from __future__ import annotations

import json
from typing import Callable, Sequence

from growth_engine.application.ports.uow import UnitOfWork
from growth_engine.application.verification.verify_publication import VerificationCandidate
from growth_engine.domain.channels.channel import ChannelConfig
from growth_engine.domain.delivery.delivery import Delivery
from growth_engine.domain.delivery.states import DeliveryState
from growth_engine.domain.kernel.hashing import canonical_json_bytes
from growth_engine.domain.ops.incident import (
    Incident,
    IncidentSeverity,
    IncidentState,
    incident_fingerprint,
)
from growth_engine.domain.publishing.execution import Execution


_JOB_OWNER = "publish-verify-worker"
# Table CHECKs allow fewer words than the use case speaks; map instead of widening the schema.
_EXISTENCE = {"EXISTS": "EXISTS", "NOT_FOUND": "NOT_FOUND", "UNAVAILABLE": "UNAVAILABLE", "MISMATCH": "EXISTS"}
_OWNERSHIP = {"MATCH": "MATCH", "MISMATCH": "MISMATCH"}


class SqliteVerificationStore:
    """Persist Meta read-back results for VerifyPublication and lease its publish-lane jobs."""

    def __init__(self, uow_factory: Callable[[], UnitOfWork], environment: str) -> None:
        self._uow_factory = uow_factory
        self._environment = environment

    def claim_verify_jobs(self, now_ms: int, *, limit: int = 10) -> Sequence[tuple[str, str, str]]:
        claimed: list[tuple[str, str, str]] = []
        with self._uow_factory().begin_immediate() as tx:
            rows = tx.connection.execute(
                """SELECT id FROM jobs
                   WHERE lane='publish' AND kind='verify_publication' AND state='PENDING' AND run_at<=?
                   ORDER BY run_at, id LIMIT ?""",
                (now_ms, limit),
            ).fetchall()
            for row in rows:
                result = tx.jobs.claim_with_lease(
                    {"id": row["id"], "state": "PENDING", "run_at": ("<=", now_ms)},
                    owner=_JOB_OWNER,
                    lease_ms=60_000,
                    now_ms=now_ms,
                )
                if result is None:
                    continue
                claimed_row, token = result
                delivery_id = json.loads(claimed_row["payload_json"]).get("delivery_id")
                if isinstance(delivery_id, str) and delivery_id:
                    claimed.append((claimed_row["id"], token, delivery_id))
        return tuple(claimed)

    def finish_verify_job(
        self,
        job_id: str,
        lease_token: str,
        *,
        at_ms: int,
        retry_at_ms: int | None = None,
        error: str | None = None,
        dead: bool = False,
    ) -> bool:
        with self._uow_factory().begin_immediate() as tx:
            row = tx.connection.execute(
                "SELECT attempts, max_attempts FROM jobs WHERE id=? AND lease_token=?",
                (job_id, lease_token),
            ).fetchone()
            if row is None:
                return False
            attempts = int(row["attempts"]) + 1
            if retry_at_ms is not None and not dead and attempts < int(row["max_attempts"]):
                from growth_engine.adapters.outbound.persistence.sqlite.cas import complete_with_lease

                return complete_with_lease(
                    tx.connection,
                    "jobs",
                    job_id,
                    lease_token,
                    fields={
                        "state": "PENDING",
                        "attempts": attempts,
                        "run_at": retry_at_ms,
                        "last_error": (error or "verify:retry")[:96],
                        "updated_at": at_ms,
                    },
                )
            state = "SUCCEEDED" if retry_at_ms is None and error is None else "DEAD"
            return tx.jobs.complete(
                job_id,
                lease_token,
                updated_at_ms=at_ms,
                state=state,
                last_error=None if error is None else error[:96],
            )

    def read_candidate(self, delivery_id: str) -> VerificationCandidate | None:
        with self._uow_factory().read_only() as tx:
            row = tx.connection.execute(
                """SELECT d.id, d.channel_id, d.platform_post_id, d.platform_visibility,
                          c.remote_account_id, c.platform, r.caption,
                          cc.id AS config_id, cc.version, cc.make_route_ref, cc.graph_api_version,
                          cc.capability_json, cc.caption_profile,
                          (SELECT e.id FROM executions e WHERE e.delivery_id=d.id
                             AND e.state IN ('REPORTED','UNKNOWN')
                             ORDER BY e.authorized_at DESC, e.id DESC LIMIT 1) AS execution_id,
                          (SELECT count(*) FROM publication_verifications v WHERE v.delivery_id=d.id
                             AND v.existence IN ('UNAVAILABLE','ERROR')) AS failed_reads
                   FROM deliveries d JOIN channels c ON c.id=d.channel_id
                   JOIN delivery_revisions r ON r.id=d.current_revision_id
                   JOIN channel_configs cc ON cc.id=r.channel_config_id
                   WHERE d.id=? AND c.environment=?""",
                (delivery_id, self._environment),
            ).fetchone()
            if row is None or not row["platform_post_id"]:
                return None
            delivery = tx.deliveries.get(delivery_id)
            execution = tx.executions.get(row["execution_id"]) if row["execution_id"] else None
        if delivery is None:
            return None
        capability = dict(json.loads(row["capability_json"]))
        capability["platform"] = row["platform"]
        return VerificationCandidate(
            delivery=delivery,
            channel_id=row["channel_id"],
            remote_page_id=row["remote_account_id"],
            platform_post_id=row["platform_post_id"],
            expected_caption=row["caption"] or "",
            channel_config=ChannelConfig(
                id=row["config_id"],
                channel_id=row["channel_id"],
                version=int(row["version"]),
                make_route_ref=row["make_route_ref"],
                graph_api_version=row["graph_api_version"],
                capability=capability,
                caption_profile=row["caption_profile"] or "default",
            ),
            attempt_number=int(row["failed_reads"]),
            execution=execution,
            previous_visibility=row["platform_visibility"],
        )

    def commit_verification(
        self,
        candidate: VerificationCandidate,
        *,
        verification_id: str,
        existence: str,
        ownership: str,
        media_present: bool | None,
        caption_match: bool | None,
        quality: str,
        platform_created_at: str | None,
        updated_delivery: Delivery,
        updated_execution: Execution | None,
        observed_visibility: str | None,
        retry_at_ms: int | None,
        incident: dict[str, object] | None,
        at_ms: int,
    ) -> bool:
        with self._uow_factory().begin_immediate() as tx:
            connection = tx.connection
            previous = candidate.delivery
            changed = updated_delivery.state is not previous.state or observed_visibility is not None
            if changed:
                fields = ["state=?", "row_version=row_version+1", "updated_at=?"]
                values: list[object] = [updated_delivery.state.value, at_ms]
                if existence == "EXISTS" and ownership == "MATCH":
                    fields += ["verified_at=?", "verification_quality=?"]
                    values += [at_ms, quality]
                if updated_delivery.state is DeliveryState.PUBLISHED and previous.state is not DeliveryState.PUBLISHED:
                    fields.append("published_at=COALESCE(published_at, ?)")
                    values.append(at_ms)
                if observed_visibility is not None:
                    fields.append("platform_visibility=?")
                    values.append(observed_visibility)
                updated = connection.execute(
                    f"UPDATE deliveries SET {', '.join(fields)} WHERE id=? AND row_version=? AND state=?",
                    (*values, previous.id, previous.row_version, previous.state.value),
                )
                if updated.rowcount != 1:
                    return False
            execution = candidate.execution
            if (
                execution is not None
                and updated_execution is not None
                and updated_execution.state is not execution.state
            ):
                moved = connection.execute(
                    "UPDATE executions SET state=?, updated_at=? WHERE id=? AND state=?",
                    (updated_execution.state.value, at_ms, execution.id, execution.state.value),
                )
                if moved.rowcount != 1:
                    raise RuntimeError("execution changed during verification")
            connection.execute(
                """INSERT INTO publication_verifications
                   (id, delivery_id, execution_id, source, checked_at, existence, ownership,
                    media_present, caption_match, quality, api_version, actor_id, evidence_json)
                   VALUES (?, ?, ?, 'meta_graph', ?, ?, ?, ?, ?, ?, ?, 'growth-engine', ?)""",
                (
                    verification_id,
                    previous.id,
                    None if execution is None else execution.id,
                    at_ms,
                    _EXISTENCE.get(existence, "ERROR"),
                    _OWNERSHIP.get(ownership, "UNAVAILABLE"),
                    _tri(media_present, "YES", "NO"),
                    _tri(caption_match, "MATCH", "MISMATCH"),
                    quality if existence in {"EXISTS", "MISMATCH", "NOT_FOUND"} else "UNAVAILABLE",
                    candidate.channel_config.graph_api_version,
                    canonical_json_bytes({
                        "existence": existence,
                        "ownership": ownership,
                        "platform_created_at": platform_created_at,
                        "platform_post_id": candidate.platform_post_id,
                        "retry_at_ms": retry_at_ms,
                    }).decode("utf-8"),
                ),
            )
            if incident is not None:
                incident_type = str(incident["incident_type"])
                tx.incidents.open_or_touch(
                    Incident(
                        id=str(incident["incident_id"]),
                        type=incident_type,
                        fingerprint=incident_fingerprint(incident_type, candidate.channel_id, previous.id),
                        channel_id=candidate.channel_id,
                        ref=previous.id,
                        severity=IncidentSeverity(str(incident["severity"])),
                        state=IncidentState.OPEN,
                        first_seen_at_ms=at_ms,
                        last_seen_at_ms=at_ms,
                    ),
                    details_json=canonical_json_bytes(incident.get("details", {})).decode("utf-8"),
                )
            tx.audit.append(
                event_id=verification_id,
                aggregate_type="delivery",
                aggregate_id=previous.id,
                actor="growth-engine",
                action="publication.verified" if existence == "EXISTS" and ownership == "MATCH"
                else f"publication.verify_{existence.lower()}",
                before_hash=None,
                after_hash=None,
                details_json=canonical_json_bytes({
                    "state": updated_delivery.state.value,
                    "quality": quality,
                    "platform_post_id": candidate.platform_post_id,
                }).decode("utf-8"),
                correlation_id=f"verify:{previous.id}",
                created_at_ms=at_ms,
            )
        return True


def _tri(value: bool | None, yes: str, no: str) -> str:
    return "UNAVAILABLE" if value is None else (yes if value else no)

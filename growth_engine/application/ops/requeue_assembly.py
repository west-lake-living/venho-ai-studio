from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable

from growth_engine.application.ports.uow import UnitOfWork
from growth_engine.domain.delivery.revision import normalize_caption


_ACTION = "content.assembly_requeued"
_RETRYABLE = (
    "ERR_GC2_QC_POST_RESPONSE_FAILED:",
    "ERR_GC2_JOB_UNSUPPORTED_QC_CONFIGURATION_ERROR:",
)


class RequeueAssemblyError(ValueError):
    code = "ERR_GC2_REQUEUE_ASSEMBLY_BLOCKED"


@dataclass(frozen=True)
class RequeueAssemblyPlan:
    job_id: str
    delivery_id: str
    slot: str
    channel_key: str
    max_new_qc_calls: int
    already_processed: bool = False


class RequeueAssembly:
    """Put one failed revision assembly back in the jobs lane.

    The worker reuses saved QC reports and settled responses; only images never
    sent to QC can cost a new call. The result is at most IN_REVIEW.
    """

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        *,
        environment: str,
        now_ms: Callable[[], int],
        id_factory: Callable[[], str],
    ) -> None:
        self._uow_factory = uow_factory
        self._environment = environment
        self._now_ms = now_ms
        self._id_factory = id_factory

    def preview(self, job_id: str) -> RequeueAssemblyPlan:
        with self._uow_factory().read_only() as tx:
            return self._plan(tx.connection, job_id)

    def execute(self, job_id: str, *, actor: str = "growth-engine-operator") -> RequeueAssemblyPlan:
        now_ms = self._now_ms()
        with self._uow_factory().begin_immediate() as tx:
            plan = self._plan(tx.connection, job_id)
            if plan.already_processed:
                return plan
            updated = tx.connection.execute(
                """UPDATE jobs SET state='PENDING', run_at=?, last_error=NULL, lease_owner=NULL,
                          lease_token=NULL, lease_until=NULL, updated_at=?
                   WHERE id=? AND kind='assemble_revision' AND state='FAILED'""",
                (now_ms, now_ms, job_id),
            )
            if updated.rowcount != 1:
                raise RequeueAssemblyError("job changed before it could be requeued")
            tx.audit.append(
                event_id=self._id_factory(),
                aggregate_type="job",
                aggregate_id=job_id,
                actor=actor,
                action=_ACTION,
                before_hash=None,
                after_hash=None,
                details_json=json.dumps({
                    "delivery_id": plan.delivery_id,
                    "max_new_qc_calls": plan.max_new_qc_calls,
                }),
                correlation_id=f"requeue-assembly:{job_id}",
                created_at_ms=now_ms,
            )
        return plan

    def _plan(self, connection: Any, job_id: str) -> RequeueAssemblyPlan:
        row = connection.execute(
            """SELECT j.state AS job_state, j.last_error, j.payload_json,
                      d.id AS delivery_id, d.state AS delivery_state, d.active,
                      d.current_revision_id, c.channel_key, c.environment, c.enabled, c.paused,
                      cc.caption_profile, p.source_snapshot_json,
                      s.local_date, s.local_time, s.deadline_at, s.cancelled_at
               FROM jobs j
               JOIN deliveries d ON d.id=json_extract(j.payload_json,'$.delivery_id')
               JOIN channels c ON c.id=d.channel_id
               JOIN channel_configs cc ON cc.channel_id=c.id
               JOIN content_packages p ON p.id=d.package_id
               JOIN slot_targets st ON st.id=d.target_id
               JOIN slots s ON s.id=st.slot_id
               WHERE j.id=? AND j.kind='assemble_revision' ORDER BY cc.version DESC LIMIT 1""",
            (job_id,),
        ).fetchone()
        if row is None or row["environment"] != self._environment:
            raise RequeueAssemblyError("assembly job was not found in this environment")
        slot = f"{row['local_date']} {row['local_time']}"
        if row["job_state"] in {"PENDING", "RUNNING", "SUCCEEDED"}:
            return RequeueAssemblyPlan(
                job_id, str(row["delivery_id"]), slot, str(row["channel_key"]), 0, already_processed=True
            )
        if row["job_state"] != "FAILED" or not str(row["last_error"] or "").startswith(_RETRYABLE):
            raise RequeueAssemblyError("job did not fail with a retryable QC error")
        if row["delivery_state"] != "DRAFT" or not row["active"] or row["current_revision_id"] is not None:
            raise RequeueAssemblyError("delivery is not an active draft without a revision")
        if row["cancelled_at"] is not None or int(row["deadline_at"]) <= self._now_ms():
            raise RequeueAssemblyError("slot is cancelled or past its deadline")
        if not row["enabled"] or row["paused"]:
            raise RequeueAssemblyError("channel is disabled or paused")
        artifacts = connection.execute(
            """SELECT (SELECT count(*) FROM outbox_commands WHERE delivery_id=?)
                    + (SELECT count(*) FROM executions WHERE delivery_id=?)""",
            (row["delivery_id"], row["delivery_id"]),
        ).fetchone()[0]
        if artifacts:
            raise RequeueAssemblyError("delivery already has dispatch artifacts")
        return RequeueAssemblyPlan(
            job_id,
            str(row["delivery_id"]),
            slot,
            str(row["channel_key"]),
            self._max_new_qc_calls(connection, row),
        )

    @staticmethod
    def _max_new_qc_calls(connection: Any, row: Any) -> int:
        captions = json.loads(row["source_snapshot_json"]).get("captions_by_profile", {})
        caption = captions.get(str(row["caption_profile"] or "default")) or captions.get("default") or ""
        caption_hash = hashlib.sha256(normalize_caption(caption).encode("utf-8")).hexdigest()
        calls = 0
        for option in json.loads(row["payload_json"]).get("asset_options", []):
            if str(option.get("option_id", "")).upper() not in {"A", "C", "FALLBACK"}:
                continue
            paid = connection.execute(
                """SELECT 1 FROM media_variants v
                   JOIN paid_calls pc ON pc.business_key LIKE 'qc:' || v.sha256 || ':' || ? || ':%'
                   WHERE v.asset_id=? AND pc.state='SETTLED' AND pc.provider_response_json IS NOT NULL
                   LIMIT 1""",
                (caption_hash, option.get("asset_id")),
            ).fetchone()
            calls += paid is None
        return calls

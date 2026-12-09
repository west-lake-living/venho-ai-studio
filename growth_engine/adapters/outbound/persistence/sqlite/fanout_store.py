from __future__ import annotations

import hashlib
import json
from typing import Callable, Sequence

from growth_engine.application.content.fan_out import FanOutChild, FanOutSource
from growth_engine.application.ports.uow import UnitOfWork
from growth_engine.domain.delivery.revision import normalize_caption
from growth_engine.domain.delivery.fanout import CHILD_CHANNEL_KEYS, SOURCE_CHANNEL_KEY, applies, is_fanout_child
from growth_engine.domain.ops.incident import Incident, IncidentSeverity, IncidentState, incident_fingerprint

_CHILD_KEYS_SQL = ",".join(f"'{key}'" for key in CHILD_CHANNEL_KEYS)
# A parent in any of these states still owns its slot; children of other slots are orphans.
_PARENT_HOLDS_SLOT = "('IN_REVIEW','APPROVED','QUEUED','EXECUTING','REPORTED_PUBLISHED','PUBLISHED','UNKNOWN')"
_LIVE_WORK = """(EXISTS(SELECT 1 FROM executions e WHERE e.delivery_id=d.id
                   AND e.state IN ('AUTHORIZED','REPORTED','UNKNOWN'))
                 OR EXISTS(SELECT 1 FROM outbox_commands oc WHERE oc.delivery_id=d.id
                   AND oc.state IN ('PENDING','DELIVERING','ACKED','AUTHORIZED')))"""


class SqliteFanOutStore:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], ids, environment: str) -> None:
        self._uow_factory = uow_factory
        self._ids = ids
        self._environment = environment

    def list_sources(self, now_ms: int) -> Sequence[FanOutSource]:
        if not applies(self._environment):
            return ()
        with self._uow_factory().read_only() as tx:
            rows = tx.connection.execute(
                f"""SELECT s.id AS slot_id, s.local_date, s.local_time, s.lane,
                           d.id, d.state, d.package_id, r.id AS revision_id, r.caption,
                           r.variant_id, v.asset_id, r.qc_report_id,
                           (a.decision='APPROVE' AND a.revision_id=r.id AND a.payload_hash=r.payload_hash
                             AND NOT EXISTS(SELECT 1 FROM approval_decisions x
                               WHERE x.decision='REVOKE' AND x.revokes_id=a.id)) AS approved
                    FROM deliveries d
                    JOIN channels c ON c.id=d.channel_id
                    JOIN slot_targets st ON st.id=d.target_id
                    JOIN slots s ON s.id=st.slot_id
                    JOIN delivery_revisions r ON r.id=d.current_revision_id AND r.delivery_id=d.id
                    JOIN media_variants v ON v.id=r.variant_id
                    LEFT JOIN approval_decisions a ON a.id=d.active_approval_id
                    WHERE c.environment=? AND c.channel_key='{SOURCE_CHANNEL_KEY}'
                      AND d.active=1 AND d.state IN ('IN_REVIEW','APPROVED')
                      AND s.cancelled_at IS NULL AND s.scheduled_at>? AND s.deadline_at>?
                    ORDER BY s.scheduled_at, s.id""",
                (self._environment, now_ms, now_ms),
            ).fetchall()
        return tuple(
            FanOutSource(
                slot_id=row["slot_id"], local_date=row["local_date"], local_time=row["local_time"],
                lane=row["lane"], delivery_id=row["id"], state=row["state"], package_id=row["package_id"],
                revision_id=row["revision_id"], caption=row["caption"], variant_id=row["variant_id"],
                asset_id=row["asset_id"], qc_report_id=row["qc_report_id"], approved=bool(row["approved"]),
            )
            for row in rows
        )

    def list_children(self, slot_id: str) -> Sequence[FanOutChild]:
        with self._uow_factory().read_only() as tx:
            rows = tx.connection.execute(
                f"""SELECT c.id AS channel_id, c.channel_key, c.platform, c.enabled,
                           st.id AS target_id, d.id AS delivery_id, d.state, d.row_version, d.package_id,
                           d.current_revision_id, fl.parent_delivery_id, fl.parent_revision_id,
                           CASE WHEN d.id IS NULL THEN 0 ELSE {_LIVE_WORK} END AS live,
                           cr.variant_id AS current_variant_id, cv.asset_id AS current_asset_id,
                           ca.source_type='upload' AS current_asset_uploaded, pv.asset_id AS parent_asset_id
                    FROM channels c
                    LEFT JOIN slot_targets st ON st.slot_id=? AND st.channel_id=c.id
                    LEFT JOIN deliveries d ON d.target_id=st.id AND d.active=1
                    LEFT JOIN fanout_links fl ON fl.child_revision_id=d.current_revision_id
                    LEFT JOIN delivery_revisions cr ON cr.id=d.current_revision_id
                    LEFT JOIN media_variants cv ON cv.id=cr.variant_id
                    LEFT JOIN media_assets ca ON ca.id=cv.asset_id
                    LEFT JOIN delivery_revisions pr ON pr.id=fl.parent_revision_id
                    LEFT JOIN media_variants pv ON pv.id=pr.variant_id
                    WHERE c.environment=? AND c.channel_key IN ({_CHILD_KEYS_SQL})
                    ORDER BY c.channel_key""",
                (slot_id, self._environment),
            ).fetchall()
        return tuple(_child(row) for row in rows)

    def list_orphans(self, now_ms: int) -> Sequence[tuple[FanOutChild, str, str, str, str]]:
        if not applies(self._environment):
            return ()
        with self._uow_factory().read_only() as tx:
            rows = tx.connection.execute(
                f"""SELECT c.id AS channel_id, c.channel_key, c.platform, c.enabled,
                           st.id AS target_id, d.id AS delivery_id, d.state, d.row_version, d.package_id,
                           d.current_revision_id, fl.parent_delivery_id, fl.parent_revision_id,
                           {_LIVE_WORK} AS live, s.id AS slot_id, s.local_date, s.local_time
                    FROM deliveries d
                    JOIN channels c ON c.id=d.channel_id
                    JOIN slot_targets st ON st.id=d.target_id
                    JOIN slots s ON s.id=st.slot_id
                    LEFT JOIN fanout_links fl ON fl.child_revision_id=d.current_revision_id
                    WHERE c.environment=? AND c.channel_key IN ({_CHILD_KEYS_SQL})
                      AND d.active=1 AND d.state='APPROVED' AND s.scheduled_at>?
                      AND NOT EXISTS(
                        SELECT 1 FROM deliveries p JOIN slot_targets pt ON pt.id=p.target_id
                        JOIN channels pc ON pc.id=p.channel_id
                        WHERE pt.slot_id=s.id AND pc.channel_key='{SOURCE_CHANNEL_KEY}'
                          AND p.active=1 AND p.state IN {_PARENT_HOLDS_SLOT})""",
                (self._environment, now_ms),
            ).fetchall()
        return tuple(
            (_child(row), row["parent_delivery_id"] or "", row["slot_id"], row["local_date"], row["local_time"])
            for row in rows
        )

    def list_withdrawable(self, now_ms: int) -> Sequence[tuple[FanOutChild, str, str, str]]:
        """Every active fan-out child of a future slot, for the channel-closing rollback."""
        if not applies(self._environment):
            return ()
        with self._uow_factory().read_only() as tx:
            rows = tx.connection.execute(
                f"""SELECT c.id AS channel_id, c.channel_key, c.platform, c.enabled,
                           st.id AS target_id, d.id AS delivery_id, d.state, d.row_version, d.package_id,
                           d.current_revision_id, fl.parent_delivery_id, fl.parent_revision_id,
                           {_LIVE_WORK} AS live, s.id AS slot_id, s.local_date, s.local_time
                    FROM deliveries d
                    JOIN channels c ON c.id=d.channel_id
                    JOIN slot_targets st ON st.id=d.target_id
                    JOIN slots s ON s.id=st.slot_id
                    LEFT JOIN fanout_links fl ON fl.child_revision_id=d.current_revision_id
                    WHERE c.environment=? AND c.channel_key IN ({_CHILD_KEYS_SQL})
                      AND d.active=1 AND s.scheduled_at>?
                      AND d.state IN ('DRAFT','IN_REVIEW','APPROVED','QUEUED','EXECUTING')
                    ORDER BY s.scheduled_at, c.channel_key""",
                (self._environment, now_ms),
            ).fetchall()
        return tuple((_child(row), row["slot_id"], row["local_date"], row["local_time"]) for row in rows)

    def is_child(self, delivery_id: str) -> bool:
        with self._uow_factory().read_only() as tx:
            row = tx.connection.execute(
                "SELECT c.channel_key, c.environment FROM deliveries d JOIN channels c ON c.id=d.channel_id WHERE d.id=?",
                (delivery_id,),
            ).fetchone()
        return row is not None and is_fanout_child(row["channel_key"], row["environment"])

    def ensure_target(self, slot_id: str, channel_id: str, *, correlation_id: str, now_ms: int) -> str:
        with self._uow_factory().begin_immediate() as tx:
            existing = tx.connection.execute(
                "SELECT id FROM slot_targets WHERE slot_id=? AND channel_id=?", (slot_id, channel_id)
            ).fetchone()
            if existing is not None:
                return str(existing["id"])
            target_id = self._ids.new_id()
            tx.connection.execute(
                "INSERT INTO slot_targets (id, slot_id, channel_id, required) VALUES (?, ?, ?, 1)",
                (target_id, slot_id, channel_id),
            )
            tx.audit.append(
                event_id=self._ids.new_id(), aggregate_type="slot_target", aggregate_id=target_id,
                actor="growth-engine-fanout", action="ensure_slot_target", before_hash=None, after_hash=None,
                details_json=json.dumps({"slot_id": slot_id, "channel_id": channel_id}),
                correlation_id=correlation_id, created_at_ms=now_ms,
            )
            return target_id

    def child_row_version(self, delivery_id: str) -> int:
        with self._uow_factory().read_only() as tx:
            return int(tx.connection.execute(
                "SELECT row_version FROM deliveries WHERE id=?", (delivery_id,)
            ).fetchone()[0])

    def find_variant(self, asset_id: str, transform_version: str) -> str | None:
        with self._uow_factory().read_only() as tx:
            row = tx.connection.execute(
                """SELECT id FROM media_variants WHERE asset_id=? AND transform_version=?
                   ORDER BY created_at DESC, id DESC LIMIT 1""",
                (asset_id, transform_version),
            ).fetchone()
        return None if row is None else str(row["id"])

    def reusable_qc(self, asset_id: str, caption: str, package_id: str) -> tuple[str, str] | None:
        """A passing report of any rendition of this original for this caption and the package facts."""
        caption_hash = hashlib.sha256(normalize_caption(caption).encode("utf-8")).hexdigest()
        with self._uow_factory().read_only() as tx:
            row = tx.connection.execute(
                """SELECT q.id, q.variant_id FROM qc_reports q
                   JOIN media_variants v ON v.id=q.variant_id
                   JOIN content_packages p ON p.id=?
                   WHERE v.asset_id=? AND q.caption_hash=? AND q.fact_snapshot_hash=p.fact_snapshot_hash
                     AND q.decision IN ('PASS','REVIEW') AND v.qc_status NOT IN ('FAIL','QUARANTINED')
                   ORDER BY q.created_at DESC, q.id DESC LIMIT 1""",
                (package_id, asset_id, caption_hash),
            ).fetchone()
        return None if row is None else (str(row["id"]), str(row["variant_id"]))

    def package_facts(self, package_id: str) -> tuple[dict[str, object], str]:
        with self._uow_factory().read_only() as tx:
            row = tx.connection.execute(
                "SELECT fact_snapshot_json, fact_snapshot_hash FROM content_packages WHERE id=?", (package_id,)
            ).fetchone()
        if row is None:
            raise RuntimeError("fan-out package is missing")
        return json.loads(str(row["fact_snapshot_json"])), str(row["fact_snapshot_hash"])

    def create_linked_revision(
        self,
        child_delivery_id: str,
        *,
        parent_delivery_id: str,
        parent_revision_id: str,
        caption: str,
        variant_id: str,
        create_revision: Callable[..., object],
        now_ms: int,
    ) -> str:
        with self._uow_factory().begin_immediate() as tx:
            parent = tx.connection.execute(
                "SELECT current_revision_id, active FROM deliveries WHERE id=?", (parent_delivery_id,)
            ).fetchone()
            if parent is None or parent["current_revision_id"] != parent_revision_id or not parent["active"]:
                raise RuntimeError("fb_hanoi revision changed before fan-out could copy it")
            expected = int(tx.connection.execute(
                "SELECT row_version FROM deliveries WHERE id=?", (child_delivery_id,)
            ).fetchone()[0])
            result = create_revision(tx, expected)
            revision_id = str(result.revision.payload["revision_id"])  # type: ignore[attr-defined]
            tx.connection.execute(
                """INSERT INTO fanout_links
                   (child_revision_id, child_delivery_id, parent_delivery_id, parent_revision_id, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (revision_id, child_delivery_id, parent_delivery_id, parent_revision_id, now_ms),
            )
            return revision_id

    def supersede_child(self, delivery_id: str, *, reason: str, correlation_id: str, now_ms: int) -> None:
        """Retire a fan-out copy and free its target (SUPERSEDED is the only inactive state)."""
        with self._uow_factory().begin_immediate() as tx:
            row = tx.connection.execute(
                f"""SELECT d.state, d.row_version, d.active, c.channel_key FROM deliveries d
                    JOIN channels c ON c.id=d.channel_id WHERE d.id=?""",
                (delivery_id,),
            ).fetchone()
            if row is None or row["channel_key"] not in CHILD_CHANNEL_KEYS or not row["active"]:
                raise RuntimeError("not an active fan-out copy")
            if row["state"] not in ("DRAFT", "IN_REVIEW", "APPROVED"):
                raise RuntimeError("fan-out copy is already handed to publishing")
            live = tx.connection.execute(f"SELECT {_LIVE_WORK} FROM deliveries d WHERE d.id=?", (delivery_id,)).fetchone()[0]
            if live:
                raise RuntimeError("fan-out copy has live publishing work")
            tx.cas_update(
                "deliveries", delivery_id, expected_row_version=int(row["row_version"]),
                fields={"state": "SUPERSEDED", "active": 0, "active_approval_id": None, "updated_at": now_ms},
            )
            tx.audit.append(
                event_id=self._ids.new_id(), aggregate_type="delivery", aggregate_id=delivery_id,
                actor="growth-engine-fanout", action="fanout.superseded", before_hash=None, after_hash=None,
                details_json=json.dumps({"from_state": row["state"], "reason": reason}, ensure_ascii=False),
                correlation_id=correlation_id, created_at_ms=now_ms,
            )

    def report_blocked(self, *, channel_id: str, parent_delivery_id: str, kind: str,
                       details: dict[str, object], now_ms: int) -> None:
        with self._uow_factory().begin_immediate() as tx:
            tx.incidents.open_or_touch(
                Incident(
                    id=self._ids.new_id(), type=kind,
                    fingerprint=incident_fingerprint(kind, channel_id, parent_delivery_id),
                    channel_id=channel_id, ref=parent_delivery_id, severity=IncidentSeverity.HIGH,
                    state=IncidentState.OPEN, first_seen_at_ms=now_ms, last_seen_at_ms=now_ms,
                ),
                details_json=json.dumps(details, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            )


def _child(row) -> FanOutChild:
    keys = set(row.keys())
    extra = {} if "current_variant_id" not in keys else {
        "current_variant_id": row["current_variant_id"], "current_asset_id": row["current_asset_id"],
        "current_asset_uploaded": bool(row["current_asset_uploaded"]),
        "linked_parent_asset_id": row["parent_asset_id"],
    }
    return FanOutChild(
        channel_id=row["channel_id"], channel_key=row["channel_key"], platform=row["platform"],
        enabled=bool(row["enabled"]), target_id=row["target_id"], delivery_id=row["delivery_id"],
        state=row["state"], row_version=row["row_version"], package_id=row["package_id"],
        current_revision_id=row["current_revision_id"], linked_parent_delivery_id=row["parent_delivery_id"],
        linked_parent_revision_id=row["parent_revision_id"], has_live_work=bool(row["live"]), **extra,
    )

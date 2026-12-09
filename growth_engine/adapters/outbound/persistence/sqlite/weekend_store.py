from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from growth_engine.application.content.weekend_events import WeekendDecision
from growth_engine.application.ports.uow import UnitOfWork
from growth_engine.domain.content.weekend_event import (
    DECISION_SOURCES,
    EVENT_SOURCE,
    FALLBACK_SOURCE,
    SKIP_SOURCE,
    WeekendWindow,
    weekend_window,
)

_EVENT_LANES = ("special",)
# Skip beats everything; an unused approved event beats the fallback Harry may have chosen earlier.
_PRECEDENCE = {SKIP_SOURCE: 0, EVENT_SOURCE: 1, FALLBACK_SOURCE: 2}


class SqliteWeekendStore:
    """Read model for Saturday event decisions; writes only the APPROVED→USED step."""

    def __init__(self, uow_factory: Callable[[], UnitOfWork], *, project_id: str = "venho_hotel") -> None:
        self._uow_factory = uow_factory
        self._project_id = project_id

    def saturday_slots(self, start_ms: int, end_ms: int) -> Sequence[tuple[str, int]]:
        # Only slots still waiting for a post: one already written (and maybe approved) needs no scan or alert.
        with self._uow_factory().read_only() as tx:
            rows = tx.connection.execute(
                f"""SELECT id, scheduled_at FROM slots
                    WHERE project_id=? AND lane IN ({','.join('?' for _ in _EVENT_LANES)})
                      AND cancelled_at IS NULL AND scheduled_at BETWEEN ? AND ?
                      AND NOT EXISTS (
                          SELECT 1 FROM slot_targets st JOIN deliveries d ON d.target_id = st.id
                          WHERE st.slot_id = slots.id AND d.active = 1 AND d.package_id IS NOT NULL)
                    ORDER BY scheduled_at""",
                (self._project_id, *_EVENT_LANES, start_ms, end_ms),
            ).fetchall()
        return tuple((str(row["id"]), int(row["scheduled_at"])) for row in rows)

    def known_event_keys(self, external_keys: Sequence[str]) -> set[str]:
        keys = sorted(set(external_keys))
        if not keys:
            return set()
        with self._uow_factory().read_only() as tx:
            rows = tx.connection.execute(
                f"""SELECT DISTINCT external_key FROM research_candidates
                    WHERE project_id=? AND source=? AND external_key IN ({','.join('?' for _ in keys)})""",
                (self._project_id, EVENT_SOURCE, *keys),
            ).fetchall()
        return {str(row["external_key"]) for row in rows}

    def weekend_decision(self, window: WeekendWindow, *, unused_only: bool = False) -> WeekendDecision | None:
        with self._uow_factory().read_only() as tx:
            return _decision(tx.connection, self._project_id, window, unused_only=unused_only)

    def slot_binding(self, slot_id: str) -> tuple[str, WeekendDecision | None] | None:
        """None for slots without the event rule; otherwise (kind, decision).

        kind is "event" or "fallback" (generate), "skip" (Harry dropped the slot) or
        "wait" (nothing approved yet: never write a generic Saturday post).
        """
        with self._uow_factory().read_only() as tx:
            slot = tx.connection.execute(
                "SELECT lane, scheduled_at FROM slots WHERE id=?", (slot_id,)
            ).fetchone()
            if slot is None or slot["lane"] not in _EVENT_LANES:
                return None
            window = weekend_window(int(slot["scheduled_at"]))
            skip = _decision(tx.connection, self._project_id, window, unused_only=False, sources=(SKIP_SOURCE,))
            if skip is not None:
                return "skip", skip
            decision = _decision(tx.connection, self._project_id, window, unused_only=True)
        if decision is None:
            return "wait", None
        return ("event" if decision.source == EVENT_SOURCE else "fallback"), decision

    def mark_candidate_used(self, candidate_id: str, *, slot_id: str, now_ms: int, correlation_id: str) -> bool:
        with self._uow_factory().begin_immediate() as tx:
            changed = tx.connection.execute(
                """UPDATE research_candidates SET state='USED', row_version=row_version+1
                   WHERE id=? AND state='APPROVED'""",
                (candidate_id,),
            ).rowcount
            if changed == 1:
                tx.connection.execute(
                    """INSERT INTO audit_events
                       (id, aggregate_type, aggregate_id, actor, action, before_hash, after_hash,
                        details_json, correlation_id, created_at)
                       VALUES (?, 'research_candidate', ?, 'weekend-lane', 'candidate.used', NULL, NULL, ?, ?, ?)""",
                    (
                        f"candidate-used:{candidate_id}",
                        candidate_id,
                        json.dumps({"slot_id": slot_id}, separators=(",", ":")),
                        correlation_id,
                        now_ms,
                    ),
                )
        return changed == 1

    def package_event(self, candidate_id: str | None) -> tuple[str, dict] | None:
        """(source, payload) of the candidate a package was written from, if any."""
        if not candidate_id:
            return None
        with self._uow_factory().read_only() as tx:
            return candidate_event(tx.connection, candidate_id)


def candidate_event(connection: Any, candidate_id: str | None) -> tuple[str, dict] | None:
    if not candidate_id:
        return None
    row = connection.execute(
        "SELECT source, payload_json FROM research_candidates WHERE id=?", (candidate_id,)
    ).fetchone()
    if row is None or row["source"] not in DECISION_SOURCES:
        return None
    return str(row["source"]), json.loads(row["payload_json"])


def _decision(
    connection: Any,
    project_id: str,
    window: WeekendWindow,
    *,
    unused_only: bool,
    sources: tuple[str, ...] = tuple(sorted(DECISION_SOURCES)),
) -> WeekendDecision | None:
    states = ("APPROVED",) if unused_only else ("APPROVED", "USED")
    rows = connection.execute(
        f"""SELECT id, source, state, payload_json, created_at FROM research_candidates
            WHERE project_id=? AND source IN ({','.join('?' for _ in sources)})
              AND state IN ({','.join('?' for _ in states)})
              AND event_start_at IS NOT NULL
              AND event_start_at<=? AND COALESCE(event_end_at, event_start_at)>=?
            ORDER BY created_at, id""",
        (project_id, *sources, *states, window.end_ms, window.start_ms),
    ).fetchall()
    if not rows:
        return None
    row = min(rows, key=lambda item: (_PRECEDENCE.get(item["source"], 9), item["created_at"], item["id"]))
    return WeekendDecision(str(row["id"]), str(row["source"]), str(row["state"]), json.loads(row["payload_json"]))

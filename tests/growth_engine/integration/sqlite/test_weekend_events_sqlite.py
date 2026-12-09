from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from growth_engine.adapters.outbound.persistence.sqlite.review_store import SqliteReviewStore
from growth_engine.adapters.outbound.persistence.sqlite.review_workflows import SqliteReviewWorkflowStore
from growth_engine.adapters.outbound.persistence.sqlite.weekend_store import SqliteWeekendStore
from growth_engine.application.errors import Conflict
from growth_engine.application.review.approve_group import ApprovalItem, ApproveGroup
from growth_engine.application.review.build_review_snapshot import weekend_warnings
from growth_engine.domain.content.weekend_event import (
    EVENT_SOURCE,
    FALLBACK_SOURCE,
    SKIP_SOURCE,
    WeekendEvent,
    day_bounds_ms,
    weekend_window,
)
from growth_engine.domain.delivery.allowed_actions import allowed_actions
from growth_engine.domain.kernel.errors import ErrorCode
from tests.growth_engine.integration.sqlite.test_review_workflows_sqlite import _in_review
from tests.growth_engine.support.fakes import FakeClock, SeqIds

ICT = ZoneInfo("Asia/Ho_Chi_Minh")


def _slot(uow_factory) -> tuple[str, int, int]:
    with uow_factory().read_only() as tx:
        row = tx.connection.execute(
            """SELECT s.id, s.scheduled_at, d.row_version FROM deliveries d
               JOIN slot_targets st ON st.id=d.target_id JOIN slots s ON s.id=st.slot_id
               WHERE d.id='delivery-synthetic'"""
        ).fetchone()
    return str(row[0]), int(row[1]), int(row[2])


def _candidate(uow_factory, candidate_id: str, source: str, start: date, end: date, *, state="APPROVED", payload=None):
    start_ms, end_ms = day_bounds_ms(start, end)
    with uow_factory().begin_immediate() as tx:
        tx.connection.execute(
            """INSERT INTO research_candidates
               (id, project_id, source, external_key, source_revision, event_key, topic_key,
                event_start_at, event_end_at, expires_at, payload_json, source_hash, state, created_at)
               VALUES (?, 'venho_hotel', ?, ?, 'r1', NULL, ?, ?, ?, ?, ?, ?, ?, 1)""",
            (candidate_id, source, candidate_id, candidate_id, start_ms, end_ms, end_ms,
             json.dumps(payload or {}), "a" * 64, state),
        )


def _bind(uow_factory, candidate_id: str) -> None:
    # Packages are immutable in production; the fixture package is re-pointed only for this test.
    with uow_factory().begin_immediate() as tx:
        tx.connection.execute("DROP TRIGGER no_package_update")
        tx.connection.execute(
            "UPDATE content_packages SET candidate_id=? WHERE id=(SELECT package_id FROM deliveries WHERE id='delivery-synthetic')",
            (candidate_id,),
        )


def _make_special(uow_factory, slot_id: str) -> None:
    with uow_factory().begin_immediate() as tx:
        tx.connection.execute("UPDATE slots SET lane='special' WHERE id=?", (slot_id,))


def _event_payload(day: date) -> dict:
    return WeekendEvent(
        name="TIX3 Live Tour 2026", start_date=day, end_date=day, venue="Nhà Thi đấu Tây Hồ",
        source_url="https://vnexpress.net/a.html", category="culture", start_time="19:00", distance_km=2.4,
    ).to_payload()


def test_approval_is_refused_when_the_event_is_not_on_the_slot_weekend(tmp_path: Path) -> None:
    _, uow_factory, _, _, _, revision = _in_review(tmp_path)
    slot_id, scheduled_at, row_version = _slot(uow_factory)
    window = weekend_window(scheduled_at)
    other_weekend = window.saturday + timedelta(days=7)
    _candidate(uow_factory, "cand-late", EVENT_SOURCE, other_weekend, other_weekend, state="USED")
    _bind(uow_factory, "cand-late")
    use_case = ApproveGroup(SqliteReviewWorkflowStore(uow_factory, SeqIds("wk")), FakeClock(2_000))
    item = ApprovalItem("delivery-synthetic", "revision-a", revision.payload_hash, row_version)

    with pytest.raises(Conflict) as raised:
        use_case.execute((item,), actor="synthetic-operator", principal="bff-test", idempotency_key="late")
    assert ErrorCode.FACT_EXPIRED.value in str(raised.value.details)

    snapshot = SqliteReviewStore(uow_factory, SeqIds("rv"), FakeClock(2_000)).load_review_data("delivery-synthetic")
    assert snapshot.action_context["event_window_ok"] is False
    approve = next(view for view in allowed_actions(snapshot.delivery, snapshot.action_context) if view.action == "approve")
    assert approve.enabled is False


def test_approval_passes_the_event_check_when_the_event_is_on_that_weekend(tmp_path: Path) -> None:
    _, uow_factory, _, _, _, revision = _in_review(tmp_path)
    _, scheduled_at, row_version = _slot(uow_factory)
    saturday = weekend_window(scheduled_at).saturday
    _candidate(uow_factory, "cand-ok", EVENT_SOURCE, saturday, saturday, state="USED", payload=_event_payload(saturday))
    _bind(uow_factory, "cand-ok")

    result = ApproveGroup(SqliteReviewWorkflowStore(uow_factory, SeqIds("wk")), FakeClock(2_000)).execute(
        (ApprovalItem("delivery-synthetic", "revision-a", revision.payload_hash, row_version),),
        actor="synthetic-operator", principal="bff-test", idempotency_key="ok",
    )
    assert len(result.approvals) == 1

    snapshot = SqliteReviewStore(uow_factory, SeqIds("rv"), FakeClock(2_000)).load_review_data("delivery-synthetic")
    assert snapshot.weekend["source"] == EVENT_SOURCE and snapshot.weekend["name"] == "TIX3 Live Tour 2026"


def test_slot_binding_prefers_skip_then_unused_event_then_fallback(tmp_path: Path) -> None:
    _, uow_factory, _, _, _, _ = _in_review(tmp_path)
    slot_id, scheduled_at, _ = _slot(uow_factory)
    store = SqliteWeekendStore(uow_factory)
    assert store.slot_binding(slot_id) is None  # regular slots have no event rule

    _make_special(uow_factory, slot_id)
    saturday = weekend_window(scheduled_at).saturday
    assert store.slot_binding(slot_id) == ("wait", None)

    _candidate(uow_factory, "fb-1", FALLBACK_SOURCE, saturday, saturday + timedelta(days=1))
    assert store.slot_binding(slot_id)[0] == "fallback"
    _candidate(uow_factory, "ev-1", EVENT_SOURCE, saturday, saturday, payload=_event_payload(saturday))
    kind, decision = store.slot_binding(slot_id)
    assert (kind, decision.candidate_id) == ("event", "ev-1")

    assert store.mark_candidate_used("ev-1", slot_id=slot_id, now_ms=3_000, correlation_id="t") is True
    assert store.mark_candidate_used("ev-1", slot_id=slot_id, now_ms=3_000, correlation_id="t") is False
    assert store.slot_binding(slot_id)[0] == "fallback"

    _candidate(uow_factory, "skip-1", SKIP_SOURCE, saturday, saturday + timedelta(days=1))
    assert store.slot_binding(slot_id)[0] == "skip"
    assert store.weekend_decision(weekend_window(scheduled_at)).source == SKIP_SOURCE


def test_known_event_keys_and_saturday_slots(tmp_path: Path) -> None:
    _, uow_factory, _, _, _, _ = _in_review(tmp_path)
    slot_id, scheduled_at, _ = _slot(uow_factory)
    store = SqliteWeekendStore(uow_factory)
    window = weekend_window(scheduled_at)
    _candidate(uow_factory, "evt-known", EVENT_SOURCE, window.saturday, window.saturday, state="REJECTED")

    assert store.known_event_keys(["evt-known", "evt-new"]) == {"evt-known"}
    assert store.saturday_slots(scheduled_at - 1, scheduled_at + 1) == ()
    _make_special(uow_factory, slot_id)
    # The fixture slot already has a written post: no scan, no Thursday alert.
    assert store.saturday_slots(scheduled_at - 1, scheduled_at + 1) == ()
    with uow_factory().begin_immediate() as tx:
        tx.connection.execute("UPDATE deliveries SET active=0, state='SUPERSEDED' WHERE id='delivery-synthetic'")
    assert store.saturday_slots(scheduled_at - 1, scheduled_at + 1) == ((slot_id, scheduled_at),)


def test_review_warns_for_fallback_and_for_saturday_posts_without_an_event() -> None:
    assert weekend_warnings("x", None, saturday_slot=False) == ()
    assert "không gắn sự kiện" in weekend_warnings("x", None, saturday_slot=True)[0]
    assert "DỰ PHÒNG" in weekend_warnings("x", {"source": FALLBACK_SOURCE}, saturday_slot=True)[0]
    payload = {"source": EVENT_SOURCE, **_event_payload(date(2026, 12, 12))}
    assert weekend_warnings("Cuối tuần vui vẻ", payload, saturday_slot=True)

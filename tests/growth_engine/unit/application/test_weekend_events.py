from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from growth_engine.application.content.decide_candidate import DecideCandidate
from growth_engine.application.content.ingest_candidate import IngestCandidate
from growth_engine.application.content.weekend_events import (
    CheckWeekendDecision,
    DecideSaturday,
    FinderResult,
    FoundEvent,
    ScanPolicy,
    ScanWeekendEvents,
    WeekendDecision,
    event_external_key,
)
from growth_engine.application.errors import Conflict
from growth_engine.domain.content.candidate import CandidateState
from growth_engine.domain.content.weekend_event import EVENT_SOURCE, FALLBACK_SOURCE, SKIP_SOURCE, WeekendEvent

ICT = ZoneInfo("Asia/Ho_Chi_Minh")
MONDAY_0700 = int(datetime(2026, 12, 7, 7, tzinfo=ICT).timestamp() * 1000)
THURSDAY_1200 = int(datetime(2026, 12, 10, 12, tzinfo=ICT).timestamp() * 1000)


class Clock:
    def __init__(self, now_ms: int) -> None:
        self.value = now_ms

    def now_ms(self) -> int:
        return self.value


class Ids:
    def __init__(self) -> None:
        self.count = 0

    def new_id(self) -> str:
        self.count += 1
        return f"id-{self.count}"


class CandidateStore:
    def __init__(self) -> None:
        self.rows: dict[str, object] = {}
        self.decisions: list[tuple[str, str, str]] = []

    def upsert_candidate(self, candidate, *, payload_json, created_at_ms, actor, correlation_id):
        self.rows[candidate.id] = candidate
        return candidate, True

    def get_candidate(self, candidate_id):
        return self.rows.get(candidate_id)

    def apply_candidate_decision(self, candidate_id, *, next_state, actor, reason, **_):
        from dataclasses import replace

        updated = replace(self.rows[candidate_id], state=next_state)
        self.rows[candidate_id] = updated
        self.decisions.append((candidate_id, actor, reason))
        return updated


class WeekendStore:
    def __init__(self, *, slots=(("slot-sat", 0),), decision=None, known=()) -> None:
        self.slots = slots
        self.decision = decision
        self.known = set(known)

    def saturday_slots(self, start_ms, end_ms):
        return self.slots

    def known_event_keys(self, keys):
        return {key for key in keys if key in self.known}

    def weekend_decision(self, window, *, unused_only=False):
        return self.decision


class Notifications:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def enqueue_unique(self, dedupe_key, message, *, created_at_ms):
        if any(key == dedupe_key for key, _ in self.sent):
            return None
        self.sent.append((dedupe_key, message))
        return f"job-{len(self.sent)}"


class Finder:
    def __init__(self, events) -> None:
        self.events = events
        self.calls = 0

    def find(self, window, *, now_ms):
        self.calls += 1
        return FinderResult(tuple(self.events), sources_read=12, paid_calls=7)


def _event(name="TIX3 Live Tour 2026", day=12, distance=2.4, category="culture", venue="Nhà Thi đấu Tây Hồ"):
    return WeekendEvent(
        name=name, start_date=date(2026, 12, day), end_date=date(2026, 12, day), venue=venue,
        source_url="https://vnexpress.net/a.html", category=category, start_time="19:00", distance_km=distance,
    )


def _scan(events, *, store=None, notifications=None, clock=None):
    candidates = CandidateStore()
    clock = clock or Clock(MONDAY_0700)
    use_case = ScanWeekendEvents(
        Finder(events), store or WeekendStore(), IngestCandidate(candidates, clock, Ids()),
        notifications if notifications is not None else Notifications(), clock,
        ScanPolicy(blocked_terms=("quốc phòng",), max_candidates=8),
    )
    return use_case, candidates


def test_scan_proposes_weekend_events_nearest_first_as_new_candidates():
    notifications = Notifications()
    use_case, candidates = _scan(
        [
            FoundEvent(_event("Hội chợ Giáng sinh EU 2026", distance=3.1, venue="Đại sứ quán Séc"), True),
            FoundEvent(_event(), True),
        ],
        notifications=notifications,
    )

    result = use_case.execute()

    assert [item["name"] for item in result.proposed] == ["TIX3 Live Tour 2026", "Hội chợ Giáng sinh EU 2026"]
    stored = list(candidates.rows.values())
    assert {row.source for row in stored} == {EVENT_SOURCE}
    assert all(row.state is CandidateState.NEW for row in stored)
    assert result.paid_calls == 7
    assert "2 ứng viên mới" in notifications.sent[0][1]


def test_scan_rejects_wrong_weekend_outside_hanoi_unsafe_and_other_categories():
    use_case, candidates = _scan(
        [
            FoundEvent(_event("Sự kiện tuần sau", day=19), True),
            FoundEvent(_event("Lễ hội ở Huế"), False),
            FoundEvent(_event("Triển lãm Quốc phòng Quốc tế"), True),
            FoundEvent(_event("Hội thảo X"), True, safety_category="politics"),
            FoundEvent(_event("TIX3 Live Tour 2026"), True),
            FoundEvent(_event("TIX3 Live Tour 2026"), True),
        ]
    )

    result = use_case.execute()

    reasons = {item["name"]: item["reason"] for item in result.rejected}
    assert reasons["Sự kiện tuần sau"].startswith("không diễn ra")
    assert reasons["Lễ hội ở Huế"] == "không ở Hà Nội"
    assert reasons["Triển lãm Quốc phòng Quốc tế"] == "brand safety: quốc phòng"
    assert reasons["Hội thảo X"] == "brand safety: politics"
    assert reasons["TIX3 Live Tour 2026"] == "trùng sự kiện"
    assert len(candidates.rows) == 1


def test_dry_run_and_known_events_store_nothing():
    known = event_external_key(_event())
    use_case, candidates = _scan([FoundEvent(_event(), True)], store=WeekendStore(known={known}))
    assert use_case.execute().already_known == 1
    assert candidates.rows == {}

    use_case, candidates = _scan([FoundEvent(_event(), True)])
    result = use_case.execute(dry_run=True)
    assert result.proposed and candidates.rows == {}


def test_scan_stops_when_harry_already_skipped_or_chose_fallback_or_no_slot():
    finder_events = [FoundEvent(_event(), True)]
    skipped = WeekendStore(decision=WeekendDecision("c1", SKIP_SOURCE, "APPROVED", {}))
    use_case, _ = _scan(finder_events, store=skipped)
    assert use_case.execute().skipped == f"decided:{SKIP_SOURCE}"
    use_case, _ = _scan(finder_events, store=WeekendStore(slots=()))
    assert use_case.execute().skipped == "no_saturday_slot"


def test_thursday_check_alerts_once_and_names_both_choices():
    notifications = Notifications()
    check = CheckWeekendDecision(WeekendStore(), notifications, Clock(THURSDAY_1200))

    assert check.execute()["result"] == "ALERTED"
    assert check.execute()["notification_id"] is None
    message = notifications.sent[0][1]
    assert "KHÔNG tự viết bài chung chung" in message
    assert "saturday skip --date 2026-12-12" in message
    assert "saturday fallback --date 2026-12-12" in message


def test_thursday_check_is_quiet_once_decided():
    notifications = Notifications()
    store = WeekendStore(decision=WeekendDecision("c1", EVENT_SOURCE, "APPROVED", {}))
    assert CheckWeekendDecision(store, notifications, Clock(THURSDAY_1200)).execute()["result"] == "DECIDED"
    assert notifications.sent == []


def test_decide_saturday_records_an_approved_fallback_with_the_operator():
    clock = Clock(THURSDAY_1200)
    candidates = CandidateStore()
    decide = DecideSaturday(
        WeekendStore(), IngestCandidate(candidates, clock, Ids()), DecideCandidate(candidates, clock, Ids()), clock
    )

    result = decide.execute(date(2026, 12, 12), choice="fallback", actor="production-operator", reason="không có sự kiện")

    row = candidates.rows[result["candidate_id"]]
    assert row.source == FALLBACK_SOURCE and row.state is CandidateState.APPROVED
    assert candidates.decisions == [(row.id, "production-operator", "không có sự kiện")]


def test_decide_saturday_refuses_non_saturday_past_or_already_decided():
    clock = Clock(THURSDAY_1200)
    candidates = CandidateStore()

    def make(store):
        return DecideSaturday(store, IngestCandidate(candidates, clock, Ids()), DecideCandidate(candidates, clock, Ids()), clock)

    with pytest.raises(ValueError):
        make(WeekendStore()).execute(date(2026, 12, 11), choice="skip", actor="op", reason="x")
    with pytest.raises(Conflict):
        make(WeekendStore()).execute(date(2026, 12, 5), choice="skip", actor="op", reason="x")
    decided = WeekendStore(decision=WeekendDecision("c1", EVENT_SOURCE, "APPROVED", {}))
    with pytest.raises(Conflict):
        make(decided).execute(date(2026, 12, 12), choice="skip", actor="op", reason="x")

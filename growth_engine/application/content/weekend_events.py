"""Saturday event research, Thursday check and Harry's fallback/skip choice.

The rule (Harry, 2026-12-09): a Saturday post is written only about a real
culture or sport event on that weekend in Hanoi, after Harry verified it.
Nothing here approves an event; research only proposes NEW candidates.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol, Sequence

from growth_engine.application.content.decide_candidate import (
    CandidateDecisionKind,
    DecideCandidate,
    DecideCandidateCommand,
)
from growth_engine.application.content.ingest_candidate import CandidateIngestCommand, IngestCandidate
from growth_engine.application.dto import CandidateInput
from growth_engine.application.errors import Conflict
from growth_engine.application.ports.clock import Clock
from growth_engine.domain.content.weekend_event import (
    EVENT_CATEGORIES,
    EVENT_SOURCE,
    FALLBACK_SOURCE,
    SKIP_SOURCE,
    WeekendEvent,
    WeekendWindow,
    blocked_term,
    event_in_window,
    fold,
    weekend_window,
)
from growth_engine.domain.kernel.hashing import canonical_json_bytes, sha256_hex

_DAY_MS = 24 * 60 * 60 * 1000


@dataclass(frozen=True)
class FoundEvent:
    event: WeekendEvent
    in_hanoi: bool
    safety_category: str = "safe"


@dataclass(frozen=True)
class FinderResult:
    events: tuple[FoundEvent, ...]
    sources_read: int = 0
    paid_calls: int = 0


class WeekendEventFinder(Protocol):
    def find(self, window: WeekendWindow, *, now_ms: int) -> FinderResult: ...


@dataclass(frozen=True)
class WeekendDecision:
    candidate_id: str
    source: str
    state: str
    payload: dict


class WeekendStore(Protocol):
    def saturday_slots(self, start_ms: int, end_ms: int) -> Sequence[tuple[str, int]]: ...
    def known_event_keys(self, external_keys: Sequence[str]) -> set[str]: ...
    def weekend_decision(self, window: WeekendWindow, *, unused_only: bool = False) -> WeekendDecision | None: ...


class NotificationQueue(Protocol):
    def enqueue_unique(self, dedupe_key: str, message: str, *, created_at_ms: int) -> str | None: ...


@dataclass(frozen=True)
class ScanPolicy:
    blocked_terms: tuple[str, ...]
    max_candidates: int = 8
    dashboard_url: str = "VENHO OS → Publishing → Sự kiện Thứ 7"


@dataclass(frozen=True)
class ScanResult:
    window: str
    proposed: tuple[dict, ...] = ()
    rejected: tuple[dict, ...] = ()
    already_known: int = 0
    sources_read: int = 0
    paid_calls: int = 0
    dry_run: bool = False
    skipped: str | None = None
    notification_id: str | None = None


def event_external_key(event: WeekendEvent) -> str:
    """Same event re-found by another source or on Thursday maps to one key."""
    return "evt-" + sha256_hex(f"{fold(event.name)}|{event.start_date.isoformat()}".encode("utf-8"))[:24]


class ScanWeekendEvents:
    """Monday/Thursday research for the coming Saturday slot."""

    def __init__(
        self,
        finder: WeekendEventFinder,
        store: WeekendStore,
        ingest: IngestCandidate,
        notifications: NotificationQueue | None,
        clock: Clock,
        policy: ScanPolicy,
        *,
        project_id: str = "venho_hotel",
    ) -> None:
        self._finder = finder
        self._store = store
        self._ingest = ingest
        self._notifications = notifications
        self._clock = clock
        self._policy = policy
        self._project_id = project_id

    def execute(self, *, dry_run: bool = False) -> ScanResult:
        now_ms = self._clock.now_ms()
        window = weekend_window(now_ms)
        if now_ms > window.end_ms:
            raise RuntimeError("weekend window must not be in the past")
        if not self._store.saturday_slots(window.start_ms, window.end_ms):
            return ScanResult(window.label(), dry_run=dry_run, skipped="no_saturday_slot")
        decided = self._store.weekend_decision(window)
        if decided is not None and decided.source != EVENT_SOURCE:
            return ScanResult(window.label(), dry_run=dry_run, skipped=f"decided:{decided.source}")

        found = self._finder.find(window, now_ms=now_ms)
        proposed: list[tuple[str, WeekendEvent]] = []
        rejected: list[dict] = []
        seen: set[str] = set()
        for item in found.events:
            event = item.event
            reason = self._reject_reason(item, window)
            key = event_external_key(event)
            if reason is None and key in seen:
                reason = "trùng sự kiện"
            if reason is not None:
                rejected.append({"name": event.name, "reason": reason})
                continue
            seen.add(key)
            proposed.append((key, event))
        known = self._store.known_event_keys([key for key, _ in proposed])
        fresh = [(key, event) for key, event in proposed if key not in known]
        # Nearest first: Harry prefers events close to West Lake.
        fresh.sort(key=lambda item: (item[1].distance_km is None, item[1].distance_km or 0.0, item[1].name))
        fresh = fresh[: self._policy.max_candidates]

        if not dry_run:
            for key, event in fresh:
                self._ingest.execute(
                    CandidateIngestCommand(
                        project_id=self._project_id,
                        candidate=_candidate_input(key, event, window),
                        actor="weekend-event-scan",
                        correlation_id=f"weekend-scan:{window.saturday.isoformat()}",
                    )
                )
        notification_id = None
        if not dry_run and self._notifications is not None:
            notification_id = self._notifications.enqueue_unique(
                f"weekend-scan:{window.saturday.isoformat()}:{_local_day(now_ms)}",
                _scan_message(window, fresh, len(known), self._policy.dashboard_url),
                created_at_ms=now_ms,
            )
        return ScanResult(
            window=window.label(),
            proposed=tuple(_summary(key, event) for key, event in fresh),
            rejected=tuple(rejected),
            already_known=len(known),
            sources_read=found.sources_read,
            paid_calls=found.paid_calls,
            dry_run=dry_run,
            notification_id=notification_id,
        )

    def _reject_reason(self, item: FoundEvent, window: WeekendWindow) -> str | None:
        event = item.event
        if item.event.category not in EVENT_CATEGORIES:
            return "không phải văn hoá/thể thao"
        if not item.in_hanoi:
            return "không ở Hà Nội"
        if item.safety_category != "safe":
            return f"brand safety: {item.safety_category}"
        term = blocked_term(f"{event.name} {event.venue}", self._policy.blocked_terms)
        if term is not None:
            return f"brand safety: {term}"
        start_ms, end_ms = event.bounds_ms()
        if not event_in_window(start_ms, end_ms, window):
            return f"không diễn ra {window.label()}"
        return None


class CheckWeekendDecision:
    """Thursday 12:00: no approved event yet means Harry decides, never the writer."""

    def __init__(self, store: WeekendStore, notifications: NotificationQueue, clock: Clock) -> None:
        self._store = store
        self._notifications = notifications
        self._clock = clock

    def execute(self) -> dict:
        now_ms = self._clock.now_ms()
        window = weekend_window(now_ms)
        slots = self._store.saturday_slots(window.start_ms, window.end_ms)
        if not slots:
            return {"result": "NO_SATURDAY_SLOT", "window": window.label()}
        decision = self._store.weekend_decision(window)
        if decision is not None:
            return {"result": "DECIDED", "window": window.label(), "source": decision.source}
        saturday = window.saturday.isoformat()
        message = (
            f"⚠️ Thứ 7 {window.saturday:%d/%m}: chưa có sự kiện nào được duyệt (12:00 thứ Năm).\n"
            "Hệ thống KHÔNG tự viết bài chung chung. Harry chọn một trong ba:\n"
            "1) Duyệt một sự kiện trong VENHO OS → Publishing → Sự kiện Thứ 7;\n"
            f"2) Bỏ slot: venho-engine saturday skip --date {saturday};\n"
            f"3) Chủ đề dự phòng (ghi rõ DỰ PHÒNG): venho-engine saturday fallback --date {saturday}."
        )
        notification_id = self._notifications.enqueue_unique(
            f"weekend-undecided:{saturday}", message, created_at_ms=now_ms
        )
        return {"result": "ALERTED", "window": window.label(), "notification_id": notification_id}


class DecideSaturday:
    """Record Harry's fallback or skip choice as an audited, approved decision."""

    def __init__(
        self,
        store: WeekendStore,
        ingest: IngestCandidate,
        decide: DecideCandidate,
        clock: Clock,
        *,
        project_id: str = "venho_hotel",
    ) -> None:
        self._store = store
        self._ingest = ingest
        self._decide = decide
        self._clock = clock
        self._project_id = project_id

    def execute(self, saturday: date, *, choice: str, actor: str, reason: str) -> dict:
        if choice not in {"fallback", "skip"}:
            raise ValueError("choice must be fallback or skip")
        if saturday.weekday() != 5:
            raise ValueError("date must be a Saturday")
        if not actor.strip() or not reason.strip():
            raise ValueError("actor and reason are required")
        window = WeekendWindow(saturday, date.fromordinal(saturday.toordinal() + 1))
        if self._clock.now_ms() > window.end_ms:
            raise Conflict("Cuối tuần này đã qua.")
        existing = self._store.weekend_decision(window)
        if existing is not None:
            raise Conflict(f"Thứ 7 {saturday:%d/%m} đã có quyết định: {existing.source}.")
        source = FALLBACK_SOURCE if choice == "fallback" else SKIP_SOURCE
        payload = {"saturday": saturday.isoformat(), "choice": choice, "reason": reason.strip()}
        ingested = self._ingest.execute(
            CandidateIngestCommand(
                project_id=self._project_id,
                candidate=CandidateInput(
                    source=source,
                    external_key=f"{source}:{saturday.isoformat()}",
                    source_revision="v1",
                    topic_key=f"{source}:{saturday.isoformat()}",
                    event_key=None,
                    event_start_at_ms=window.start_ms,
                    event_end_at_ms=window.end_ms,
                    expires_at_ms=window.end_ms,
                    payload=payload,
                    source_hash="",
                ),
                actor=actor,
                correlation_id=f"saturday-{choice}:{saturday.isoformat()}",
            )
        )
        decided = self._decide.execute(
            DecideCandidateCommand(
                candidate_id=ingested.candidate.id,
                source_hash=ingested.candidate.source_hash,
                decision=CandidateDecisionKind.APPROVE,
                actor=actor,
                reason=reason.strip(),
                correlation_id=f"saturday-{choice}:{saturday.isoformat()}",
            )
        )
        return {
            "result": "RECORDED",
            "saturday": saturday.isoformat(),
            "choice": choice,
            "candidate_id": decided.candidate.id,
            "decision_id": decided.decision_id,
        }


def _candidate_input(key: str, event: WeekendEvent, window: WeekendWindow) -> CandidateInput:
    start_ms, end_ms = event.bounds_ms()
    payload = {**event.to_payload(), "weekend": window.saturday.isoformat()}
    return CandidateInput(
        source=EVENT_SOURCE,
        external_key=key,
        source_revision=sha256_hex(canonical_json_bytes(payload))[:32],
        topic_key=f"weekend-event:{key}",
        event_key=key,
        event_start_at_ms=start_ms,
        event_end_at_ms=end_ms,
        expires_at_ms=min(end_ms, window.end_ms),
        payload=payload,
        source_hash="",
    )


def _summary(key: str, event: WeekendEvent) -> dict:
    return {
        "external_key": key,
        "name": event.name,
        "date": event.start_date.isoformat(),
        "time": event.start_time,
        "venue": event.venue,
        "distance_km": event.distance_km,
        "source_url": event.source_url,
        "missing": list(event.missing),
    }


def _scan_message(window: WeekendWindow, fresh: list, known: int, dashboard: str) -> str:
    if not fresh:
        return (
            f"Sự kiện Thứ 7 {window.saturday:%d/%m}: lượt tìm này không có ứng viên mới"
            f"{f' ({known} sự kiện đã có từ lượt trước)' if known else ''}. Không có bài nào được soạn."
        )
    lines = [f"Sự kiện Thứ 7 {window.saturday:%d/%m}: {len(fresh)} ứng viên mới chờ Harry xác minh ({dashboard})."]
    for _, event in fresh[:5]:
        distance = f"{event.distance_km:.1f} km" if event.distance_km is not None else "chưa rõ khoảng cách"
        lines.append(f"• {event.name} — {event.start_date:%d/%m}, {event.venue} ({distance})")
    return "\n".join(lines)


def _local_day(now_ms: int) -> int:
    return (now_ms + 7 * 60 * 60 * 1000) // _DAY_MS

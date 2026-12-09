"""Saturday slot = one real, human-verified weekend event (Harry, 2026-12-09).

Pure rules shared by research, lane binding and review: which weekend a slot
covers, whether an event falls in it, and what an event post must say.
"""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

_ICT = ZoneInfo("Asia/Ho_Chi_Minh")

EVENT_SOURCE = "weekend_event"
FALLBACK_SOURCE = "saturday_fallback"
SKIP_SOURCE = "saturday_skip"
DECISION_SOURCES = frozenset({EVENT_SOURCE, FALLBACK_SOURCE, SKIP_SOURCE})
EVENT_CATEGORIES = frozenset({"culture", "sport"})

_TIME = re.compile(r"^([01]?\d|2[0-3])[:h]([0-5]\d)$")
_MONEY = re.compile(
    r"\d[\d.,]*\s*(?:k\b|nghìn|ngàn|triệu|đồng|đ\b|vnd\b|usd\b)|giá vé|vé từ|miễn phí|free\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class WeekendWindow:
    saturday: date
    sunday: date

    @property
    def start_ms(self) -> int:
        return _local_ms(self.saturday, time.min)

    @property
    def end_ms(self) -> int:
        return _local_ms(self.sunday, time.max)

    def label(self) -> str:
        return f"{self.saturday:%d/%m}–{self.sunday:%d/%m/%Y}"


def weekend_window(at_ms: int) -> WeekendWindow:
    """The Saturday and Sunday of the ICT week (Mon–Sun) that contains at_ms."""
    local = datetime.fromtimestamp(at_ms / 1000, tz=timezone.utc).astimezone(_ICT).date()
    saturday = local + timedelta(days=5 - local.weekday())
    return WeekendWindow(saturday, saturday + timedelta(days=1))


def event_in_window(start_ms: int | None, end_ms: int | None, window: WeekendWindow) -> bool:
    """True when the event runs on the Saturday or Sunday of the window."""
    if type(start_ms) is not int:
        return False
    end = end_ms if type(end_ms) is int else start_ms
    return start_ms <= window.end_ms and end >= window.start_ms and end >= start_ms


def day_bounds_ms(start: date, end: date | None = None) -> tuple[int, int]:
    return _local_ms(start, time.min), _local_ms(end or start, time.max)


@dataclass(frozen=True)
class WeekendEvent:
    """What Harry verifies and what the caption must state."""

    name: str
    start_date: date
    end_date: date
    venue: str
    source_url: str
    category: str
    start_time: str | None = None
    address: str | None = None
    source_name: str | None = None
    distance_km: float | None = None
    price_text: str | None = None

    def __post_init__(self) -> None:
        for field in ("name", "venue", "source_url"):
            if not str(getattr(self, field) or "").strip():
                raise ValueError(f"{field} is required")
        if not self.source_url.startswith(("https://", "http://")):
            raise ValueError("source_url must be an http(s) link")
        if self.end_date < self.start_date:
            raise ValueError("end_date is before start_date")
        if self.category not in EVENT_CATEGORIES:
            raise ValueError("category must be culture or sport")
        if self.start_time is not None and not _TIME.match(self.start_time.strip()):
            raise ValueError("start_time must look like HH:MM")
        if self.distance_km is not None and (not math.isfinite(self.distance_km) or self.distance_km < 0):
            raise ValueError("distance_km must be a non-negative number")

    @property
    def missing(self) -> tuple[str, ...]:
        """Fields Harry asked for that the source did not give; shown, never guessed."""
        return tuple(
            label for label, value in (("giờ", self.start_time), ("khoảng cách", self.distance_km))
            if value is None
        )

    def bounds_ms(self) -> tuple[int, int]:
        return day_bounds_ms(self.start_date, self.end_date)

    def to_payload(self) -> dict[str, object]:
        return {
            "name": self.name,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "start_time": self.start_time,
            "venue": self.venue,
            "address": self.address,
            "source_url": self.source_url,
            "source_name": self.source_name,
            "category": self.category,
            # Text, not float: candidate payloads are canonical JSON.
            "distance_km": None if self.distance_km is None else f"{self.distance_km:.1f}",
            "price_text": self.price_text,
            "missing": list(self.missing),
        }

    @classmethod
    def from_payload(cls, payload: dict[str, object]) -> "WeekendEvent":
        distance = payload.get("distance_km")
        return cls(
            name=str(payload.get("name") or ""),
            start_date=date.fromisoformat(str(payload["start_date"])),
            end_date=date.fromisoformat(str(payload.get("end_date") or payload["start_date"])),
            venue=str(payload.get("venue") or ""),
            source_url=str(payload.get("source_url") or ""),
            category=str(payload.get("category") or ""),
            start_time=_optional(payload.get("start_time")),
            address=_optional(payload.get("address")),
            source_name=_optional(payload.get("source_name")),
            distance_km=None if distance in (None, "") else float(str(distance)),
            price_text=_optional(payload.get("price_text")),
        )


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Straight-line distance; captions and the dashboard call it đường chim bay."""
    radius = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def blocked_term(text: str, blocked_terms: tuple[str, ...]) -> str | None:
    """First brand-safety term found in text, matched with or without accents."""
    folded = fold(text)
    for term in blocked_terms:
        needle = fold(term).strip()
        if needle and re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", folded):
            return term
    return None


def event_brief(event: WeekendEvent, publish_rule: str) -> str:
    """Writer brief: the event facts are the only facts the post may state."""
    when = event.start_date.strftime("%d/%m/%Y")
    if event.end_date != event.start_date:
        when = f"{event.start_date:%d/%m} đến {event.end_date:%d/%m/%Y}"
    hour = f" lúc {event.start_time}" if event.start_time else ""
    return (
        "Create a Facebook post that invites readers to a real weekend event in Hanoi and suggests "
        "staying at Ven Ho Hotel near West Lake for it. State exactly these facts, unchanged: "
        f"event name '{event.name}'; date {when}{hour}; venue '{event.venue}'"
        f"{f' ({event.address})' if event.address else ''}. "
        "Add no other schedule, programme, performer, ticket price or promise that is not in these facts; "
        "if the time is not given, do not state one. Tell readers to check the organiser's official page "
        "before going. Do not claim a walking or travel time. Tone: warm, clear, trustworthy. "
        f"Length: medium. CTA type: booking_soft. {publish_rule}"
    ).strip()


def event_caption_warnings(caption: str, event: WeekendEvent) -> tuple[str, ...]:
    """Advice for the reviewer: the caption must name the verified facts and invent none."""
    folded = fold(caption)
    warnings: list[str] = []
    if not _mostly_present(event.name, folded):
        warnings.append(f"Caption chưa nêu đúng tên sự kiện “{event.name}”.")
    if not _date_present(folded, event):
        warnings.append(f"Caption chưa nêu ngày sự kiện ({event.start_date:%d/%m}).")
    if event.start_time and not _time_present(folded, event.start_time):
        warnings.append(f"Caption chưa nêu giờ sự kiện ({event.start_time}).")
    if not _mostly_present(event.venue, folded):
        warnings.append(f"Caption chưa nêu địa điểm “{event.venue}”.")
    match = _MONEY.search(caption)
    if match and not event.price_text:
        warnings.append(f"Caption nhắc giá/vé “{match.group(0)}” nhưng nguồn đã duyệt không có giá.")
    return tuple(warnings)


def fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.casefold().replace("đ", "d"))
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _mostly_present(phrase: str, folded_caption: str) -> bool:
    tokens = [token for token in re.findall(r"\w+", fold(phrase)) if len(token) >= 2]
    if not tokens:
        return True
    found = sum(1 for token in tokens if re.search(rf"(?<!\w){re.escape(token)}(?!\w)", folded_caption))
    return found / len(tokens) >= 0.6


def _date_present(folded_caption: str, event: WeekendEvent) -> bool:
    day = event.start_date
    while day <= event.end_date:
        pattern = rf"(?<!\d)0?{day.day}\s*(?:/|-|\.|thang)\s*0?{day.month}(?!\d)"
        if re.search(pattern, folded_caption):
            return True
        day += timedelta(days=1)
    return False


def _time_present(folded_caption: str, start_time: str) -> bool:
    hour, minute = (int(part) for part in re.split(r"[:h]", start_time.strip()))
    options = [rf"(?<!\d)0?{hour}\s*[:h]\s*{minute:02d}(?!\d)"]
    if minute == 0:
        options.append(rf"(?<!\d)0?{hour}\s*(?:h|gio)(?!\w)")
        if hour > 12:
            options.append(rf"(?<!\d){hour - 12}\s*(?:h|gio)\s*(?:toi|chieu)")
    return any(re.search(option, folded_caption) for option in options)


def _optional(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _local_ms(day: date, wall: time) -> int:
    return int(datetime.combine(day, wall, _ICT).timestamp() * 1000)

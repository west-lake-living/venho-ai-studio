from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

_ICT = ZoneInfo("Asia/Ho_Chi_Minh")
_MONDAY = 0
_WEEKEND_OK = {3, 4, 5, 6}  # Thursday onwards: "cuối tuần" reads as the coming weekend

_WEEK_START = re.compile(r"tuần mới|đầu tuần|\bnew week\b|\bstart of the week\b", re.IGNORECASE)
_WEEKEND = re.compile(r"cuối tuần này|\bthis weekend\b", re.IGNORECASE)
_ABSENT_FURNITURE = re.compile(
    r"không (?:có|kê|bày|đặt)\b[^.!?\n]{0,20}\b(?:bàn|ghế)"
    r"|\bno (?:benches|furniture|outdoor (?:seating|furniture))\b"
    r"|\bwithout (?:any )?(?:furniture|benches|seating)\b",
    re.IGNORECASE,
)


def local_weekday(at_ms: int) -> int:
    return datetime.fromtimestamp(at_ms / 1000, tz=timezone.utc).astimezone(_ICT).weekday()


def topic_fits_weekday(topic: str, at_ms: int) -> bool:
    topic = unicodedata.normalize("NFC", topic)
    weekday = local_weekday(at_ms)
    if _WEEK_START.search(topic):
        return weekday == _MONDAY
    if re.search(r"cuối tuần|\bweekend\b", topic, re.IGNORECASE):
        return weekday in _WEEKEND_OK
    return True


def caption_warnings(caption: str, scheduled_at_ms: int | None) -> tuple[str, ...]:
    """Advice for the human reviewer; never a substitute for reading the post."""
    caption = unicodedata.normalize("NFC", caption)
    warnings: list[str] = []
    if scheduled_at_ms is not None:
        weekday = local_weekday(scheduled_at_ms)
        match = _WEEK_START.search(caption)
        if match and weekday != _MONDAY:
            warnings.append(f"Nhắc “{match.group(0)}” nhưng bài không đăng vào thứ Hai.")
        match = _WEEKEND.search(caption)
        if match and weekday not in _WEEKEND_OK:
            warnings.append(f"Nhắc “{match.group(0)}” nhưng bài đăng đầu hoặc giữa tuần.")
    match = _ABSENT_FURNITURE.search(caption)
    if match:
        warnings.append(f"Khẳng định chỗ ngồi không có căn cứ: “{match.group(0)}”.")
    return tuple(warnings)

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from growth_engine.domain.content.weekend_event import (
    WeekendEvent,
    blocked_term,
    day_bounds_ms,
    event_brief,
    event_caption_warnings,
    event_in_window,
    haversine_km,
    weekend_window,
)

ICT = ZoneInfo("Asia/Ho_Chi_Minh")


def _ms(*args: int) -> int:
    return int(datetime(*args, tzinfo=ICT).timestamp() * 1000)


def _event(**overrides) -> WeekendEvent:
    values = dict(
        name="TIX3 Live Tour 2026 – Bức Tường",
        start_date=date(2026, 12, 12),
        end_date=date(2026, 12, 12),
        venue="Nhà Thi đấu Tây Hồ",
        source_url="https://vnexpress.net/buc-tuong-to-chuc-tour-concert-5139365.html",
        category="culture",
        start_time="19:00",
        distance_km=2.4,
    )
    values.update(overrides)
    return WeekendEvent(**values)


def test_weekend_window_is_saturday_and_sunday_of_the_slot_week():
    for at in (_ms(2026, 12, 7, 9), _ms(2026, 12, 12, 9), _ms(2026, 12, 13, 23)):
        window = weekend_window(at)
        assert (window.saturday, window.sunday) == (date(2026, 12, 12), date(2026, 12, 13))


def test_event_in_window_requires_saturday_or_sunday_overlap():
    window = weekend_window(_ms(2026, 12, 12, 9))
    assert event_in_window(*day_bounds_ms(date(2026, 12, 12)), window)
    assert event_in_window(*day_bounds_ms(date(2026, 12, 13)), window)
    assert event_in_window(*day_bounds_ms(date(2026, 12, 11), date(2026, 12, 13)), window)
    assert not event_in_window(*day_bounds_ms(date(2026, 12, 11)), window)
    assert not event_in_window(*day_bounds_ms(date(2026, 12, 19)), window)
    assert not event_in_window(None, None, window)


def test_event_requires_verifiable_fields_and_reports_missing_ones():
    with pytest.raises(ValueError):
        _event(venue="")
    with pytest.raises(ValueError):
        _event(source_url="vnexpress.net/x")
    with pytest.raises(ValueError):
        _event(category="other")
    assert _event(start_time=None, distance_km=None).missing == ("giờ", "khoảng cách")


def test_payload_round_trip_keeps_facts():
    event = _event(price_text="Vé từ 900.000đ")
    assert WeekendEvent.from_payload(event.to_payload()) == event


def test_caption_with_all_facts_has_no_warning():
    caption = (
        "Tối Thứ Bảy 12/12, Bức Tường về Tây Hồ. TIX3 Live Tour 2026 diễn ra lúc 19:00 "
        "tại Nhà Thi đấu Tây Hồ."
    )
    assert event_caption_warnings(caption, _event()) == ()


def test_caption_missing_facts_or_inventing_price_is_flagged():
    warnings = event_caption_warnings("Cuối tuần này Hà Nội có nhiều sự kiện, vé từ 500k.", _event())
    text = " ".join(warnings)
    assert "tên sự kiện" in text
    assert "ngày" in text
    assert "giờ" in text
    assert "địa điểm" in text
    assert "giá" in text


def test_time_accepts_vietnamese_spellings():
    base = "TIX3 Live Tour 2026 Bức Tường ngày 12 tháng 12 tại Nhà Thi đấu Tây Hồ"
    assert event_caption_warnings(f"{base}, từ 19h.", _event()) == ()
    assert event_caption_warnings(f"{base}, lúc 7 giờ tối.", _event()) == ()


def test_blocked_terms_match_without_accents():
    assert blocked_term("Trien lam Quoc phong Quoc te", ("quốc phòng",)) == "quốc phòng"
    assert blocked_term("Đêm nhạc Bức Tường", ("quốc phòng", "tôn giáo")) is None


def test_haversine_is_straight_line_km():
    assert haversine_km(21.0426, 105.8260, 21.0426, 105.8260) == 0
    assert 1.0 < haversine_km(21.0426, 105.8260, 21.0285, 105.8542) < 4.0


def test_brief_names_only_the_verified_facts():
    brief = event_brief(_event(), "Published Saturday.")
    assert "TIX3 Live Tour 2026 – Bức Tường" in brief
    assert "12/12/2026 lúc 19:00" in brief
    assert "Nhà Thi đấu Tây Hồ" in brief
    assert "ticket price" in brief
    assert "do not state one" in brief

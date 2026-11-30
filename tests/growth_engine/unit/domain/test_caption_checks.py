from __future__ import annotations

import unicodedata
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from growth_engine.domain.content.caption_checks import caption_warnings, topic_fits_weekday


def _at(day: int) -> int:  # December 2026: the 7th is a Monday, the 11th a Friday
    return int(datetime(2026, 12, day, 9, tzinfo=ZoneInfo("Asia/Ho_Chi_Minh")).timestamp() * 1000)


@pytest.mark.parametrize(
    ("caption", "day", "count"),
    [
        ("Tuần mới không nhất thiết…", 11, 1),
        ("Tuần mới không nhất thiết…", 7, 0),
        ("A new week doesn't have to start", 11, 1),
        ("Cuối tuần này ghé Hồ Tây", 9, 1),
        ("Cuối tuần này ghé Hồ Tây", 11, 0),
        ("vỉa hè gọn gàng, không có ghế để ngồi lại", 11, 1),
        ("và thường không kê bàn ghế ngoài trời", 9, 1),
        ("There are no benches to stop at", 9, 2),
        ("Không khí trong lành, ghế gỗ đặt gần cửa sổ", 9, 0),
        ("Khách sạn Ven Hồ, view West Lake, gần the Hanoi Social Club", 9, 0),
        ("Nhắn Ven Hồ nhé.\nMessage us to check availability for your dates and ask for tips.", 9, 1),
        ("#VenHoHotelHanoi #WestLakeHanoi https://venhohotel.com/in-the-room", 9, 0),
        ("Không cần tìm quán nổi tiếng. Bàn làm việc có gương.", 9, 0),
    ],
)
def test_caption_warnings(caption: str, day: int, count: int) -> None:
    assert len(caption_warnings(caption, _at(day))) == count
    assert len(caption_warnings(unicodedata.normalize("NFD", caption), _at(day))) == count


def test_week_start_and_weekend_topics_only_fit_their_days() -> None:
    assert not topic_fits_weekday("Một vòng xe quanh hồ để bắt đầu tuần mới", _at(11))
    assert topic_fits_weekday("Một vòng xe quanh hồ để bắt đầu tuần mới", _at(7))
    assert not topic_fits_weekday("Cuối tuần ở Tây Hồ", _at(9))
    assert topic_fits_weekday("Cuối tuần ở Tây Hồ", _at(12))
    assert topic_fits_weekday("Quán cà phê view hồ", _at(9))


def test_the_real_unaccented_topic_list_is_matched() -> None:
    lanes = yaml.safe_load(
        Path("config/projects/venho_hotel/content/content_pillars.yaml").read_text(encoding="utf-8")
    )["lanes"]
    topics = [topic for lane in lanes.values() for topic in lane.get("topics", [])]
    blocked_on_friday = {topic for topic in topics if not topic_fits_weekday(topic, _at(11))}
    blocked_on_wednesday = {topic for topic in topics if not topic_fits_weekday(topic, _at(9))}
    assert blocked_on_friday == {
        "mot vong xe quanh ho de bat dau tuan moi", "tieng chuong chua vong qua mat nuoc dau tuan",
    }
    assert blocked_on_wednesday - blocked_on_friday == {
        "hoang hon tren rooftop cuoi tuan", "dich vu nghi duong cuoi tuan tai Ven Ho Hotel",
    }

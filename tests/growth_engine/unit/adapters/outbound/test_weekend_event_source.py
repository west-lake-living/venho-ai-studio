from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from growth_engine.adapters.outbound.legacy.generator_adapter import _verified_event, _weekend_event
from growth_engine.adapters.outbound.legacy.weekend_event_source import WeekendEventSource, load_weekend_config
from growth_engine.domain.content.weekend_event import WeekendWindow

WINDOW = WeekendWindow(date(2026, 12, 12), date(2026, 12, 13))
RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Bức Tường tổ chức tour concert tại Nhà thi đấu Tây Hồ</title>
<link>https://vnexpress.net/buc-tuong-5139365.html</link><description>Hà Nội 12/12</description>
<pubDate>Mon, 07 Dec 2026 01:00:00 +0700</pubDate></item>
<item><title>Giá vàng hôm nay</title><link>https://vnexpress.net/vang.html</link>
<description>Kinh tế</description></item>
</channel></rss>"""


def _config(**overrides):
    config = {
        "hotel": {"lat": 21.0426, "lon": 105.8260},
        "tavily": {"enabled": True, "queries": ["sự kiện {saturday}"]},
        "google_news": {"queries": []},
        "rss_feeds": [{"url": "https://vnexpress.net/rss/giai-tri.rss", "source_name": "VnExpress", "keywords": ["Hà Nội"]}],
        "official_pages": [],
        "venues": [{"name": "Nhà thi đấu Tây Hồ", "aliases": ["nha thi dau tay ho"], "lat": 21.0650, "lon": 105.8100}],
        "geocode": {"enabled": True},
        "blocked_terms": ["quốc phòng"],
    }
    config.update(overrides)
    return config


def test_finder_extracts_dated_culture_events_with_source_link_and_distance():
    prompts = []

    def extract(system, contents):
        payload = json.loads(contents)
        prompts.append(payload)
        source_id = payload["items"][0]["id"]
        return json.dumps([
            {"id": source_id, "name": "TIX3 Live Tour 2026", "category": "culture", "start_date": "2026-12-12",
             "end_date": None, "start_time": "19:00", "venue": "Nhà Thi đấu Tây Hồ", "address": None,
             "in_hanoi": True, "safety_category": "safe", "price_text": None},
            {"id": source_id, "name": "Hội thảo kinh tế", "category": "other", "start_date": "2026-12-12",
             "venue": "X", "in_hanoi": True, "safety_category": "safe"},
            {"id": "unknown-id", "name": "Bịa", "category": "culture", "start_date": "2026-12-12", "venue": "Y"},
        ])

    finder = WeekendEventSource(_config(), http_get=lambda url: RSS, extract_fn=extract, env={})

    result = finder.find(WINDOW, now_ms=0)

    assert prompts[0]["weekend"] == ["2026-12-12", "2026-12-13"]
    assert [item["title"] for item in prompts[0]["items"]] == ["Bức Tường tổ chức tour concert tại Nhà thi đấu Tây Hồ"]
    assert len(result.events) == 1
    event = result.events[0].event
    assert (event.name, event.start_time, event.source_url) == (
        "TIX3 Live Tour 2026", "19:00", "https://vnexpress.net/buc-tuong-5139365.html"
    )
    assert event.end_date == date(2026, 12, 12)
    assert 2.0 < event.distance_km < 4.0
    assert result.events[0].in_hanoi is True
    assert result.paid_calls == 1  # no Tavily key: only the extraction call


def test_invalid_extraction_json_proposes_nothing():
    finder = WeekendEventSource(_config(), http_get=lambda url: RSS, extract_fn=lambda s, c: "not json", env={})
    assert finder.find(WINDOW, now_ms=0).events == ()


def test_geocode_uses_only_street_or_building_matches():
    def extract(system, contents):
        source_id = json.loads(contents)["items"][0]["id"]
        return json.dumps([
            {"id": source_id, "name": f"Sự kiện {index}", "category": "sport", "start_date": "2026-12-13",
             "venue": venue, "in_hanoi": True, "safety_category": "safe"}
            for index, venue in enumerate(("Sân A", "Sân B"))
        ])

    answers = {
        "Sân A, Hà Nội": [{"addresstype": "city", "lat": "21.0283", "lon": "105.8540"}],
        "Sân B, Hà Nội": [{"addresstype": "leisure", "lat": "21.0283", "lon": "105.8540"}],
    }
    finder = WeekendEventSource(
        _config(venues=[]), http_get=lambda url: RSS, extract_fn=extract, geocode_fn=answers.__getitem__, env={}
    )

    events = {item.event.venue: item.event for item in finder.find(WINDOW, now_ms=0).events}

    assert events["Sân A"].distance_km is None  # a city centroid is not a venue position
    assert events["Sân B"].distance_km is not None


def test_failing_source_does_not_hide_the_others():
    calls = []

    def http_get(url):
        calls.append(url)
        raise OSError("offline")

    finder = WeekendEventSource(_config(), http_get=http_get, extract_fn=lambda s, c: "[]", env={})
    assert finder.find(WINDOW, now_ms=0).events == ()
    assert calls == ["https://vnexpress.net/rss/giai-tri.rss"]


def test_repository_config_loads_with_safety_terms():
    config = load_weekend_config(Path("config/projects"))
    finder = WeekendEventSource(config, env={})
    assert "quốc phòng" in finder.blocked_terms
    assert finder.max_candidates == 8
    assert config["tavily"]["max_queries"] <= 6


def test_generator_lists_the_bound_event_as_the_only_verified_event():
    payload = {
        "name": "TIX3 Live Tour 2026", "start_date": "2026-12-12", "end_date": "2026-12-12", "start_time": "19:00",
        "venue": "Nhà Thi đấu Tây Hồ", "source_url": "https://vnexpress.net/a.html", "category": "culture",
    }
    verified = _verified_event(_weekend_event(payload))
    assert verified == {
        "name": "TIX3 Live Tour 2026", "start_date": "2026-12-12", "end_date": "2026-12-12",
        "location": "Nhà Thi đấu Tây Hồ", "description": "Bắt đầu 19:00", "source_link": "https://vnexpress.net/a.html",
    }
    assert _weekend_event(None) is None

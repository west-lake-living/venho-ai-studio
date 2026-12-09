"""Find culture/sport events for one weekend: Tavily + RSS + official pages, Gemini extraction.

Everything returned is a proposal. Dates, times and venues come from the
article text through one extraction call; nothing is approved here, and a
distance is only computed from a configured venue or a street/building-level
geocode (a city-level match would put every venue at Hoàn Kiếm).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time as time_module
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

from growth_engine.application.content.weekend_events import FinderResult, FoundEvent
from growth_engine.domain.content.weekend_event import (
    WeekendEvent,
    WeekendWindow,
    fold,
    haversine_km,
)
from research_engine.trend_radar.collectors.news_rss import collect_google_news, headline_id
from research_engine.trend_radar.collectors.official_pages import collect_official_page
from research_engine.trend_radar.collectors.tavily_search import collect_tavily_search

_LOG = logging.getLogger(__name__)
_USER_AGENT = "VenHoGrowthEngine/1.0 (weekend event research)"
_MAX_ITEMS = 60
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PRECISE_TYPES = frozenset(
    {"amenity", "building", "house", "house_number", "road", "leisure", "tourism", "stadium", "theatre"}
)

_EXTRACT_PROMPT = """Bạn đọc danh sách bài báo/trang sự kiện và rút ra SỰ KIỆN cụ thể cho một khách sạn ở Tây Hồ, Hà Nội.

Chỉ rút sự kiện có tên riêng, ngày cụ thể và địa điểm cụ thể được nêu trong chính item đó. Không đoán, không bổ sung từ trí nhớ.
Trả về JSON array; mỗi phần tử:
- "id": id của item nguồn (giữ nguyên)
- "name": tên sự kiện đúng như nguồn viết
- "category": "culture" (âm nhạc, sân khấu, triển lãm, lễ hội văn hoá, ẩm thực, hội chợ) | "sport" (giải đấu, chạy bộ, trận đấu) | "other"
- "start_date", "end_date": YYYY-MM-DD theo nguồn; không rõ thì null
- "start_time": "HH:MM" nếu nguồn nêu giờ bắt đầu, ngược lại null
- "venue": tên địa điểm; "address": địa chỉ nếu nguồn có, ngược lại null
- "in_hanoi": true chỉ khi diễn ra ở Hà Nội
- "safety_category": "safe" | "politics" | "military" | "religion_sensitive" | "disaster_or_tragedy" | "crime_or_scandal"
- "price_text": câu về giá vé đúng như nguồn viết, null nếu nguồn không nói
Một item có thể không có sự kiện nào (bỏ qua) hoặc nhiều sự kiện. Chỉ trả JSON."""


@dataclass(frozen=True)
class _RawItem:
    id: str
    title: str
    snippet: str
    url: str
    source_name: str
    published_at: str | None


class WeekendEventSource:
    """WeekendEventFinder adapter; all network calls are injectable for tests."""

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        http_get: Callable[[str], str] | None = None,
        http_post: Callable[..., dict[str, Any]] | None = None,
        extract_fn: Callable[[str, str], str] | None = None,
        geocode_fn: Callable[[str], list[dict[str, Any]]] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._config = dict(config)
        self._http_get = http_get
        self._http_post = http_post
        self._extract_fn = extract_fn
        self._geocode_fn = geocode_fn
        self._env = os.environ if env is None else env
        hotel = self._config.get("hotel") or {}
        self._hotel = (float(hotel["lat"]), float(hotel["lon"]))

    @classmethod
    def from_file(cls, path: Path, **kwargs: Any) -> "WeekendEventSource":
        return cls(yaml.safe_load(path.read_text(encoding="utf-8")) or {}, **kwargs)

    @property
    def blocked_terms(self) -> tuple[str, ...]:
        return tuple(str(term) for term in self._config.get("blocked_terms") or [])

    @property
    def max_candidates(self) -> int:
        return int(self._config.get("max_candidates") or 8)

    def find(self, window: WeekendWindow, *, now_ms: int) -> FinderResult:
        items, paid = self._collect(window)
        if not items:
            return FinderResult((), sources_read=0, paid_calls=paid)
        extracted = self._extract(items, window)
        paid += 1
        by_id = {item.id: item for item in items}
        found: list[FoundEvent] = []
        geocodes = 0
        for entry in extracted:
            source = by_id.get(str(entry.get("id")))
            if source is None:
                continue
            if entry.get("category") not in {"culture", "sport"}:
                continue  # only culture and sport events may become Saturday candidates
            try:
                start = _iso_date(entry.get("start_date"))
                end = _iso_date(entry.get("end_date")) or start
                if start is None:
                    continue
                distance, geocoded = self._distance(entry, allow_geocode=geocodes < 8)
                geocodes += int(geocoded)
                event = WeekendEvent(
                    name=str(entry.get("name") or "").strip(),
                    start_date=start,
                    end_date=end,
                    venue=str(entry.get("venue") or "").strip(),
                    source_url=source.url,
                    category=str(entry["category"]),
                    start_time=_time(entry.get("start_time")),
                    address=_text(entry.get("address")),
                    source_name=source.source_name or None,
                    distance_km=distance,
                    price_text=_text(entry.get("price_text")),
                )
            except (TypeError, ValueError):
                continue  # missing name/venue/date: not a verifiable event
            found.append(
                FoundEvent(
                    event=event,
                    in_hanoi=entry.get("in_hanoi") is True,
                    safety_category=str(entry.get("safety_category") or "unknown"),
                )
            )
        return FinderResult(tuple(found), sources_read=len(items), paid_calls=paid)

    # -- collection -------------------------------------------------------

    def _collect(self, window: WeekendWindow) -> tuple[list[_RawItem], int]:
        items: dict[str, _RawItem] = {}
        paid = 0
        fmt = {"saturday": f"{window.saturday:%d/%m}", "sunday": f"{window.sunday:%d/%m}", "year": window.saturday.year}
        tavily = self._config.get("tavily") or {}
        api_key = self._env.get("TAVILY_API_KEY", "")
        if tavily.get("enabled", True) and api_key:
            for query in list(tavily.get("queries") or [])[: int(tavily.get("max_queries") or 6)]:
                paid += 1
                try:
                    rows = collect_tavily_search(
                        str(query).format(**fmt), api_key=api_key,
                        max_results=int(tavily.get("max_results") or 8), http_post=self._http_post,
                    )
                except Exception as error:  # one source failing must not hide the others
                    _LOG.warning("tavily query failed: error_class=%s", type(error).__name__)
                    continue
                for row in rows:
                    self._add(items, row.get("title", ""), row.get("snippet", ""), row.get("source_uri", ""), "", None)
        news = self._config.get("google_news") or {}
        for query in news.get("queries") or []:
            try:
                rows = collect_google_news(
                    str(query).format(**fmt), window_days=int(news.get("window_days") or 14),
                    max_results=int(news.get("max_results_per_query") or 15), http_get=self._http_get,
                )
            except Exception as error:
                _LOG.warning("google news query failed: error_class=%s", type(error).__name__)
                continue
            for row in rows:
                self._add(items, row["title"], row.get("source_name", ""), row["source_uri"], row.get("source_name", ""), row.get("published_at"))
        for feed in self._config.get("rss_feeds") or []:
            try:
                rows = self._rss(str(feed["url"]))
            except Exception as error:
                _LOG.warning("rss feed failed: source=%s error_class=%s", feed.get("source_name"), type(error).__name__)
                continue
            keywords = [fold(str(word)) for word in feed.get("keywords") or []]
            for title, link, summary, published in rows:
                text = fold(f"{title} {summary}")
                if keywords and not any(word in text for word in keywords):
                    continue
                self._add(items, title, summary, link, str(feed.get("source_name") or ""), published)
        for page in self._config.get("official_pages") or []:
            try:
                rows = collect_official_page(
                    str(page["url"]), path_prefix=str(page["path_prefix"]),
                    source_name=str(page["source_name"]), http_get=self._http_get,
                )
            except Exception as error:
                _LOG.warning("official page failed: source=%s error_class=%s", page.get("source_name"), type(error).__name__)
                continue
            for row in rows:
                self._add(items, row["title"], row.get("snippet", ""), row["source_uri"], row.get("source_name", ""), None)
        return list(items.values())[:_MAX_ITEMS], paid

    @staticmethod
    def _add(items: dict[str, _RawItem], title: str, snippet: str, url: str, source_name: str, published: str | None) -> None:
        title = (title or "").strip()
        if not title or not str(url).startswith(("https://", "http://")):
            return
        key = headline_id(title)
        if key not in items:
            items[key] = _RawItem(key, title, (snippet or "")[:600], url, source_name, published)

    def _rss(self, url: str) -> list[tuple[str, str, str, str | None]]:
        text = (self._http_get or _get_text)(url)
        root = ET.fromstring(text)
        rows = []
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            summary = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
            try:
                published = parsedate_to_datetime(item.findtext("pubDate") or "").isoformat()
            except (TypeError, ValueError):
                published = None
            rows.append((title, link, " ".join(summary.split()), published))
        return rows

    # -- extraction -------------------------------------------------------

    def _extract(self, items: list[_RawItem], window: WeekendWindow) -> list[dict[str, Any]]:
        contents = json.dumps(
            {
                "weekend": [window.saturday.isoformat(), window.sunday.isoformat()],
                "items": [
                    {"id": item.id, "title": item.title, "snippet": item.snippet, "published_at": item.published_at}
                    for item in items
                ],
            },
            ensure_ascii=False,
        )
        raw = (self._extract_fn or self._gemini)(_EXTRACT_PROMPT, contents).strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            # Fail closed: an unreadable reply proposes nothing rather than guessing.
            _LOG.warning("weekend event extraction returned invalid JSON")
            return []
        return [entry for entry in parsed if isinstance(entry, dict)] if isinstance(parsed, list) else []

    def _gemini(self, system: str, contents: str) -> str:
        api_key = self._env.get("GEMINI_API_KEY", "")
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=90_000))
        response = client.models.generate_content(
            model=str(self._config.get("gemini_model") or "gemini-flash-latest"),
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=system, temperature=0, response_mime_type="application/json"
            ),
        )
        return response.text or "[]"

    # -- distance ---------------------------------------------------------

    def _distance(self, entry: Mapping[str, Any], *, allow_geocode: bool) -> tuple[float | None, bool]:
        text = fold(f"{entry.get('venue') or ''} {entry.get('address') or ''}")
        for venue in self._config.get("venues") or []:
            if any(fold(str(alias)) in text for alias in venue.get("aliases") or [venue.get("name", "")]):
                return round(haversine_km(*self._hotel, float(venue["lat"]), float(venue["lon"])), 1), False
        geocode = self._config.get("geocode") or {}
        query = _text(entry.get("address")) or _text(entry.get("venue"))
        if not allow_geocode or not geocode.get("enabled", False) or not query:
            return None, False
        try:
            results = (self._geocode_fn or _nominatim)(f"{query}, Hà Nội")
        except Exception as error:
            _LOG.warning("geocode failed: error_class=%s", type(error).__name__)
            return None, True
        for result in results:
            kind = str(result.get("addresstype") or result.get("category") or "")
            if kind in _PRECISE_TYPES:
                return round(haversine_km(*self._hotel, float(result["lat"]), float(result["lon"])), 1), True
        return None, True


def load_weekend_config(config_root: Path, project: str = "venho_hotel") -> dict[str, Any]:
    path = config_root / project / "research" / "saturday_events.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _nominatim(query: str) -> list[dict[str, Any]]:
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": query, "format": "jsonv2", "limit": 3, "countrycodes": "vn"}
    )
    time_module.sleep(1.1)  # Nominatim usage policy: at most one request per second
    return json.loads(_get_text(url))


def _get_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read().decode("utf-8", errors="replace")


def _iso_date(value: object) -> date | None:
    return date.fromisoformat(value) if isinstance(value, str) and _ISO.match(value) else None


def _time(value: object) -> str | None:
    text = _text(value)
    return text if text and re.match(r"^([01]?\d|2[0-3])[:h][0-5]\d$", text) else None


def _text(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

import yaml

from growth_engine.domain.content.caption_checks import topic_fits_weekday
from growth_orchestrator.application.topic_ideation import (
    IDEA_DEDUPE_DAYS,
    ideate_topics,
    load_seasonal_calendar,
    too_similar,
)


ClientFn = Callable[..., str]

_ICT = ZoneInfo("Asia/Ho_Chi_Minh")
_LOG = logging.getLogger(__name__)
# Pinned: a "-latest" alias can move to a dearer model without notice.
_MODEL = "gemini-3.1-flash-lite"
_TIMEOUT_MS = 60_000
# Bounds the bill of one call, thinking included; a cut-off reply falls back to curated topics.
_MAX_OUTPUT_TOKENS = 6_000
_EXTRA_RULES = """

Thêm:
- mỗi chủ đề là cụm từ nêu thẳng cảnh hoặc việc, không nhắc lại câu hỏi gốc; các chủ đề không được mở đầu giống nhau
- ít nhất một nửa số chủ đề gắn với một mục cụ thể trong "seasonal_hooks_this_month", mỗi mục chỉ dùng cho một hoặc hai chủ đề; không tự thêm hoa, lá, thời tiết ngoài danh sách đó
- đặt chủ đề mạnh nhất, đúng mùa nhất lên đầu
- viết như người sống ở Tây Hồ kể chuyện, không viết như quảng cáo"""
# Cheaper models copy the brief's root question into every topic.
_ECHO = re.compile(r"^sống bên hồ tây(?: hôm nay)?(?: là)?\b[\s:,–-]*", re.IGNORECASE)
# Things the hotel does not offer (or we may not promise); the prompt alone does not stop them.
_NOT_OURS = re.compile(
    r"\b(?:ban công|bể bơi|hồ bơi|nhà hàng|spa|bữa sáng|buffet|bồn tắm|quầy bar|phòng gym)\b", re.IGNORECASE
)
_WEEKDAYS = ("thứ Hai", "thứ Ba", "thứ Tư", "thứ Năm", "thứ Sáu", "thứ Bảy", "Chủ nhật")


class SeasonalTopicIdeas:
    """Ask Gemini once for topics that fit the publish day; best effort, [] on any failure."""

    def __init__(self, *, config_root: Path, client_fn: ClientFn | None = None, model: str = _MODEL) -> None:
        self._config_root = Path(config_root)
        self._client_fn = client_fn
        self._model = model

    @property
    def available(self) -> bool:
        return self._client_fn is not None or bool(os.environ.get("GEMINI_API_KEY", "").strip())

    def ideas(
        self,
        *,
        project: str,
        lane: Mapping[str, Any],
        at_ms: int,
        recent_topic_keys: Sequence[str],
        tone_examples: Sequence[str],
    ) -> list[str]:
        if not self.available:
            return []
        try:
            published = datetime.fromtimestamp(at_ms / 1000, tz=timezone.utc).astimezone(_ICT)
            used = [_key_text(key) for key in recent_topic_keys]
            used += self._pre_cutover_topics(project, published.date())
            fresh = ideate_topics(
                {
                    "id": lane.get("id"),
                    # Lanes are named after a weekday but a slot may use any lane.
                    "name": f"{_without_day(str(lane.get('name') or lane.get('id') or ''))} "
                    f"(bài đăng 9h sáng {_WEEKDAYS[published.weekday()]})",
                    "topics": [topic for topic in tone_examples if topic_fits_weekday(topic, at_ms)],
                },
                target_date=published.date(),
                calendar=load_seasonal_calendar(self._config_root, project),
                recent_topics=used,
                client_fn=_guarded(self._client_fn or _gemini),
                model=self._model,
            )
            kept = [
                idea for idea in fresh
                if topic_fits_weekday(idea, at_ms) and not any(too_similar(_loose(idea), _loose(seen)) for seen in used)
            ]
            _LOG.info("topic ideation: lane=%s returned=%d usable=%d", lane.get("id"), len(fresh), len(kept))
            return kept
        except Exception as error:  # ideation must never cost a slot its post
            _LOG.warning("topic ideation unavailable: error_class=%s", type(error).__name__)
            return []

    def _pre_cutover_topics(self, project: str, on: date) -> list[str]:
        path = self._config_root / project / "growth_engine" / "pre_cutover_topics.yaml"
        if not path.is_file():
            return []
        entries = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("topics") or []
        return [
            str(entry["topic"]) for entry in entries
            if (on - entry["posted_on"]).days <= IDEA_DEDUPE_DAYS
        ]


def _key_text(topic_key: str) -> str:
    """`pillar:slug-digest` back to its readable slug; plain topic text passes through."""
    match = re.fullmatch(r"[a-z0-9-]+:(.+)-[0-9a-f]{10}", topic_key)
    return match.group(1).replace("-", " ") if match else topic_key


def _loose(text: str) -> str:
    # Topic keys lost every "đ" (it has no ASCII decomposition), so drop it on both sides.
    return re.sub(r"[đĐ]", "", text)


def _without_day(name: str) -> str:
    return re.sub(r"\s*\b(?:dau tuan|cuoi tuan)\b", "", name, flags=re.IGNORECASE).strip()


def _guarded(client_fn: ClientFn) -> ClientFn:
    """Tighten the shared brief, clean the reply, and trace failures ideate_topics swallows."""

    def call(**kwargs: Any) -> str:
        try:
            reply = client_fn(**{**kwargs, "system": kwargs["system"] + _EXTRA_RULES})
            return json.dumps(_clean(json.loads(reply)), ensure_ascii=False)
        except Exception as error:
            _LOG.warning(
                "topic ideation call failed: error_class=%s code=%s",
                type(error).__name__, getattr(error, "code", None),
            )
            raise

    return call


def _clean(ideas: Any) -> list[str]:
    cleaned = []
    for idea in ideas if isinstance(ideas, list) else []:
        if not isinstance(idea, str):
            continue
        text = _ECHO.sub("", unicodedata.normalize("NFC", " ".join(idea.split())))
        if text and not _NOT_OURS.search(text):
            cleaned.append(text[0].upper() + text[1:])
    return cleaned


def _gemini(*, model: str, system: str, contents: str) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"], http_options=types.HttpOptions(timeout=_TIMEOUT_MS)
    )
    response = client.models.generate_content(
        model=model,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=system,
            temperature=0.9,
            response_mime_type="application/json",
            max_output_tokens=_MAX_OUTPUT_TOKENS,
        ),
    )
    usage = getattr(response, "usage_metadata", None)
    _LOG.info(
        "topic ideation usage: model=%s input=%s output=%s thinking=%s",
        getattr(response, "model_version", model),
        getattr(usage, "prompt_token_count", None),
        getattr(usage, "candidates_token_count", None),
        getattr(usage, "thoughts_token_count", None),
    )
    return response.text

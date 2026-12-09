from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import unicodedata
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

import yaml
from PIL import Image

from agent_studio.growth.reference_asset_resolver import ReferenceAssetResolver
from agent_studio.growth.scenario_registry import ScenarioRegistry
from content_studio.builders.social_builder import build_social_draft
from content_studio.content_context import load_content_config
from content_studio.generators.claude_social_generator import ClaudeDraftResponseError, claude_social_generator
from content_studio.generators.voice_corpus import rotating_voice_exemplars
from content_studio.schemas.content_request import ContentRequest
from growth_engine.application.dto import DraftPackage, DraftRequest
from growth_engine.application.errors import DraftAfterProviderError, DraftBeforeProviderError
from growth_engine.adapters.outbound.media.local_legacy_image_library import (
    LocalLegacyImage,
    LocalLegacyImageLibrary,
)
from growth_engine.adapters.outbound.legacy.topic_ideas import SeasonalTopicIdeas
from growth_engine.domain.content.caption_checks import topic_fits_weekday
from growth_engine.domain.content.weekend_event import WeekendEvent, event_brief
from growth_orchestrator.application.image_options import (
    alternate_scenario,
    library_photo_path,
    topic_scenario,
)
from image_studio_runtime.adapters.gpt_image_provider import gpt_image_provider_from_env
from image_studio_runtime.adapters.m02_prompt_bridge import build_final_prompt
from prompt_studio.builders.content_prompt_builder import build_content_prompt
from prompt_studio.builders.image_prompt_builder import build_image_prompt
from prompt_studio.knowledge_reader import KnowledgeDna, read_dna
from prompt_studio.prompt_rules import load_prompt_rules
from shared.security import ensure_safe_slug


TextGenerator = Callable[[ContentRequest, Any, dict[str, Any]], dict[str, Any]]

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[4]
# "special" is the cadence lane of the Saturday slot (cadence_policy.yaml).
_LANE_ALIASES = {"saturday_trend": "saturday", "trend": "saturday", "special": "saturday"}
_LOG = logging.getLogger(__name__)
_LANGUAGE_RULES = {
    "vi": (
        "Write the whole post in natural Vietnamese with full accents, as a Hanoi local would say it, "
        "never as a translation and with no English sentence or parallel English version. "
        "Vary sentence length, prefer one concrete observation over a list of room features, "
        "and avoid the patterns 'không chỉ… mà còn', 'không phải… mà là' and em dashes."
    ),
}


class LegacyGeneratorAdapter:
    """Build a Growth draft with legacy prompt/provider components, without legacy stores."""

    def __init__(
        self,
        *,
        repo_root: Path = _DEFAULT_REPO_ROOT,
        data_root: Path | None = None,
        config_root: Path | None = None,
        scenario_registry: ScenarioRegistry | None = None,
        reference_resolver: ReferenceAssetResolver | None = None,
        generator_fn: TextGenerator | None = None,
        image_provider: Any | None = None,
        image_library: LocalLegacyImageLibrary | None = None,
        image_alternatives_enabled: bool | None = None,
        temp_root: Path | None = None,
        topic_ideas: SeasonalTopicIdeas | None = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.data_root = Path(data_root) if data_root is not None else self.repo_root / "data" / "projects"
        self.config_root = Path(config_root) if config_root is not None else self.repo_root / "config" / "projects"
        self.scenario_registry = scenario_registry
        self.reference_resolver = reference_resolver
        self.generator_fn = generator_fn or claude_social_generator
        self.image_provider = image_provider or gpt_image_provider_from_env(os.environ)
        self.image_library = image_library
        self.image_alternatives_enabled = (
            os.environ.get("GROWTH_IMAGE_ALTERNATIVES") == "1"
            if image_alternatives_enabled is None
            else image_alternatives_enabled
        )
        self.temp_root = Path(temp_root) if temp_root is not None else None
        self.topic_ideas = topic_ideas
        self._temporary_directories: list[tempfile.TemporaryDirectory[str]] = []

    def draft(self, request: DraftRequest) -> DraftPackage:
        attempted = received = False
        response = None

        def generate(*args):
            nonlocal attempted, received, response
            attempted = True
            response = self.generator_fn(*args)
            received = True
            return response

        try:
            return self._build_draft(request, generate)
        except ClaudeDraftResponseError as error:
            raise DraftAfterProviderError("provider_draft_json", error.response_text) from None
        except Exception:
            if received:
                raise DraftAfterProviderError("draft_adapter", response) from None
            if not attempted:
                raise DraftBeforeProviderError("draft_request") from None
            raise

    def _build_draft(self, request: DraftRequest, generate: TextGenerator) -> DraftPackage:
        project = ensure_safe_slug(request.project_id, field="project_id")
        content_config = load_content_config(project, config_root=self.config_root)
        lanes = content_config.get("content_pillars", {}).get("lanes", {})
        lane_key = self._lane_key(request.lane, lanes, request.slot_id)
        lane_key, topic = self._lane_topic(request, lanes, lane_key)
        lane = lanes[lane_key]
        candidates = list(lane.get("scenario_pool") or [])
        registry = self._scenario_registry(project)
        scenario_key = self._scenario_key(request, topic, candidates)
        scenario = registry.resolve(scenario_key)
        rotation_key = datetime.fromtimestamp(request.at_ms / 1000, tz=timezone.utc).date().isoformat()
        content_dna = self._read_dna(project, scenario.dna_subject, rotation_key=rotation_key)

        tone_config = content_config.get("tone_of_voice", {}).get("tone", {})
        prompt_rules = load_prompt_rules(project, repo_root=self.repo_root)
        target_language = str(request.facts.get("target_language") or "vi")
        audience = str(
            request.facts.get("target_audience")
            or "Vietnamese travelers considering a stay near West Lake"
        )
        pillar = str(lane.get("id") or lane_key)
        tone = str(tone_config.get("default") or prompt_rules.get("tone") or "warm, clear, trustworthy")
        platform_rule = str(lane.get("prompt_rules") or "default")
        weekend_event = _weekend_event(request.facts.get("weekend_event"))
        saturday_bound = weekend_event is not None or request.facts.get("saturday_fallback") is True
        request_for_builder = ContentRequest(
            project=project,
            content_type="facebook_post",
            topic=topic,
            target_audience=audience,
            content_pillar=pillar,
            tone=tone,
            target_language=target_language,
            cta_type="booking_soft",
            # The legacy writer lists verified events (or says none) only for this lane name;
            # an empty list makes it write a general weekend post, which is what a fallback is.
            lane="saturday_trend" if saturday_bound else lane_key,
            verified_events=[] if weekend_event is None else [_verified_event(weekend_event)],
            dna_subject=scenario.dna_subject,
            recent_topics=self._string_list(request.facts.get("recent_topics")),
            prompt_rules=platform_rule,
            voice_exemplars=rotating_voice_exemplars(
                request.slot_id, corpus_root=self.repo_root / "data" / "voice_corpus" / "samples"
            ),
        )
        brief = self._brief(request, request_for_builder)
        content_prompt = build_content_prompt(
            dna=content_dna,
            task_brief=brief,
            brief_slug=_slug(f"facebook-{topic}")[:80],
            target_language=target_language,
            prompt_rules=prompt_rules,
            platform="facebook",
        )
        content_output = build_social_draft(
            request_for_builder,
            content_prompt,
            content_config,
            generator_fn=generate,
        )
        caption = _caption_text(
            content_output.hook,
            content_output.body,
            content_output.cta,
            content_output.hashtags,
        )
        fact_keys = tuple(sorted(set(self._string_list(request.facts.get("fact_keys")))))
        topic_key = str(request.facts.get("topic_key") or _topic_key(pillar, topic))
        image_options = self._image_options(
            project=project,
            request=request,
            topic=topic,
            scenario_key=scenario_key,
            candidates=candidates,
            registry=registry,
        )
        profiles = self._caption_profiles(project, request.facts)
        return DraftPackage(
            topic_key=topic_key,
            pillar=pillar,
            brief=brief,
            fact_keys=fact_keys,
            captions_by_profile={profile: caption for profile in profiles},
            image_options=tuple(image_options),
        )

    def close(self) -> None:
        """Remove returned temporary image files after the consuming job finishes."""
        while self._temporary_directories:
            self._temporary_directories.pop().cleanup()

    def __enter__(self) -> "LegacyGeneratorAdapter":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def _scenario_registry(self, project: str) -> ScenarioRegistry:
        if self.scenario_registry is None:
            path = self.config_root / project / "growth" / "scenario_registry.yaml"
            self.scenario_registry = ScenarioRegistry.from_file(path)
        return self.scenario_registry

    def _reference_asset_resolver(self, project: str) -> ReferenceAssetResolver:
        if self.reference_resolver is None:
            path = self.config_root / project / "growth" / "reference_assets.yaml"
            self.reference_resolver = ReferenceAssetResolver.from_file(path, assets_root=self.repo_root)
        return self.reference_resolver

    def _lane_key(self, requested: str, lanes: Mapping[str, Any], slot_id: str) -> str:
        normalized = _LANE_ALIASES.get(str(requested).lower(), str(requested).lower())
        if normalized in lanes:
            return normalized
        available = sorted(key for key, value in lanes.items() if value.get("topics"))
        if not available:
            raise ValueError("No content lanes with topics are configured")
        return available[_stable_index(slot_id, len(available))]

    def _lane_topic(
        self, request: DraftRequest, lanes: Mapping[str, Any], lane_key: str
    ) -> tuple[str, str]:
        """Pick an unused topic, moving to another lane when a generic slot's lane is used up."""
        provided = request.facts.get("topic")
        if isinstance(provided, str) and provided.strip():
            return lane_key, provided.strip()
        recent = {item.casefold() for item in self._string_list(request.facts.get("recent_topics"))}
        lane_keys = [lane_key]
        requested = str(request.lane).lower()
        if _LANE_ALIASES.get(requested, requested) not in lanes:
            lane_keys += sorted(key for key, value in lanes.items() if key != lane_key and value.get("topics"))
        unused_by_lane = {}
        for key in lane_keys:
            pillar = str(lanes[key].get("id") or key)
            # Callers exclude topic keys; plain topic text is accepted too.
            unused_by_lane[key] = [
                topic for topic in self._lane_topics(lanes[key])
                if topic.casefold() not in recent and _topic_key(pillar, topic).casefold() not in recent
            ]
        idea = self._seasonal_idea(request, lanes[lane_key])
        if idea is not None:
            return lane_key, idea
        # "New week" and weekend topics wait for a matching day while others remain.
        for day_bound in (True, False):
            for key in lane_keys:
                usable = [
                    topic for topic in unused_by_lane[key]
                    if not day_bound or topic_fits_weekday(topic, request.at_ms)
                ]
                if usable:
                    return key, usable[_stable_index(request.slot_id, len(usable))]
        topics = self._lane_topics(lanes[lane_key])
        if not topics:
            raise ValueError(f"Lane has no topic candidates: {lanes[lane_key].get('id', 'unknown')}")
        return lane_key, topics[_stable_index(request.slot_id, len(topics))]

    def _seasonal_idea(self, request: DraftRequest, lane: Mapping[str, Any]) -> str | None:
        if self.topic_ideas is None:
            return None
        ideas = self.topic_ideas.ideas(
            project=request.project_id,
            lane=lane,
            at_ms=request.at_ms,
            recent_topic_keys=self._string_list(request.facts.get("recent_topics")),
            tone_examples=self._lane_topics(lane),
        )
        return ideas[0] if ideas else None

    @staticmethod
    def _lane_topics(lane: Mapping[str, Any]) -> list[str]:
        paused = set(lane.get("paused_topics") or [])
        topics = [str(value).strip() for value in lane.get("topics", []) if str(value).strip()]
        for special in lane.get("special_topics", []) or []:
            topics.extend(str(value).strip() for value in special.get("topics", []) if str(value).strip())
        return [topic for topic in topics if topic not in paused]

    def _scenario_key(self, request: DraftRequest, topic: str, candidates: list[str]) -> str:
        requested = request.facts.get("scenario_key")
        registry = self._scenario_registry(request.project_id)
        if isinstance(requested, str) and requested:
            if candidates and requested not in candidates:
                raise ValueError("Requested scenario_key is outside the selected lane scenario_pool")
            registry.resolve(requested)
            return requested
        if not candidates:
            raise ValueError("Selected lane has no scenario_pool")
        matched = topic_scenario(topic, candidates)
        return matched or candidates[_stable_index(request.slot_id, len(candidates))]

    def _read_dna(self, project: str, subject: str, *, rotation_key: str) -> KnowledgeDna:
        if not subject:
            raise ValueError("Selected scenario does not declare a DNA subject")
        root = self.data_root / project / "knowledge"
        path = root / f"VENHO_HOTEL_{subject.upper()}_DNA.json"
        if subject == "lake_view_room":
            room_dnas = sorted(root.glob("VENHO_HOTEL_LAKE_VIEW_ROOM_[12]_DNA.json"))
            if room_dnas:
                path = room_dnas[_stable_index(rotation_key, len(room_dnas))]
        return read_dna(path)

    def _caption_profiles(self, project: str, facts: Mapping[str, object]) -> list[str]:
        configured = facts.get("caption_profiles")
        if isinstance(configured, (list, tuple)):
            profiles = [str(item).strip() for item in configured if str(item).strip()]
        else:
            path = self.config_root / project / "growth_engine" / "channels.yaml"
            payload = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
            profiles = [
                str(channel.get("caption_profile") or "default")
                for channel in (payload or {}).get("channels", [])
                if isinstance(channel, dict)
            ]
        return sorted(set(profiles or ["default"]))

    def _brief(self, request: DraftRequest, content_request: ContentRequest) -> str:
        supplied = request.facts.get("brief")
        if isinstance(supplied, str) and supplied.strip():
            return supplied.strip()
        weekend_event = _weekend_event(request.facts.get("weekend_event"))
        if weekend_event is not None:
            return event_brief(
                weekend_event,
                f"{_publish_day_rule(request.at_ms)} {_LANGUAGE_RULES.get(content_request.target_language, '')}",
            )
        return (
            f"Create a Facebook post about '{content_request.topic}' for {content_request.target_audience}. "
            f"Content pillar: {content_request.content_pillar}. Tone: {content_request.tone}. "
            f"Length: medium. CTA type: {content_request.cta_type}. "
            "The topic is an angle to write about, not a source: do not add a business name, event, date, "
            "price or claim of popularity that the supplied details or writing samples do not contain. "
            f"{_publish_day_rule(request.at_ms)} {_LANGUAGE_RULES.get(content_request.target_language, '')}"
        ).strip()

    def _image_options(
        self,
        *,
        project: str,
        request: DraftRequest,
        topic: str,
        scenario_key: str,
        candidates: list[str],
        registry: ScenarioRegistry,
    ) -> list[dict[str, Any]]:
        rotation_key = datetime.fromtimestamp(request.at_ms / 1000, tz=timezone.utc).date().isoformat()
        options: list[dict[str, Any]] = []
        resolver = self._reference_asset_resolver(project)
        reference_ids = list(registry.resolve(scenario_key).reference_asset_ids or [])
        reference_images, local_reference = self._load_reference_images(
            reference_ids, resolver=resolver, rotation_key=rotation_key, rotation_offset=0,
            scenario_key=scenario_key,
        )

        if getattr(self.image_provider, "enabled", True) and reference_images:
            option_a = self._generate_image_option(
                option_id="A",
                project=project,
                topic=topic,
                request=request,
                scenario_key=scenario_key,
                registry=registry,
                resolver=resolver,
                rotation_key=rotation_key,
                rotation_offset=0,
                reference_images=reference_images,
                reference_local_path=None if local_reference is None else local_reference.relative_path,
                reference_local_sha256=None if local_reference is None else local_reference.sha256,
            )
            if option_a:
                options.append(option_a)

            if self.image_alternatives_enabled:
                alternative = alternate_scenario(scenario_key, candidates, registry)
                if alternative:
                    alternative_ids = list(registry.resolve(alternative).reference_asset_ids or [])
                    alternative_images, alternative_local = self._load_reference_images(
                        alternative_ids,
                        resolver=resolver,
                        rotation_key=rotation_key,
                        rotation_offset=1,
                        scenario_key=alternative,
                    )
                    option_b = self._generate_image_option(
                        option_id="B",
                        project=project,
                        topic=topic,
                        request=request,
                        scenario_key=alternative,
                        registry=registry,
                        resolver=resolver,
                        rotation_key=rotation_key,
                        rotation_offset=1,
                        reference_images=alternative_images,
                        reference_local_path=(None if alternative_local is None else alternative_local.relative_path),
                        reference_local_sha256=(None if alternative_local is None else alternative_local.sha256),
                    )
                    if option_b:
                        options.append(option_b)

        photo_added = False
        if self.image_library is not None and reference_ids:
            try:
                local_photo = self.image_library.resolve(reference_ids[0], rotation_key, 1) if self.image_library else None
            except (OSError, RuntimeError, ValueError) as error:
                _LOG.warning(
                    "legacy image library photo unavailable: scenario=%s error_code=%s",
                    scenario_key,
                    _safe_error_code(error),
                )
                local_photo = None
            option_c = (
                self._copy_local_library_option(local_photo, scenario_key, request)
                if local_photo is not None else None
            )
            if option_c:
                options.append(option_c)
                photo_added = True
        else:
            try:
                photo_path = library_photo_path(
                    scenario_key,
                    registry,
                    resolver,
                    rotation_key=rotation_key,
                )
                if photo_path and photo_path.is_file():
                    option_c = self._copy_library_option(photo_path, scenario_key, request)
                    if option_c:
                        options.append(option_c)
                        photo_added = True
            except (OSError, KeyError, ValueError) as error:
                # A missing curated reference is not a reason to write a broken file path.
                _LOG.warning(
                    "legacy local photo unavailable: scenario=%s error_code=%s",
                    scenario_key,
                    _safe_error_code(error),
                )
        if not options:
            _LOG.warning(
                "legacy image sources unavailable: scenario=%s reference_ids=%d; draft will remain without media",
                scenario_key,
                len(reference_ids),
            )
        return options

    def _load_reference_images(
        self,
        reference_ids: list[str],
        *,
        resolver: ReferenceAssetResolver,
        rotation_key: str,
        rotation_offset: int,
        scenario_key: str,
    ) -> tuple[list[bytes] | None, LocalLegacyImage | None]:
        if not reference_ids:
            return None, None
        if self.image_library is not None:
            try:
                images = [
                    self.image_library.resolve(reference_id, rotation_key, rotation_offset)
                    for reference_id in reference_ids
                ]
                if any(image is None for image in images):
                    _LOG.warning(
                        "legacy image reference unavailable: scenario=%s error_code=ERR_GC2_IMAGE_ALLOWLIST_EMPTY",
                        scenario_key,
                    )
                    return None, None
                concrete_images = [image for image in images if image is not None]
                return [_image_bytes_as_png(image.data) for image in concrete_images], concrete_images[0]
            except (OSError, RuntimeError, ValueError) as error:
                _LOG.warning(
                    "legacy image reference unavailable: scenario=%s error_code=%s",
                    scenario_key,
                    _safe_error_code(error),
                )
                return None, None
        try:
            return (
                resolver.resolve(reference_ids, rotation_key=rotation_key, rotation_offset=rotation_offset),
                None,
            )
        except (OSError, KeyError, ValueError):
            return None, None

    def _generate_image_option(
        self,
        *,
        option_id: str,
        project: str,
        topic: str,
        request: DraftRequest,
        scenario_key: str,
        registry: ScenarioRegistry,
        resolver: ReferenceAssetResolver,
        rotation_key: str,
        rotation_offset: int,
        reference_images: list[bytes] | None,
        reference_local_path: str | None,
        reference_local_sha256: str | None,
    ) -> dict[str, Any] | None:
        scenario = registry.resolve(scenario_key)
        if scenario.reference_asset_ids and not reference_images:
            return None

        dna = self._read_dna(project, scenario.dna_subject, rotation_key=rotation_key)
        contract = build_image_prompt(
            dna,
            f"A real photo for: {topic}. Scene: {scenario.display_name}.",
            brief_slug=_slug(f"{scenario_key}-{request.slot_id}")[:80],
        )
        final_prompt = build_final_prompt(
            {
                "base_prompt": contract.final_prompt,
                "scenario_key": scenario_key,
            }
        )
        image_bytes = self.image_provider.generate(
            final_prompt,
            size="1024x1280",
            quality="medium",
            reference_images=reference_images,
        )
        image_path, output_bytes = self._write_generated_image(option_id, scenario_key, image_bytes)
        provenance = {
            "source": "configured_image_provider",
            "provider": str(getattr(self.image_provider, "model", type(self.image_provider).__name__)),
            "scenario_key": scenario_key,
            "dna_subject": scenario.dna_subject,
            "reference_asset_ids": list(scenario.reference_asset_ids),
            "prompt_sha256": hashlib.sha256(final_prompt.encode("utf-8")).hexdigest(),
            "image_sha256": hashlib.sha256(output_bytes).hexdigest(),
        }
        if reference_local_path:
            provenance["reference_local_library_path"] = reference_local_path
        if reference_local_sha256:
            provenance["reference_local_library_sha256"] = reference_local_sha256
        return {"option_id": option_id, "path": str(image_path), "provenance": provenance}

    def _copy_local_library_option(
        self,
        library_image: LocalLegacyImage,
        scenario_key: str,
        request: DraftRequest,
    ) -> dict[str, Any] | None:
        try:
            with Image.open(BytesIO(library_image.data)) as image:
                image.verify()
        except (OSError, ValueError):
            return None
        temporary_dir = self._temporary_directory()
        suffix = Path(library_image.name).suffix.lower()
        if suffix not in {".jpg", ".jpeg", ".png", ".heic", ".heif"}:
            suffix = ".jpg" if library_image.mime_type == "image/jpeg" else ".png"
        target = Path(temporary_dir.name) / f"C-{_slug(scenario_key)}{suffix}"
        target.write_bytes(library_image.data)
        scenario = self._scenario_registry(request.project_id).resolve(scenario_key)
        reference_ids = list(scenario.reference_asset_ids or [])
        return {
            "option_id": "C",
            "path": str(target),
            "provenance": {
                "source": "local_legacy_library",
                "source_ref": f"legacy-local:{library_image.relative_path}",
                "relative_path": library_image.relative_path,
                "reference_asset_id": reference_ids[0] if reference_ids else None,
                "scenario_key": scenario_key,
                "dna_subject": scenario.dna_subject,
                "source_name": library_image.name,
                "image_sha256": library_image.sha256,
                "at_ms": request.at_ms,
            },
        }

    def _copy_library_option(
        self,
        photo_path: Path,
        scenario_key: str,
        request: DraftRequest,
    ) -> dict[str, Any] | None:
        try:
            with Image.open(photo_path) as image:
                image.verify()
            photo_bytes = photo_path.read_bytes()
        except (OSError, ValueError):
            return None
        temporary_dir = self._temporary_directory()
        suffix = photo_path.suffix.lower() or ".img"
        target = Path(temporary_dir.name) / f"C-{_slug(scenario_key)}{suffix}"
        target.write_bytes(photo_bytes)
        return {
            "option_id": "C",
            "path": str(target),
            "provenance": {
                "source": "curated_reference_asset",
                "scenario_key": scenario_key,
            "dna_subject": self._scenario_registry(request.project_id).resolve(scenario_key).dna_subject,
                "source_name": photo_path.name,
                "image_sha256": hashlib.sha256(photo_bytes).hexdigest(),
                "at_ms": request.at_ms,
            },
        }

    def _write_generated_image(self, option_id: str, scenario_key: str, image_bytes: bytes) -> tuple[Path, bytes]:
        with Image.open(BytesIO(image_bytes)) as image:
            image.load()
            output = BytesIO()
            converted = image.convert("RGBA" if "A" in image.getbands() else "RGB")
            converted.save(output, format="PNG", optimize=True)
        output_bytes = output.getvalue()
        target = Path(self._temporary_directory().name) / f"{option_id}-{_slug(scenario_key)}.png"
        target.write_bytes(output_bytes)
        return target, output_bytes

    def _temporary_directory(self) -> tempfile.TemporaryDirectory[str]:
        if self.temp_root is not None:
            self.temp_root.mkdir(parents=True, exist_ok=True)
            directory = tempfile.TemporaryDirectory(prefix="gc2-", dir=self.temp_root)
        else:
            directory = tempfile.TemporaryDirectory(prefix="venho-gc2-")
        self._temporary_directories.append(directory)
        return directory

    @staticmethod
    def _string_list(value: object) -> list[str]:
        if not isinstance(value, (list, tuple)):
            return []
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _caption_text(hook: str, body: str, cta: str, hashtags: list[str]) -> str:
    pieces = [str(value).strip() for value in (hook, body, cta) if str(value).strip()]
    tag_line = " ".join(str(tag).strip() for tag in hashtags if str(tag).strip())
    if tag_line:
        pieces.append(tag_line)
    return "\n\n".join(pieces)


def _image_bytes_as_png(data: bytes) -> bytes:
    with Image.open(BytesIO(data)) as image:
        image.load()
        output = BytesIO()
        image.convert("RGB").save(output, format="PNG")
        return output.getvalue()


def _safe_error_code(error: Exception) -> str:
    code = getattr(error, "code", None)
    if isinstance(code, str) and code.startswith("ERR_"):
        return code[:96]
    return f"ERR_GC2_IMAGE_{type(error).__name__.upper()[:48]}"


def _publish_day_rule(at_ms: int) -> str:
    published = datetime.fromtimestamp(at_ms / 1000, tz=timezone.utc).astimezone(ZoneInfo("Asia/Ho_Chi_Minh"))
    return (
        f"The post is published on {published:%A %d %B %Y} at {published:%H:%M} Hanoi time; "
        "any mention of the week, weekend or a date must fit that day. "
        "Visual facts about what a photo does not show (for example no furniture or seating) are image "
        "rules: never state them as facts about the place, and do not describe weather as observed."
    )


def _weekend_event(value: object) -> WeekendEvent | None:
    if not isinstance(value, Mapping):
        return None
    # A bound event that no longer parses must stop the draft, not become a generic post.
    return WeekendEvent.from_payload(dict(value))


def _verified_event(event: WeekendEvent) -> dict[str, Any]:
    location = event.venue if not event.address else f"{event.venue}, {event.address}"
    description = f"Bắt đầu {event.start_time}" if event.start_time else "Giờ chưa công bố"
    return {
        "name": event.name,
        "start_date": event.start_date.isoformat(),
        "end_date": event.end_date.isoformat(),
        "location": location,
        "description": description,
        "source_link": event.source_url,
    }


def _stable_index(key: str, size: int) -> int:
    if size <= 0:
        raise ValueError("Cannot select from an empty candidate list")
    digest = hashlib.sha256(str(key).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % size


def _slug(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii").lower()
    result = re.sub(r"[^a-z0-9]+", "-", ascii_value).strip("-")
    return result or "draft"


def _topic_key(pillar: str, topic: str) -> str:
    slug = _slug(topic)[:48]
    digest = hashlib.sha256(topic.encode("utf-8")).hexdigest()[:10]
    return f"{_slug(pillar)[:24]}:{slug}-{digest}"

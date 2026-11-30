from __future__ import annotations

import json
import hashlib
import shutil
from io import BytesIO
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

from growth_engine.adapters.outbound.legacy.fact_source import LegacyFactSource
from growth_engine.adapters.outbound.legacy.generator_adapter import LegacyGeneratorAdapter
from growth_engine.adapters.outbound.media.local_legacy_image_library import LocalLegacyImageLibrary
from growth_engine.application.dto import DraftRequest


REPO_ROOT = Path(__file__).resolve().parents[4]


class FakeTextProvider:
    def __init__(self) -> None:
        self.calls = []

    def __call__(self, request, prompt, config):
        self.calls.append((request, prompt, config))
        return {
            "title": "Một buổi sáng bên Hồ Tây",
            "hook": "Một buổi sáng chậm bên Hồ Tây",
            "body": "Mặt hồ yên và ánh sáng dịu mở đầu ngày Hà Nội.",
            "cta": "Nhắn Ven Hồ để hỏi phòng phù hợp.",
            "hashtags": ["#venhohotelhanoi", "#hotay"],
        }


class FakeImageProvider:
    enabled = True
    model = "fake-image"

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.calls = []

    def generate(self, prompt, *, size, quality, reference_images=None):
        self.calls.append((prompt, size, quality, reference_images))
        return self.payload


def _image_bytes(path: Path) -> bytes:
    Image.new("RGB", (32, 24), (30, 90, 120)).save(path, format="PNG")
    return path.read_bytes()


def _write_fact(root: Path, key: str, **overrides) -> None:
    facts_dir = root / "venho_hotel" / "growth" / "facts"
    facts_dir.mkdir(parents=True, exist_ok=True)
    safe_name = key.replace(".", "__")
    payload = {
        "fact_key": key,
        "value": "Ven Ho is beside West Lake",
        "status": "approved",
        "valid_from": "2026-01-01T00:00:00+00:00",
        "valid_to": None,
        **overrides,
    }
    (facts_dir / f"{safe_name}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_generator_returns_contract_fields_and_keeps_images_temporary(tmp_path, monkeypatch):
    data_root = tmp_path / "data" / "projects"
    knowledge_dir = data_root / "venho_hotel" / "knowledge"
    knowledge_dir.mkdir(parents=True)
    shutil.copyfile(
        REPO_ROOT / "data/projects/venho_hotel/knowledge/VENHO_HOTEL_WESTLAKE_DNA.json",
        knowledge_dir / "VENHO_HOTEL_WESTLAKE_DNA.json",
    )
    publishing_dir = data_root / "venho_hotel" / "publishing"
    publishing_dir.mkdir(parents=True)
    sentinel = publishing_dir / "existing.json"
    sentinel.write_text('{"untouched": true}', encoding="utf-8")
    before = (sentinel.stat().st_mtime_ns, sentinel.read_bytes())

    assets_root = tmp_path / "assets"
    assets_root.mkdir()
    asset_path = assets_root / "reference.png"
    _image_bytes(asset_path)

    from agent_studio.growth.scenario_registry import ScenarioRegistry
    from agent_studio.growth.reference_asset_resolver import ReferenceAssetResolver

    registry = ScenarioRegistry.from_file(
        REPO_ROOT / "config/projects/venho_hotel/growth/scenario_registry.yaml"
    )
    mapping = {
        asset_id: "reference.png"
        for scenario in registry.scenarios.values()
        for asset_id in scenario.reference_asset_ids
    }
    resolver = ReferenceAssetResolver(mapping, assets_root=assets_root)
    text_provider = FakeTextProvider()
    image_provider = FakeImageProvider(asset_path.read_bytes())
    temp_root = tmp_path / "runtime-images"
    monkeypatch.setenv("GROWTH_IMAGE_ALTERNATIVES", "0")

    adapter = LegacyGeneratorAdapter(
        repo_root=REPO_ROOT,
        data_root=data_root,
        config_root=REPO_ROOT / "config/projects",
        scenario_registry=registry,
        reference_resolver=resolver,
        generator_fn=text_provider,
        image_provider=image_provider,
        temp_root=temp_root,
    )
    package = adapter.draft(
        DraftRequest(
            project_id="venho_hotel",
            slot_id="slot-contract-1",
            lane="monday",
            at_ms=1_799_000_000_000,
            facts={"topic": "sương sớm trên mặt hồ", "fact_keys": ["hotel.room_count"]},
        )
    )

    assert package.topic_key and package.pillar == "west_lake_life" and package.brief
    assert package.fact_keys == ("hotel.room_count",)
    assert package.captions_by_profile["default"] == (
        "Một buổi sáng chậm bên Hồ Tây\n\n"
        "Mặt hồ yên và ánh sáng dịu mở đầu ngày Hà Nội.\n\n"
        "Nhắn Ven Hồ để hỏi phòng phù hợp.\n\n#venhohotelhanoi #hotay"
    )
    assert len(text_provider.calls) == 1
    assert text_provider.calls[0][0].topic == "sương sớm trên mặt hồ"
    assert len(package.image_options) >= 1
    image_option = package.image_options[0]
    assert image_option["option_id"] == "A"
    assert Path(image_option["path"]).is_file()
    assert Path(image_option["path"]).is_relative_to(temp_root)
    assert image_option["provenance"]["scenario_key"] == "venho_west_lake_landscape"
    assert (sentinel.stat().st_mtime_ns, sentinel.read_bytes()) == before

    adapter.close()
    assert not Path(image_option["path"]).exists()


def test_generator_uses_allowlisted_legacy_local_photo_for_ai_edit_and_real_photo_option(
    tmp_path, monkeypatch
):
    data_root = tmp_path / "data" / "projects"
    knowledge_dir = data_root / "venho_hotel" / "knowledge"
    knowledge_dir.mkdir(parents=True)
    shutil.copyfile(
        REPO_ROOT / "data/projects/venho_hotel/knowledge/VENHO_HOTEL_WESTLAKE_DNA.json",
        knowledge_dir / "VENHO_HOTEL_WESTLAKE_DNA.json",
    )
    source_buffer = BytesIO()
    Image.new("RGB", (800, 1000), (44, 92, 121)).save(source_buffer, format="JPEG")
    source_bytes = source_buffer.getvalue()
    legacy_root = tmp_path / "assets/raw"
    source_path = legacy_root / "westlake" / "approved-west-lake-photo.jpg"
    source_path.parent.mkdir(parents=True)
    source_path.write_bytes(source_bytes)
    source_sha = hashlib.sha256(source_bytes).hexdigest()
    library = LocalLegacyImageLibrary(
        legacy_root,
        {
            "venho_lake_landscape_approved": (
                {"path": "westlake/approved-west-lake-photo.jpg", "sha256": source_sha},
            )
        },
    )
    from agent_studio.growth.scenario_registry import ScenarioRegistry
    from agent_studio.growth.reference_asset_resolver import ReferenceAssetResolver

    registry = ScenarioRegistry.from_file(
        REPO_ROOT / "config/projects/venho_hotel/growth/scenario_registry.yaml"
    )
    resolver = ReferenceAssetResolver.from_file(
        REPO_ROOT / "config/projects/venho_hotel/growth/reference_assets.yaml",
        assets_root=tmp_path / "empty-assets-root",
    )
    text_provider = FakeTextProvider()
    image_provider = FakeImageProvider(source_bytes)
    monkeypatch.setenv("GROWTH_IMAGE_ALTERNATIVES", "0")
    adapter = LegacyGeneratorAdapter(
        repo_root=REPO_ROOT,
        data_root=data_root,
        config_root=REPO_ROOT / "config/projects",
        scenario_registry=registry,
        reference_resolver=resolver,
        generator_fn=text_provider,
        image_provider=image_provider,
        image_library=library,
        image_alternatives_enabled=False,
        temp_root=tmp_path / "runtime-images",
    )

    package = adapter.draft(
        DraftRequest(
            project_id="venho_hotel",
            slot_id="slot-drive-reference-1",
            lane="monday",
            at_ms=1_799_000_000_000,
            facts={"topic": "sương sớm trên mặt hồ", "fact_keys": []},
        )
    )

    assert len(image_provider.calls) == 1
    references = image_provider.calls[0][3]
    assert references and len(references) == 1
    with Image.open(BytesIO(references[0])) as reference:
        assert reference.format == "PNG"
    assert {item["option_id"] for item in package.image_options} == {"A", "C"}
    real_photo = next(item for item in package.image_options if item["option_id"] == "C")
    assert real_photo["provenance"]["source_ref"] == "legacy-local:westlake/approved-west-lake-photo.jpg"
    assert real_photo["provenance"]["image_sha256"] == source_sha
    assert real_photo["provenance"]["relative_path"] == "westlake/approved-west-lake-photo.jpg"
    generated_option = next(item for item in package.image_options if item["option_id"] == "A")
    assert generated_option["provenance"]["reference_local_library_path"] == "westlake/approved-west-lake-photo.jpg"
    assert generated_option["provenance"]["reference_local_library_sha256"] == source_sha
    assert real_photo["provenance"]["reference_asset_id"] == "venho_lake_landscape_approved"
    adapter.close()


def test_fact_source_returns_only_approved_current_facts_and_is_read_only(tmp_path):
    data_root = tmp_path / "data" / "projects"
    _write_fact(data_root, "hotel.current", confidence=0.82)
    _write_fact(data_root, "hotel.pending", status="pending")
    _write_fact(data_root, "hotel.future", valid_from="2027-01-01T00:00:00+00:00")
    _write_fact(data_root, "hotel.expired", valid_to="2026-02-01T00:00:00+00:00")
    publishing_dir = data_root / "venho_hotel" / "publishing"
    publishing_dir.mkdir(parents=True)
    sentinel = publishing_dir / "existing.json"
    sentinel.write_text('{"untouched": true}', encoding="utf-8")
    before = (sentinel.stat().st_mtime_ns, sentinel.read_bytes())
    at_ms = int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)

    snapshot = LegacyFactSource(data_root=data_root).approved_facts(
        ["hotel.expired", "hotel.current", "hotel.pending", "hotel.future", "hotel.missing"],
        at_ms,
    )

    assert list(snapshot.facts) == ["hotel.current"]
    assert snapshot.facts["hotel.current"]["status"] == "approved"
    assert len(snapshot.snapshot_hash) == 64
    assert snapshot.snapshot_hash == LegacyFactSource(data_root=data_root).approved_facts(
        ["hotel.missing", "hotel.future", "hotel.current", "hotel.pending", "hotel.expired"],
        at_ms,
    ).snapshot_hash
    assert (sentinel.stat().st_mtime_ns, sentinel.read_bytes()) == before


def test_fact_source_does_not_create_missing_fact_directory(tmp_path):
    data_root = tmp_path / "data" / "projects"
    facts_dir = data_root / "venho_hotel" / "growth" / "facts"
    snapshot = LegacyFactSource(data_root=data_root).approved_facts(["hotel.missing"], 1_800_000_000_000)

    assert snapshot.facts == {}
    assert len(snapshot.snapshot_hash) == 64
    assert not facts_dir.exists()


def _topic_request(lane: str, recent: list[str], slot_id: str = "slot-topic-1", **facts) -> DraftRequest:
    return DraftRequest(
        project_id="venho_hotel", slot_id=slot_id, lane=lane, at_ms=1_799_000_000_000,
        facts={"recent_topics": recent, **facts},
    )


_LANES = {
    "monday": {"id": "west_lake_life", "topics": ["ho tay", "ha noi"]},
    "friday": {"id": "hotel_experience", "topics": ["phong"]},
}


def test_topic_selection_excludes_recent_topic_keys_not_only_text():
    from growth_engine.adapters.outbound.legacy.generator_adapter import _topic_key

    adapter = LegacyGeneratorAdapter(repo_root=REPO_ROOT, generator_fn=FakeTextProvider(), image_provider=FakeImageProvider(b""))
    for used, left in (("ho tay", "ha noi"), ("ha noi", "ho tay")):
        for recent in ([_topic_key("west_lake_life", used)], [used]):
            assert adapter._lane_topic(_topic_request("monday", recent), _LANES, "monday") == ("monday", left)


def test_generic_slot_moves_lane_when_exhausted_but_named_lane_does_not():
    from growth_engine.adapters.outbound.legacy.generator_adapter import _topic_key

    adapter = LegacyGeneratorAdapter(repo_root=REPO_ROOT, generator_fn=FakeTextProvider(), image_provider=FakeImageProvider(b""))
    used = [_topic_key("west_lake_life", topic) for topic in ("ho tay", "ha noi")]
    assert adapter._lane_topic(_topic_request("regular", used), _LANES, "monday") == ("friday", "phong")
    assert adapter._lane_topic(_topic_request("monday", used), _LANES, "monday")[0] == "monday"
    provided = _topic_request("regular", used, topic="chu de rieng")
    assert adapter._lane_topic(provided, _LANES, "monday") == ("monday", "chu de rieng")


def test_day_bound_topics_wait_for_a_matching_day():
    adapter = LegacyGeneratorAdapter(repo_root=REPO_ROOT, generator_fn=FakeTextProvider(), image_provider=FakeImageProvider(b""))
    lanes = {"monday": {"id": "west_lake_life", "topics": ["Chào tuần mới", "ho tay"]}}
    friday = int(datetime(2026, 12, 11, 2, tzinfo=timezone.utc).timestamp() * 1000)

    def request(recent):
        base = _topic_request("regular", recent)
        return DraftRequest(base.project_id, base.slot_id, base.lane, friday, base.facts)

    assert adapter._lane_topic(request([]), lanes, "monday") == ("monday", "ho tay")
    # Nothing else left: a drafted post a person can reject beats an empty slot.
    assert adapter._lane_topic(request(["ho tay"]), lanes, "monday") == ("monday", "Chào tuần mới")


def test_brief_names_the_publish_day_in_hanoi_time():
    from growth_engine.adapters.outbound.legacy.generator_adapter import _publish_day_rule

    late_utc = int(datetime(2026, 12, 10, 20, tzinfo=timezone.utc).timestamp() * 1000)
    assert "Friday 11 December 2026 at 03:00 Hanoi time" in _publish_day_rule(late_utc)


def test_drafts_are_vietnamese_only_and_carry_the_owner_voice():
    text = FakeTextProvider()
    adapter = LegacyGeneratorAdapter(repo_root=REPO_ROOT, generator_fn=text, image_provider=FakeImageProvider(b""))
    try:
        adapter.draft(_topic_request("monday", []))
    finally:
        adapter.close()
    sent, prompt = text.calls[0][:2]
    assert sent.target_language == "vi"
    assert len(sent.voice_exemplars) == 3 and all(sent.voice_exemplars)
    from content_studio.generators.voice_corpus import rotating_voice_exemplars

    root = REPO_ROOT / "data" / "voice_corpus" / "samples"
    usable = {body for key in range(60) for body in rotating_voice_exemplars(str(key), corpus_root=root)}
    assert len(usable) == 7 and not any("công an" in body or "trả giá" in body for body in usable)
    assert "Write the content in Vietnamese." in prompt.final_prompt
    assert "no English sentence" in prompt.final_prompt

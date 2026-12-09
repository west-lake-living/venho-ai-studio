from __future__ import annotations

from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from growth_engine.adapters.outbound.persistence.sqlite.repositories.publish_scheduler import (
    SqlitePublishSchedulerTransaction,
)
from growth_engine.application.dto import FactSnapshot
from growth_engine.application.errors import Conflict
from growth_engine.application.review.approve_group import ApprovalItem
from growth_engine.application.review.create_revision import RevisionDraft
from growth_engine.domain.delivery.fanout import instagram_caption_problems
from growth_engine.domain.kernel.hashing import sha256_hex
from growth_engine.settings import Settings
from tests.growth_engine.integration.sqlite.test_p4_production_preparation import (
    _FakeContentGenerator,
    _FakeFacts,
    _FakeQcEvaluator,
)
from tests.growth_engine.support.fakes import FakeClock, SeqIds
from tests.growth_engine.test_manage_production_channels import _controls, _manifest, channels

SLOT = date(2026, 11, 28)


class _CountingQc(_FakeQcEvaluator):
    def __init__(self) -> None:
        self.calls = 0

    def evaluate(self, variant, caption, facts, policy):
        self.calls += 1
        return super().evaluate(variant, caption, facts, policy)


class _CountingGenerator(_FakeContentGenerator):
    calls = 0

    def draft(self, request):
        type(self).calls += 1
        return super().draft(request)


@pytest.fixture
def prepared(tmp_path):
    """Production group slot with fb_hanoi drafted and both child pages enabled, no fan-out yet."""
    from growth_engine.bootstrap import build_container

    image = tmp_path / "photo.png"
    Image.new("RGB", (1600, 1200), (42, 96, 120)).save(image)  # landscape: IG must pad to 4:5
    clock = FakeClock(int(datetime(2026, 11, 27, 3, tzinfo=timezone.utc).timestamp() * 1000))
    hook = "https://make.example.invalid/mock"
    settings = Settings(
        env="production", db_path=str(tmp_path / "growth.db"), media_root=str(tmp_path / "media"),
        make_webhook_urls={"PAGE_A": hook, "PAGE_B": hook, "IG_VENHO": hook},
        public_base_url="https://growth.example.invalid",
        capability_keys="synthetic:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    )
    container = build_container(settings, clock=clock, ids=SeqIds("fanout"))
    container.migration_service.run(Path(settings.db_path), check=False)
    channels.provision(settings.db_path, _manifest(), now_ms=clock.now_ms())
    _controls(Path(settings.db_path), "LIVE_MANUAL")
    for key in ("fb_hanoi", "fb_venho", "ig_venho"):
        channels.set_enabled(settings.db_path, key, True, now_ms=clock.now_ms())
    _CountingGenerator.calls = 0
    container.generate_package._generator = _CountingGenerator(image)
    container.generate_package._fact_source = _FakeFacts()
    qc = _CountingQc()
    container.evaluate_qc._evaluator = qc
    container.queue_slot_generation.execute(SLOT, channel_key="group")
    jobs = container.content_jobs_worker.process_once(limit=20)
    assert jobs.failed == jobs.unknown == 0
    return container, clock, qc


def _rows(container) -> dict[str, dict]:
    with container.uow_factory().read_only() as tx:
        rows = tx.connection.execute(
            """SELECT c.channel_key, d.id, d.state, d.row_version, d.package_id, d.current_revision_id,
                      d.channel_id, r.payload_hash, r.caption, r.variant_id, v.width, v.height, v.transform_version
               FROM deliveries d JOIN channels c ON c.id=d.channel_id
               JOIN delivery_revisions r ON r.id=d.current_revision_id
               JOIN media_variants v ON v.id=r.variant_id
               WHERE d.active=1"""
        ).fetchall()
    return {row["channel_key"]: dict(row) for row in rows}


def _approve(container, *keys: str, key: str) -> None:
    rows = _rows(container)
    container.approve_group.execute(
        [ApprovalItem(rows[k]["id"], rows[k]["current_revision_id"], rows[k]["payload_hash"], rows[k]["row_version"])
         for k in keys],
        actor="harry", principal="harry", idempotency_key=key,
    )


def _conflict_codes(container, *keys: str, key: str) -> set[str]:
    with pytest.raises(Conflict) as raised:
        _approve(container, *keys, key=key)
    return {item["code"] for item in raised.value.details["conflicts"]}


def _gate(container, channel_key: str) -> bool:
    row = _rows(container)[channel_key]
    with container.uow_factory().read_only() as tx:
        return SqlitePublishSchedulerTransaction(tx, "production")._fanout_parent_allows(
            row["id"], row["channel_id"], row["current_revision_id"]
        )


def _edit(container, channel_key: str, caption: str) -> None:
    row = _rows(container)[channel_key]
    container.evaluate_qc.execute(
        variant_id=row["variant_id"], caption=caption, facts=FactSnapshot({}, sha256_hex(b"{}")),
        project="venho_hotel", subject="outside",
    )
    container.fan_out_posts._create_revision.execute(
        row["id"], expected_row_version=row["row_version"], draft=RevisionDraft(caption=caption), actor="harry",
    )


def _actions(result) -> list[tuple[str, str]]:
    return sorted((action.channel_key, action.action) for action in result.actions)


def test_group_generation_drafts_only_fb_hanoi(prepared):
    container, _clock, _qc = prepared
    assert set(_rows(container)) == {"fb_hanoi"}


def test_fanout_copies_caption_and_image_without_any_ai_call(prepared):
    container, _clock, qc = prepared
    qc_before, drafts_before = qc.calls, _CountingGenerator.calls

    dry = container.fan_out_posts.execute(dry_run=True)
    assert _actions(dry) == [("fb_venho", "CREATE"), ("ig_venho", "CREATE")]
    assert set(_rows(container)) == {"fb_hanoi"}  # dry-run writes nothing

    result = container.fan_out_posts.execute()
    assert not result.failed and len(result.applied) == 2
    rows = _rows(container)
    hanoi, venho, ig = rows["fb_hanoi"], rows["fb_venho"], rows["ig_venho"]
    assert venho["state"] == ig["state"] == "IN_REVIEW"
    assert hanoi["package_id"] == venho["package_id"] == ig["package_id"]
    assert hanoi["caption"] == venho["caption"] == ig["caption"]
    assert venho["variant_id"] == hanoi["variant_id"]
    assert ig["variant_id"] != hanoi["variant_id"]
    assert ig["width"] * 5 == ig["height"] * 4
    assert (qc.calls, _CountingGenerator.calls) == (qc_before, drafts_before)

    again = container.fan_out_posts.execute()
    assert {action.action for action in again.actions} == {"UP_TO_DATE"} and not again.applied
    assert _rows(container) == rows


def test_one_bundle_approval_covers_three_payloads(prepared):
    container, _clock, _qc = prepared
    container.fan_out_posts.execute()

    assert "FANOUT_PARENT_NOT_APPROVED" in _conflict_codes(container, "fb_venho", key="child-only")
    assert "FANOUT_BUNDLE_INCOMPLETE" in _conflict_codes(container, "fb_hanoi", key="parent-only")
    with pytest.raises(Conflict, match="Mở duyệt nhóm"):
        _approve(container, "ig_venho", key="ig-only")
    assert {row["state"] for row in _rows(container).values()} == {"IN_REVIEW"}  # batch is atomic

    _approve(container, "fb_hanoi", "fb_venho", "ig_venho", key="bundle")
    assert {row["state"] for row in _rows(container).values()} == {"APPROVED"}
    assert _gate(container, "fb_venho") and _gate(container, "ig_venho")


def test_editing_fb_hanoi_blocks_and_rederives_children(prepared):
    container, _clock, _qc = prepared
    container.fan_out_posts.execute()
    _approve(container, "fb_hanoi", "fb_venho", "ig_venho", key="bundle")

    _edit(container, "fb_hanoi", "Caption sửa tay sau khi duyệt.")
    # Before the reconcile tick the stale copies stay APPROVED but can never be enqueued.
    assert not _gate(container, "fb_venho") and not _gate(container, "ig_venho")

    result = container.fan_out_posts.execute()
    assert _actions(result) == [("fb_venho", "DERIVE"), ("ig_venho", "DERIVE")] and not result.failed
    rows = _rows(container)
    assert {row["state"] for row in rows.values()} == {"IN_REVIEW"}
    assert {row["caption"] for row in rows.values()} == {"Caption sửa tay sau khi duyệt."}

    _approve(container, "fb_hanoi", "fb_venho", "ig_venho", key="bundle-2")
    assert _gate(container, "fb_venho") and _gate(container, "ig_venho")


def test_revoking_fb_hanoi_revokes_both_children(prepared):
    container, _clock, _qc = prepared
    container.fan_out_posts.execute()
    _approve(container, "fb_hanoi", "fb_venho", "ig_venho", key="bundle")

    container.revoke_approval.execute(_rows(container)["fb_hanoi"]["id"], actor="harry", reason="đổi ý")
    assert not _gate(container, "fb_venho")
    result = container.fan_out_posts.execute()
    assert _actions(result) == [("fb_venho", "REVOKE_CHILD"), ("ig_venho", "REVOKE_CHILD")]
    assert {row["state"] for row in _rows(container).values()} == {"IN_REVIEW"}


def test_slot_approved_before_fanout_gets_children_for_one_batch(prepared):
    container, _clock, _qc = prepared
    _approve(container, "fb_hanoi", key="legacy")  # 11–21/12: approved before fan-out existed

    container.fan_out_posts.execute()
    rows = _rows(container)
    assert rows["fb_hanoi"]["state"] == "APPROVED"
    assert rows["fb_venho"]["state"] == rows["ig_venho"]["state"] == "IN_REVIEW"

    _approve(container, "fb_venho", "ig_venho", key="children")
    assert _gate(container, "fb_venho") and _gate(container, "ig_venho")


def test_hand_edited_child_is_blocked_not_overwritten(prepared):
    container, _clock, _qc = prepared
    container.fan_out_posts.execute()
    _edit(container, "fb_venho", "Chỉ sửa riêng fb_venho.")

    result = container.fan_out_posts.execute()
    assert ("fb_venho", "BLOCKED_CHILD_EDITED") in _actions(result)
    assert _rows(container)["fb_venho"]["caption"] == "Chỉ sửa riêng fb_venho."
    assert "FANOUT_NOT_DERIVED" in _conflict_codes(container, "fb_hanoi", "fb_venho", "ig_venho", key="edited")


def test_instagram_caption_over_limit_is_blocked_and_reported_not_trimmed(prepared):
    container, _clock, _qc = prepared
    caption = "Hồ Tây chiều nay. " + " ".join(f"#tag{i}" for i in range(31))
    _edit(container, "fb_hanoi", caption)

    result = container.fan_out_posts.execute()
    assert _actions(result) == [("fb_venho", "CREATE"), ("ig_venho", "BLOCKED_IG_CAPTION")]
    rows = _rows(container)
    assert "ig_venho" not in rows and rows["fb_venho"]["caption"] == caption
    with container.uow_factory().read_only() as tx:
        incidents = [r[0] for r in tx.connection.execute("SELECT type FROM incidents WHERE state='OPEN'")]
    assert "FANOUT_IG_CAPTION_LIMIT" in incidents


def test_past_slots_are_skipped(prepared):
    container, clock, _qc = prepared
    clock.set(clock.now_ms() + 2 * 24 * 3_600_000)
    assert container.fan_out_posts.execute().actions == ()


@pytest.mark.parametrize(
    ("caption", "expected"),
    [("ok #a #b", ()), ("x" * 2201, ("caption_too_long:2201>2200",)),
     (" ".join(f"#t{i}" for i in range(30)), ())],
)
def test_instagram_caption_limits(caption, expected):
    assert instagram_caption_problems(caption) == expected


def test_withdraw_cancels_future_copies_so_hanoi_can_resume_alone(prepared):
    container, _clock, _qc = prepared
    container.fan_out_posts.execute()
    _approve(container, "fb_hanoi", "fb_venho", "ig_venho", key="bundle")
    path = container.settings.db_path
    for key in ("ig_venho", "fb_venho"):
        channels.set_enabled(path, key, False, now_ms=_clock.now_ms())

    dry = container.fan_out_posts.withdraw()
    assert _actions(dry) == [("fb_venho", "WITHDRAW"), ("ig_venho", "WITHDRAW")]
    assert set(_rows(container)) == {"fb_hanoi", "fb_venho", "ig_venho"}

    done = container.fan_out_posts.withdraw(dry_run=False)
    assert len(done.applied) == 2 and not done.failed
    rows = _rows(container)
    assert set(rows) == {"fb_hanoi"} and rows["fb_hanoi"]["state"] == "APPROVED"
    assert container.fan_out_posts.execute().actions == ()  # channels closed: nothing comes back

    for key in ("fb_venho", "ig_venho"):
        channels.set_enabled(path, key, True, now_ms=_clock.now_ms())
    assert _actions(container.fan_out_posts.execute()) == [("fb_venho", "CREATE"), ("ig_venho", "CREATE")]


def test_child_from_another_package_is_replaced(prepared):
    container, _clock, _qc = prepared
    container.fan_out_posts.execute()
    old_child = _rows(container)["fb_venho"]["id"]
    with container.uow_factory().begin_immediate() as tx:
        # Simulate fb_hanoi switching package: point the child at a cloned package row.
        package = tx.connection.execute("SELECT * FROM content_packages LIMIT 1").fetchone()
        columns = list(package.keys())
        values = [("pkg-other" if c == "id" else package[c]) for c in columns]
        tx.connection.execute("DROP TRIGGER IF EXISTS content_packages_no_duplicate_spec")
        try:
            tx.connection.execute(
                f"INSERT INTO content_packages ({','.join(columns)}) VALUES ({','.join('?' * len(columns))})", values)
        except Exception:
            pytest.skip("content_packages is not clonable in this schema")
        tx.connection.execute("UPDATE deliveries SET package_id='pkg-other' WHERE id=?", (old_child,))

    result = container.fan_out_posts.execute()
    assert ("fb_venho", "REPLACE") in _actions(result) and not result.failed
    rows = _rows(container)
    assert rows["fb_venho"]["id"] != old_child
    assert rows["fb_venho"]["package_id"] == rows["fb_hanoi"]["package_id"]


def test_copy_captions_are_edited_only_through_fb_hanoi(prepared):
    container, _clock, _qc = prepared
    container.fan_out_posts.execute()
    rows = _rows(container)

    for key in ("fb_venho", "ig_venho"):
        review = container.dashboard_api.execute(
            "delivery.review", payload={"delivery_id": rows[key]["id"]}, actor="harry", correlation_id="t",
            if_match=None, idempotency_key=None)
        actions = {a["action"]: a for a in review["allowed_actions"]}
        assert actions["approve"]["enabled"]
        assert actions["replace_image"]["enabled"] and actions["rotate_image"]["enabled"]
        for locked in ("edit_caption", "reject"):
            assert actions[locked] == {"action": locked, "enabled": False, "reason_code": "FANOUT_EDIT_FB_HANOI"}
        for operation, payload in (
            ("delivery.revision.create", {"delivery_id": rows[key]["id"], "caption": "sửa riêng"}),
            ("delivery.reject", {"delivery_id": rows[key]["id"], "revision_id": rows[key]["current_revision_id"],
                                 "reason": "x", "replace_mode": "NEW_TOPIC"}),
        ):
            with pytest.raises(Conflict) as raised:
                container.dashboard_api.execute(operation, payload=payload, actor="harry", correlation_id="t",
                                                if_match=f'"delivery:{rows[key]["id"]}:{rows[key]["row_version"]}"',
                                                idempotency_key="k")
            assert raised.value.details["code"] == "FANOUT_EDIT_FB_HANOI"
    hanoi = container.dashboard_api.execute(
        "delivery.review", payload={"delivery_id": rows["fb_hanoi"]["id"]}, actor="harry", correlation_id="t",
        if_match=None, idempotency_key=None)
    assert {a["action"]: a["enabled"] for a in hanoi["allowed_actions"]}["edit_caption"]
    assert _rows(container) == rows


def _upload(container, name: str, size: tuple[int, int], color: tuple[int, int, int]) -> str:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    buffer.seek(0)
    return container.dashboard_api.execute(
        "asset.upload", payload={"stream": buffer, "filename": f"{name}.jpg", "content_type": "image/jpeg"},
        actor="harry", correlation_id="t", if_match=None, idempotency_key=f"upload-{name}",
    )["asset_id"]


def _choose_image(container, channel_key: str, key: str, **image: str) -> None:
    row = _rows(container)[channel_key]
    result = container.dashboard_api.execute(
        "delivery.revision.create", payload={"delivery_id": row["id"], **image}, actor="harry", correlation_id="t",
        if_match=f'"delivery:{row["id"]}:{row["row_version"]}"', idempotency_key=key,
    )
    if result["job_id"]:
        jobs = container.content_jobs_worker.process_once(limit=10)
        assert jobs.failed == jobs.unknown == 0


def test_each_page_can_publish_its_own_image_and_stays_linked(prepared):
    container, _clock, qc = prepared
    _approve(container, "fb_hanoi", key="legacy")  # 11–21/12: fb_hanoi approved before fan-out
    container.fan_out_posts.execute()
    hanoi_before = _rows(container)["fb_hanoi"]
    qc_before = qc.calls

    _choose_image(container, "fb_venho", "venho-photo", asset_id=_upload(container, "venho", (1200, 1600), (200, 40, 40)))
    venho = _rows(container)["fb_venho"]
    # Instagram picks the Facebook rendition just uploaded; it is rendered to 4:5 on save.
    _choose_image(container, "ig_venho", "ig-photo", variant_id=venho["variant_id"])
    rows = _rows(container)

    assert rows["fb_hanoi"] == hanoi_before  # the source post is untouched
    assert venho["variant_id"] != hanoi_before["variant_id"]
    assert rows["ig_venho"]["variant_id"] not in {venho["variant_id"], hanoi_before["variant_id"]}
    assert rows["ig_venho"]["width"] * 5 == rows["ig_venho"]["height"] * 4
    assert rows["fb_venho"]["caption"] == rows["ig_venho"]["caption"] == hanoi_before["caption"]
    assert qc.calls == qc_before  # uploads never call the AI check

    assert {a.action for a in container.fan_out_posts.execute(dry_run=True).actions} == {"UP_TO_DATE"}
    _approve(container, "fb_venho", "ig_venho", key="children")
    assert _gate(container, "fb_venho") and _gate(container, "ig_venho")


def test_own_image_survives_fb_hanoi_caption_change(prepared):
    container, _clock, _qc = prepared
    container.fan_out_posts.execute()
    _choose_image(container, "fb_venho", "venho-photo", asset_id=_upload(container, "venho", (1600, 1200), (10, 200, 10)))
    own = _rows(container)["fb_venho"]["variant_id"]

    _edit(container, "fb_hanoi", "Caption mới của fb_hanoi.")
    result = container.fan_out_posts.execute()
    assert _actions(result) == [("fb_venho", "DERIVE"), ("ig_venho", "DERIVE")] and not result.failed
    rows = _rows(container)
    assert rows["fb_venho"]["variant_id"] == own  # Harry's choice for this Page is kept
    assert rows["ig_venho"]["variant_id"] != own  # the other Page still follows fb_hanoi
    assert {row["caption"] for row in rows.values()} == {"Caption mới của fb_hanoi."}

    _approve(container, "fb_hanoi", "fb_venho", "ig_venho", key="bundle")
    assert _gate(container, "fb_venho") and _gate(container, "ig_venho")


def test_copy_caption_edit_is_refused_even_with_an_image(prepared):
    container, _clock, _qc = prepared
    container.fan_out_posts.execute()
    row = _rows(container)["fb_venho"]
    asset_id = _upload(container, "venho", (1200, 1600), (1, 2, 3))
    with pytest.raises(Conflict) as raised:
        container.dashboard_api.execute(
            "delivery.revision.create", payload={"delivery_id": row["id"], "asset_id": asset_id, "caption": "riêng"},
            actor="harry", correlation_id="t", if_match=f'"delivery:{row["id"]}:{row["row_version"]}"',
            idempotency_key="caption-and-image",
        )
    assert raised.value.details["code"] == "FANOUT_EDIT_FB_HANOI"
    assert _rows(container)["fb_venho"] == row


def test_unchecked_own_image_falls_back_to_fb_hanoi_without_ai_call(prepared):
    container, _clock, qc = prepared
    container.fan_out_posts.execute()
    _choose_image(container, "fb_venho", "venho-photo", asset_id=_upload(container, "venho", (1600, 1200), (9, 9, 9)))
    # Treat it as a library image: no existing report covers fb_hanoi's next caption.
    container.fan_out_posts._accept_upload = None

    _edit(container, "fb_hanoi", "Caption khác hẳn.")
    calls = qc.calls
    result = container.fan_out_posts.execute()
    assert not result.failed and qc.calls == calls
    rows = _rows(container)
    assert rows["fb_venho"]["variant_id"] == rows["fb_hanoi"]["variant_id"]

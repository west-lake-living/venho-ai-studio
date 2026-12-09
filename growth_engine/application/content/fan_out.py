from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Protocol, Sequence

from growth_engine.application.dto import FactSnapshot
from growth_engine.application.ports.clock import Clock
from growth_engine.application.review.create_revision import RevisionDraft
from growth_engine.domain.delivery.fanout import CHILD_CHANNEL_KEYS, FANOUT_ACTOR, instagram_caption_problems
from growth_engine.domain.media.media_policy import INSTAGRAM_PHOTO_V1, MediaProfile


ACTOR = FANOUT_ACTOR
_EDITABLE = frozenset({"DRAFT", "IN_REVIEW", "APPROVED"})


@dataclass(frozen=True)
class FanOutSource:
    """The fb_hanoi delivery of one future slot, with its current revision."""

    slot_id: str
    local_date: str
    local_time: str
    lane: str
    delivery_id: str
    state: str
    package_id: str
    revision_id: str
    caption: str
    variant_id: str
    asset_id: str
    qc_report_id: str
    approved: bool


@dataclass(frozen=True)
class FanOutChild:
    channel_id: str
    channel_key: str
    platform: str
    enabled: bool
    target_id: str | None
    delivery_id: str | None
    state: str | None
    row_version: int | None
    package_id: str | None
    current_revision_id: str | None
    linked_parent_delivery_id: str | None
    linked_parent_revision_id: str | None
    has_live_work: bool
    current_variant_id: str | None = None
    current_asset_id: str | None = None
    current_asset_uploaded: bool = False
    linked_parent_asset_id: str | None = None

    @property
    def has_own_image(self) -> bool:
        """Harry chose another image for this Page than the fb_hanoi revision it copies."""
        return bool(self.current_asset_id and self.linked_parent_asset_id
                    and self.current_asset_id != self.linked_parent_asset_id)


@dataclass(frozen=True)
class FanOutAction:
    slot_id: str
    local_date: str
    local_time: str
    parent_delivery_id: str
    parent_state: str
    channel_key: str
    action: str
    reason: str = ""
    child_delivery_id: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {key: value for key, value in self.__dict__.items() if value not in (None, "")}


@dataclass(frozen=True)
class FanOutResult:
    actions: tuple[FanOutAction, ...]
    applied: tuple[FanOutAction, ...] = ()
    failed: tuple[tuple[FanOutAction, str], ...] = field(default_factory=tuple)


class FanOutStore(Protocol):
    def list_sources(self, now_ms: int) -> Sequence[FanOutSource]: ...
    def list_children(self, slot_id: str) -> Sequence[FanOutChild]: ...
    def list_orphans(self, now_ms: int) -> Sequence[tuple[FanOutChild, str, str, str, str]]: ...
    def list_withdrawable(self, now_ms: int) -> Sequence[tuple[FanOutChild, str, str, str]]: ...
    def ensure_target(self, slot_id: str, channel_id: str, *, correlation_id: str, now_ms: int) -> str: ...
    def child_row_version(self, delivery_id: str) -> int: ...
    def find_variant(self, asset_id: str, transform_version: str) -> str | None: ...
    def reusable_qc(self, asset_id: str, caption: str, package_id: str) -> tuple[str, str] | None: ...
    def package_facts(self, package_id: str) -> tuple[dict[str, object], str]: ...
    def create_linked_revision(
        self,
        child_delivery_id: str,
        *,
        parent_delivery_id: str,
        parent_revision_id: str,
        caption: str,
        variant_id: str,
        create_revision: Callable[..., object],
        now_ms: int,
    ) -> str: ...
    def supersede_child(self, delivery_id: str, *, reason: str, correlation_id: str, now_ms: int) -> None: ...
    def report_blocked(self, *, channel_id: str, parent_delivery_id: str, kind: str, details: dict[str, object], now_ms: int) -> None: ...


class FanOutPosts:
    """Copy the fb_hanoi post of each future slot to fb_venho and ig_venho without any AI call.

    Children reuse fb_hanoi's package, current revision caption and image: Facebook uses the
    same variant, Instagram renders instagram_photo_v1 from the same original. A child may
    publish only while its revision is linked to fb_hanoi's current, approved revision.
    """

    def __init__(
        self,
        store: FanOutStore,
        *,
        reserve_target: object,
        prepare_variant: object,
        transform_version: Callable[[MediaProfile], str],
        derive_qc: Callable[..., object],
        create_revision: object,
        revoke_approval: object,
        clock: Clock,
        accept_upload: Callable[..., object] | None = None,
    ) -> None:
        self._store = store
        self._reserve_target = reserve_target
        self._prepare_variant = prepare_variant
        self._transform_version = transform_version
        self._derive_qc = derive_qc
        self._create_revision = create_revision
        self._revoke = revoke_approval
        self._clock = clock
        self._accept_upload = accept_upload

    def plan(self, *, include_disabled: bool = False) -> tuple[FanOutAction, ...]:
        now_ms = self._clock.now_ms()
        actions: list[FanOutAction] = []
        for source in self._store.list_sources(now_ms):
            for child in self._store.list_children(source.slot_id):
                if child.channel_key not in CHILD_CHANNEL_KEYS:
                    continue
                if not child.enabled:
                    if include_disabled:
                        actions.append(self._action(source, child, "WOULD_CREATE_WHEN_ENABLED", "channel_disabled"))
                    continue
                actions.append(self._decide(source, child))
        for child, parent_delivery_id, slot_id, local_date, local_time in self._store.list_orphans(now_ms):
            if child.state == "APPROVED" and not child.has_live_work:
                actions.append(FanOutAction(
                    slot_id, local_date, local_time, parent_delivery_id, "NOT_REVIEWABLE",
                    child.channel_key, "REVOKE_CHILD", "parent_not_in_review_or_approved", child.delivery_id,
                ))
        return tuple(actions)

    def execute(self, *, dry_run: bool = False, include_disabled: bool = False) -> FanOutResult:
        actions = self.plan(include_disabled=include_disabled)
        if dry_run:
            return FanOutResult(actions)
        applied: list[FanOutAction] = []
        failed: list[tuple[FanOutAction, str]] = []
        sources = {source.delivery_id: source for source in self._store.list_sources(self._clock.now_ms())}
        logger = logging.getLogger("growth_engine.jobs")
        for action in actions:
            if action.action in {"UP_TO_DATE", "SKIP_LIVE", "WOULD_CREATE_WHEN_ENABLED", "BLOCKED_CHILD_EDITED"}:
                continue
            try:
                self._apply(action, sources.get(action.parent_delivery_id))
            except Exception as error:  # one slot never blocks the others
                failed.append((action, type(error).__name__))
                logger.error("fan-out failed: slot=%s channel=%s action=%s error_type=%s",
                             action.local_date, action.channel_key, action.action, type(error).__name__)
                continue
            applied.append(action)
            logger.info("fan-out slot=%s channel=%s action=%s", action.local_date, action.channel_key, action.action)
        return FanOutResult(actions, tuple(applied), tuple(failed))

    def withdraw(self, *, dry_run: bool = True) -> FanOutResult:
        """Rollback for closing fb_venho/ig_venho: supersede every future fan-out copy not yet handed to Make.

        SUPERSEDED frees the target; without this the slot keeps three active deliveries and the fb_hanoi-only gate refuses
        to resume. QUEUED/EXECUTING copies are reported, never touched.
        """
        actions: list[FanOutAction] = []
        for child, slot_id, local_date, local_time in self._store.list_withdrawable(self._clock.now_ms()):
            live = child.has_live_work or child.state not in _EDITABLE
            actions.append(FanOutAction(
                slot_id, local_date, local_time, child.linked_parent_delivery_id or "", "",
                child.channel_key, "SKIP_LIVE" if live else "WITHDRAW",
                f"child_state:{child.state}" if live else "", child.delivery_id,
            ))
        if dry_run:
            return FanOutResult(tuple(actions))
        applied: list[FanOutAction] = []
        failed: list[tuple[FanOutAction, str]] = []
        for action in actions:
            if action.action != "WITHDRAW":
                continue
            try:
                self._store.supersede_child(action.child_delivery_id, reason="fan-out channel closed (rollback)",
                                            correlation_id=f"fanout-withdraw:{action.child_delivery_id}",
                                            now_ms=self._clock.now_ms())
            except Exception as error:
                failed.append((action, type(error).__name__))
                continue
            applied.append(action)
        return FanOutResult(tuple(actions), tuple(applied), tuple(failed))

    def _decide(self, source: FanOutSource, child: FanOutChild) -> FanOutAction:
        if child.platform == "instagram" and (problems := instagram_caption_problems(source.caption)):
            return self._action(source, child, "BLOCKED_IG_CAPTION", ",".join(problems))
        if child.delivery_id is None:
            return self._action(source, child, "CREATE")
        if child.has_live_work or child.state not in _EDITABLE:
            return self._action(source, child, "SKIP_LIVE", f"child_state:{child.state}")
        if child.package_id != source.package_id:
            return self._action(source, child, "REPLACE", "child_from_another_package")
        if child.current_revision_id is None:
            return self._action(source, child, "DERIVE", "child_has_no_revision")
        if child.linked_parent_revision_id is None:
            return self._action(source, child, "BLOCKED_CHILD_EDITED", "child_revision_not_derived")
        if child.linked_parent_revision_id != source.revision_id:
            return self._action(source, child, "DERIVE", "parent_revision_changed")
        if child.state == "APPROVED" and not source.approved:
            return self._action(source, child, "REVOKE_CHILD", "parent_approval_revoked")
        return self._action(source, child, "UP_TO_DATE")

    def _apply(self, action: FanOutAction, source: FanOutSource | None) -> None:
        now_ms = self._clock.now_ms()
        correlation_id = f"fanout:{action.parent_delivery_id}:{action.channel_key}"
        if action.action == "REVOKE_CHILD":
            self._revoke.execute(action.child_delivery_id, actor=ACTOR,
                                 reason=f"fb_hanoi changed: {action.reason}", correlation_id=correlation_id)
            return
        if source is None:
            raise RuntimeError("fan-out source changed during the run")
        child = next(item for item in self._store.list_children(source.slot_id)
                     if item.channel_key == action.channel_key)
        if action.action == "BLOCKED_IG_CAPTION":
            if child.delivery_id and child.state == "APPROVED" and not child.has_live_work:
                self._revoke.execute(child.delivery_id, actor=ACTOR,
                                     reason="Instagram caption limit", correlation_id=correlation_id)
            self._store.report_blocked(
                channel_id=child.channel_id, parent_delivery_id=source.delivery_id, kind="FANOUT_IG_CAPTION_LIMIT",
                details={"problems": action.reason, "slot": f"{source.local_date} {source.local_time}"}, now_ms=now_ms,
            )
            return
        if action.action == "REPLACE":
            self._store.supersede_child(child.delivery_id, reason="fb_hanoi now uses another package",
                                        correlation_id=correlation_id, now_ms=now_ms)
            child = next(item for item in self._store.list_children(source.slot_id)
                         if item.channel_key == action.channel_key)
        delivery_id = child.delivery_id if child.state in _EDITABLE and child.delivery_id else None
        if delivery_id is None:
            target_id = child.target_id or self._store.ensure_target(
                source.slot_id, child.channel_id, correlation_id=correlation_id, now_ms=now_ms
            )
            delivery_id = self._reserve_target.execute(
                target_id, package_id=source.package_id, lane=source.lane, correlation_id=correlation_id
            ).id
        # A Page keeps the image Harry chose for it; only the caption follows fb_hanoi.
        variant_id = self._own_image_variant(child, source) if action.action == "DERIVE" else None
        if variant_id is None:
            variant_id = self._source_image_variant(child, source)
        self._store.create_linked_revision(
            delivery_id,
            parent_delivery_id=source.delivery_id,
            parent_revision_id=source.revision_id,
            caption=source.caption,
            variant_id=variant_id,
            create_revision=lambda tx, expected: self._create_revision.execute(
                delivery_id, expected_row_version=expected,
                draft=RevisionDraft(caption=source.caption, variant_id=variant_id),
                actor=ACTOR, transaction=tx,
            ),
            now_ms=now_ms,
        )

    def _source_image_variant(self, child: FanOutChild, source: FanOutSource) -> str:
        if child.platform != "instagram":
            return source.variant_id
        version = self._transform_version(INSTAGRAM_PHOTO_V1)
        variant_id = self._store.find_variant(source.asset_id, version) or self._prepare_variant.execute(
            source.asset_id, INSTAGRAM_PHOTO_V1, version
        ).id
        self._derive_qc(source_report_id=source.qc_report_id, variant_id=variant_id)
        return variant_id

    def _own_image_variant(self, child: FanOutChild, source: FanOutSource) -> str | None:
        """The Page's own image, checked against fb_hanoi's new caption without any AI call.

        Uploads skip the AI check as on every Page. Another image keeps its place only when an
        existing report of the same original covers the new caption; otherwise the copy falls
        back to fb_hanoi's image and Harry chooses again while re-approving.
        """
        if not child.has_own_image or child.current_variant_id is None or child.current_asset_id is None:
            return None
        variant_id = child.current_variant_id
        if child.current_asset_uploaded and self._accept_upload is not None:
            facts, facts_hash = self._store.package_facts(source.package_id)
            self._accept_upload(variant_id=variant_id, caption=source.caption,
                                facts=FactSnapshot(facts, facts_hash), actor=ACTOR)
            return variant_id
        reusable = self._store.reusable_qc(child.current_asset_id, source.caption, source.package_id)
        if reusable is None:
            logging.getLogger("growth_engine.jobs").warning(
                "fan-out own image dropped: slot=%s channel=%s reason=no_qc_for_new_caption",
                source.local_date, child.channel_key,
            )
            return None
        report_id, report_variant_id = reusable
        if report_variant_id != variant_id:
            self._derive_qc(source_report_id=report_id, variant_id=variant_id)
        return variant_id

    @staticmethod
    def _action(source: FanOutSource, child: FanOutChild, action: str, reason: str = "") -> FanOutAction:
        return FanOutAction(
            source.slot_id, source.local_date, source.local_time, source.delivery_id, source.state,
            child.channel_key, action, reason, child.delivery_id,
        )

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Protocol

from growth_engine.application.errors import Conflict, NotFound, PreconditionFailed
from growth_engine.application.ports.clock import Clock, IdGenerator
from growth_engine.application.review.create_revision import CreateRevision, RevisionDraft
from growth_engine.domain.delivery.revision import normalize_caption
from growth_engine.domain.delivery.states import DeliveryState
from growth_engine.domain.kernel.errors import DomainError, ErrorCode

EDITABLE_STATES = frozenset({DeliveryState.IN_REVIEW, DeliveryState.APPROVED})


@dataclass(frozen=True)
class RevisionRequestContext:
    state: DeliveryState
    row_version: int
    caption: str
    variant_id: str
    asset_id: str
    fact_snapshot_hash: str
    deadline_at_ms: int
    option_asset_ids: frozenset[str]


@dataclass(frozen=True)
class RevisionImage:
    asset_id: str
    variant_id: str | None
    uploaded: bool


class RevisionRequestStore(Protocol):
    def load_revision_request(self, delivery_id: str) -> RevisionRequestContext | None: ...
    def resolve_image(
        self, delivery_id: str, *, variant_id: str | None, asset_id: str | None
    ) -> RevisionImage | None: ...
    def has_qc_report(self, variant_id: str, caption_hash: str, fact_snapshot_hash: str) -> bool: ...
    def enqueue_revision(
        self,
        *,
        job_id: str,
        business_key: str,
        delivery_id: str,
        payload: dict[str, object],
        created_at_ms: int,
    ) -> str: ...


@dataclass(frozen=True)
class RequestRevisionResult:
    delivery_id: str
    state: str
    row_version: int
    revision_id: str | None = None
    payload_hash: str | None = None
    job_id: str | None = None


class RequestRevision:
    """Save an edit now when its image/caption pair is already checked; otherwise queue the check.

    The paid image check runs in the jobs worker, the only process holding provider keys.
    """

    def __init__(
        self, store: RevisionRequestStore, create_revision: CreateRevision, clock: Clock, ids: IdGenerator
    ) -> None:
        self._store = store
        self._create_revision = create_revision
        self._clock = clock
        self._ids = ids

    def execute(
        self,
        delivery_id: str,
        *,
        expected_row_version: int,
        caption: str | None,
        variant_id: str | None,
        asset_id: str | None,
        actor: str,
        idempotency_key: str,
        caption_locked: bool = False,
    ) -> RequestRevisionResult:
        if variant_id is not None and asset_id is not None:
            raise ValueError("chỉ chọn một trong variant_id hoặc asset_id")
        context = self._store.load_revision_request(delivery_id)
        if context is None:
            raise NotFound("Không tìm thấy bài cần chỉnh sửa.")
        if context.row_version != expected_row_version:
            raise PreconditionFailed("Bài đã thay đổi; hãy mở lại bản xem trước.")
        if context.state not in EDITABLE_STATES:
            raise Conflict("Chỉ sửa được bài đang chờ duyệt hoặc đã duyệt chờ giờ đăng.")
        if self._clock.now_ms() >= context.deadline_at_ms:
            raise DomainError(ErrorCode.DEADLINE_PASSED, "Bài đã quá giờ đăng.")

        target_caption = normalize_caption(caption) if caption is not None else context.caption
        if caption_locked and target_caption != context.caption:
            raise Conflict(
                "Bản này chép từ bài fb_hanoi; hãy sửa nội dung ở bài fb_hanoi.",
                {"code": "FANOUT_EDIT_FB_HANOI", "delivery_id": delivery_id},
            )
        if not target_caption.strip():
            raise ValueError("Nội dung không được để trống.")
        target = RevisionImage(context.asset_id, context.variant_id, False)
        if variant_id is not None or asset_id is not None:
            found = self._store.resolve_image(delivery_id, variant_id=variant_id, asset_id=asset_id)
            if found is None:
                raise NotFound("Không tìm thấy ảnh đã chọn.")
            if not (
                found.uploaded or found.asset_id == context.asset_id or found.asset_id in context.option_asset_ids
            ):
                raise Conflict("Ảnh này không thuộc bài đang sửa.")
            target = found
        if target_caption == context.caption and target.asset_id == context.asset_id:
            raise Conflict("Chưa có thay đổi nào để lưu.")

        caption_hash = hashlib.sha256(target_caption.encode("utf-8")).hexdigest()
        if target.variant_id is not None and self._store.has_qc_report(
            target.variant_id, caption_hash, context.fact_snapshot_hash
        ):
            result = self._create_revision.execute(
                delivery_id,
                expected_row_version=expected_row_version,
                draft=RevisionDraft(caption=target_caption, variant_id=target.variant_id),
                actor=actor,
            )
            return RequestRevisionResult(
                delivery_id=delivery_id,
                state=result.delivery_state.value,
                row_version=result.row_version,
                revision_id=str(result.revision.payload["revision_id"]),
                payload_hash=result.revision.payload_hash,
            )

        job_id = self._store.enqueue_revision(
            job_id=self._ids.new_id(),
            business_key=f"revise-revision:{delivery_id}:{idempotency_key}",
            delivery_id=delivery_id,
            payload={
                "delivery_id": delivery_id,
                "expected_row_version": expected_row_version,
                "caption": target_caption,
                "asset_id": target.asset_id,
                "actor": actor,
            },
            created_at_ms=self._clock.now_ms(),
        )
        return RequestRevisionResult(
            delivery_id=delivery_id,
            state=context.state.value,
            row_version=context.row_version,
            job_id=job_id,
        )

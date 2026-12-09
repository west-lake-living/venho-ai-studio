from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping

from growth_engine.domain.delivery.delivery import Delivery
from growth_engine.domain.delivery.states import DeliveryEvent, DeliveryState
from growth_engine.domain.delivery.transitions import guard_is_satisfied
from growth_engine.domain.kernel.errors import ErrorCode


@dataclass(frozen=True)
class ActionView:
    action: str
    enabled: bool
    reason_code: str | None = None


_CONFLICT = ErrorCode.STATE_CONFLICT.value


FANOUT_EDIT_FB_HANOI = "FANOUT_EDIT_FB_HANOI"
# A copy's caption follows fb_hanoi (editing it alone would block it for good); each Page may
# still publish its own image, which keeps the link to fb_hanoi's revision. Rejecting or
# cancelling is done on fb_hanoi too: a cancelled copy would never take the replacement post.
_FANOUT_LOCKED = frozenset({"edit_caption", "reject", "cancel"})


def allowed_actions(
    delivery: Delivery,
    ctx: Mapping[str, object] | None = None,
) -> list[ActionView]:
    context = ctx or {}
    views = _allowed_actions(delivery, context)
    if context.get("fanout_child"):
        return [ActionView(v.action, False, FANOUT_EDIT_FB_HANOI) if v.action in _FANOUT_LOCKED else v for v in views]
    return views


def _allowed_actions(delivery: Delivery, context: Mapping[str, object]) -> list[ActionView]:
    state = delivery.state
    if state is DeliveryState.DRAFT:
        return [_action("cancel", _can_cancel(state, context))]
    if state is DeliveryState.IN_REVIEW:
        return [
            _action("approve", guard_is_satisfied(state, DeliveryEvent.APPROVE, context)),
            _action("edit_caption", True),
            _action("replace_image", True),
            _action("rotate_image", True),
            _action("reject", guard_is_satisfied(state, DeliveryEvent.REJECT, context)),
            _action("cancel", _can_cancel(state, context)),
        ]
    if state is DeliveryState.APPROVED:
        editable = guard_is_satisfied(state, DeliveryEvent.CREATE_REVISION, context)
        return [
            _action("revoke", guard_is_satisfied(state, DeliveryEvent.REVOKE, context)),
            _action("edit_caption", editable),
            _action("replace_image", editable),
            _action("cancel", _can_cancel(state, context)),
        ]
    if state is DeliveryState.QUEUED:
        can_change = guard_is_satisfied(state, DeliveryEvent.REVOKE, context)
        return [
            _action("revoke", can_change),
            _action("cancel", can_change and _can_cancel(state, context)),
        ]
    if state in {DeliveryState.EXECUTING, DeliveryState.REPORTED_PUBLISHED}:
        return [_action("open_post", _has_permalink(delivery, context))] if _has_permalink(delivery, context) else []
    if state is DeliveryState.UNKNOWN:
        return [ActionView("reconcile", True)]
    if state is DeliveryState.BLOCKED:
        return [
            ActionView("view_reason", True),
            _action("safe_retry", guard_is_satisfied(state, DeliveryEvent.SAFE_RETRY, context)),
            _action("mark_failed", guard_is_satisfied(state, DeliveryEvent.MARK_FAILED_FINAL, context)),
            _action("cancel", _can_cancel(state, context)),
        ]
    if state is DeliveryState.PUBLISHED and _has_permalink(delivery, context):
        return [ActionView("open_post", True)]
    return []


def _can_cancel(state: DeliveryState, context: Mapping[str, object]) -> bool:
    # The reason is typed when the button is pressed and checked again then; offering the button
    # must not depend on it, or "Từ chối bài" never appears.
    return guard_is_satisfied(state, DeliveryEvent.CANCEL, {**context, "reason": context.get("reason") or "pending"})


def _action(action: str, enabled: bool) -> ActionView:
    return ActionView(action, enabled, None if enabled else _CONFLICT)


def _has_permalink(delivery: Delivery, context: Mapping[str, object]) -> bool:
    value = context.get("permalink", delivery.permalink)
    return isinstance(value, str) and bool(value.strip())

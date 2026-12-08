from __future__ import annotations

from typing import Any, Mapping

from growth_engine.adapters.outbound.meta.platform_reader import PlatformPostResult, PlatformReader
from growth_engine.domain.channels.channel import ChannelConfig


# Read-back fields per platform, from the GET probes in meta_probe_candidates.yaml (05/11/2026).
# Production channel_configs only name the token; the reader supplies how to read a post.
READ_PROFILES: Mapping[str, Mapping[str, object]] = {
    "facebook": {
        "post_collection_edge": "posts",
        "post_fields": ["id", "from", "message", "full_picture", "created_time"],
        "post_id_path": "id",
        "owner_page_id_path": "from.id",
        "caption_path": "message",
        "created_time_path": "created_time",
        "media_path": "full_picture",
    },
    "instagram": {
        "post_collection_edge": "media",
        "post_fields": ["id", "owner", "caption", "timestamp", "media_url"],
        "platform_post_id_path": "id",
        "owner_account_id_path": "owner.id",
        "caption_path": "caption",
        "created_time_path": "timestamp",
        "media_path": "media_url",
    },
}
_TOKEN_PREFIX = "GE_META_READ_TOKEN_"


class MetaPublicationReader:
    """Pick the channel's read token and platform read profile, then read one post (GET only)."""

    def __init__(self, tokens: Mapping[str, str], *, transport: Any = None) -> None:
        self._tokens = dict(tokens)
        self._transport = transport

    def read_post(
        self,
        *,
        channel_config: ChannelConfig,
        remote_page_id: str,
        platform_post_id: str,
        expected_caption: str,
    ) -> PlatformPostResult:
        capability = dict(channel_config.capability)
        profile = READ_PROFILES.get(str(capability.get("platform", "")))
        if profile is None:
            raise ValueError("channel platform has no Meta read profile")
        token_ref = capability.get("meta_read_token_ref")
        if not isinstance(token_ref, str) or not token_ref.startswith(_TOKEN_PREFIX):
            raise ValueError("channel capability does not name a Meta read token")
        token = self._tokens.get(token_ref.removeprefix(_TOKEN_PREFIX), "").strip()
        if not token:
            # Missing token is a permission problem, not a missing post: never mark the delivery UNKNOWN.
            return PlatformPostResult("UNAVAILABLE", "UNKNOWN", error_kind="PERMISSION")
        config = ChannelConfig(
            id=channel_config.id,
            channel_id=channel_config.channel_id,
            version=channel_config.version,
            make_route_ref=channel_config.make_route_ref,
            graph_api_version=channel_config.graph_api_version,
            capability={**profile, **capability},
            caption_profile=channel_config.caption_profile,
        )
        return PlatformReader(access_token=token, transport=self._transport).read_post(
            channel_config=config,
            remote_page_id=remote_page_id,
            platform_post_id=platform_post_id,
            expected_caption=expected_caption,
        )

from __future__ import annotations

import re

# fb_hanoi is the reviewed source; the other two production channels publish the same post
# (decision 11/11/2026: every FB slot goes to both Pages, Instagram follows from 09/12/2026).
SOURCE_CHANNEL_KEY = "fb_hanoi"
CHILD_CHANNEL_KEYS = ("fb_venho", "ig_venho")
# Revisions written by the fan-out job carry their own link; every other writer inherits one.
FANOUT_ACTOR = "growth-engine-fanout"

# Only the production Pages follow fb_hanoi; test channels keep their own posts.
FANOUT_ENVIRONMENTS = frozenset({"production"})

INSTAGRAM_CAPTION_MAX_CHARS = 2_200
INSTAGRAM_MAX_HASHTAGS = 30
_HASHTAG = re.compile(r"(?<![\w#&])#\w+", re.UNICODE)


def instagram_caption_problems(caption: str) -> tuple[str, ...]:
    """Instagram rejects these captions; report them instead of trimming the reviewed text."""
    problems: list[str] = []
    if len(caption) > INSTAGRAM_CAPTION_MAX_CHARS:
        problems.append(f"caption_too_long:{len(caption)}>{INSTAGRAM_CAPTION_MAX_CHARS}")
    hashtags = len(_HASHTAG.findall(caption))
    if hashtags > INSTAGRAM_MAX_HASHTAGS:
        problems.append(f"too_many_hashtags:{hashtags}>{INSTAGRAM_MAX_HASHTAGS}")
    return tuple(problems)


def applies(environment: str) -> bool:
    return environment in FANOUT_ENVIRONMENTS


def is_fanout_child(channel_key: str, environment: str) -> bool:
    return channel_key in CHILD_CHANNEL_KEYS and applies(environment)

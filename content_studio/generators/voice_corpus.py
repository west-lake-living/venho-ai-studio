from __future__ import annotations

import hashlib
from pathlib import Path

import yaml

# Service, story and practical notes hold guest incidents and pricing; keep them out of public drafts.
_PUBLIC_VOICE_ANGLES = frozenset({"observation", "context", "guide"})


def _read_sample(path: Path) -> tuple[str | None, str]:
    text = path.read_text(encoding="utf-8").strip()
    angle_type = None
    if text.startswith("---\n") and "\n---" in text[4:]:
        _, raw, body = text.split("---", 2)
        metadata = yaml.safe_load(raw) or {}
        angle_type = str(metadata.get("angle_type")) if metadata.get("angle_type") else None
        text = body.strip()
    return angle_type, text


def load_voice_exemplars(
    *,
    corpus_root: Path = Path("data/voice_corpus/samples"),
    angle_type: str | None = None,
    limit: int = 3,
) -> list[str]:
    """Load a small few-shot set; an empty operator corpus is valid."""
    if not corpus_root.exists():
        return []
    typed: list[str] = []
    untyped: list[str] = []
    for path in sorted(corpus_root.glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        sample_angle, body = _read_sample(path)
        if not body:
            continue
        if angle_type and sample_angle == angle_type:
            typed.append(body)
        elif not sample_angle:
            untyped.append(body)
    return (typed + untyped)[:limit]


def rotating_voice_exemplars(key: str, *, corpus_root: Path, limit: int = 3) -> list[str]:
    """Pick a stable, rotating few-shot set for callers that have no angle_type."""
    if not corpus_root.exists():
        return []
    samples = [_read_sample(path) for path in sorted(corpus_root.glob("*.md"))]
    bodies = [body for angle, body in samples if body and angle in _PUBLIC_VOICE_ANGLES]
    if not bodies:
        return []
    start = int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big") % len(bodies)
    return [bodies[(start + offset) % len(bodies)] for offset in range(min(limit, len(bodies)))]

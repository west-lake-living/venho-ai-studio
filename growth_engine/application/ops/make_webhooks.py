from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

_HEX64 = frozenset("0123456789abcdef")


def webhook_fingerprint(url: str) -> str:
    return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()


def _is_fingerprint(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX64


@dataclass(frozen=True)
class WebhookFingerprints:
    """sha256 of the approved production webhook and of known test webhooks; never the URLs."""

    production: str
    test: frozenset[str]

    @classmethod
    def load(cls, path: Path) -> "WebhookFingerprints":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            production = data.get("production_sha256", "")
            test = frozenset(value for value in data.get("test_sha256", ()) if _is_fingerprint(value))
        except (OSError, ValueError, AttributeError, TypeError):
            return cls("", frozenset())
        return cls(production if _is_fingerprint(production) else "", test)

    def problems(self, urls: Mapping[str, str]) -> tuple[str, ...]:
        """Reasons the production routes are unsafe; empty when every route is the approved webhook."""
        found: set[str] = set()
        if not self.production:
            found.add("production_webhook_fingerprint_not_configured")
        if self.production in self.test:
            found.add("production_webhook_fingerprint_is_a_test_webhook")
        if not urls:
            found.add("production_make_route_ref_missing")
        for url in urls.values():
            fingerprint = webhook_fingerprint(url)
            if fingerprint in self.test:
                found.add("production_route_uses_test_webhook")
            elif self.production and fingerprint != self.production:
                found.add("production_route_not_approved_webhook")
        return tuple(sorted(found))

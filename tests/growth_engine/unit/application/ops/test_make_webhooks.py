from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from growth_engine.application.ops.make_webhooks import WebhookFingerprints, webhook_fingerprint
from growth_engine.bootstrap import DoctorService

PROD = "https://hook.us2.make.com/productionhookid"
TEST = "https://hook.us2.make.com/testhookid"
REPO_CONFIG = Path(__file__).resolve().parents[5] / "config/projects/venho_hotel/growth_engine/make_webhooks.json"


def _routes(url: str) -> dict[str, str]:
    return {"PAGE_A": url, "PAGE_B": url, "IG_VENHO": url}


def _write(path: Path, production: str, test: list[str]) -> Path:
    path.write_text(json.dumps({"production_sha256": production, "test_sha256": test}), encoding="utf-8")
    return path


def test_routes_must_use_the_approved_production_webhook(tmp_path):
    prints = WebhookFingerprints.load(_write(tmp_path / "f.json", webhook_fingerprint(PROD), [webhook_fingerprint(TEST)]))
    assert prints.problems(_routes(PROD)) == ()
    assert prints.problems(_routes(f"  {PROD}\n")) == ()
    assert prints.problems(_routes(TEST)) == ("production_route_uses_test_webhook",)
    assert prints.problems({**_routes(PROD), "PAGE_B": PROD + "x"}) == ("production_route_not_approved_webhook",)
    assert prints.problems({}) == ("production_make_route_ref_missing",)


def test_missing_or_unsafe_fingerprints_fail_closed(tmp_path):
    assert WebhookFingerprints.load(tmp_path / "absent.json").problems(_routes(PROD)) == (
        "production_webhook_fingerprint_not_configured",
    )
    bad = WebhookFingerprints.load(_write(tmp_path / "bad.json", "not-a-hash", []))
    assert "production_webhook_fingerprint_not_configured" in bad.problems(_routes(PROD))
    same = webhook_fingerprint(TEST)
    assert "production_webhook_fingerprint_is_a_test_webhook" in WebhookFingerprints.load(
        _write(tmp_path / "same.json", same, [same])
    ).problems(_routes(TEST))


def test_repository_config_holds_hashes_only():
    data = json.loads(REPO_CONFIG.read_text(encoding="utf-8"))
    assert "make.com" not in REPO_CONFIG.read_text(encoding="utf-8")
    assert data["test_sha256"] and all(len(value) == 64 for value in data["test_sha256"])


def test_doctor_names_the_problem_without_the_url(tmp_path):
    folder = tmp_path / "config/projects/venho_hotel/growth_engine"
    folder.mkdir(parents=True)
    _write(folder / "make_webhooks.json", webhook_fingerprint(PROD), [webhook_fingerprint(TEST)])
    doctor = DoctorService(
        SimpleNamespace(make_webhook_urls=_routes(TEST)),
        connect=None, migration_runner=None, sqlite_version_check=None, sqlite_version_error=Exception,
        repo_root=tmp_path,
    )
    check = doctor._make_webhook_check()
    assert check.status == "FAIL" and "production_route_uses_test_webhook" in check.detail
    assert TEST not in check.detail and "testhookid" not in check.detail
    doctor.settings = SimpleNamespace(make_webhook_urls=_routes(PROD))
    assert doctor._make_webhook_check().status == "PASS"

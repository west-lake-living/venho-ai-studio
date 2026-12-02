#!/usr/bin/env python3
"""Point every production Make route at the production webhook, or send a harmless probe.

  set-production-make-webhook.py set     # paste the URL (hidden), write 3 lines, restart services
  set-production-make-webhook.py probe   # POST {"probe":"wiring-check"} to the configured URL

Never prints a URL: only its last 4 characters and its sha256 (for make_webhooks.json).
"""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SECRETS = Path.home() / "venho/secrets"
PROD_ENV = SECRETS / "growth-engine.env"
TEST_ENV = SECRETS / "growth-engine-test.env"
LEGACY_ENV = SECRETS / "growth.env"
ROUTES = ("GE_MAKE_WEBHOOK_URL_PAGE_A", "GE_MAKE_WEBHOOK_URL_PAGE_B", "GE_MAKE_WEBHOOK_URL_IG_VENHO")
SERVICES = ("growth-engine-api", "growth-engine-worker@jobs", "growth-engine-worker@publish")
SHAPE = re.compile(r"https://hook\.us2\.make\.com/[A-Za-z0-9]+")
LINE = re.compile(r"\s*(?:export\s+)?([A-Z0-9_]+)=(.*)")


def fail(message: str) -> None:
    print(f"STOP: {message}", file=sys.stderr)
    sys.exit(1)


def sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def values(path: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            match = LINE.fullmatch(line)
            if match:
                found[match.group(1)] = match.group(2).strip().strip("\"'")
    return found


def outside_publish_window() -> None:
    clock = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%H:%M")
    if "08:30" <= clock <= "09:30":
        fail("08:30-09:30 ICT is the publish window; run this later")


def set_webhook() -> None:
    outside_publish_window()
    if not sys.stdin.isatty():
        fail("run this in an interactive terminal (ssh -t)")
    url = getpass.getpass("Paste the production webhook URL (Make > Webhooks > Growth Agent FB IG > Copy): ").strip()
    if not SHAPE.fullmatch(url):
        fail("the value is not https://hook.us2.make.com/<id>")
    test_hashes = {sha(v) for k, v in values(TEST_ENV).items() if "WEBHOOK" in k}
    if sha(url) in test_hashes:
        fail("this is the TEST webhook (venho-growth-test); copy the production one")
    legacy = values(LEGACY_ENV).get("MAKE_GROWTH_WEBHOOK_URL", "")
    print(f"URL ends with: …{url[-4:]}  (compare with Make before continuing)")
    print(f"sha256: {sha(url)}")
    print(f"same as legacy MAKE_GROWTH_WEBHOOK_URL: {'yes' if legacy and sha(legacy) == sha(url) else 'no'}")
    if input("Type YES if the last 4 characters match Make: ").strip() != "YES":
        fail("not confirmed; nothing changed")

    lines = PROD_ENV.read_text(encoding="utf-8").splitlines(keepends=True)
    seen: set[str] = set()
    for index, line in enumerate(lines):
        match = LINE.fullmatch(line.rstrip("\n"))
        if match and match.group(1) in ROUTES:
            if match.group(1) in seen:
                fail(f"{match.group(1)} appears twice; fix the file by hand")
            seen.add(match.group(1))
            lines[index] = f"{match.group(1)}={url}\n"
    if seen != set(ROUTES):
        fail("the env file does not have exactly the three route lines; nothing changed")

    backup = PROD_ENV.with_name(f"{PROD_ENV.name}.bak-webhook-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
    shutil.copy2(PROD_ENV, backup)
    os.chmod(backup, 0o600)
    handle, temporary = tempfile.mkstemp(dir=PROD_ENV.parent, prefix=".growth-engine.env.")
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.writelines(lines)
    os.chmod(temporary, 0o600)
    os.replace(temporary, PROD_ENV)
    check = values(PROD_ENV)
    if any(sha(check[route]) != sha(url) for route in ROUTES):
        fail(f"verification failed; restore {backup.name}")
    print(f"Wrote 3 lines; backup {backup.name} (mode 600).")
    subprocess.run(["systemctl", "--user", "restart", *SERVICES], check=True)
    states = subprocess.run(["systemctl", "--user", "is-active", *SERVICES], capture_output=True, text=True).stdout.split()
    print("services:", dict(zip(SERVICES, states)))


def probe() -> None:
    outside_publish_window()
    configured = values(PROD_ENV)
    urls = {configured.get(route, "") for route in ROUTES}
    if len(urls) != 1 or not SHAPE.fullmatch(next(iter(urls))):
        fail("the three routes are missing or not one webhook")
    url = urls.pop()
    if sha(url) in {sha(v) for k, v in values(TEST_ENV).items() if "WEBHOOK" in k}:
        fail("production still points at the TEST webhook")
    request = urllib.request.Request(
        url, data=json.dumps({"probe": "wiring-check"}).encode(), method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        body = response.read(200).decode("utf-8", "replace").strip()
        print(f"probe to …{url[-4:]}: HTTP {response.status} {body!r}")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    if command == "set":
        set_webhook()
    elif command == "probe":
        probe()
    else:
        fail("usage: set-production-make-webhook.py set|probe")

from __future__ import annotations

import os
import logging
import random
import sqlite3
import sys
import subprocess
import tempfile
import time
from collections import Counter
from datetime import datetime
from uuid import uuid4
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

class _SystemClock:
    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000


class _UuidIds:
    def new_id(self) -> str:
        return str(uuid4())


class _NoVerifiedMakeErrorClasses:
    def retryable_for(self, error_class: str) -> bool | None:
        return None


def _legacy_image_library_paths(settings: Any, repo_root: Path, project_config: Path) -> tuple[Path, Path]:
    production = str(getattr(settings, "env", "")).lower() == "production"
    default_config = (
        Path.home() / "venho" / "config" / "growth-engine-image-library.yaml"
        if production
        else project_config / "image_library.yaml"
    )
    default_root = (
        Path.home() / "venho" / "growth-runtime" / "venho-ai-studio" / "assets" / "raw"
        if production
        else repo_root / "assets" / "raw"
    )
    config_path = str(getattr(settings, "image_library_config", "") or "").strip()
    assets_root = str(getattr(settings, "legacy_assets_root", "") or "").strip()
    return (
        Path(config_path).expanduser() if config_path else default_config,
        Path(assets_root).expanduser() if assets_root else default_root,
    )


def _legacy_reference_subjects(repo_root: Path) -> dict[str, str]:
    yaml = import_module("yaml")
    growth_dir = repo_root / "config" / "projects" / "venho_hotel" / "growth"
    scenarios = yaml.safe_load((growth_dir / "scenario_registry.yaml").read_text(encoding="utf-8")) or {}
    catalog = yaml.safe_load((growth_dir / "reference_assets.yaml").read_text(encoding="utf-8")) or {}
    catalog_ids = set((catalog.get("assets", {}) or {}).keys())
    subjects: dict[str, set[str]] = {}
    for scenario in (scenarios.get("scenarios", {}) or {}).values():
        if not isinstance(scenario, dict):
            continue
        subject = scenario.get("dna_subject")
        if not isinstance(subject, str) or not subject:
            continue
        for reference_id in scenario.get("reference_asset_ids", []) or []:
            if str(reference_id) in catalog_ids:
                subjects.setdefault(str(reference_id), set()).add(subject)
    return {
        reference_id: next(iter(values))
        for reference_id, values in subjects.items()
        if len(values) == 1
    }


class _LazyCapabilityIssuer:
    def __init__(self, key_config: str) -> None:
        self._key_config = key_config
        self._manager: Any | None = None

    @property
    def active_key_id(self) -> str:
        self._load_manager()
        return self._manager.active_key_id

    def issue(self, claims: Any, *, key_id: str | None = None) -> str:
        self._load_manager()
        return self._manager.issue(claims, key_id=key_id)

    def verify(self, token: str, audience: str, now_ms: int) -> Any:
        self._load_manager()
        return self._manager.verify(token, audience, now_ms)

    def _load_manager(self) -> None:
        if self._manager is None:
            module = import_module("growth_engine.adapters.outbound.security.capability_tokens")
            self._manager = module.CapabilityTokenManager(module.parse_key_ring(self._key_config))


class _LazyMediaUrlIssuer:
    def __init__(self, public_base_url: str, key_config: str) -> None:
        self._public_base_url = public_base_url
        self._key_config = key_config
        self._issuer: Any | None = None

    def media_url(self, sha256: str, command_id: str, expires_at_ms: int) -> str:
        if self._issuer is None:
            module = import_module("growth_engine.adapters.outbound.media.signed_urls")
            self._issuer = module.SignedMediaUrlIssuer(self._public_base_url, self._key_config)
        return self._issuer.media_url(sha256, command_id, expires_at_ms)


class _LazyLocalMediaVerifier:
    def __init__(self, media_root: str) -> None:
        self._media_root = media_root
        self._store: Any | None = None

    def verify(self, object_key: str, sha256: str) -> bool:
        if _is_required(self._media_root):
            return False
        if self._store is None:
            module = import_module("growth_engine.adapters.outbound.media.local_store")
            self._store = module.LocalMediaStore(Path(self._media_root))
        return self._store.verify(object_key, sha256)


class _LazyLocalMediaWriter:
    def __init__(self, media_root: str) -> None:
        self._media_root = media_root
        self._store: Any | None = None

    def put_original(self, stream: Any, *, max_bytes: int) -> Any:
        if _is_required(self._media_root):
            raise ValueError("configure GE_MEDIA_ROOT before ingesting generated images")
        if self._store is None:
            module = import_module("growth_engine.adapters.outbound.media.local_store")
            self._store = module.LocalMediaStore(Path(self._media_root))
        return self._store.put_original(stream, max_bytes=max_bytes)

    def put_variant(self, data: bytes, sha256: str) -> str:
        if _is_required(self._media_root):
            raise ValueError("configure GE_MEDIA_ROOT before writing generated variants")
        if self._store is None:
            module = import_module("growth_engine.adapters.outbound.media.local_store")
            self._store = module.LocalMediaStore(Path(self._media_root))
        return self._store.put_variant(data, sha256)

    def open(self, object_key: str) -> Any:
        if _is_required(self._media_root):
            raise ValueError("configure GE_MEDIA_ROOT before reading generated images")
        if self._store is None:
            module = import_module("growth_engine.adapters.outbound.media.local_store")
            self._store = module.LocalMediaStore(Path(self._media_root))
        return self._store.open(object_key)


MIGRATIONS = Path(__file__).parent / "adapters" / "outbound" / "persistence" / "sqlite" / "migrations"
REQUIRED_CHANNELS = frozenset({"fb_hanoi", "fb_venho", "ig_venho"})
_REQUIRED = "REQUIRED_FROM_P0"


def _publish_lock_owner_pids(lock_path: Path) -> tuple[int, ...] | None:
    """Return Linux flock owner PIDs for this inode; None means ownership is unreadable."""
    try:
        stat_result = lock_path.stat()
        device_inode = (
            f"{os.major(stat_result.st_dev):02x}:"
            f"{os.minor(stat_result.st_dev):02x}:{stat_result.st_ino}"
        )
        lines = Path("/proc/locks").read_text(encoding="ascii").splitlines()
    except OSError:
        return None
    owners: list[int] = []
    for line in lines:
        fields = line.split()
        if len(fields) < 6 or fields[1:4] != ["FLOCK", "ADVISORY", "WRITE"]:
            continue
        if fields[5] != device_inode:
            continue
        try:
            owners.append(int(fields[4]))
        except ValueError:
            return None
    return tuple(owners)


def _systemd_publish_unit() -> tuple[str, int] | None:
    unit = "growth-engine-worker@publish.service"
    values: list[str] = []
    for property_name in ("ActiveState", "MainPID"):
        try:
            result = subprocess.run(
                ["systemctl", "--user", "show", "--property", property_name, "--value", unit],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        values.append(result.stdout.strip())
    try:
        return values[0], int(values[1])
    except (IndexError, ValueError):
        return None


def _blocked_publish_lock_check(lock_path: Path) -> "DoctorCheck":
    owners = _publish_lock_owner_pids(lock_path)
    unit = _systemd_publish_unit()
    if owners is None or unit is None:
        return DoctorCheck("Publish lane instance", "WARN", "Lock đang được giữ nhưng chưa thể xác minh owner systemd.")
    state, main_pid = unit
    if len(owners) == 1 and state == "active" and main_pid > 0 and owners[0] == main_pid:
        return DoctorCheck("Publish lane instance", "PASS", "Một growth-engine-worker@publish.service đang giữ lock đúng thiết kế.")
    if not owners:
        return DoctorCheck("Publish lane instance", "WARN", "Lock contention thoáng qua; chưa thấy owner trong /proc/locks.")
    return DoctorCheck("Publish lane instance", "FAIL", "Publish lock không thuộc instance systemd growth-engine-worker@publish duy nhất.")


@dataclass(frozen=True)
class DoctorCheck:
    name: str
    status: str
    detail: str


@dataclass(frozen=True)
class DoctorReport:
    checks: tuple[DoctorCheck, ...]
    pre_switch: bool = False

    @property
    def failed(self) -> bool:
        return any(check.status == "FAIL" for check in self.checks)

    def render(self) -> str:
        label = "venho-engine doctor --pre-switch" if self.pre_switch else "venho-engine doctor"
        lines = [label, "", "| Kiểm tra | Trạng thái | Chi tiết |", "|---|---|---|"]
        lines.extend(
            f"| {check.name} | **{check.status}** | {check.detail} |" for check in self.checks
        )
        return "\n".join(lines)


class SqliteMigrationService:
    def __init__(self, connect: Callable[[str | Path], sqlite3.Connection], migration_runner: Any) -> None:
        self._connect = connect
        self._migration_runner = migration_runner

    def run(self, db_path: Path, check: bool) -> str:
        connection = self._connect(db_path)
        try:
            runner = self._migration_runner(MIGRATIONS)
            if check:
                versions = runner.check(connection)
                return f"Schema is current at version {max(versions, default=0)}."
            count = runner.apply(connection, application_version="venho-engine")
            versions = runner.check(connection)
            return f"Applied {count} migration(s); schema version {max(versions, default=0)}."
        finally:
            connection.close()


class DoctorService:
    def __init__(
        self,
        settings: Any,
        *,
        connect: Callable[[str | Path], sqlite3.Connection],
        migration_runner: Any,
        sqlite_version_check: Callable[[tuple[int, ...]], None],
        sqlite_version_error: type[Exception],
        meta_token_expiry_monitor: Any | None = None,
        repo_root: Path | None = None,
    ) -> None:
        self.settings = settings
        self._connect = connect
        self._migration_runner = migration_runner
        self._sqlite_version_check = sqlite_version_check
        self._sqlite_version_error = sqlite_version_error
        self._meta_token_expiry_monitor = meta_token_expiry_monitor
        self._repo_root = (repo_root or Path(__file__).resolve().parents[1]).resolve()

    def run(self, *, pre_switch: bool = False) -> DoctorReport:
        checks: list[DoctorCheck] = []
        checks.extend(self._runtime_checks())
        connection, connection_error = self._database_connection()
        if connection is None:
            checks.extend(
                (
                    DoctorCheck("SQLite PRAGMA", "FAIL", "Không mở được cơ sở dữ liệu."),
                    DoctorCheck("Schema version", "FAIL", "Không kiểm tra được schema."),
                    DoctorCheck("Channel config", "WARN", "Chưa đọc được cấu hình kênh."),
                )
            )
        else:
            try:
                checks.append(self._pragma_check(connection))
                checks.append(self._schema_check(connection))
                checks.append(self._channel_check(connection))
                if str(getattr(self.settings, "env", "")).lower() == "production":
                    checks.append(self._p4_provider_budget_check(connection))
                    checks.append(self._p4_image_source_check())
            finally:
                connection.close()
        checks.extend(
            (
                self._media_root_check(),
                self._settings_check(),
                self._clock_check(),
                self._publish_lock_check(),
                self._heartbeat_check(),
                self._backup_check(),
            )
        )
        if str(getattr(self.settings, "env", "")).lower() == "production":
            checks.extend(self._offsite_checks())
            checks.append(self._make_webhook_check())
            checks.append(self._meta_token_expiry_check())
            if self._meta_token_expiry_monitor is not None:
                self._meta_token_expiry_monitor.execute()
        if connection_error and not any(check.status == "FAIL" for check in checks):
            checks.append(DoctorCheck("Database", "FAIL", "Không mở được cơ sở dữ liệu."))
        return DoctorReport(tuple(checks), pre_switch=pre_switch)

    def _runtime_checks(self) -> list[DoctorCheck]:
        python_ok = sys.version_info >= (3, 11)
        try:
            self._sqlite_version_check(sqlite3.sqlite_version_info)
            sqlite_ok = True
        except self._sqlite_version_error:
            sqlite_ok = False
        status = "PASS" if python_ok and sqlite_ok else "FAIL"
        detail = f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}; SQLite {sqlite3.sqlite_version}."
        return [DoctorCheck("Python & SQLite version", status, detail)]

    def _database_connection(self) -> tuple[sqlite3.Connection | None, bool]:
        if _is_required(self.settings.db_path):
            return None, True
        try:
            return self._connect(self.settings.db_path), False
        except (OSError, sqlite3.Error, self._sqlite_version_error):
            return None, True

    @staticmethod
    def _pragma_check(connection: sqlite3.Connection) -> DoctorCheck:
        values = {
            "foreign_keys": int(connection.execute("PRAGMA foreign_keys").fetchone()[0]),
            "journal_mode": str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
            "synchronous": int(connection.execute("PRAGMA synchronous").fetchone()[0]),
            "busy_timeout": int(connection.execute("PRAGMA busy_timeout").fetchone()[0]),
        }
        expected = {"foreign_keys": 1, "journal_mode": "wal", "synchronous": 2, "busy_timeout": 5000}
        ok = values == expected
        return DoctorCheck("SQLite PRAGMA", "PASS" if ok else "FAIL", str(values))

    def _schema_check(self, connection: sqlite3.Connection) -> DoctorCheck:
        try:
            versions = self._migration_runner(MIGRATIONS).check(connection)
        except Exception:
            return DoctorCheck("Schema version", "FAIL", "Migration chưa đầy đủ hoặc checksum không khớp.")
        return DoctorCheck(
            "Schema version",
            "PASS",
            f"v{max(versions, default=0)} ({len(versions)} migration).",
        )

    @staticmethod
    def _channel_check(connection: sqlite3.Connection) -> DoctorCheck:
        try:
            rows = connection.execute(
                """SELECT c.channel_key, c.remote_account_id, c.enabled,
                          count(cc.id) AS config_count
                   FROM channels c LEFT JOIN channel_configs cc ON cc.channel_id=c.id
                   GROUP BY c.id"""
            ).fetchall()
        except sqlite3.Error:
            return DoctorCheck("Channel config", "WARN", "Schema chưa có cấu hình kênh.")
        by_key = {str(row["channel_key"]): row for row in rows}
        missing = sorted(REQUIRED_CHANNELS - set(by_key))
        placeholders = sorted(
            key
            for key, row in by_key.items()
            if _is_required(str(row["remote_account_id"])) and int(row["enabled"])
        )
        no_config = sorted(key for key, row in by_key.items() if int(row["config_count"]) < 1)
        if placeholders:
            return DoctorCheck("Channel config", "FAIL", f"Kênh bật nhưng thiếu remote ID: {', '.join(placeholders)}.")
        if missing or no_config:
            detail = []
            if missing:
                detail.append(f"thiếu {', '.join(missing)}")
            if no_config:
                detail.append(f"chưa có config {', '.join(no_config)}")
            return DoctorCheck("Channel config", "WARN", "; ".join(detail) + ".")
        return DoctorCheck("Channel config", "PASS", f"{len(by_key)} kênh có channel_config.")

    def _media_root_check(self) -> DoctorCheck:
        if _is_required(self.settings.media_root):
            return DoctorCheck("Media root writable", "FAIL", "GE_MEDIA_ROOT chưa cấu hình.")
        root = Path(self.settings.media_root)
        if not root.is_dir():
            return DoctorCheck("Media root writable", "FAIL", "Thư mục media chưa tồn tại.")
        try:
            with tempfile.NamedTemporaryFile(prefix=".doctor-", dir=root, delete=True):
                pass
        except OSError:
            return DoctorCheck("Media root writable", "FAIL", "Không ghi được vào thư mục media.")
        return DoctorCheck("Media root writable", "PASS", "Thư mục media ghi được.")

    def _settings_check(self) -> DoctorCheck:
        values: dict[str, object] = {
            "GE_DB_PATH": self.settings.db_path,
            "GE_MEDIA_ROOT": self.settings.media_root,
            "GE_PUBLIC_BASE_URL": self.settings.public_base_url,
            "GE_CAPABILITY_KEYS": self.settings.capability_keys,
            "GE_SERVICE_TOKENS": self.settings.service_tokens,
        }
        values.update({f"GE_MAKE_WEBHOOK_URL_{key}": value for key, value in self.settings.make_webhook_urls.items()})
        values.update({f"GE_META_READ_TOKEN_{key}": value for key, value in self.settings.meta_read_tokens.items()})
        values.update({f"GE_TELEGRAM_{key}": value for key, value in self.settings.telegram.items()})
        missing = sorted(name for name, value in values.items() if _is_required(str(value)))
        status = "FAIL" if missing else "PASS"
        detail = "Chưa cấu hình: " + ", ".join(missing) + "." if missing else "Không còn giá trị rỗng/REQUIRED_FROM_P0."
        return DoctorCheck("Settings complete", status, detail)

    def _make_webhook_check(self) -> DoctorCheck:
        WebhookFingerprints = import_module("growth_engine.application.ops.make_webhooks").WebhookFingerprints
        path = self._repo_root / "config" / "projects" / "venho_hotel" / "growth_engine" / "make_webhooks.json"
        problems = WebhookFingerprints.load(path).problems(dict(self.settings.make_webhook_urls))
        if problems:
            return DoctorCheck("Make webhook production", "FAIL", ", ".join(problems) + ".")
        return DoctorCheck("Make webhook production", "PASS", "Mọi route trỏ đúng webhook production đã duyệt.")

    def _p4_provider_budget_check(self, connection: sqlite3.Connection) -> DoctorCheck:
        try:
            yaml = import_module("yaml")
            growth_dir = self._repo_root / "config" / "projects" / "venho_hotel" / "growth"
            model = yaml.safe_load((growth_dir / "model_policy.yaml").read_text(encoding="utf-8")) or {}
            budget = yaml.safe_load((growth_dir / "budget_policy.yaml").read_text(encoding="utf-8")) or {}
            costs = yaml.safe_load((growth_dir / "paid_call_costs.yaml").read_text(encoding="utf-8")) or {}
        except (OSError, ValueError, TypeError):
            return DoctorCheck("P4 provider and v2 budget", "FAIL", "Growth provider or budget policy could not be read.")

        required_provider_policy = (
            model.get("text_provider") == "anthropic"
            and model.get("image_provider") == "openai"
            and model.get("qc_provider") == "openai"
        )
        expected_keys = tuple(dict.fromkeys((
            str(model.get("text_key_env", "ANTHROPIC_API_KEY")),
            str(model.get("image_key_env", "OPENAI_API_KEY")),
            str(model.get("qc_key_env", "OPENAI_API_KEY")),
        )))
        missing = tuple(name for name in expected_keys if not os.environ.get(name, "").strip())
        try:
            cap = int(budget["monthly_cap_minor"])
            text_cost = int(costs["text_generation_minor"])
            image_cost = int(costs["image_generation_minor"])
            qc_cost = int(costs["vision_qc_minor"])
            qc_calls = int(model.get("qc_calls_per_slot_max", 2))
            image_calls = 1 + int(bool(model.get("image_alternatives_enabled", False)))
            if model.get("topic_ideation_enabled") is True and os.environ.get("GEMINI_API_KEY", "").strip():
                text_cost += int(costs["topic_ideation_minor"])
            required_minor = text_cost + image_cost * image_calls + qc_cost * qc_calls
            currency = str(budget["currency"])
            if cap <= 0 or min(text_cost, image_cost, qc_cost) <= 0 or qc_calls < 1:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            return DoctorCheck("P4 provider and v2 budget", "FAIL", "P4 budget cap or cost estimates are invalid.")

        now = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh"))
        period_key = now.strftime("%Y-%m")
        try:
            totals = connection.execute(
                """SELECT COALESCE(SUM(CASE WHEN state IN ('RESERVED','UNKNOWN') THEN reserved_minor
                                   WHEN state='SETTLED' THEN COALESCE(actual_minor,reserved_minor)
                                   ELSE 0 END),0)
                   FROM paid_calls WHERE period_key=? AND currency=?""",
                (period_key, currency),
            ).fetchone()
            used_minor = int(totals[0])
        except sqlite3.Error:
            return DoctorCheck("P4 provider and v2 budget", "FAIL", "v2 paid-call ledger is unavailable.")
        remaining_minor = max(0, cap - used_minor)
        problems: list[str] = []
        if not required_provider_policy:
            problems.append("provider_policy_mismatch")
        if missing:
            problems.append("missing_keys=" + ",".join(missing))
        if remaining_minor < required_minor:
            problems.append(f"v2_budget_remaining={remaining_minor} {currency}; required_reserve={required_minor} {currency}")
        if problems:
            return DoctorCheck("P4 provider and v2 budget", "FAIL", "; ".join(problems))
        return DoctorCheck(
            "P4 provider and v2 budget",
            "PASS",
            f"legacy provider keys present by name ({', '.join(expected_keys)}); v2 monthly remaining {remaining_minor} {currency}; P4 reserve estimate {required_minor} {currency}.",
        )

    def _p4_image_source_check(self) -> DoctorCheck:
        library_adapter = import_module(
            "growth_engine.adapters.outbound.media.local_legacy_image_library"
        )
        try:
            yaml = import_module("yaml")
            project_dir = self._repo_root / "config" / "projects" / "venho_hotel"
            scenarios = yaml.safe_load(
                (project_dir / "growth" / "scenario_registry.yaml").read_text(encoding="utf-8")
            ) or {}
            legacy_catalog = yaml.safe_load(
                (project_dir / "growth" / "reference_assets.yaml").read_text(encoding="utf-8")
            ) or {}
            catalog_ids = legacy_catalog.get("assets", {})
            if not isinstance(catalog_ids, dict):
                raise ValueError(
                    "ERR_GC2_LEGACY_IMAGE_CATALOG_INVALID: Catalog assets phải là mapping; "
                    "file=reference_assets.yaml"
                )
            scenario_ids = {
                str(reference_id)
                for scenario in (scenarios.get("scenarios", {}) or {}).values()
                if isinstance(scenario, dict)
                for reference_id in (scenario.get("reference_asset_ids", []) or [])
            }
            required_ids = scenario_ids.intersection(str(value) for value in catalog_ids)
            unused_ids = sorted(scenario_ids - required_ids)
            config_path, assets_root = _legacy_image_library_paths(
                self.settings,
                self._repo_root,
                project_dir / "growth_engine",
            )
            image_library = library_adapter.LocalLegacyImageLibrary.from_yaml(
                config_path,
                root=assets_root,
            )
            missing_groups = sorted(
                reference_id
                for reference_id in required_ids
                if not image_library.allowlist.get(reference_id)
            )
            if missing_groups:
                return DoctorCheck(
                    "P4 image source",
                    "FAIL",
                    "ERR_GC2_LEGACY_IMAGE_GROUP_EMPTY: Nhóm không có ảnh trong allowlist; "
                    "file=growth-engine-image-library.yaml; groups=" + ",".join(missing_groups),
                )
            image_groups = image_library.inspect_reference_ids(required_ids)
        except Exception as error:
            if isinstance(error, library_adapter.LegacyImageValidationError):
                return DoctorCheck("P4 image source", "FAIL", str(error))
            safe_message = library_adapter._redact_public_message(str(error))
            return DoctorCheck(
                "P4 image source",
                "FAIL",
                "ERR_GC2_P4_IMAGE_VALIDATION: "
                + safe_message
                + "; file=growth-engine-image-library.yaml",
            )
        no_valid_images = [group for group in image_groups if group.valid_count == 0]
        if no_valid_images:
            summary = "; ".join(self._legacy_image_group_summary(group) for group in image_groups)
            return DoctorCheck(
                "P4 image source",
                "FAIL",
                "ERR_GC2_LEGACY_IMAGE_GROUP_NO_VALID_FILES: Nhóm không còn ảnh hợp lệ; " + summary,
            )
        excluded_groups = [group for group in image_groups if group.issues]
        if excluded_groups:
            excluded = "; ".join(self._legacy_image_group_summary(group) for group in image_groups)
            return DoctorCheck(
                "P4 image source",
                "WARN",
                f"ERR_GC2_LEGACY_IMAGE_CANDIDATES_EXCLUDED: Có ảnh không hợp lệ bị loại; "
                f"các nhóm vẫn còn ảnh dùng được; legacy_reference_groups={len(required_ids)}; "
                f"ignored_uncatalogued_scenario_groups={len(unused_ids)}; {excluded}",
            )
        return DoctorCheck(
            "P4 image source",
            "PASS",
            f"legacy_reference_groups={len(required_ids)}; local_images=SHA256 verified; ignored_uncatalogued_scenario_groups={len(unused_ids)}.",
        )

    @staticmethod
    def _legacy_image_group_summary(group: Any) -> str:
        reasons = Counter(f"{issue.code} ({issue.message})" for issue in group.issues)
        reason_text = ", ".join(f"{reason} x{count}" for reason, count in sorted(reasons.items()))
        files = ",".join(issue.relative_path for issue in group.issues)
        return (
            f"group={group.reference_id} valid={group.valid_count} excluded={group.excluded_count} "
            f"reasons=[{reason_text}] files=[{files}]"
        )

    @staticmethod
    def _clock_check() -> DoctorCheck:
        return DoctorCheck("Clock skew", "WARN", "Chưa có nguồn thời gian chuẩn để đo độ lệch.")

    def _meta_token_expiry_check(self) -> DoctorCheck:
        evaluate_expiry = import_module(
            "growth_engine.application.ops.meta_token_expiry"
        ).evaluate_meta_token_expiry
        expiry = evaluate_expiry(
            getattr(self.settings, "meta_token_expiries", {}),
            getattr(self.settings, "meta_data_access_expiries", {}),
            now_ms=time.time_ns() // 1_000_000,
        )
        return DoctorCheck("Meta token expiry", expiry.status, expiry.detail)

    def _publish_lock_check(self) -> DoctorCheck:
        if _is_required(self.settings.db_path):
            return DoctorCheck("Publish lane instance", "WARN", "Chưa xác định đường dẫn state.")
        lock_path = Path(self.settings.db_path).parent / "publish.lock"
        if not lock_path.exists():
            return DoctorCheck("Publish lane instance", "WARN", "Chưa có publish worker/lock.")
        try:
            import fcntl

            descriptor = os.open(lock_path, os.O_RDONLY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)
        except BlockingIOError:
            return _blocked_publish_lock_check(lock_path)
        except OSError:
            return DoctorCheck("Publish lane instance", "WARN", "Không kiểm tra được publish lock.")
        return DoctorCheck("Publish lane instance", "PASS", "Không có instance khác giữ lock.")

    @staticmethod
    def _heartbeat_check() -> DoctorCheck:
        return DoctorCheck("Heartbeat age", "WARN", "Heartbeat worker chưa được triển khai ở pha P2.")

    def _backup_check(self) -> DoctorCheck:
        if _is_required(self.settings.db_path):
            return DoctorCheck("Backup age", "WARN", "Chưa xác định thư mục backup.")
        backup = import_module("growth_engine.adapters.outbound.backup.sqlite_backup")
        backups = backup.staged_backups(backup.staging_directory(Path(self.settings.db_path)))
        if not backups:
            return DoctorCheck("Backup age", "WARN", "Chưa tìm thấy snapshot hoàn tất trong backup-staging.")
        age_seconds = int(time.time() - backups[0][0] / 1000)
        status = "PASS" if 0 <= age_seconds <= 2 * 60 * 60 else "FAIL"
        return DoctorCheck("Backup age", status, f"Backup mới nhất {age_seconds // 60} phút trước.")



    def _offsite_checks(self) -> tuple[DoctorCheck, DoctorCheck]:
        offsite = import_module("growth_engine.adapters.outbound.backup.offsite")
        try:
            recipient, checksum = offsite.load_recipient(self._repo_root)
            offsite.check_recipient(recipient)
        except offsite.OffsiteError as error:
            status = "WARN" if str(error) == "offsite_age_cli_missing" else "FAIL"
            return (DoctorCheck("Offsite recipient", status, str(error)),
                    DoctorCheck("Offsite backup age", "WARN", "offsite_recipient_unavailable"))
        receipt, reason = offsite.receipt_status(Path(self.settings.db_path), checksum, time.time_ns() // 1_000_000)
        return (DoctorCheck("Offsite recipient", "PASS", "recipient_checksum_and_age_valid"),
                DoctorCheck("Offsite backup age", "PASS" if receipt else "WARN", reason))


def build_offsite_tools():
    return import_module("growth_engine.adapters.outbound.backup.offsite")


def build_backup_alert(settings):
    telegram = import_module("growth_engine.adapters.outbound.notify.telegram_notifier")
    try:
        return telegram.TelegramNotifier(settings.telegram.get("BOT_TOKEN", ""), settings.telegram.get("CHAT_ID", "")).send
    except ValueError:
        def unavailable(_message):
            raise RuntimeError("telegram_not_configured")
        return unavailable


def build_backup_tools():
    backup = import_module("growth_engine.adapters.outbound.backup.sqlite_backup")
    restore = import_module("growth_engine.adapters.outbound.backup.restore")
    return backup.SqliteBackup(), restore.RestoreBackup(), backup.staged_backups, backup.staging_directory


@dataclass(frozen=True)
class Container:
    settings: Any
    uow_factory: Callable[[], Any]
    migration_service: SqliteMigrationService
    legacy_import_service: Any
    doctor_service: DoctorService
    analytics_views: Any
    channel_reconcile_store: Any
    insights_repository: Any
    generation_store: Any
    review_store: Any
    review_data_reader: Any
    dashboard_api: Any
    operator_controls: Any
    approve_group: Any
    reject_revision: Any
    revoke_approval: Any
    cancel_delivery: Any
    reschedule_slot: Any
    ensure_slots: Any
    generate_package: Any
    image_library: Any
    repair_slot_media: Any
    resolve_p4_qc_unknown: Any
    reprocess_p4_qc_evidence: Any
    requeue_assembly: Any
    prepare_variant: Any
    evaluate_qc: Any
    content_jobs_worker: Any
    queue_slot_generation: Any
    cutover_readiness: Any
    run_lanes: Any
    scan_weekend_events: Any
    check_weekend_decision: Any
    decide_saturday: Any
    weekend_store: Any
    readiness_check: Callable[[], tuple[bool, int | None]]
    ingest_candidate: Any
    ingest_asset: Any
    decide_candidate: Any
    expire_candidates: Any
    enqueue_due: Any
    expire_overdue: Any
    authorize_publish: Any
    receive_receipt: Any
    apply_receipt: Any
    process_receipt_jobs: Any
    process_verification_jobs: Any
    fan_out_posts: Any
    watch_receipt_timeouts: Any
    receipt_store: Any
    dispatch_store: Any
    dispatch_outbox: Any
    publishing_policy: Any
    publish_lane: Any
    jobs_lane: Any
    collect_metrics: Any | None
    notification_queue: Any
    notifications: Any | None
    reminders: Any
    backup_service: Any
    restore_service: Any


def run_production_expiry(db: Path, at_ms: int):
    PublishMode = import_module("growth_engine.domain.publishing.runtime_mode").PublishMode
    connect = import_module("growth_engine.adapters.outbound.persistence.sqlite.connection").connect
    SqlitePublishSchedulerStore = import_module("growth_engine.adapters.outbound.persistence.sqlite.repositories.publish_scheduler").SqlitePublishSchedulerStore
    SqliteUnitOfWork = import_module("growth_engine.adapters.outbound.persistence.sqlite.uow").SqliteUnitOfWork
    ExpireOverdue = import_module("growth_engine.application.publishing.expire_overdue").ExpireOverdue

    def guard(tx) -> None:
        controls = tx.controls.get("production")
        if controls is None or (controls.mode is not PublishMode.DISABLED and not controls.global_pause):
            raise ValueError("expiry_requires_disabled_or_paused")
        if tx.connection.execute(
            """SELECT 1 FROM executions e JOIN deliveries d ON d.id=e.delivery_id
               JOIN channels c ON c.id=d.channel_id WHERE c.environment='production' LIMIT 1"""
        ).fetchone() is not None:
            raise ValueError("expiry_requires_zero_production_grants")

    store = SqlitePublishSchedulerStore(
        lambda: SqliteUnitOfWork(lambda: connect(db)), "production", expiry_guard=guard,
    )
    return ExpireOverdue(store, _UuidIds()).execute(at_ms)


def build_container(
    settings: Any,
    *,
    metrics_source: Any | None = None,
    clock: Any | None = None,
    ids: Any | None = None,
) -> Container:
    if (
        settings.env.lower() == "production"
        and metrics_source is not None
        and getattr(metrics_source, "source_kind", None) != "meta_graph"
    ):
        raise ValueError("production composition requires a meta_graph metrics source")
    connection_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.connection"
    )
    migrator_adapter = import_module("growth_engine.adapters.outbound.persistence.sqlite.migrator")
    uow_adapter = import_module("growth_engine.adapters.outbound.persistence.sqlite.uow")
    candidate_store_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.candidate_store"
    )
    ingest_adapter = import_module("growth_engine.application.content.ingest_candidate")
    decide_adapter = import_module("growth_engine.application.content.decide_candidate")
    expire_adapter = import_module("growth_engine.application.content.expire_candidates")
    enqueue_adapter = import_module("growth_engine.application.publishing.enqueue_due")
    overdue_adapter = import_module("growth_engine.application.publishing.expire_overdue")
    scheduler_store_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.repositories.publish_scheduler"
    )
    dispatch_store_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.repositories.dispatch"
    )
    dispatch_adapter = import_module("growth_engine.application.publishing.dispatch_outbox")
    authorize_adapter = import_module("growth_engine.application.publishing.authorize_publish")
    authorize_store_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.authorize_store"
    )
    receipt_store_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.receipt_store"
    )
    receive_receipt_adapter = import_module("growth_engine.application.publishing.receive_receipt")
    apply_receipt_adapter = import_module("growth_engine.application.publishing.apply_receipt")
    process_receipt_jobs_adapter = import_module(
        "growth_engine.application.publishing.process_receipt_jobs"
    )
    receipt_timeout_adapter = import_module("growth_engine.application.publishing.watch_receipt_timeouts")
    policy_adapter = import_module("growth_engine.domain.publishing.window")
    transport_adapter = import_module("growth_engine.adapters.outbound.make.http_transport")
    envelope_adapter = import_module("growth_engine.adapters.outbound.make.envelope")
    worker_loop_adapter = import_module("growth_engine.adapters.inbound.workers.loop")
    publish_lane_adapter = import_module("growth_engine.adapters.inbound.workers.publish_lane")
    heartbeat_adapter = import_module("growth_engine.application.ops.heartbeat")
    jobs_lane_adapter = import_module("growth_engine.adapters.inbound.workers.jobs_lane")
    content_jobs_adapter = import_module("growth_engine.adapters.inbound.workers.content_jobs")
    queue_slot_adapter = import_module("growth_engine.application.content.queue_slot_generation")
    prepare_variant_adapter = import_module("growth_engine.application.media.prepare_variant")
    evaluate_qc_adapter = import_module("growth_engine.application.media.evaluate_qc")
    cutover_readiness_adapter = import_module("growth_engine.application.ops.cutover_readiness")
    pillow_processor_adapter = import_module("growth_engine.adapters.outbound.media.pillow_processor")
    legacy_qc_adapter = import_module("growth_engine.adapters.outbound.legacy.qc_adapter")
    notifications_adapter = import_module("growth_engine.application.ops.notifications")
    reminders_adapter = import_module("growth_engine.application.ops.reminders")
    notification_queue_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.notifications"
    )
    lanes_adapter = import_module("growth_engine.application.content.run_lanes")
    ensure_slots_adapter = import_module("growth_engine.application.scheduling.ensure_slots")
    reserve_target_adapter = import_module("growth_engine.application.scheduling.reserve_target")
    generate_package_adapter = import_module("growth_engine.application.content.generate_package")
    repair_slot_media_adapter = import_module("growth_engine.application.content.repair_slot_media")
    resolve_p4_qc_adapter = import_module("growth_engine.application.ops.resolve_p4_qc_unknown")
    reprocess_p4_qc_adapter = import_module("growth_engine.application.ops.reprocess_p4_qc_evidence")
    requeue_assembly_adapter = import_module("growth_engine.application.ops.requeue_assembly")
    p4_media_repair_store_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.p4_media_repair"
    )
    lane_store_adapter = import_module("growth_engine.adapters.outbound.persistence.sqlite.lane_store")
    legacy_generator_adapter = import_module("growth_engine.adapters.outbound.legacy.generator_adapter")
    local_image_library_adapter = import_module("growth_engine.adapters.outbound.media.local_legacy_image_library")
    legacy_fact_adapter = import_module("growth_engine.adapters.outbound.legacy.fact_source")
    ingest_asset_adapter = import_module("growth_engine.application.media.ingest_asset")
    upload_asset_adapter = import_module("growth_engine.application.media.upload_asset")
    dashboard_asset_store_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.dashboard_assets"
    )
    legacy_adapter = import_module("growth_engine.adapters.outbound.legacy.importer")
    backup_adapter = import_module("growth_engine.adapters.outbound.backup.sqlite_backup")
    restore_adapter = import_module("growth_engine.adapters.outbound.backup.restore")
    connect = connection_adapter.connect
    migration_runner_type = migrator_adapter.MigrationRunner
    connection_factory = lambda: connect(settings.db_path)
    migration_runner = migration_runner_type(MIGRATIONS)

    def readiness_check() -> tuple[bool, int | None]:
        connection: sqlite3.Connection | None = None
        try:
            connection = connection_factory()
            versions = migration_runner.check(connection)
            return True, max(versions, default=0)
        except Exception:
            return False, None
        finally:
            if connection is not None:
                connection.close()

    uow_factory = lambda: uow_adapter.SqliteUnitOfWork(connection_factory)
    analytics_adapter = import_module("growth_engine.application.queries.analytics_views")
    channel_reconcile_store_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.channel_reconcile_store"
    )
    insights_repository_adapter = import_module(
        "growth_engine.adapters.outbound.analytics.sqlite_insights_repository"
    )
    generation_store_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.generation_store"
    )
    review_store_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.review_store"
    )
    review_workflows_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.review_workflows"
    )
    dashboard_reads_adapter = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.dashboard_reads"
    )
    dashboard_api_adapter = import_module("growth_engine.adapters.inbound.api.dashboard_facade")
    slot_views_adapter = import_module("growth_engine.application.queries.slot_views")
    incident_views_adapter = import_module("growth_engine.application.queries.incident_views")
    review_snapshot_adapter = import_module("growth_engine.application.review.build_review_snapshot")
    create_revision_adapter = import_module("growth_engine.application.review.create_revision")
    controls_adapter = import_module("growth_engine.application.ops.controls")
    approve_group_adapter = import_module("growth_engine.application.review.approve_group")
    reject_revision_adapter = import_module("growth_engine.application.review.reject_revision")
    revoke_approval_adapter = import_module("growth_engine.application.review.revoke_approval")
    cancel_delivery_adapter = import_module("growth_engine.application.review.cancel_delivery")
    reschedule_slot_adapter = import_module("growth_engine.application.scheduling.reschedule_slot")
    metrics_registry_adapter = import_module("growth_engine.adapters.outbound.meta.metric_registry")
    metrics_registry_path = (
        Path(__file__).resolve().parents[1]
        / "config/projects/venho_hotel/growth_engine/metrics_registry.yaml"
    )
    analytics_views = analytics_adapter.AnalyticsViews(
        uow_factory,
        engagement_capabilities=metrics_registry_adapter.load_facebook_engagement_capabilities(
            metrics_registry_path
        ),
    )
    clock = clock or _SystemClock()
    ids = ids or _UuidIds()
    channel_reconcile_store = channel_reconcile_store_adapter.SqliteChannelReconcileStore(
        uow_factory, ids
    )
    insights_repository = insights_repository_adapter.SQLiteInsightsRepository(uow_factory)
    project_config = Path(__file__).resolve().parents[1] / "config" / "projects" / "venho_hotel" / "growth_engine"
    notification_config = import_module("yaml").safe_load(
        (project_config / "notification_policy.yaml").read_text(encoding="utf-8")
    )
    dashboard_base_url = settings.dashboard_base_url.strip()
    notification_queue = notification_queue_adapter.SqliteNotificationQueue(
        uow_factory,
        ids,
        dashboard_base_url=dashboard_base_url,
        templates=notification_config.get("templates", {}),
        timezone_name=notification_config.get("timezone", "Asia/Ho_Chi_Minh"),
    )
    reminder_repository = notification_queue_adapter.SqliteReminderRepository(
        uow_factory,
        ids,
        environment="production" if settings.env.lower() == "production" else "test",
        timezone_name=notification_config.get("timezone", "Asia/Ho_Chi_Minh"),
    )
    reminder_config = notification_config.get("reminders", {})
    reminder_policy = reminders_adapter.ReminderPolicy(
        timezone=notification_config.get("timezone", "Asia/Ho_Chi_Minh"),
        reminder_offsets_minutes=tuple(reminder_config.get("offsets_minutes", (1440, 360))),
        window_minutes=int(reminder_config.get("scheduler_window_minutes", 15)),
        digest_local_time=str(notification_config.get("daily_digest", {}).get("local_time", "20:00")),
        dashboard_base_url=dashboard_base_url,
    )
    reminders = reminders_adapter.Reminders(reminder_repository, notification_queue, reminder_policy)
    telegram = settings.telegram
    telegram_token = telegram.get("BOT_TOKEN", "").strip()
    telegram_chat_id = telegram.get("CHAT_ID", "").strip()
    notification_sender = None
    if (
        telegram_token
        and telegram_chat_id
        and "REQUIRED_FROM_P0" not in telegram_token
        and "REQUIRED_FROM_P0" not in telegram_chat_id
    ):
        telegram_adapter = import_module("growth_engine.adapters.outbound.notify.telegram_notifier")
        notification_sender = telegram_adapter.TelegramNotifier(telegram_token, telegram_chat_id)
    notifications = (
        notifications_adapter.Notifications(notification_queue, notification_sender, clock)
        if notification_sender is not None
        else None
    )
    generation_store = generation_store_adapter.SqliteGenerationStore(uow_factory, ids)
    review_store = review_store_adapter.SqliteReviewStore(uow_factory, ids, clock)
    review_workflow_store = review_workflows_adapter.SqliteReviewWorkflowStore(uow_factory, ids)
    reschedule_store = review_workflows_adapter.SqliteRescheduleStore(uow_factory, ids)
    approve_group = approve_group_adapter.ApproveGroup(review_workflow_store, clock)
    reject_revision = reject_revision_adapter.RejectRevision(review_workflow_store, clock, ids)
    revoke_approval = revoke_approval_adapter.RevokeApproval(review_workflow_store, clock, ids)
    cancel_delivery = cancel_delivery_adapter.CancelDelivery(review_workflow_store, clock)
    reschedule_slot = reschedule_slot_adapter.RescheduleSlot(reschedule_store, clock, ids)
    candidate_store = candidate_store_adapter.SqliteCandidateStore(uow_factory)
    channel_environment = "production" if settings.env.lower() == "production" else "test"
    token_issuer = _LazyCapabilityIssuer(settings.capability_keys)
    scheduler_store = scheduler_store_adapter.SqlitePublishSchedulerStore(
        uow_factory, channel_environment, lambda: token_issuer.active_key_id
    )
    enqueue_due = enqueue_adapter.EnqueueDue(scheduler_store, token_issuer, ids)
    expire_overdue = overdue_adapter.ExpireOverdue(scheduler_store, ids)
    publishing_policy = policy_adapter.PublishingPolicy(
        window_minutes=30,
        grant_ttl_seconds=60,
        receipt_grace_minutes=15,
        redeliver_after_ack_minutes=5,
        max_transport_attempts=8,
        verify_delay_minutes=5,
        unknown_escalation_minutes=60,
    )
    dispatch_store = dispatch_store_adapter.SqliteDispatchStore(
        uow_factory,
        channel_environment,
        settings.make_webhook_urls,
        token_issuer,
        redeliver_after_ack_minutes=publishing_policy.redeliver_after_ack_minutes,
    )
    dispatch_outbox = dispatch_adapter.DispatchOutbox(
        dispatch_store,
        transport_adapter.HttpTransport(clock),
        _LazyMediaUrlIssuer(settings.public_base_url, settings.capability_keys),
        envelope_adapter.MakeEnvelopeBuilder(),
        policy=publishing_policy,
        rng=random.uniform,
    )
    authorize_store = authorize_store_adapter.SqliteAuthorizePublishStore(
        uow_factory, channel_environment, clock
    )
    authorize_publish = authorize_adapter.AuthorizePublish(
        authorize_store,
        token_issuer,
        _LazyLocalMediaVerifier(settings.media_root),
        clock,
        ids,
        publishing_policy,
    )
    receipt_store = receipt_store_adapter.SqliteReceiptStore(uow_factory)
    receive_receipt = receive_receipt_adapter.ReceiveReceipt(receipt_store, clock, ids)
    apply_receipt = apply_receipt_adapter.ApplyReceipt(
        receipt_store, clock, ids, _NoVerifiedMakeErrorClasses()
    )
    watch_receipt_timeouts = receipt_timeout_adapter.WatchReceiptTimeouts(
        receipt_store, clock, ids
    )

    process_receipt_jobs = process_receipt_jobs_adapter.ProcessReceiptJobs(
        receipt_store, apply_receipt, clock
    )
    verification_store = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.verification_store"
    ).SqliteVerificationStore(uow_factory, channel_environment)
    verify_publication = import_module(
        "growth_engine.application.verification.verify_publication"
    ).VerifyPublication(
        verification_store,
        import_module("growth_engine.adapters.outbound.meta.publication_reader").MetaPublicationReader(
            settings.meta_read_tokens
        ),
        clock,
        ids,
    )
    process_verification_jobs = import_module(
        "growth_engine.application.verification.process_verification_jobs"
    ).ProcessVerificationJobs(verification_store, verify_publication, clock)
    heartbeat = heartbeat_adapter.Heartbeat(
        settings.heartbeat_url,
        publish_lane_adapter.UrllibHeartbeatSender(),
    )
    expiry_monitor_type = import_module(
        "growth_engine.application.ops.meta_token_expiry"
    ).MetaTokenExpiryMonitor
    meta_token_expiry_monitor = expiry_monitor_type(
        settings.meta_token_expiries,
        settings.meta_data_access_expiries,
        notification_queue,
        clock.now_ms,
    )
    production_token_expiry_handler = (
        {"meta_token_expiry": meta_token_expiry_monitor.execute}
        if settings.env.lower() == "production"
        else {}
    )
    def enqueue_due_tick():
        result = enqueue_due.execute(clock.now_ms())
        logger = logging.getLogger("growth_engine.publish")
        for delivery_id in result.enqueued_delivery_ids:
            logger.info("enqueue-due delivery_id=%s outcome=COMMAND_CREATED", delivery_id)
        return result

    def expire_overdue_tick():
        result = expire_overdue.execute(clock.now_ms())
        logger = logging.getLogger("growth_engine.publish")
        for delivery_id in result.expired_delivery_ids:
            logger.info("expire-overdue delivery_id=%s outcome=EXPIRED reason=deadline_passed", delivery_id)
        for delivery_id, reason in zip(result.skipped_delivery_ids, result.skip_reasons, strict=True):
            logger.info("expire-overdue delivery_id=%s outcome=SKIPPED reason=%s", delivery_id, reason)
        return result

    worker_tasks = publish_lane_adapter.build_publish_tasks(
        {
            "enqueue_due": enqueue_due_tick,
            "expire_overdue": expire_overdue_tick,
            "dispatch_outbox": lambda: dispatch_outbox.execute(clock.now_ms()),
            "apply_receipts": process_receipt_jobs.execute,
            "receipt_timeouts": watch_receipt_timeouts.execute,
            "verify_publications": process_verification_jobs.execute,
            "database_health": readiness_check,
            "heartbeat": heartbeat.execute,
            **({"notifications": lambda: notifications.dispatch()} if notifications is not None else {}),
            **production_token_expiry_handler,
        }
    )
    worker_loop = worker_loop_adapter.WorkerLoop(
        worker_tasks,
        clock,
        on_error=lambda task, error: logging.getLogger("growth_engine.publish").error(
            "publish task failed: task=%s error_type=%s", task.name, type(error).__name__
        ),
    )
    publish_lane = publish_lane_adapter.PublishLane(
        worker_loop,
        Path(settings.db_path).parent / "publish.lock",
    )
    collect_metrics = None
    if metrics_source is not None:
        collector_adapter = import_module("growth_engine.application.analytics.collect_metrics")
        collect_metrics = collector_adapter.CollectMetrics(uow_factory, metrics_source, ids, clock)

    repo_root = Path(__file__).resolve().parents[1]
    cadence_policy, budget_policy, cost_estimates = _load_generation_policies(repo_root)
    ensure_slots = ensure_slots_adapter.EnsureSlots(generation_store, clock, ids)
    lane_store = lane_store_adapter.SqliteRunLanesStore(
        uow_factory,
        ensure_slots,
        cadence_policy,
        environment=channel_environment,
        timezone_name=cadence_policy.timezone,
    )
    lane_generation_store = generation_store_adapter.SqliteGenerationStore(
        uow_factory,
        ids,
        reserve_drafts=False,
    )
    model_policy = import_module("yaml").safe_load(
        (repo_root / "config" / "projects" / "venho_hotel" / "growth" / "model_policy.yaml").read_text(
            encoding="utf-8"
        )
    ) or {}
    image_config_path, legacy_assets_root = _legacy_image_library_paths(settings, repo_root, project_config)
    try:
        image_library = local_image_library_adapter.LocalLegacyImageLibrary.from_yaml(
            image_config_path,
            root=legacy_assets_root,
        )
    except FileNotFoundError:
        if str(getattr(settings, "env", "")).lower() != "production":
            raise
        # Keep the dashboard/API available; production doctor and generation remain fail-closed.
        image_library = local_image_library_adapter.LocalLegacyImageLibrary(legacy_assets_root, {})
    generator = legacy_generator_adapter.LegacyGeneratorAdapter(
        repo_root=repo_root,
        image_library=image_library,
        image_alternatives_enabled=bool(model_policy.get("image_alternatives_enabled", False)),
        topic_ideas=(
            import_module("growth_engine.adapters.outbound.legacy.topic_ideas").SeasonalTopicIdeas(
                config_root=repo_root / "config" / "projects"
            )
            if model_policy.get("topic_ideation_enabled") is True
            else None
        ),
    )
    fact_source = legacy_fact_adapter.LegacyFactSource(
        project="venho_hotel", data_root=repo_root / "data" / "projects"
    )
    media_store = _LazyLocalMediaWriter(settings.media_root)
    asset_ingestor = ingest_asset_adapter.IngestAsset(
        uow_factory,
        media_store,
        clock,
        ids,
    )
    repair_store = p4_media_repair_store_adapter.SqliteP4MediaRepairStore(
        uow_factory,
        ids,
        environment=channel_environment,
        transform_version_for_facebook=pillow_processor_adapter.transform_version(
            import_module("growth_engine.domain.media.media_policy").FACEBOOK_PHOTO_V1
        ),
    )
    repair_slot_media = repair_slot_media_adapter.RepairSlotMedia(
        repair_store,
        image_library,
        asset_ingestor,
        clock,
        environment=channel_environment,
        reference_subjects=_legacy_reference_subjects(repo_root),
    )
    dashboard_reads = dashboard_reads_adapter.SqliteDashboardReads(
        uow_factory,
        environment=channel_environment,
        now_ms=clock.now_ms,
        media_store=media_store,
    )
    slot_views = slot_views_adapter.GetSlotViews(dashboard_reads)
    incident_views = incident_views_adapter.GetIncidentViews(dashboard_reads)
    review_snapshot = review_snapshot_adapter.BuildReviewSnapshot(
        review_store,
        preview_url_builder=lambda sha: f"/api/growth/v2/assets/preview/{sha}",
    )
    create_revision = create_revision_adapter.CreateRevision(review_store, clock, ids)
    request_revision = import_module("growth_engine.application.review.request_revision").RequestRevision(
        import_module(
            "growth_engine.adapters.outbound.persistence.sqlite.revision_requests"
        ).SqliteRevisionRequestStore(uow_factory),
        create_revision,
        clock,
        ids,
    )
    controls = controls_adapter.ControlsUseCase(
        uow_factory, clock, ids, environment=channel_environment
    )
    dashboard_asset_store = dashboard_asset_store_adapter.SqliteDashboardAssetUploadStore(
        uow_factory
    )
    dashboard_upload_asset = upload_asset_adapter.UploadAsset(
        asset_ingestor,
        dashboard_asset_store,
        ids=ids,
        now_ms=clock.now_ms,
    )
    dashboard_api = dashboard_api_adapter.DashboardApi(
        reads=dashboard_reads,
        slot_views=slot_views,
        incident_views=incident_views,
        review_snapshot=review_snapshot,
        request_revision=request_revision,
        reschedule_slot=reschedule_slot,
        approve_group=approve_group,
        reject_revision=reject_revision,
        revoke_approval=revoke_approval,
        cancel_delivery=cancel_delivery,
        decide_candidate=decide_adapter.DecideCandidate(candidate_store, clock, ids),
        controls=controls,
        upload_asset=dashboard_upload_asset,
        clock=clock,
        fanout_child=import_module("growth_engine.adapters.outbound.persistence.sqlite.fanout_store").SqliteFanOutStore(
            uow_factory, ids, channel_environment
        ).is_child,
    )
    generate_package = generate_package_adapter.GeneratePackage(
        lane_generation_store,
        generator,
        fact_source,
        asset_ingestor,
        clock,
        ids,
        budget_policy=budget_policy,
        cost_estimates=cost_estimates,
    )
    package_factory = jobs_lane_adapter.GeneratePackageLaneFactory(
        generate_package,
        lane_store,
        package_spec_hash=_generation_spec_hash(repo_root),
    )
    reserve_target = reserve_target_adapter.ReserveTarget(generation_store, clock, ids)
    weekend_store = import_module(
        "growth_engine.adapters.outbound.persistence.sqlite.weekend_store"
    ).SqliteWeekendStore(uow_factory)
    run_lanes = lanes_adapter.RunLanes(lane_store, package_factory, reserve_target, clock, weekend=weekend_store)
    weekend_events = import_module("growth_engine.application.content.weekend_events")
    weekend_source = import_module("growth_engine.adapters.outbound.legacy.weekend_event_source")
    weekend_finder = weekend_source.WeekendEventSource(
        weekend_source.load_weekend_config(repo_root / "config" / "projects")
    )
    weekend_ingest = ingest_adapter.IngestCandidate(candidate_store, clock, ids)
    scan_weekend_events = weekend_events.ScanWeekendEvents(
        weekend_finder,
        weekend_store,
        weekend_ingest,
        notification_queue,
        clock,
        weekend_events.ScanPolicy(
            blocked_terms=weekend_finder.blocked_terms, max_candidates=weekend_finder.max_candidates
        ),
    )
    check_weekend_decision = weekend_events.CheckWeekendDecision(weekend_store, notification_queue, clock)
    decide_saturday = weekend_events.DecideSaturday(
        weekend_store, weekend_ingest, decide_adapter.DecideCandidate(candidate_store, clock, ids), clock
    )
    prepare_variant = prepare_variant_adapter.PrepareVariant(
        uow_factory,
        media_store,
        pillow_processor_adapter.PillowImageProcessor(),
        clock,
        ids,
    )
    qc_evaluator = legacy_qc_adapter.LegacyQcAdapter(
        media_store,
        base_dir=repo_root,
        provider="openai",
    )
    evaluate_qc = evaluate_qc_adapter.EvaluateQc(
        uow_factory,
        qc_evaluator,
        clock,
        ids,
        budget_policy=budget_policy,
        cost_estimate_minor=cost_estimates["vision_qc_minor"],
    )
    content_jobs_worker = content_jobs_adapter.ContentJobsWorker(
        uow_factory,
        clock,
        ids,
        media_store,
        package_factory,
        reserve_target,
        prepare_variant,
        evaluate_qc,
        create_revision,
        pillow_processor_adapter.transform_version,
        environment=channel_environment,
    )
    fan_out_posts = import_module("growth_engine.application.content.fan_out").FanOutPosts(
        import_module("growth_engine.adapters.outbound.persistence.sqlite.fanout_store").SqliteFanOutStore(
            uow_factory, ids, channel_environment
        ),
        reserve_target=reserve_target,
        prepare_variant=prepare_variant,
        transform_version=pillow_processor_adapter.transform_version,
        derive_qc=evaluate_qc.derive_for_rendition,
        create_revision=create_revision,
        revoke_approval=revoke_approval,
        clock=clock,
        accept_upload=evaluate_qc.accept_upload,
    )
    queue_slot_generation = queue_slot_adapter.QueueSlotGeneration(
        uow_factory,
        ensure_slots,
        cadence_policy,
        clock,
        ids,
        environment=channel_environment,
    )
    cutover_readiness = cutover_readiness_adapter.CutoverReadiness(settings.db_path, now_ms=clock.now_ms)

    def report_jobs_error(task: Any, error: Exception) -> None:
        now_ms = clock.now_ms()
        incident_type = "JOBS_LANE_TASK_FAILED"
        incident = import_module("growth_engine.domain.ops.incident").Incident(
            id=ids.new_id(),
            type=incident_type,
            fingerprint=import_module("growth_engine.domain.ops.incident").incident_fingerprint(
                incident_type, None, task.name
            ),
            channel_id=None,
            ref=task.name,
            severity=import_module("growth_engine.domain.ops.incident").IncidentSeverity.HIGH,
            state=import_module("growth_engine.domain.ops.incident").IncidentState.OPEN,
            first_seen_at_ms=now_ms,
            last_seen_at_ms=now_ms,
        )
        with uow_factory().begin_immediate() as tx:
            tx.incidents.open_or_touch(
                incident,
                details_json=json.dumps({"error_class": type(error).__name__}, separators=(",", ":")),
            )
        logging.getLogger("growth_engine.jobs").error(
            "jobs lane task failed: task=%s error_type=%s", task.name, type(error).__name__
        )

    def production_controls_allow_generation() -> bool:
        with uow_factory().read_only() as tx:
            controls = tx.controls.get(channel_environment)
        return bool(
            controls is not None
            and controls.mode.value != "DISABLED"
            and not controls.global_pause
        )

    def recurring_generation(handler: Callable[[], Any]) -> Callable[[], Any]:
        return jobs_lane_adapter.gate_production_generation(
            handler,
            environment=channel_environment,
            controls_allow_generation=production_controls_allow_generation,
        )

    jobs_handlers = {
        "ensure_slots": recurring_generation(lambda: lane_store.ensure_slots(clock.now_ms(), horizon_days=14)),
        "weekly": recurring_generation(lambda: run_lanes.run_weekly(horizon_days=14)),
        "fast": recurring_generation(lambda: run_lanes.run_fast(horizon_days=14)),
        "replacement": recurring_generation(lambda: run_lanes.run_replacement(horizon_days=14)),
        "content_jobs": lambda: content_jobs_worker.process_once(limit=20),
        # Copying reviewed fb_hanoi posts makes no paid call, so it also runs while generation is paused.
        "fan_out": lambda: fan_out_posts.execute(),
        # Tavily/Gemini cost money: paused or disabled production means no scan.
        "weekend_scan": recurring_generation(lambda: scan_weekend_events.execute()),
        # Only reads and alerts Harry, so it keeps running while paused.
        "weekend_check": lambda: check_weekend_decision.execute(),
    }
    if notifications is not None:
        jobs_handlers["daily_digest"] = lambda: reminders.enqueue_daily_digest(clock.now_ms())
        if dashboard_base_url.startswith("https://"):
            jobs_handlers["reminders"] = lambda: reminders.tick(clock.now_ms())
    if collect_metrics is not None:
        jobs_handlers["metrics"] = lambda: collect_metrics.execute(clock.now_ms())
    jobs_tasks = jobs_lane_adapter.build_jobs_tasks(jobs_handlers)
    jobs_loop = worker_loop_adapter.WorkerLoop(
        jobs_tasks,
        clock,
        on_error=report_jobs_error,
    )
    jobs_lane = jobs_lane_adapter.JobsLane(jobs_loop)
    return Container(
        settings=settings,
        uow_factory=uow_factory,
        migration_service=SqliteMigrationService(connect, migration_runner_type),
        legacy_import_service=legacy_adapter.LegacyImportDryRun(),
        doctor_service=DoctorService(
            settings,
            connect=connect,
            migration_runner=migration_runner_type,
            sqlite_version_check=connection_adapter.check_sqlite_version,
            sqlite_version_error=connection_adapter.SQLiteVersionError,
            meta_token_expiry_monitor=meta_token_expiry_monitor,
            repo_root=repo_root,
        ),
        analytics_views=analytics_views,
        channel_reconcile_store=channel_reconcile_store,
        insights_repository=insights_repository,
        generation_store=generation_store,
        review_store=review_store,
        review_data_reader=review_store,
        dashboard_api=dashboard_api,
        operator_controls=controls,
        approve_group=approve_group,
        reject_revision=reject_revision,
        revoke_approval=revoke_approval,
        cancel_delivery=cancel_delivery,
        reschedule_slot=reschedule_slot,
        ensure_slots=ensure_slots,
        generate_package=generate_package,
        image_library=image_library,
        repair_slot_media=repair_slot_media,
        resolve_p4_qc_unknown=resolve_p4_qc_adapter.ResolveP4QcUnknown(
            uow_factory, now_ms=clock.now_ms, id_factory=ids.new_id
        ),
        reprocess_p4_qc_evidence=reprocess_p4_qc_adapter.ReprocessP4QcEvidence(
            uow_factory,
            qc_evaluator,
            create_revision,
            now_ms=clock.now_ms,
            id_factory=ids.new_id,
        ),
        requeue_assembly=requeue_assembly_adapter.RequeueAssembly(
            uow_factory, environment=channel_environment, now_ms=clock.now_ms, id_factory=ids.new_id
        ),
        prepare_variant=prepare_variant,
        evaluate_qc=evaluate_qc,
        content_jobs_worker=content_jobs_worker,
        queue_slot_generation=queue_slot_generation,
        cutover_readiness=cutover_readiness,
        run_lanes=run_lanes,
        scan_weekend_events=scan_weekend_events,
        check_weekend_decision=check_weekend_decision,
        decide_saturday=decide_saturday,
        weekend_store=weekend_store,
        readiness_check=readiness_check,
        ingest_candidate=ingest_adapter.IngestCandidate(candidate_store, clock, ids),
        ingest_asset=asset_ingestor,
        decide_candidate=decide_adapter.DecideCandidate(candidate_store, clock, ids),
        expire_candidates=expire_adapter.ExpireCandidates(candidate_store, clock),
        enqueue_due=enqueue_due,
        expire_overdue=expire_overdue,
        authorize_publish=authorize_publish,
        receive_receipt=receive_receipt,
        apply_receipt=apply_receipt,
        process_receipt_jobs=process_receipt_jobs,
        process_verification_jobs=process_verification_jobs,
        fan_out_posts=fan_out_posts,
        watch_receipt_timeouts=watch_receipt_timeouts,
        receipt_store=receipt_store,
        dispatch_store=dispatch_store,
        dispatch_outbox=dispatch_outbox,
        publishing_policy=publishing_policy,
        publish_lane=publish_lane,
        jobs_lane=jobs_lane,
        collect_metrics=collect_metrics,
        notification_queue=notification_queue,
        notifications=notifications,
        reminders=reminders,
        backup_service=backup_adapter.SqliteBackup(),
        restore_service=restore_adapter.RestoreBackup(),
    )


def _is_required(value: str) -> bool:
    return not value.strip() or _REQUIRED in value


def _load_generation_policies(repo_root: Path) -> tuple[Any, Any, dict[str, int]]:
    yaml = import_module("yaml")

    project = repo_root / "config" / "projects" / "venho_hotel"
    cadence = yaml.safe_load((project / "growth" / "cadence_policy.yaml").read_text(encoding="utf-8"))
    budget = yaml.safe_load((project / "growth" / "budget_policy.yaml").read_text(encoding="utf-8"))
    costs = yaml.safe_load((project / "growth" / "paid_call_costs.yaml").read_text(encoding="utf-8"))
    weekday = {name: index for index, name in enumerate(("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))}
    cadence_domain = import_module("growth_engine.domain.scheduling.cadence")

    rules = tuple(
        cadence_domain.CadenceRule(
            weekday[str(item["day"]).casefold()], str(item["type"]), str(item["lane"])
        )
        for item in cadence["slots"]
    )
    cadence_policy = cadence_domain.CadencePolicy(
        version=int(cadence["version"]),
        project_id="venho_hotel",
        timezone=str(cadence["timezone"]),
        publish_time=str(cadence["publish_time"]),
        rules=rules,
    )
    budget_policy = type("GrowthBudgetPolicy", (), {
        "monthly_cap_minor": int(budget["monthly_cap_minor"]),
        "currency": str(budget["currency"]),
    })()
    cost_estimates = {
        key: int(costs[key])
        for key in ("text_generation_minor", "topic_ideation_minor", "image_generation_minor", "vision_qc_minor")
    }
    return cadence_policy, budget_policy, cost_estimates


def _generation_spec_hash(repo_root: Path) -> str:
    import hashlib

    paths = (
        "config/projects/venho_hotel/content/content_pillars.yaml",
        "config/projects/venho_hotel/growth/cadence_policy.yaml",
        "config/projects/venho_hotel/growth/model_policy.yaml",
        "config/projects/venho_hotel/growth/paid_call_costs.yaml",
        "config/projects/venho_hotel/growth_engine/channels.yaml",
    )
    digest = hashlib.sha256()
    for relative in paths:
        path = repo_root / relative
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()

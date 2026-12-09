from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from datetime import date
from importlib import import_module
from pathlib import Path
from typing import Protocol

import typer

from growth_engine.settings import Settings



app = typer.Typer()
backup_cli = typer.Typer(help="Create an encrypted Growth Engine backup.")
app.add_typer(backup_cli, name="backup")
saturday_cli = typer.Typer(help="Saturday slot: real weekend events verified by Harry.")
app.add_typer(saturday_cli, name="saturday")


class MigrationService(Protocol):
    def run(self, db_path: Path, check: bool) -> str: ...


class LegacyImportService(Protocol):
    def run(self, source_dir: Path, report_path: Path) -> str: ...

    def apply(self, source_dir: Path, database_path: Path, report_path: Path) -> str: ...


@app.callback()
def main(ctx: typer.Context) -> None:
    """Growth Engine command line."""
    if ctx.obj is None:
        ctx.obj = {}


@app.command()
def migrate(
    ctx: typer.Context,
    check: bool = typer.Option(False, "--check", help="Verify schema without applying migrations."),
) -> None:
    settings = Settings.from_env()
    configured_path = Path(settings.db_path)
    if "REQUIRED_FROM_P0" in str(configured_path) or not str(configured_path).strip():
        raise typer.BadParameter("configure GE_DB_PATH before running migrations")
    service = ctx.obj.get("migration_service") if isinstance(ctx.obj, dict) else None
    if service is None:
        from growth_engine.bootstrap import build_container

        service = build_container(settings).migration_service
    typer.echo(service.run(configured_path, check))


@app.command("legacy-import")
def legacy_import(
    ctx: typer.Context,
    source: Path = typer.Option(..., "--source", help="Directory containing read-only legacy snapshots."),
    report: Path = typer.Option(..., "--report", help="Markdown import report output path."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Import only into a disposable database."),
    apply: bool = typer.Option(False, "--apply", help="Apply an approved delta to an existing migrated database."),
    target_database: Path | None = typer.Option(
        None,
        "--target-db",
        help="Existing, fully migrated SQLite target; required with --apply.",
    ),
) -> None:
    if dry_run == apply:
        raise typer.BadParameter("choose exactly one of --dry-run or --apply")
    if dry_run and target_database is not None:
        raise typer.BadParameter("--target-db is only valid with --apply")
    if apply and target_database is None:
        raise typer.BadParameter("--apply requires --target-db for an existing migrated SQLite database")
    service = ctx.obj.get("legacy_import_service") if isinstance(ctx.obj, dict) else None
    if service is None:
        from growth_engine.bootstrap import build_container

        service = build_container(Settings.from_env()).legacy_import_service
    try:
        if apply:
            typer.echo(service.apply(source, target_database, report))
        else:
            typer.echo(service.run(source, report))
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error


@app.command()
def openapi(
    out: Path = typer.Option(..., "--out", help="Write generated OpenAPI JSON to this path."),
) -> None:
    """Generate the API contract without opening DB or external services."""
    try:
        from types import SimpleNamespace

        from growth_engine.adapters.inbound.api.app import create_app
    except ImportError as error:
        typer.echo("Install the [api] extra to generate the OpenAPI contract.", err=True)
        raise typer.Exit(code=1) from error
    document = create_app(SimpleNamespace()).openapi()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    typer.echo(f"OpenAPI written: {out}")


@app.command()
def doctor(
    pre_switch: bool = typer.Option(False, "--pre-switch", help="Run checks before switching a release."),
) -> None:
    from growth_engine.bootstrap import build_container

    try:
        container = build_container(Settings.from_env())
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    report = container.doctor_service.run(pre_switch=pre_switch)
    typer.echo(report.render())
    if report.failed:
        raise typer.Exit(code=1)


@app.command()
def api(
    host: str = typer.Option("127.0.0.1", "--host", help="API bind address."),
    port: int = typer.Option(8021, "--port", min=1, max=65535, help="API bind port."),
) -> None:
    from growth_engine.adapters.inbound.api.app import create_app
    from growth_engine.bootstrap import build_container

    try:
        container = build_container(Settings.from_env())
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    try:
        uvicorn = import_module("uvicorn")
    except ImportError as error:
        typer.echo("Install the [api] extra to run the API command.", err=True)
        raise typer.Exit(code=1) from error
    uvicorn.run(create_app(container), host=host, port=port)


@app.command()
def worker(
    lane: str = typer.Option(..., "--lane", help="Worker lane to run."),
) -> None:
    """Run the publish or content-jobs lane."""
    if lane not in {"publish", "jobs"}:
        raise typer.BadParameter("lane must be 'publish' or 'jobs'")
    logging.basicConfig(
        level=logging.INFO,
        force=True,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = Settings.from_env()
    if not settings.db_path.strip() or "REQUIRED_FROM_P0" in settings.db_path:
        raise typer.BadParameter("configure GE_DB_PATH before running the worker")
    from growth_engine.bootstrap import build_container

    container = build_container(settings)
    worker_lane = container.publish_lane if lane == "publish" else container.jobs_lane
    raise typer.Exit(code=worker_lane.run_forever())


@app.command("prepare-slot")
def prepare_slot(
    local_date: str = typer.Option(..., "--date", help="Configured slot date in YYYY-MM-DD."),
    channel: str = typer.Option("fb_hanoi", "--channel", help="Use fb_hanoi under DISABLED or group under paused LIVE_MANUAL."),
) -> None:
    """Queue one content-only production slot with global pause active."""
    settings = Settings.from_env()
    from growth_engine.bootstrap import build_container

    try:
        parsed_date = date.fromisoformat(local_date)
        container = build_container(settings)
        result = container.queue_slot_generation.execute(parsed_date, channel_key=channel)
    except (ValueError, RuntimeError, OSError) as error:
        typer.echo(json.dumps({"result": "BLOCKED", "reason": type(error).__name__}), err=True)
        raise typer.Exit(code=1) from error
    typer.echo(json.dumps({
        "result": "QUEUED",
        "slot_id": result.slot_id,
        "job_id": result.job_id,
        "state": result.state,
        "replayed": result.replayed,
    }, ensure_ascii=False, sort_keys=True))


@app.command("fan-out")
def fan_out(
    dry_run: bool = typer.Option(True, "--dry-run/--apply", help="List what would change (default) or apply it."),
    include_disabled: bool = typer.Option(False, "--include-disabled", help="Also list slots for channels still disabled."),
    withdraw: bool = typer.Option(False, "--withdraw", help="Rollback: cancel future fan-out copies (disable the channels first)."),
) -> None:
    """Copy each future fb_hanoi post to fb_venho and ig_venho; no AI call."""
    from growth_engine.bootstrap import build_container

    container = build_container(Settings.from_env())
    if withdraw:
        result = container.fan_out_posts.withdraw(dry_run=dry_run)
    else:
        result = container.fan_out_posts.execute(dry_run=dry_run, include_disabled=include_disabled)
    typer.echo(json.dumps({
        "mode": ("withdraw-" if withdraw else "") + ("dry-run" if dry_run else "apply"),
        "actions": [action.as_dict() for action in result.actions],
        "applied": len(result.applied),
        "failed": [{**action.as_dict(), "error": error} for action, error in result.failed],
    }, ensure_ascii=False, sort_keys=True, indent=1))
    if result.failed:
        raise typer.Exit(code=1)


@saturday_cli.command("scan")
def saturday_scan(
    dry_run: bool = typer.Option(True, "--dry-run/--apply", help="List candidates (default) or store them for Harry."),
) -> None:
    """Search this week's Saturday–Sunday events (paid: Tavily + one Gemini call)."""
    from dataclasses import asdict

    from growth_engine.bootstrap import build_container

    result = build_container(Settings.from_env()).scan_weekend_events.execute(dry_run=dry_run)
    typer.echo(json.dumps(asdict(result), ensure_ascii=False, indent=1, default=str))


@saturday_cli.command("status")
def saturday_status(
    local_date: str = typer.Option(..., "--date", help="Saturday in YYYY-MM-DD."),
) -> None:
    """Show what decides a Saturday slot: an approved event, a fallback, a skip, or nothing yet."""
    from growth_engine.bootstrap import build_container
    from growth_engine.domain.content.weekend_event import WeekendWindow

    saturday = _saturday(local_date)
    container = build_container(Settings.from_env())
    window = WeekendWindow(saturday, date.fromordinal(saturday.toordinal() + 1))
    decision = container.weekend_store.weekend_decision(window)
    typer.echo(json.dumps({
        "saturday": saturday.isoformat(),
        "decision": None if decision is None else {
            "source": decision.source, "state": decision.state,
            "candidate_id": decision.candidate_id, "payload": decision.payload,
        },
    }, ensure_ascii=False, indent=1))


@saturday_cli.command("fallback")
def saturday_fallback(
    local_date: str = typer.Option(..., "--date", help="Saturday in YYYY-MM-DD."),
    reason: str = typer.Option(..., "--reason", help="Why Harry chose the fallback topic."),
    operator_confirmed: str = typer.Option(..., "--operator-confirmed", help="Must equal fallback:YYYY-MM-DD."),
) -> None:
    """Harry chose a fallback topic: the post is written as a general weekend post marked DỰ PHÒNG."""
    _decide_saturday(local_date, "fallback", reason, operator_confirmed)


@saturday_cli.command("skip")
def saturday_skip(
    local_date: str = typer.Option(..., "--date", help="Saturday in YYYY-MM-DD."),
    reason: str = typer.Option(..., "--reason", help="Why Harry dropped the slot."),
    operator_confirmed: str = typer.Option(..., "--operator-confirmed", help="Must equal skip:YYYY-MM-DD."),
) -> None:
    """Harry dropped this Saturday: nothing is written for it."""
    _decide_saturday(local_date, "skip", reason, operator_confirmed)


def _saturday(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise typer.BadParameter("date must be YYYY-MM-DD") from error
    if parsed.weekday() != 5:
        raise typer.BadParameter("date must be a Saturday")
    return parsed


def _decide_saturday(local_date: str, choice: str, reason: str, operator_confirmed: str) -> None:
    from growth_engine.bootstrap import build_container

    saturday = _saturday(local_date)
    if operator_confirmed != f"{choice}:{saturday.isoformat()}":
        raise typer.BadParameter(f"--operator-confirmed must be {choice}:{saturday.isoformat()}")
    container = build_container(Settings.from_env())
    result = container.decide_saturday.execute(saturday, choice=choice, actor="production-operator", reason=reason)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=1))


@app.command("repair-p4-media")
def repair_p4_media(
    local_date: str = typer.Option(..., "--date", help="Existing P4 DRAFT slot date in YYYY-MM-DD."),
    channel: str = typer.Option("fb_hanoi", "--channel", help="P4 recovery is limited to fb_hanoi."),
    reference_asset_id: str | None = typer.Option(None, "--reference-asset-id", help="Catalog reference group matching the draft scene; prompted if omitted."),
) -> None:
    """Attach an allowlisted image to an existing DRAFT without regenerating its text package."""
    from growth_engine.bootstrap import build_container

    try:
        parsed_date = date.fromisoformat(local_date)
        container = build_container(Settings.from_env())
        allowed_references = sorted(container.repair_slot_media.allowed_reference_ids)
        if not allowed_references:
            raise ValueError(
                "no reviewed local image paths are configured in the image library"
            )
        preview = container.repair_slot_media.preview_context(
            parsed_date,
            channel_key=channel,
        )
        typer.echo(json.dumps({
            "draft_delivery_id": preview["delivery_id"],
            "topic_key": preview["topic_key"],
            "brief": preview["brief"],
            "available_reference_groups": allowed_references,
        }, ensure_ascii=False, sort_keys=True), err=True)
        chosen_reference = reference_asset_id or typer.prompt(
            "Legacy reference asset ID (" + ", ".join(allowed_references) + ")"
        )
        if chosen_reference not in allowed_references:
            raise ValueError("selected reference group is not in the reviewed image allowlist")
        result = container.repair_slot_media.execute(
            parsed_date,
            channel_key=channel,
            reference_asset_id=chosen_reference,
        )
    except (ValueError, RuntimeError, OSError) as error:
        typer.echo(json.dumps({
            "result": "BLOCKED",
            "reason": type(error).__name__,
            "message": _safe_cli_error(error),
        }, ensure_ascii=False, sort_keys=True), err=True)
        raise typer.Exit(code=1) from error
    typer.echo(json.dumps({
        "result": "QUEUED",
        "delivery_id": result.delivery_id,
        "asset_id": result.asset_id,
        "source_sha256": result.source_sha256,
        "source_relative_path": result.source_relative_path,
        "reference_asset_id": result.reference_asset_id,
        "prepare_job_id": result.prepare_job_id,
        "assemble_job_id": result.assemble_job_id,
        "requeued": result.requeued,
        "text_package_regenerated": False,
    }, ensure_ascii=False, sort_keys=True))


def _require_p4_confirmation(
    preflight_only: bool, supplied: str | None, action: str, job_id: str
) -> None:
    if (preflight_only and supplied is None) or (
        not preflight_only and supplied == f"{action}:{job_id}"
    ):
        return
    typer.echo(json.dumps({
        "result": "BLOCKED",
        "code": "ERR_GC2_OPERATOR_CONFIRMATION_REQUIRED",
        "reason": "run the operator wrapper for confirmation of this action and job",
    }), err=True)
    raise typer.Exit(code=2)


def _generation_operator(ctx, job_id, action, preflight_only, operator_confirmed, actual_minor=None):
    from growth_engine.application.content.generate_package import (
        GeneratePackageCommand, GenerationPostResponseFailed,
    )
    from growth_engine.application.dto import DraftRequest

    if action != "STATUS":
        _require_p4_confirmation(preflight_only, operator_confirmed, action, job_id)
    try:
        settings = Settings.from_env()
        if settings.env != "production":
            raise ValueError("generation_recovery_requires_production")
        container = _container(ctx, settings)
        store = container.generation_store
        status, recovery = store.operator_job(
            job_id, action=action, now_ms=time.time_ns() // 1_000_000,
            actual_minor=actual_minor, apply=action == "RESOLVE" and not preflight_only,
        )
        if action == "REPROCESS" and not preflight_only and recovery is not None:
            payload = recovery["payload"]
            command = GeneratePackageCommand(
                request=DraftRequest("venho_hotel", payload["slot_id"], payload["lane"], recovery["at_ms"]),
                package_spec_hash=payload["package_spec_hash"],
                generator_version=payload["generator_version"], lane=payload["lane"],
            )
            result = container.generate_package.complete_from_evidence(
                recovery["business_key"], command, recovery["evidence"], outer_job_id=job_id,
            )
            status = {"result": "REPROCESSED", "job_id": job_id, "package_id": result.package.id,
                      "provider_calls": 0, "paid_calls_created": 0}
        typer.echo(json.dumps(status, sort_keys=True))
    except (ValueError, RuntimeError, OSError, sqlite3.Error, GenerationPostResponseFailed) as error:
        reason = str(error)
        code = getattr(error, "code", "ERR_GC2_GENERATION_RECOVERY_BLOCKED")
        if not isinstance(error, GenerationPostResponseFailed) and not re.fullmatch(r"generation_[a-z_]+", reason):
            reason = type(error).__name__
        blocked = {"result": "BLOCKED", "code": code, "reason": reason}
        if reason == "generation_evidence_incomplete":
            blocked["next_step"] = "review missing draft or original media evidence before approving any new provider call"
        typer.echo(json.dumps(blocked), err=True)
        raise typer.Exit(code=1) from None


@app.command("resolve-generation-unknown")
def resolve_generation_unknown(
    ctx: typer.Context,
    job_id: str = typer.Option(..., "--job"),
    actual_minor: int = typer.Option(..., "--actual-minor", min=0),
    preflight_only: bool = typer.Option(False, "--preflight-only"),
    operator_confirmed: str | None = typer.Option(None, "--operator-confirmed", hidden=True),
) -> None:
    _generation_operator(ctx, job_id, "RESOLVE", preflight_only, operator_confirmed, actual_minor)


@app.command("reprocess-generation-evidence")
def reprocess_generation_evidence(
    ctx: typer.Context,
    job_id: str = typer.Option(..., "--job"),
    preflight_only: bool = typer.Option(False, "--preflight-only"),
    operator_confirmed: str | None = typer.Option(None, "--operator-confirmed", hidden=True),
) -> None:
    _generation_operator(ctx, job_id, "REPROCESS", preflight_only, operator_confirmed)


@app.command("generation-recovery-status")
def generation_recovery_status(ctx: typer.Context, job_id: str = typer.Option(..., "--job")) -> None:
    _generation_operator(ctx, job_id, "STATUS", True, None)


@app.command("resolve-p4-qc-unknown")
def resolve_p4_qc_unknown(
    ctx: typer.Context,
    job_id: str = typer.Option(..., "--job", help="UNKNOWN assemble_revision job ID for the 2026-11-21 P4 slot."),
    actual_minor: int | None = typer.Option(None, "--actual-minor", min=0, help="Settled legacy QC cost in VND minor units; defaults to the reserved per-call amount."),
    input_tokens: int | None = typer.Option(None, "--input-tokens", min=0, help="Provider usage evidence from the successful response."),
    output_tokens: int | None = typer.Option(None, "--output-tokens", min=0, help="Provider usage evidence from the successful response."),
    preflight_only: bool = typer.Option(False, "--preflight-only", help="Read-only operator preflight."),
    operator_confirmed: str | None = typer.Option(None, "--operator-confirmed", hidden=True),
) -> None:
    """Settle one evidenced P4 QC call and requeue exactly one controlled QC retry."""
    from growth_engine.application.ops.resolve_p4_qc_unknown import (
        P4QcResolutionError,
    )

    _require_p4_confirmation(preflight_only, operator_confirmed, "RESOLVE", job_id)
    try:
        settings = Settings.from_env()
        if settings.env.lower() != "production":
            raise P4QcResolutionError("resolution command is restricted to production")
        service = ctx.obj.get("resolve_p4_qc_unknown_service") if isinstance(ctx.obj, dict) else None
        if service is None:
            from growth_engine.bootstrap import build_container

            service = build_container(settings).resolve_p4_qc_unknown
        preview = service.preview(job_id, actual_minor=actual_minor)
        if preview.already_resolved:
            typer.echo(json.dumps({
                "result": "ALREADY_RESOLVED",
                "job_id": preview.job_id,
                "delivery_id": preview.delivery_id,
                "paid_call_id": preview.paid_call_id,
                "actual_minor": preview.actual_minor,
            }, sort_keys=True))
            return
        if (input_tokens is None) != (output_tokens is None):
            raise P4QcResolutionError("supply both --input-tokens and --output-tokens, or neither")
        if preflight_only:
            typer.echo(json.dumps({
                "preflight": "READY",
                "job_id": preview.job_id,
                "delivery_id": preview.delivery_id,
                "slot": {"date": preview.slot_date, "time": preview.slot_time, "timezone": "Asia/Ho_Chi_Minh"},
                "paid_call_id": preview.paid_call_id,
                "paid_call_state": preview.paid_call_state,
                "reserved_minor": preview.reserved_minor,
                "actual_minor": preview.actual_minor,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "publishing": "DISABLED + global_pause required",
            }, ensure_ascii=False, sort_keys=True))
            return
        result = service.execute(
            job_id,
            actual_minor=actual_minor,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
    except typer.Exit:
        raise
    except P4QcResolutionError as error:
        typer.echo(json.dumps({"result": "BLOCKED", "reason": str(error)}, ensure_ascii=False), err=True)
        raise typer.Exit(code=1) from error
    except (OSError, ValueError, RuntimeError) as error:
        typer.echo(json.dumps({"result": "BLOCKED", "reason": type(error).__name__}, ensure_ascii=False), err=True)
        raise typer.Exit(code=1) from error
    typer.echo(json.dumps({
        "result": "RESOLVED_AND_REQUEUED",
        "job_id": result.job_id,
        "delivery_id": result.delivery_id,
        "paid_call_id": result.paid_call_id,
        "actual_minor": result.actual_minor,
        "qc_retry_key": result.qc_retry_key,
        "already_resolved": result.already_resolved,
    }, ensure_ascii=False, sort_keys=True))


@app.command("reprocess-p4-qc-evidence")
def reprocess_p4_qc_evidence(
    ctx: typer.Context,
    job_id: str = typer.Option(..., "--job", help="Failed P4 assemble_revision job ID."),
    preflight_only: bool = typer.Option(False, "--preflight-only", help="Read-only operator preflight."),
    operator_confirmed: str | None = typer.Option(None, "--operator-confirmed", hidden=True),
) -> None:
    """Reprocess stored filtered P4 QC response evidence without calling a provider."""
    from growth_engine.application.ops.reprocess_p4_qc_evidence import (
        P4QcEvidenceError,
    )

    _require_p4_confirmation(preflight_only, operator_confirmed, "REPROCESS", job_id)
    try:
        settings = Settings.from_env()
        if settings.env.lower() != "production":
            raise P4QcEvidenceError("reprocessing command is restricted to production")
        service = ctx.obj.get("reprocess_p4_qc_evidence_service") if isinstance(ctx.obj, dict) else None
        if service is None:
            from growth_engine.bootstrap import build_container

            service = build_container(settings).reprocess_p4_qc_evidence
        preview = service.preview(job_id)
        if preview.already_processed:
            typer.echo(json.dumps({
                "result": "ALREADY_PROCESSED",
                "job_id": preview.job_id,
                "delivery_id": preview.delivery_id,
            }, sort_keys=True))
            return
        if preflight_only:
            typer.echo(json.dumps({
                "preflight": "READY",
                "job_id": preview.job_id,
                "delivery_id": preview.delivery_id,
                "evidence_length": preview.evidence_length,
                "readable_keys": list(preview.readable_keys),
                "provider_calls": 0,
                "paid_calls_created": 0,
                "publishing": "DISABLED + global_pause required",
            }, ensure_ascii=False, sort_keys=True))
            return
        result = service.execute(job_id)
    except typer.Exit:
        raise
    except P4QcEvidenceError as error:
        typer.echo(json.dumps({
            "result": "BLOCKED",
            "code": error.code,
            "reason": _safe_cli_error(error),
            "option_b": "one new QC call up to 400 VND requires separate operator approval; not started",
        }, ensure_ascii=False, sort_keys=True), err=True)
        raise typer.Exit(code=1) from error
    except (OSError, ValueError, RuntimeError) as error:
        typer.echo(json.dumps({
            "result": "BLOCKED",
            "code": "ERR_GC2_P4_QC_REPROCESS_FAILED",
            "reason": _safe_cli_error(error),
        }, ensure_ascii=False, sort_keys=True), err=True)
        raise typer.Exit(code=1) from error
    typer.echo(json.dumps({
        "result": "REPROCESSED",
        "job_id": result.job_id,
        "delivery_id": result.delivery_id,
        "qc_report_id": result.qc_report_id,
        "revision_id": result.revision_id,
        "already_processed": result.already_processed,
        "provider_calls": 0,
        "paid_calls_created": 0,
        "delivery_state": "IN_REVIEW",
    }, ensure_ascii=False, sort_keys=True))


@app.command("requeue-assembly")
def requeue_assembly(
    ctx: typer.Context,
    job_id: str = typer.Option(..., "--job", help="Failed assemble_revision job ID."),
    preflight_only: bool = typer.Option(False, "--preflight-only", help="Read-only operator preflight."),
    operator_confirmed: str | None = typer.Option(None, "--operator-confirmed", hidden=True),
) -> None:
    """Retry one failed draft assembly; the result still needs human approval."""
    _require_p4_confirmation(preflight_only, operator_confirmed, "REQUEUE", job_id)
    try:
        service = ctx.obj.get("requeue_assembly_service") if isinstance(ctx.obj, dict) else None
        if service is None:
            from growth_engine.bootstrap import build_container

            service = build_container(Settings.from_env()).requeue_assembly
        plan = service.preview(job_id) if preflight_only else service.execute(job_id)
    except (OSError, ValueError, RuntimeError) as error:
        typer.echo(json.dumps({
            "result": "BLOCKED",
            "code": getattr(error, "code", "ERR_GC2_REQUEUE_ASSEMBLY_BLOCKED"),
            "reason": _safe_cli_error(error),
        }, ensure_ascii=False, sort_keys=True), err=True)
        raise typer.Exit(code=1) from error
    summary = {
        "job_id": plan.job_id,
        "delivery_id": plan.delivery_id,
        "slot": plan.slot,
        "channel_key": plan.channel_key,
        "max_new_qc_calls": plan.max_new_qc_calls,
    }
    if plan.already_processed:
        summary["result"] = "ALREADY_PROCESSED"
    elif preflight_only:
        summary["preflight"] = "READY"
    else:
        summary["result"] = "REQUEUED"
    typer.echo(json.dumps(summary, ensure_ascii=False, sort_keys=True))


def _p4_qc_summary(result_json: str) -> dict[str, object]:
    report = json.loads(result_json)
    if not isinstance(report, dict):
        return {}
    report = report.get("validator_report", {})
    if not isinstance(report, dict):
        return {}
    summary: dict[str, object] = {}
    verdict = report.get("verdict")
    if verdict in ("approve", "revise", "regenerate", "reject"):
        summary["verdict"] = verdict
    for field in ("overall_score_bp", "dna_match_score_bp"):
        if type(report.get(field)) is int:
            summary[field] = report[field]
    categories = report.get("category_scores_bp")
    if isinstance(categories, dict):
        summary["category_scores_bp"] = {
            key: value for key, value in categories.items()
            if key in {"dna_match", "authenticity", "composition", "lighting",
                       "material", "technical_quality", "forbidden"} and type(value) is int
        }
    sections = report.get("section_scores")
    if isinstance(sections, list):
        summary["section_scores"] = [
            {"section": _qc_section_id(row.get("section")), "key": _qc_section_id(row.get("key")),
             "score_bp": row["score_bp"]}
            for row in sections if isinstance(row, dict) and type(row.get("score_bp")) is int
        ]
    checks = report.get("forbidden_violations")
    if isinstance(checks, list):
        summary["forbidden_checks"] = [
            {
                "rule_id": hashlib.sha256(row["rule"].encode()).hexdigest()[:16]
                if isinstance(row.get("rule"), str) else None,
                "violated": row["violated"] if type(row.get("violated")) is bool else None,
                "confidence_bp": row["confidence_bp"],
            }
            for row in checks if isinstance(row, dict) and type(row.get("confidence_bp")) is int
        ]
    return summary


def _qc_section_id(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,79}", value) else None


def _p4_preview_caption(caption: str) -> str:
    from urllib.parse import parse_qsl, urlsplit

    def redact_signed(match: re.Match[str]) -> str:
        try:
            parts = urlsplit(match[0])
            if parts.username or any(
                re.search(r"signature|token|credential|^sig$|^t$|^key$|^x-amz-|^x-goog-", key, re.I)
                for key, _ in parse_qsl(parts.query, keep_blank_values=True)
            ):
                return "[URL bảo mật đã ẩn]"
            return match[0]
        except ValueError:
            return "[URL bảo mật đã ẩn]"

    return _CLI_URL.sub(redact_signed, caption)


@app.command("p4-review-preview")
def p4_review_preview(
    delivery_id: str = typer.Option(..., "--delivery", help="Production fb_hanoi delivery ID."),
) -> None:
    """Show the current P4 revision and verified local JPEG for operator review."""
    import sqlite3
    from contextlib import closing
    from datetime import datetime
    from zoneinfo import ZoneInfo

    try:
        settings = Settings.from_env()
        if settings.env.lower() != "production":
            raise ValueError("production environment required")
        db = Path(settings.db_path).expanduser().resolve()
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """SELECT d.id AS delivery_id,d.state,d.row_version,r.id AS revision_id,
                          r.caption,r.payload_hash,r.scheduled_at,c.remote_account_id AS page_id,
                          v.width,v.height,v.byte_size,v.sha256,v.object_key,v.mime
                   FROM deliveries d JOIN channels c ON c.id=d.channel_id
                   JOIN delivery_revisions r ON r.id=d.current_revision_id AND r.delivery_id=d.id
                   JOIN media_variants v ON v.id=r.variant_id
                   WHERE d.id=? AND d.active=1 AND c.environment='production'
                     AND c.channel_key='fb_hanoi' AND c.platform='facebook'
                     AND d.state IN ('IN_REVIEW','APPROVED')""",
                (delivery_id,),
            ).fetchone()
        if row is None:
            raise ValueError("active fb_hanoi review revision required")
        result = dict(row)
        sha = result["sha256"]
        key = result.pop("object_key")
        if not re.fullmatch(r"[0-9a-f]{64}", sha) or key != f"variants/{sha[:2]}/{sha}.jpg":
            raise ValueError("invalid variant object key")
        root = Path(settings.media_root).expanduser().resolve(strict=True)
        file = (root / key).resolve(strict=True)
        if not file.is_relative_to(root) or not file.is_file() or file.stat().st_size != result["byte_size"]:
            raise ValueError("variant path or size mismatch")
        with file.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
                raise ValueError("variant SHA-256 mismatch")
        result["variant_path"] = str(file)
        result["scheduled_at_ict"] = datetime.fromtimestamp(
            result.pop("scheduled_at") / 1000, tz=ZoneInfo("Asia/Ho_Chi_Minh")
        ).isoformat()
        result["caption"] = _p4_preview_caption(result["caption"])
    except (OSError, ValueError, sqlite3.Error) as error:
        typer.echo(json.dumps({"result": "BLOCKED", "code": "ERR_GC2_P4_REVIEW_PREVIEW",
                               "reason": _safe_cli_error(error)}, ensure_ascii=False), err=True)
        raise typer.Exit(code=1) from error
    typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))


@app.command("p4-slot-status")
def p4_slot_status(
    local_date: str = typer.Option(..., "--date", help="P4 slot date in YYYY-MM-DD."),
) -> None:
    """Read-only P4 status summary; omits caption, file paths, Drive URLs and secrets."""
    import sqlite3

    try:
        settings = Settings.from_env()
        parsed_date = date.fromisoformat(local_date)
        db_path = Path(settings.db_path).expanduser().resolve()
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            controls = connection.execute(
                "SELECT publish_mode, global_pause FROM runtime_controls WHERE environment='production'"
            ).fetchone()
            target = connection.execute(
                """SELECT s.id AS slot_id, s.local_date, s.local_time,
                          d.id AS delivery_id, d.state AS delivery_state, d.current_revision_id,
                          d.row_version, d.package_id, p.created_at AS package_created_at,
                          p.source_snapshot_json, p.fact_snapshot_json,
                          c.enabled, c.remote_account_id
                   FROM slots s JOIN slot_targets st ON st.slot_id=s.id
                   JOIN channels c ON c.id=st.channel_id
                   LEFT JOIN deliveries d ON d.target_id=st.id AND d.active=1
                   LEFT JOIN content_packages p ON p.id=d.package_id
                   WHERE c.environment='production' AND c.channel_key='fb_hanoi'
                     AND s.local_date=? AND s.local_time='09:00'
                   ORDER BY s.id LIMIT 1""",
                (parsed_date.isoformat(),),
            ).fetchone()
            if target is None:
                raise ValueError("P4 fb_hanoi slot was not found")
            package_snapshot = json.loads(str(target["source_snapshot_json"] or "{}"))
            package_images = package_snapshot.get("images", [])
            if not isinstance(package_images, list):
                package_images = []
            asset_ids = {
                str(image["asset_id"])
                for image in package_images
                if isinstance(image, dict) and isinstance(image.get("asset_id"), str)
            }
            package_created_at = int(target["package_created_at"] or 0)
            delivery_id = target["delivery_id"]
            related_jobs: list[dict[str, object]] = []
            rows = connection.execute(
                """SELECT j.id,j.kind,j.state,j.attempts,j.last_error,j.payload_json,j.created_at,
                          EXISTS(SELECT 1 FROM audit_events a
                                 WHERE a.aggregate_type='job' AND a.aggregate_id=j.id
                                   AND a.action='p4.qc_evidence_reprocessed'
                                   AND json_extract(a.details_json,'$.delivery_id')=?
                                   AND json_extract(a.details_json,'$.revision_id')=?) AS recovered
                   FROM jobs j WHERE lane='jobs' AND kind IN ('generate_slot','prepare_variant','assemble_revision')
                     AND created_at>=? ORDER BY created_at,id""",
                (delivery_id, target["current_revision_id"], package_created_at),
            ).fetchall()
            decoded_jobs: list[tuple[sqlite3.Row, dict[str, object]]] = []
            for job in rows:
                payload = json.loads(str(job["payload_json"]))
                decoded_jobs.append((job, payload))
                if payload.get("delivery_id") == delivery_id:
                    options = payload.get("asset_options", [])
                    if not isinstance(options, list):
                        options = []
                    for option in options:
                        if isinstance(option, dict) and isinstance(option.get("asset_id"), str):
                            asset_ids.add(str(option["asset_id"]))
            for job, payload in decoded_jobs:
                related = (
                    payload.get("slot_id") == target["slot_id"]
                    or payload.get("delivery_id") == delivery_id
                    or payload.get("asset_id") in asset_ids
                )
                if related:
                    related_jobs.append({
                        "id": str(job["id"]),
                        "kind": str(job["kind"]),
                        "state": str(job["state"]),
                        "recovery_status": "RECOVERED" if job["recovered"] else None,
                        "attempts": int(job["attempts"]),
                        "last_error": None if not job["last_error"] else _safe_cli_error_text(str(job["last_error"])),
                    })
            if asset_ids:
                placeholders = ",".join("?" for _ in asset_ids)
                media_assets = int(connection.execute(
                    f"SELECT count(*) FROM media_assets WHERE id IN ({placeholders})", tuple(asset_ids)
                ).fetchone()[0])
                media_variants = int(connection.execute(
                    f"SELECT count(*) FROM media_variants WHERE asset_id IN ({placeholders})", tuple(asset_ids)
                ).fetchone()[0])
                qc_reports = int(connection.execute(
                    f"""SELECT count(*) FROM qc_reports q JOIN media_variants v ON v.id=q.variant_id
                        WHERE v.asset_id IN ({placeholders})""",
                    tuple(asset_ids),
                ).fetchone()[0])
            else:
                media_assets = media_variants = qc_reports = 0
            if delivery_id:
                outbox_count = int(connection.execute(
                    "SELECT count(*) FROM outbox_commands WHERE delivery_id=?", (delivery_id,)
                ).fetchone()[0])
                execution_count = int(connection.execute(
                    "SELECT count(*) FROM executions WHERE delivery_id=?", (delivery_id,)
                ).fetchone()[0])
            else:
                outbox_count = execution_count = 0
            revision = None
            paid_call_keys: list[str] = []
            paid_call_prefixes = [f"generate:{target['slot_id']}:%"]
            if target["current_revision_id"]:
                revision_row = connection.execute(
                    """SELECT r.id,r.payload_hash,v.sha256 AS variant_sha256,
                              v.mime,v.width,v.height,v.byte_size,v.qc_status,
                              q.decision AS qc_decision,q.caption_hash,q.ruleset_hash,
                              q.fact_snapshot_hash,q.result_json
                       FROM delivery_revisions r JOIN media_variants v ON v.id=r.variant_id
                       JOIN qc_reports q ON q.id=r.qc_report_id WHERE r.id=?""",
                    (target["current_revision_id"],),
                ).fetchone()
                if revision_row is not None:
                    revision = dict(revision_row)
                    revision["qc_report"] = _p4_qc_summary(revision.pop("result_json"))
                    paid_call_keys.append(
                        "qc:{variant_sha256}:{caption_hash}:{fact_snapshot_hash}:{ruleset_hash}".format(
                            **dict(revision_row)
                        )
                    )
            paid_call_where = ["business_key LIKE ?"]
            paid_call_params: list[str] = list(paid_call_prefixes)
            if asset_ids:
                placeholders = ",".join("?" for _ in asset_ids)
                variant_hashes = [str(row[0]) for row in connection.execute(
                    f"SELECT DISTINCT sha256 FROM media_variants WHERE asset_id IN ({placeholders})",
                    tuple(asset_ids),
                ).fetchall()]
                for variant_sha in variant_hashes:
                    paid_call_where.append("business_key LIKE ?")
                    paid_call_params.append(f"qc:{variant_sha}:%")
            for business_key in paid_call_keys:
                paid_call_where.append("business_key LIKE ?")
                paid_call_params.append(business_key + "%")
            paid_calls = [dict(row) for row in connection.execute(
                """SELECT operation,state,reserved_minor,actual_minor
                   FROM paid_calls WHERE """ + " OR ".join(paid_call_where) + " ORDER BY created_at,id",
                tuple(paid_call_params),
            ).fetchall()]
        finally:
            connection.close()
    except (OSError, sqlite3.Error, ValueError) as error:
        typer.echo(json.dumps({"result": "FAIL", "reason": type(error).__name__, "message": _safe_cli_error(error)}, sort_keys=True), err=True)
        raise typer.Exit(code=1) from error
    typer.echo(json.dumps({
        "result": "OK",
        "slot": {"date": str(target["local_date"]), "time": str(target["local_time"]), "timezone": "Asia/Ho_Chi_Minh"},
        "controls": None if controls is None else dict(controls),
        "channel": {"key": "fb_hanoi", "enabled": bool(target["enabled"]), "remote_account_id": str(target["remote_account_id"])},
        "delivery": None if not delivery_id else {
            "id": str(delivery_id),
            "state": str(target["delivery_state"]),
            "row_version": int(target["row_version"]),
            "revision_id": target["current_revision_id"],
            "package_id": str(target["package_id"]),
        },
        "revision": revision,
        "media": {"assets": media_assets, "variants": media_variants, "qc_reports": qc_reports},
        "jobs": related_jobs,
        "paid_calls": paid_calls,
        "outbox_count": outbox_count,
        "execution_count": execution_count,
    }, ensure_ascii=False, sort_keys=True))


@app.command("cutover-readiness")
def cutover_readiness(
    local_date: str = typer.Option(..., "--date", help="Target slot date in YYYY-MM-DD."),
    local_time: str = typer.Option("09:00", "--time", help="Target slot time in Asia/Ho_Chi_Minh."),
) -> None:
    """Read-only gate: approved fb_hanoi delivery and production mapping dry run."""
    settings = Settings.from_env()
    from growth_engine.application.ops.cutover_readiness import CutoverReadiness

    try:
        date.fromisoformat(local_date)
        result = CutoverReadiness(settings.db_path).execute(local_date, local_time)
    except (ValueError, OSError) as error:
        typer.echo(json.dumps({"result": "FAIL", "reason": type(error).__name__}), err=True)
        raise typer.Exit(code=1) from error
    typer.echo(json.dumps({
        "result": "PASS" if result.ready else "FAIL",
        "slot": {"date": result.slot_date, "time": result.slot_time, "timezone": "Asia/Ho_Chi_Minh"},
        "delivery_id": result.delivery_id,
        "revision_id": result.revision_id,
        "mapping_dry_run": result.mapping_dry_run,
        "mapping_target_id": result.mapping_target_id,
        "mapping_route_ref": result.mapping_route_ref,
        "reasons": list(result.reasons),
        "overdue_deliveries": {
            "result": "WARN" if result.overdue_deliveries else "CLEAR",
            "reason": "nonterminal_delivery_past_publish_deadline" if result.overdue_deliveries else None,
            "items": [
                {"delivery_id": item.delivery_id, "channel_key": item.channel_key,
                 "state": item.state, "deadline_at_ms": item.deadline_at_ms}
                for item in result.overdue_deliveries
            ],
        },
    }, ensure_ascii=False, sort_keys=True))
    if not result.ready:
        raise typer.Exit(code=1)


_CLI_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(authorization|bearer|access[_-]?token|refresh[_-]?token|api[_-]?key|client[_-]?secret|password)"
    r"(\s*[:=]\s*|\s+)([^\s,;]+)"
)
_CLI_URL = re.compile(r"https?://[^\s\])}>,]+", re.IGNORECASE)
_CLI_LONG_SECRET = re.compile(r"\b[A-Za-z0-9_-]{48,}\b")
_CLI_KEY = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|EAA[A-Za-z0-9_-]{16,}|ya29\.[A-Za-z0-9._-]{16,})\b")


def _safe_cli_error(error: Exception) -> str:
    return _safe_cli_error_text(str(error) or type(error).__name__)


def _safe_cli_error_text(message: str) -> str:
    safe = _CLI_SECRET_ASSIGNMENT.sub(r"\1\2[REDACTED]", message)
    safe = _CLI_URL.sub("[URL REDACTED]", safe)
    safe = _CLI_KEY.sub("[SECRET REDACTED]", safe)
    safe = _CLI_LONG_SECRET.sub("[SECRET REDACTED]", safe)
    return " ".join(safe.split())[:384]
    if not result.ready:
        raise typer.Exit(code=1)


@app.command("apply-test-receipts")
def apply_test_receipts() -> None:
    """Apply one batch of due receipts from the isolated TEST database only."""
    settings = Settings.from_env()
    if settings.env.casefold() != "test":
        raise typer.BadParameter("apply-test-receipts requires GE_ENV=test")
    test_state = (Path.home() / "venho/state/growth-engine-test").resolve()
    try:
        Path(settings.db_path).expanduser().resolve().relative_to(test_state)
    except ValueError as error:
        raise typer.BadParameter(
            "GE_DB_PATH must be inside the isolated TEST state directory"
        ) from error
    from growth_engine.bootstrap import build_container

    container = build_container(settings)
    result = container.process_receipt_jobs.execute()
    typer.echo(
        f"receipt_jobs claimed={result.claimed} completed={result.completed} failed={result.failed}"
    )
    if result.failed:
        raise typer.Exit(code=1)


@app.command("stage-backup")
def stage_backup() -> None:
    from growth_engine.adapters.inbound.cli.cutover_ops import backup
    _cutover_output(lambda: backup(Settings.from_env()))


@app.command("restore-rehearsal")
def restore_rehearsal() -> None:
    from growth_engine.adapters.inbound.cli.cutover_ops import rehearsal
    _cutover_output(lambda: rehearsal(Settings.from_env()))


@app.command("cutover-ops")
def cutover_ops(
    action: str,
    local_date: str = typer.Option(..., "--date"),
    operator_confirmed: str = typer.Option("", "--operator-confirmed", hidden=True),
    channels: str = typer.Option("fb_hanoi", "--channels", help="Comma list of slot targets the gate expects (preflight/approved)."),
) -> None:
    from growth_engine.adapters.inbound.cli import cutover_ops as operator
    from zoneinfo import ZoneInfo
    from datetime import datetime
    from uuid import uuid4

    def run():
        settings = Settings.from_env()
        date.fromisoformat(local_date)
        if action == "generation-clear":
            return operator.generation_clear(settings)
        if action == "backup-fresh":
            return {"result": "PASS", "snapshot": operator.fresh_backup(settings).name}
        if action == "status":
            return operator.state(settings, local_date)
        if action == "verified-hanoi":
            return operator.verified_hanoi(settings, local_date)
        if action in {"preflight", "approved", "disabled-preflight"}:
            expected = {key.strip() for key in channels.split(",") if key.strip()}
            if not expected or not expected <= set(operator.TARGETS):
                raise ValueError("unknown_gate_channel")
            return operator.pending_gate(settings, local_date, approved=action == "approved",
                                         channels=expected, require_disabled=action == "disabled-preflight")
        if operator_confirmed != f"{action}:{local_date}":
            raise ValueError("operator_confirmation_required")
        clock = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%H:%M")
        if "08:30" <= clock <= "09:30":
            raise ValueError("publish_window_locked")
        if action == "expire-overdue-now":
            return operator.expire_overdue_now(settings)
        return operator.gate(settings, action, local_date, actor="production-operator", correlation_id=str(uuid4()))

    _cutover_output(run)


def _cutover_output(run) -> None:
    try:
        result = run()
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as error:
        code = str(error) if isinstance(error, ValueError) and re.fullmatch(r"[a-z_0-9]+", str(error)) else type(error).__name__
        result = {"result": "FAIL", "reason": code}
    typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True))
    if result["result"] != "PASS":
        raise typer.Exit(code=1)


@backup_cli.command("offsite-now")
def backup_offsite_now() -> None:
    from growth_engine.adapters.inbound.cli.cutover_ops import offsite_backup
    _cutover_output(lambda: offsite_backup(Settings.from_env()))


@backup_cli.command("offsite-status")
def backup_offsite_status() -> None:
    from growth_engine.adapters.inbound.cli.cutover_ops import offsite_status
    _cutover_output(lambda: offsite_status(Settings.from_env()))


@backup_cli.command("offsite-check-folder")
def backup_offsite_check_folder(folder: str | None = typer.Option(None, "--folder")) -> None:
    from growth_engine.adapters.inbound.cli.cutover_ops import check_offsite_folder
    _cutover_output(lambda: check_offsite_folder(Settings.from_env(), folder))


@backup_cli.command("offsite-create-folder")
def backup_offsite_create_folder() -> None:
    from growth_engine.adapters.inbound.cli.cutover_ops import create_offsite_folder
    _cutover_output(lambda: create_offsite_folder(Settings.from_env()))


@backup_cli.command("now")
def backup_now(
    ctx: typer.Context,
    destination: Path = typer.Option(..., "--destination", help="New .age backup artifact path."),
) -> None:
    """Snapshot SQLite and referenced media, then encrypt with age."""
    settings = Settings.from_env()
    if any("REQUIRED_FROM_P0" in value for value in (settings.db_path, settings.media_root)):
        raise typer.BadParameter("configure GE_DB_PATH and GE_MEDIA_ROOT before backup")
    recipient = os.environ.get("GE_AGE_RECIPIENT", "")
    try:
        container = _container(ctx, settings)
        result = container.backup_service.create(
            db_path=Path(settings.db_path),
            media_root=Path(settings.media_root),
            destination=destination,
            age_recipient=recipient,
            now_ms=time.time_ns() // 1_000_000,
        )
    except (ValueError, RuntimeError, OSError) as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(f"Backup created: {result.destination} ({result.artifact_count} media artifacts)")


@app.command()
def restore(
    ctx: typer.Context,
    from_backup: Path = typer.Option(..., "--from", help="Encrypted .age backup artifact."),
    target: Path = typer.Option(..., "--target", help="New empty restore target directory."),
    identity: Path = typer.Option(..., "--identity", help="Protected age identity file supplied by operator."),
) -> None:
    """Restore into a new directory with publishing disabled and epoch rotated."""
    try:
        settings = Settings.from_env()
        container = _container(ctx, settings)
        result = container.restore_service.restore(
            encrypted_backup=from_backup,
            target=target,
            identity_file=identity,
            now_ms=time.time_ns() // 1_000_000,
        )
    except (ValueError, RuntimeError, OSError) as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(
        f"Restored to {result.db_path}; publishing disabled; "
        f"rotated {result.dispatch_epochs_rotated} dispatch epoch(s)."
    )


def _container(ctx: typer.Context, settings: Settings):
    services = ctx.obj if isinstance(ctx.obj, dict) else {}
    container = services.get("container")
    if container is None:
        from growth_engine.bootstrap import build_container

        container = build_container(settings)
        services["container"] = container
        ctx.obj = services
    return container

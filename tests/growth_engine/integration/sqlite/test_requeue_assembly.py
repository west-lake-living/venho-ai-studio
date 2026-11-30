from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from growth_engine.adapters.inbound.cli.main import app
from growth_engine.adapters.outbound.persistence.sqlite.connection import connect
from growth_engine.adapters.outbound.persistence.sqlite.uow import SqliteUnitOfWork
from growth_engine.application.ops.requeue_assembly import RequeueAssembly, RequeueAssemblyError
from tests.growth_engine.integration.sqlite.test_reprocess_p4_qc_evidence import _seed_reprocessable_job
from tests.growth_engine.support.fakes import SeqIds

JOB = "e0d00517-3661-4390-a532-6f516e0ef176"
DELIVERY = "2509f430-4a4a-47dd-97a9-4b99e8d4ba88"
DEADLINE_MS = 1_795_230_000_000


def _service(database: Path, *, now_ms: int = DEADLINE_MS - 1, environment: str = "production") -> RequeueAssembly:
    return RequeueAssembly(
        lambda: SqliteUnitOfWork(lambda: connect(database), sleep=lambda _: None),
        environment=environment, now_ms=lambda: now_ms, id_factory=SeqIds("requeue").new_id,
    )


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "growth.db"
    _seed_reprocessable_job(path)
    _run(path, "UPDATE runtime_controls SET publish_mode='LIVE_MANUAL', global_pause=0")
    payload = {
        "delivery_id": DELIVERY,
        "asset_options": [{"option_id": "A", "asset_id": "asset-p4", "provenance": {"dna_subject": "outside"}}],
    }
    _run(path, "UPDATE jobs SET payload_json=?", json.dumps(payload))
    return path


def _run(path: Path, sql: str, *values: object) -> None:
    with connect(path) as connection:
        connection.execute(sql, values)


def _job(path: Path):
    with connect(path) as connection:
        return connection.execute("SELECT state,last_error FROM jobs WHERE id=?", (JOB,)).fetchone()


def test_requeue_works_while_live_is_audited_and_idempotent(database: Path) -> None:
    service = _service(database)
    plan = service.preview(JOB)
    assert (plan.delivery_id, plan.slot, plan.max_new_qc_calls) == (DELIVERY, "2026-11-21 09:00", 0)
    assert _job(database)["state"] == "FAILED"

    assert service.execute(JOB).already_processed is False
    assert tuple(_job(database)) == ("PENDING", None)
    assert service.execute(JOB).already_processed is True
    with connect(database) as connection:
        assert connection.execute(
            "SELECT count(*) FROM audit_events WHERE action='content.assembly_requeued'"
        ).fetchone()[0] == 1
        for table in ("outbox_commands", "executions", "approval_decisions"):
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_images_never_sent_to_qc_are_reported_as_new_cost(database: Path) -> None:
    _run(database, "DELETE FROM paid_calls")
    assert _service(database).preview(JOB).max_new_qc_calls == 1


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE jobs SET last_error='ERR_GC2_GENERATION_UNKNOWN: x'",
        "UPDATE jobs SET state='UNKNOWN'",
        "UPDATE deliveries SET state='EXPIRED'",
        "UPDATE deliveries SET state='SUPERSEDED', active=0",
        "UPDATE slots SET cancelled_at=1, cancel_reason='x'",
        "UPDATE channels SET enabled=0",
        "UPDATE channels SET paused=1",
    ],
)
def test_requeue_refuses_anything_but_a_live_failed_draft(database: Path, sql: str) -> None:
    _run(database, sql)
    before = tuple(_job(database))
    with pytest.raises(RequeueAssemblyError):
        _service(database).execute(JOB)
    assert tuple(_job(database)) == before


def test_requeue_refuses_past_deadline_and_other_environment(database: Path) -> None:
    for service in (_service(database, now_ms=DEADLINE_MS), _service(database, environment="test")):
        with pytest.raises(RequeueAssemblyError):
            service.execute(JOB)


def test_cli_requires_confirmation_for_this_job(database: Path) -> None:
    obj = {"requeue_assembly_service": _service(database)}
    runner = CliRunner()
    assert runner.invoke(app, ["requeue-assembly", "--job", JOB], obj=obj).exit_code == 2
    wrong = ["requeue-assembly", "--job", JOB, "--operator-confirmed", "REQUEUE:other"]
    assert runner.invoke(app, wrong, obj=obj).exit_code == 2
    preview = runner.invoke(app, ["requeue-assembly", "--job", JOB, "--preflight-only"], obj=obj)
    assert json.loads(preview.output)["preflight"] == "READY"
    assert _job(database)["state"] == "FAILED"
    done = runner.invoke(app, ["requeue-assembly", "--job", JOB, "--operator-confirmed", f"REQUEUE:{JOB}"], obj=obj)
    assert json.loads(done.output)["result"] == "REQUEUED"

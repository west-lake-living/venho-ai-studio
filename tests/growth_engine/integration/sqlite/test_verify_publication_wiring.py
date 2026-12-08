from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from growth_engine.adapters.inbound.api.app import create_app
from growth_engine.adapters.inbound.cli.cutover_ops import _outcome_post_id
from growth_engine.adapters.inbound.workers.publish_lane import build_publish_tasks
from growth_engine.adapters.outbound.meta.publication_reader import MetaPublicationReader
from growth_engine.adapters.outbound.persistence.sqlite.verification_store import SqliteVerificationStore
from growth_engine.application.verification.process_verification_jobs import ProcessVerificationJobs
from growth_engine.application.verification.verify_publication import VerifyPublication
from tests.growth_engine.integration.sqlite.test_publish_scheduler_wiring import (
    _make_authorized_container,
    _make_receipt_body,
)
from tests.growth_engine.support.fakes import SeqIds


class _Response:
    def __init__(self, status: int, body: dict[str, object]) -> None:
        self.status = status
        self.body = json.dumps(body).encode()


class FakeGraph:
    def __init__(self, status: int, body: dict[str, object]) -> None:
        self.status, self.body, self.urls, self.tokens = status, body, [], []

    def get(self, url, *, headers, timeout):
        self.urls.append(url)
        self.tokens.append(headers.get("Authorization", ""))
        return _Response(self.status, self.body)


class StepClock:
    def __init__(self, now_ms: int) -> None:
        self.value = now_ms

    def now_ms(self) -> int:
        return self.value


def _published(tmp_path: Path, *, token_ref: str = "GE_META_READ_TOKEN_PAGE_A"):
    container, _settings, lease, grant, bearer, now_ms = _make_authorized_container(
        tmp_path, capability={"meta_read_token_ref": token_ref, "scopes": ["executions.authorize"]}
    )
    response = TestClient(create_app(container)).post(
        "/internal/growth/v2/receipts",
        headers={"Authorization": f"Bearer {bearer}"},
        json=_make_receipt_body(lease, grant, now_ms),
    )
    assert response.status_code == 200, response.json()
    assert container.process_receipt_jobs.execute().completed == 1
    with container.uow_factory().read_only() as tx:
        caption = tx.connection.execute(
            "SELECT r.caption FROM deliveries d JOIN delivery_revisions r ON r.id=d.current_revision_id "
            "WHERE d.id='delivery-sqlite'"
        ).fetchone()[0]
    return container, now_ms, caption


def _processor(container, graph: FakeGraph, clock: StepClock, tokens=None):
    store = SqliteVerificationStore(container.uow_factory, "test")
    reader = MetaPublicationReader({"PAGE_A": "synthetic-read-token"} if tokens is None else tokens, transport=graph)
    return ProcessVerificationJobs(store, VerifyPublication(store, reader, clock, SeqIds("verify")), clock)


def _state(container):
    with container.uow_factory().read_only() as tx:
        delivery = dict(tx.connection.execute(
            "SELECT state, verified_at, verification_quality, published_at FROM deliveries WHERE id='delivery-sqlite'"
        ).fetchone())
        job = dict(tx.connection.execute(
            "SELECT state, attempts, run_at, last_error FROM jobs WHERE kind='verify_publication'"
        ).fetchone())
        rows = [dict(r) for r in tx.connection.execute(
            "SELECT existence, ownership, media_present, caption_match, quality FROM publication_verifications"
        )]
        incidents = [r[0] for r in tx.connection.execute("SELECT type FROM incidents WHERE state='OPEN'")]
        execution = tx.connection.execute(
            "SELECT state FROM executions WHERE delivery_id='delivery-sqlite'"
        ).fetchone()[0]
    return delivery, job, rows, incidents, execution


def test_verify_job_reads_facebook_post_and_marks_delivery_published(tmp_path: Path) -> None:
    container, now_ms, caption = _published(tmp_path)
    graph = FakeGraph(200, {
        "id": "post-synthetic-001", "from": {"id": "synthetic-page", "name": "Page"},
        "message": caption, "full_picture": "https://cdn.example.test/p.jpg", "created_time": "2026-12-07T13:30:49+0000",
    })
    clock = StepClock(now_ms + 600_000)

    result = _processor(container, graph, clock).execute()

    assert (result.claimed, result.verified, result.retried, result.failed) == (1, 1, 0, 0)
    delivery, job, rows, incidents, execution = _state(container)
    assert delivery["state"] == "PUBLISHED"
    assert delivery["verification_quality"] == "PASS"
    assert delivery["verified_at"] == delivery["published_at"] == clock.value
    assert job["state"] == "SUCCEEDED"
    assert rows == [{"existence": "EXISTS", "ownership": "MATCH", "media_present": "YES",
                     "caption_match": "MATCH", "quality": "PASS"}]
    assert incidents == [] and execution == "REPORTED"
    query = parse_qs(urlsplit(graph.urls[0]).query)
    assert urlsplit(graph.urls[0]).path.endswith("/post-synthetic-001")
    assert query["fields"] == ["id,from,message,full_picture,created_time"]
    assert graph.tokens == ["Bearer synthetic-read-token"]
    # A second tick finds nothing: the job is done and is never re-run.
    assert _processor(container, graph, clock).execute().claimed == 0


def test_meta_outage_reschedules_without_touching_delivery_or_opening_incident(tmp_path: Path) -> None:
    container, now_ms, _caption = _published(tmp_path)
    clock = StepClock(now_ms + 600_000)

    result = _processor(container, FakeGraph(500, {"error": {"code": 2}}), clock).execute()

    assert (result.verified, result.retried) == (0, 1)
    delivery, job, rows, incidents, _execution = _state(container)
    assert delivery["state"] == "REPORTED_PUBLISHED"
    assert job["state"] == "PENDING" and job["run_at"] == clock.value + 5 * 60_000
    assert rows[0]["existence"] == "UNAVAILABLE" and rows[0]["quality"] == "UNAVAILABLE"
    assert incidents == []


def test_missing_read_token_is_permission_incident_not_unknown(tmp_path: Path) -> None:
    container, now_ms, _caption = _published(tmp_path, token_ref="GE_META_READ_TOKEN_PAGE_B")
    graph = FakeGraph(200, {})

    _processor(container, graph, StepClock(now_ms + 600_000)).execute()

    delivery, job, _rows, incidents, execution = _state(container)
    assert graph.urls == []
    assert delivery["state"] == "REPORTED_PUBLISHED" and execution == "REPORTED"
    assert job["state"] == "PENDING"
    assert incidents == ["META_READ_PERMISSION"]


def test_post_from_another_page_marks_unknown_with_critical_incident(tmp_path: Path) -> None:
    container, now_ms, caption = _published(tmp_path)
    graph = FakeGraph(200, {"id": "post-synthetic-001", "from": {"id": "someone-else"}, "message": caption,
                            "full_picture": "x", "created_time": "t"})

    _processor(container, graph, StepClock(now_ms + 600_000)).execute()

    delivery, job, rows, incidents, execution = _state(container)
    assert delivery["state"] == "UNKNOWN" and execution == "UNKNOWN"
    assert rows[0]["ownership"] == "MISMATCH"
    assert incidents == ["PUBLICATION_MISMATCH"]
    assert job["state"] == "SUCCEEDED"


def test_container_runs_verification_on_the_publish_lane() -> None:
    names = {task.name for task in build_publish_tasks({
        "enqueue_due": lambda: None, "expire_overdue": lambda: None, "verify_publications": lambda: None,
    })}
    assert "verify-publications" in names


@pytest.mark.parametrize(
    ("raw", "expected"),
    [('{"platform_post_id":"1124616474074140_122158327749351048"}', "1124616474074140_122158327749351048"),
     ("POST_CREATED", None), (None, None), ('{"platform_post_id":""}', None)],
)
def test_cutover_gate_reads_post_id_from_stored_execution_outcome(raw, expected) -> None:
    assert _outcome_post_id(raw) == expected


def test_instagram_read_profile_matches_owner_and_caption() -> None:
    from growth_engine.domain.channels.channel import ChannelConfig

    graph = FakeGraph(200, {"id": "18000000000000001", "owner": {"id": "17841457936965829"},
                            "caption": "Xin chào\r\n#HoTay", "timestamp": "2026-12-09T02:00:00+0000",
                            "media_url": "https://cdn.example.test/m.jpg"})
    result = MetaPublicationReader({"IG_VENHO": "synthetic-ig-token"}, transport=graph).read_post(
        channel_config=ChannelConfig(
            id="cfg", channel_id="production-ig_venho", version=1, make_route_ref="GE_MAKE_WEBHOOK_URL_IG_VENHO",
            graph_api_version="v27.0",
            capability={"platform": "instagram", "meta_read_token_ref": "GE_META_READ_TOKEN_IG_VENHO"},
        ),
        remote_page_id="17841457936965829",
        platform_post_id="18000000000000001",
        expected_caption="Xin chào\n#HoTay",
    )
    assert (result.existence, result.ownership, result.media_present, result.caption_match) == (
        "EXISTS", "MATCH", True, True)
    assert parse_qs(urlsplit(graph.urls[0]).query)["fields"] == ["id,owner,caption,timestamp,media_url"]
    assert urlsplit(graph.urls[0]).path == "/v27.0/18000000000000001"

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from growth_engine.adapters.inbound.workers.content_jobs import ContentJobsWorker
from growth_engine.adapters.outbound.persistence.sqlite.connection import connect
from growth_engine.adapters.outbound.persistence.sqlite.review_store import SqliteReviewStore
from growth_engine.adapters.outbound.persistence.sqlite.revision_requests import SqliteRevisionRequestStore
from growth_engine.adapters.outbound.persistence.sqlite.uow import SqliteUnitOfWork
from growth_engine.application.errors import Conflict, NotFound, PreconditionFailed
from growth_engine.application.review.build_review_snapshot import BuildReviewSnapshot
from growth_engine.application.review.create_revision import CreateRevision
from growth_engine.application.review.request_revision import RequestRevision
from growth_engine.domain.kernel.errors import DomainError
from growth_engine.domain.media.asset import VariantQcStatus
from growth_engine.domain.media.qc import QcDecision
from tests.growth_engine.integration.sqlite.test_revision_store import _fixture, _qc, _variant
from tests.growth_engine.support.fakes import FakeClock, SeqIds

DELIVERY = "delivery-synthetic"


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.database, self.uow, _slot, _variant_b, _caption, self.revision = _fixture(
            tmp_path, source_snapshot=json.dumps({"images": [
                {"option_id": "A", "asset_id": "asset-synthetic", "source_type": "ai_generated",
                 "provenance": {"dna_subject": "lobby"}},
                {"option_id": "C", "asset_id": "asset-other", "source_type": "legacy",
                 "provenance": {"dna_subject": "facade"}},
            ]})
        )
        self.clock = FakeClock(500)
        self.calls: list[dict] = []
        self.decision = QcDecision.REVIEW
        # asset-other is drafted for this post and already checked with the current caption.
        with self.uow().begin_immediate() as tx:
            for asset, source in (("asset-other", "ai_generated"), ("asset-foreign", "ai_generated"),
                                  ("asset-upload", "upload")):
                tx.connection.execute(
                    """INSERT INTO media_assets (id,source_type,source_ref,source_revision,source_sha256,
                       original_key,metadata_json,created_at) VALUES (?,?,?,?,?,?,'{}',1)""",
                    (asset, source, asset, "1", hashlib.sha256(asset.encode()).hexdigest(), f"originals/{asset}"),
                )
                if asset != "asset-upload":
                    tx.media.save_variant(_variant(f"v-{asset}", asset, asset.encode(), VariantQcStatus.REVIEW))
            other = tx.media.get_variant("v-asset-other")
            facts_hash = self.revision.payload["fact_snapshot_hash"]
            tx.qc.save(_qc("qc-other", other, "Synthetic approved caption", facts_hash))
        self.review_store = SqliteReviewStore(self.uow, SeqIds("audit"), self.clock)
        self.create = CreateRevision(self.review_store, self.clock, SeqIds("rev"))
        self.request = RequestRevision(
            SqliteRevisionRequestStore(self.uow), self.create, self.clock, SeqIds("job")
        )
        self.worker = ContentJobsWorker(
            self.uow, self.clock, SeqIds("w"), None, None, None, self, self, self.create,
            lambda _profile: "synthetic-v1", environment="test",
        )

    def execute(self, *args, **values):  # prepare_variant and evaluate_qc doubles
        with self.uow().begin_immediate() as tx:
            if args:
                tx.media.save_variant(_variant("v-upload", args[0], b"upload", VariantQcStatus.PENDING))
                return None
            self.calls.append(values)
            variant = tx.media.get_variant(values["variant_id"])
            report = _qc(f"qc-{len(self.calls)}", variant, values["caption"], values["facts"].snapshot_hash)
            object.__setattr__(report, "decision", self.decision)
            tx.qc.save(report)
            tx.media.update_qc_status(variant.id, VariantQcStatus(self.decision.value))
            return report

    def ask(self, key: str = "k", version: int = 4, **values):
        values = {"caption": None, "variant_id": None, "asset_id": None, **values}
        return self.request.execute(
            DELIVERY, expected_row_version=version, actor="harry", idempotency_key=key, **values
        )

    def row(self, sql: str):
        with connect(self.database) as connection:
            return tuple(connection.execute(sql).fetchone())

    def snapshot(self):
        return BuildReviewSnapshot(self.review_store, preview_url_builder=str).execute(DELIVERY)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def test_checked_image_is_saved_at_once_and_needs_approval_again(env: Env) -> None:
    result = env.ask(variant_id="v-asset-other")
    assert result.job_id is None and result.state == "IN_REVIEW" and env.calls == []
    assert env.row("SELECT active_approval_id, state FROM deliveries") == (None, "IN_REVIEW")
    assert [(o["label"], o["selected"]) for o in env.snapshot().image_options] == [
        ("Ảnh AI", False), ("Ảnh thật", True),
    ]


def test_new_caption_is_checked_by_the_worker_then_saved(env: Env) -> None:
    result = env.ask(caption="Nội dung mới")
    assert result.job_id and env.row("SELECT state FROM deliveries") == ("APPROVED",)
    assert env.snapshot().pending_revision_job_id == result.job_id
    assert env.ask(caption="Nội dung mới").job_id == result.job_id  # same Idempotency-Key
    with pytest.raises(Conflict):
        env.ask("k2", caption="Nội dung khác")

    assert env.worker.process_once().completed == 1
    assert [call["subject"] for call in env.calls] == ["lobby"]
    snapshot = env.snapshot()
    assert (snapshot.state, snapshot.caption, snapshot.pending_revision_job_id) == ("IN_REVIEW", "Nội dung mới", None)
    assert env.row("SELECT count(*) FROM outbox_commands") == (0,)


def test_uploaded_image_is_prepared_and_checked_against_the_planned_subject(env: Env) -> None:
    env.ask(asset_id="asset-upload")
    assert env.worker.process_once().completed == 1
    assert env.calls[0]["subject"] == "lobby" and env.calls[0]["variant_id"] == "v-upload"
    assert env.snapshot().image_options[-1]["label"] == "Ảnh đang dùng"


def test_failed_check_keeps_the_current_post(env: Env) -> None:
    env.decision = QcDecision.FAIL
    env.ask(caption="Nội dung mới")
    assert env.worker.process_once().failed == 1
    assert env.row("SELECT state, current_revision_id FROM deliveries") == ("APPROVED", "revision-a")
    assert "ERR_GC2_QC_FAILED" in env.row("SELECT last_error FROM jobs WHERE kind='revise_revision'")[0]


def test_post_changed_while_waiting_is_not_paid_for(env: Env) -> None:
    env.ask(caption="Nội dung mới")
    with connect(env.database) as connection:
        connection.execute("UPDATE deliveries SET row_version=5")
    assert env.worker.process_once().failed == 1
    assert env.calls == []


def test_replayed_job_after_lost_lease_is_a_no_op(env: Env) -> None:
    job = env.ask(caption="Nội dung mới").job_id
    env.worker.process_once()
    with connect(env.database) as connection:
        connection.execute(f"UPDATE jobs SET state='PENDING' WHERE id='{job}'")
    assert env.worker.process_once().completed == 1
    assert len(env.calls) == 1


@pytest.mark.parametrize(
    ("values", "error"),
    [
        ({"variant_id": "v-asset-foreign"}, Conflict),
        ({"variant_id": "missing"}, NotFound),
        ({"caption": "Synthetic approved caption"}, Conflict),
        ({}, Conflict),
        ({"variant_id": "v-asset-other", "asset_id": "asset-other"}, ValueError),
        ({"caption": "x", "version": 3}, PreconditionFailed),
    ],
)
def test_invalid_edits_are_refused(env: Env, values: dict, error: type[Exception]) -> None:
    with pytest.raises(error):
        env.ask(**values)


def test_edit_after_deadline_is_refused(env: Env) -> None:
    env.clock.set(10_000)
    with pytest.raises(DomainError):
        env.ask(caption="muộn")

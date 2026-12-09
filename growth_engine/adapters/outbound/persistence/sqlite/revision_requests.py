from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from growth_engine.adapters.outbound.persistence.sqlite.repositories.jobs import JobRecord
from growth_engine.application.errors import Conflict
from growth_engine.application.review.request_revision import RevisionImage, RevisionRequestContext
from growth_engine.domain.delivery.states import DeliveryState


class SqliteRevisionRequestStore:
    def __init__(self, uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = uow_factory

    def load_revision_request(self, delivery_id: str) -> RevisionRequestContext | None:
        with self._uow_factory().read_only() as tx:
            row = tx.connection.execute(
                """SELECT d.state, d.row_version, r.caption, r.variant_id, v.asset_id, r.deadline_at,
                          p.fact_snapshot_hash, p.source_snapshot_json
                   FROM deliveries d
                   JOIN delivery_revisions r ON r.id=d.current_revision_id AND r.delivery_id=d.id
                   JOIN media_variants v ON v.id=r.variant_id
                   JOIN content_packages p ON p.id=d.package_id
                   WHERE d.id=?""",
                (delivery_id,),
            ).fetchone()
        if row is None:
            return None
        return RevisionRequestContext(
            state=DeliveryState(row["state"]),
            row_version=int(row["row_version"]),
            caption=str(row["caption"]),
            variant_id=str(row["variant_id"]),
            asset_id=str(row["asset_id"]),
            fact_snapshot_hash=str(row["fact_snapshot_hash"]),
            deadline_at_ms=int(row["deadline_at"]),
            option_asset_ids=frozenset(str(item["asset_id"]) for item in package_images(row["source_snapshot_json"])),
        )

    def resolve_image(
        self, delivery_id: str, *, variant_id: str | None, asset_id: str | None
    ) -> RevisionImage | None:
        with self._uow_factory().read_only() as tx:
            other_format = False
            if variant_id is not None:
                found = tx.connection.execute(
                    """SELECT v.asset_id, v.transform_version <> (
                           SELECT cv.transform_version FROM deliveries d
                           JOIN delivery_revisions r ON r.id=d.current_revision_id
                           JOIN media_variants cv ON cv.id=r.variant_id WHERE d.id=?) AS other_format
                       FROM media_variants v WHERE v.id=?""",
                    (delivery_id, variant_id),
                ).fetchone()
                asset_id = None if found is None else str(found["asset_id"])
                # An Instagram copy picks from the post's Facebook renditions; the 4:5 one is made on save.
                other_format = found is not None and bool(found["other_format"])
            asset = tx.connection.execute(
                "SELECT source_type FROM media_assets WHERE id=?", (asset_id,)
            ).fetchone()
            if asset is None:
                return None
            # The current revision's transform is the one this channel publishes.
            variant = tx.connection.execute(
                """SELECT v.id FROM media_variants v
                   WHERE v.asset_id=? AND v.transform_version=(
                       SELECT cv.transform_version FROM deliveries d
                       JOIN delivery_revisions r ON r.id=d.current_revision_id
                       JOIN media_variants cv ON cv.id=r.variant_id WHERE d.id=?)
                   ORDER BY v.created_at DESC LIMIT 1""",
                (asset_id, delivery_id),
            ).fetchone()
        if variant_id is not None and not other_format and (variant is None or str(variant["id"]) != variant_id):
            return None
        return RevisionImage(
            asset_id=str(asset_id),
            variant_id=None if variant is None else str(variant["id"]),
            uploaded=str(asset["source_type"]) == "upload",
        )

    def has_qc_report(self, variant_id: str, caption_hash: str, fact_snapshot_hash: str) -> bool:
        with self._uow_factory().read_only() as tx:
            return tx.connection.execute(
                """SELECT 1 FROM qc_reports
                   WHERE variant_id=? AND caption_hash=? AND fact_snapshot_hash=?
                     AND decision IN ('PASS','REVIEW') LIMIT 1""",
                (variant_id, caption_hash, fact_snapshot_hash),
            ).fetchone() is not None

    def enqueue_revision(
        self,
        *,
        job_id: str,
        business_key: str,
        delivery_id: str,
        payload: dict[str, object],
        created_at_ms: int,
    ) -> str:
        with self._uow_factory().begin_immediate() as tx:
            existing = tx.connection.execute(
                "SELECT id FROM jobs WHERE kind='revise_revision' AND business_key=?", (business_key,)
            ).fetchone()
            if existing is not None:
                return str(existing["id"])
            if pending_revision_job(tx.connection, delivery_id) is not None:
                raise Conflict("Bài đang được kiểm tra bản sửa trước; hãy chờ xong rồi sửa tiếp.")
            tx.jobs.save(JobRecord(
                id=job_id,
                kind="revise_revision",
                lane="jobs",
                business_key=business_key,
                payload_json=json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                state="PENDING",
                run_at_ms=created_at_ms,
                created_at_ms=created_at_ms,
                updated_at_ms=created_at_ms,
            ))
        return job_id


def pending_revision_job(connection: Any, delivery_id: str) -> str | None:
    row = connection.execute(
        """SELECT id FROM jobs WHERE kind='revise_revision' AND state IN ('PENDING','RUNNING')
             AND json_extract(payload_json,'$.delivery_id')=? ORDER BY created_at LIMIT 1""",
        (delivery_id,),
    ).fetchone()
    return None if row is None else str(row["id"])


def package_images(source_snapshot_json: str) -> list[dict[str, Any]]:
    try:
        images = json.loads(source_snapshot_json).get("images", [])
    except (AttributeError, TypeError, json.JSONDecodeError):
        return []
    if not isinstance(images, list):
        return []
    return [item for item in images if isinstance(item, dict) and isinstance(item.get("asset_id"), str)]

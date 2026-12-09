from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import replace
from typing import Callable

from .loop import PeriodicTask
from growth_engine.application.content.generate_package import (
    GeneratePackage,
    GeneratePackageCommand,
)
from growth_engine.application.content.run_lanes import LaneBinding, LanePackage, LanePackageFactory
from growth_engine.domain.kernel.hashing import canonical_json_bytes


JobHandler = Callable[[], object]


def gate_production_generation(
    handler: JobHandler,
    *,
    environment: str,
    controls_allow_generation: Callable[[], bool],
) -> JobHandler:
    """Fail closed for recurring production generation while paused/disabled.

    Explicit content jobs remain available to the audited P4 preparation path.
    """
    def guarded() -> object:
        if environment == "production" and not controls_allow_generation():
            return {"skipped": "production_generation_controls"}
        return handler()

    return guarded


def build_jobs_tasks(handlers: Mapping[str, JobHandler]) -> tuple[PeriodicTask, ...]:
    """Build the currently specified recurring jobs-lane schedule in ICT."""
    required = {"ensure_slots", "weekly", "fast"}
    missing = sorted(required - handlers.keys())
    if missing:
        raise ValueError(f"missing jobs-lane handlers: {', '.join(missing)}")

    tasks = [
        PeriodicTask("ensure-slots", handlers["ensure_slots"], cron_ict="00:10"),
        # Harry reviews upcoming posts on Monday, so nothing is drafted on Sunday.
        PeriodicTask("weekly-0600", handlers["weekly"], cron_ict="MON 06:00"),
        PeriodicTask("weekly-0700", handlers["weekly"], cron_ict="MON 07:00"),
    ]
    tasks.extend(
        PeriodicTask(f"fast-{day.lower()}-{hour:02d}40", handlers["fast"], cron_ict=f"{day} {hour:02d}:40")
        for day in ("MON", "TUE", "WED", "THU", "FRI", "SAT")
        for hour in range(7, 23)
    )
    if "replacement" in handlers:
        # The card does not define a replacement cadence; process superseded targets
        # every 15 minutes so review-time replacements do not wait for the next weekly run.
        tasks.append(PeriodicTask("replacement", handlers["replacement"], interval_s=15 * 60))
    if "reminders" in handlers:
        tasks.append(PeriodicTask("review-reminders", handlers["reminders"], interval_s=15 * 60))
    if "daily_digest" in handlers:
        tasks.append(PeriodicTask("daily-digest", handlers["daily_digest"], cron_ict="20:00"))
    if "metrics" in handlers:
        # Keep analytics on the slower jobs lane; an exception is isolated by WorkerLoop.
        tasks.append(PeriodicTask("metrics-collector", handlers["metrics"], interval_s=15 * 60))
    if "fan_out" in handlers:
        tasks.append(PeriodicTask("fan-out", handlers["fan_out"], interval_s=120))
    if "weekend_scan" in handlers:
        # Saturday events: research Monday, refresh Thursday, both before Harry's review.
        tasks.append(PeriodicTask("weekend-scan-mon", handlers["weekend_scan"], cron_ict="MON 07:00"))
        tasks.append(PeriodicTask("weekend-scan-thu", handlers["weekend_scan"], cron_ict="THU 07:00"))
    if "weekend_check" in handlers:
        tasks.append(PeriodicTask("weekend-check-thu", handlers["weekend_check"], cron_ict="THU 12:00"))
    if "content_jobs" in handlers:
        tasks.append(PeriodicTask("content-job-processor", handlers["content_jobs"], interval_s=10))
    return tuple(tasks)


class JobsLane:
    """Run the content jobs scheduler; failures are isolated by WorkerLoop."""

    def __init__(self, loop) -> None:
        self._loop = loop

    def run_forever(self) -> int:
        self._loop.run_forever()
        return 0


class GeneratePackageLaneFactory(LanePackageFactory):
    """Adapt package generation to the per-slot package factory port used by RunLanes."""

    def __init__(self, use_case: GeneratePackage, lane_store, *, package_spec_hash: str) -> None:
        self._use_case = use_case
        self._lane_store = lane_store
        self._package_spec_hash = package_spec_hash

    def create(
        self,
        slot_id: str,
        lane: str,
        *,
        excluded_topic_keys: tuple[str, ...],
        attempt: int = 0,
        binding: LaneBinding | None = None,
    ) -> LanePackage:
        request = self._lane_store.draft_request(
            slot_id,
            lane,
            now_ms=0,
            recent_topics=excluded_topic_keys,
        )
        spec: dict[str, object] = {"config_hash": self._package_spec_hash, "lane": lane}
        if attempt:
            spec["attempt"] = attempt  # attempt 0 keeps the key of packages already generated
        if binding is not None:
            # Each approved event (or fallback choice) gets its own idempotency key.
            spec["binding"] = {"kind": binding.kind, "candidate_id": binding.candidate_id}
            facts = dict(request.facts)
            if binding.kind == "event":
                facts.update(
                    weekend_event=dict(binding.payload),
                    topic=str(binding.payload.get("name") or ""),
                    topic_key=f"weekend-event:{binding.candidate_id}",
                )
            else:
                facts["saturday_fallback"] = True
            request = replace(request, facts=facts)
        lane_hash = hashlib.sha256(canonical_json_bytes(spec)).hexdigest()
        result = self._use_case.execute(
            GeneratePackageCommand(
                request=request,
                package_spec_hash=lane_hash,
                generator_version="legacy-adapter-v1",
                lane=lane,
                candidate_id=None if binding is None else binding.candidate_id,
            )
        )
        return LanePackage(result.package.id, result.package.topic_key)

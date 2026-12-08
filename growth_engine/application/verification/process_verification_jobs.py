from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol, Sequence

from growth_engine.application.ports.clock import Clock
from growth_engine.application.verification.verify_publication import VerifyPublication


_FAILURE_RETRY_MS = 15 * 60_000


class VerifyJobStore(Protocol):
    def claim_verify_jobs(self, now_ms: int, *, limit: int = 10) -> Sequence[tuple[str, str, str]]: ...

    def finish_verify_job(
        self,
        job_id: str,
        lease_token: str,
        *,
        at_ms: int,
        retry_at_ms: int | None = None,
        error: str | None = None,
        dead: bool = False,
    ) -> bool: ...


@dataclass(frozen=True)
class VerifyJobsResult:
    claimed: int
    verified: int
    retried: int
    failed: int


class ProcessVerificationJobs:
    """Run due verify_publication jobs queued by receipt apply; reschedule reads Meta could not answer."""

    def __init__(self, store: VerifyJobStore, verify: VerifyPublication, clock: Clock) -> None:
        self._store = store
        self._verify = verify
        self._clock = clock

    def execute(self) -> VerifyJobsResult:
        jobs = self._store.claim_verify_jobs(self._clock.now_ms())
        verified = retried = failed = 0
        logger = logging.getLogger("growth_engine.publish")
        for job_id, lease_token, delivery_id in jobs:
            try:
                result = self._verify.execute(delivery_id)
            except Exception as error:
                failed += 1
                logger.error("verify failed: delivery_id=%s error_type=%s", delivery_id, type(error).__name__)
                self._store.finish_verify_job(
                    job_id,
                    lease_token,
                    at_ms=self._clock.now_ms(),
                    retry_at_ms=self._clock.now_ms() + _FAILURE_RETRY_MS,
                    error=f"verify:{type(error).__name__}",
                )
                continue
            logger.info("verify delivery_id=%s outcome=%s state=%s", delivery_id, result.outcome,
                        result.delivery_state.value)
            if result.retry_at_ms is not None:
                retried += 1
                self._store.finish_verify_job(
                    job_id, lease_token, at_ms=self._clock.now_ms(), retry_at_ms=result.retry_at_ms,
                    error=f"verify:{result.outcome}",
                )
            else:
                verified += 1
                self._store.finish_verify_job(job_id, lease_token, at_ms=self._clock.now_ms())
        return VerifyJobsResult(len(jobs), verified, retried, failed)

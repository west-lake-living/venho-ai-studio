from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from growth_engine.adapters.inbound.workers.jobs_lane import (
    build_jobs_tasks,
    gate_production_generation,
)
from growth_engine.adapters.inbound.workers.loop import PeriodicTask, WorkerLoop
from growth_engine.application.content.run_lanes import (
    LanePackage,
    LaneTarget,
    RunLanes,
)
from growth_engine.application.scheduling.reserve_target import TargetAlreadyReserved
from growth_engine.domain.delivery.delivery import Delivery
from growth_engine.domain.delivery.states import DeliveryState
from typer.testing import CliRunner


def test_worker_cli_dispatches_jobs_lane(monkeypatch):
    from growth_engine.adapters.inbound.cli import main as cli_main

    calls = []

    class FakeLane:
        def run_forever(self):
            calls.append("jobs")
            return 0

    settings = SimpleNamespace(db_path="/tmp/test-growth.sqlite")
    monkeypatch.setattr(cli_main.Settings, "from_env", lambda: settings)
    monkeypatch.setattr(
        "growth_engine.bootstrap.build_container",
        lambda configured: SimpleNamespace(publish_lane=FakeLane(), jobs_lane=FakeLane()),
    )
    result = CliRunner().invoke(cli_main.app, ["worker", "--lane", "jobs"])

    assert result.exit_code == 0
    assert calls == ["jobs"]


def test_recurring_generation_is_blocked_fail_closed_in_disabled_production():
    calls = []
    allowed = {"value": False}
    handler = gate_production_generation(
        lambda: calls.append("generated"),
        environment="production",
        controls_allow_generation=lambda: allowed["value"],
    )

    assert handler() == {"skipped": "production_generation_controls"}
    assert calls == []
    allowed["value"] = True
    assert handler() is None
    assert calls == ["generated"]


def test_recurring_generation_remains_enabled_outside_production():
    calls = []
    handler = gate_production_generation(
        lambda: calls.append("generated"),
        environment="test",
        controls_allow_generation=lambda: False,
    )

    assert handler() is None
    assert calls == ["generated"]


def test_cutover_readiness_cli_uses_read_only_service_without_bootstrap(monkeypatch, tmp_path):
    from growth_engine.adapters.inbound.cli import main as cli_main
    from growth_engine.application.ops.cutover_readiness import CutoverReadinessResult

    monkeypatch.setattr(
        cli_main.Settings,
        "from_env",
        lambda: SimpleNamespace(db_path=str(tmp_path / "production.db")),
    )
    monkeypatch.setattr(
        "growth_engine.application.ops.cutover_readiness.CutoverReadiness",
        lambda _path: SimpleNamespace(
            execute=lambda _date, _time: CutoverReadinessResult(
                True,
                "2026-11-20",
                "09:00",
                "delivery-synthetic",
                "revision-synthetic",
                "PASS",
                (),
                "1124616474074140",
                "GE_MAKE_WEBHOOK_URL_PAGE_A",
            )
        ),
    )
    monkeypatch.setattr(
        "growth_engine.bootstrap.build_container",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("readiness command must not build the full application")
        ),
    )

    result = CliRunner().invoke(
        cli_main.app,
        ["cutover-readiness", "--date", "2026-11-20", "--time", "09:00"],
    )

    assert result.exit_code == 0, result.output
    assert '"mapping_dry_run": "PASS"' in result.output
    assert '"mapping_target_id": "1124616474074140"' in result.output


def test_test_receipt_cli_runs_only_one_receipt_batch(monkeypatch, tmp_path):
    from growth_engine.adapters.inbound.cli import main as cli_main

    (tmp_path / "venho/state/growth-engine-test").mkdir(parents=True)
    database = tmp_path / "venho/state/growth-engine-test/growth_engine.db"
    settings = SimpleNamespace(env="test", db_path=str(database))
    calls = []
    monkeypatch.setattr(cli_main.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli_main.Settings, "from_env", lambda: settings)
    monkeypatch.setattr(
        "growth_engine.bootstrap.build_container",
        lambda configured: SimpleNamespace(
            process_receipt_jobs=SimpleNamespace(
                execute=lambda: (calls.append("receipt-batch") or SimpleNamespace(claimed=1, completed=1, failed=0))
            ),
            publish_lane=SimpleNamespace(run_forever=lambda: calls.append("scheduler")),
            dispatch_outbox=SimpleNamespace(execute=lambda *_args: calls.append("dispatch")),
        ),
    )

    result = CliRunner().invoke(cli_main.app, ["apply-test-receipts"])

    assert result.exit_code == 0
    assert "receipt_jobs claimed=1 completed=1 failed=0" in result.stdout
    assert calls == ["receipt-batch"]


def test_test_receipt_cli_refuses_non_test_environment(monkeypatch):
    from growth_engine.adapters.inbound.cli import main as cli_main

    monkeypatch.setattr(
        cli_main.Settings,
        "from_env",
        lambda: SimpleNamespace(env="production", db_path="/tmp/prod.db"),
    )
    monkeypatch.setattr(
        "growth_engine.bootstrap.build_container",
        lambda _settings: (_ for _ in ()).throw(AssertionError("must not build production container")),
    )

    result = CliRunner().invoke(cli_main.app, ["apply-test-receipts"])

    assert result.exit_code != 0
    assert "requires GE_ENV=test" in result.output


def test_test_receipt_cli_refuses_database_outside_test_state(monkeypatch, tmp_path):
    from growth_engine.adapters.inbound.cli import main as cli_main

    monkeypatch.setattr(cli_main.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        cli_main.Settings,
        "from_env",
        lambda: SimpleNamespace(env="test", db_path=str(tmp_path / "production.db")),
    )
    monkeypatch.setattr(
        "growth_engine.bootstrap.build_container",
        lambda _settings: (_ for _ in ()).throw(AssertionError("must not build isolated container")),
    )

    result = CliRunner().invoke(cli_main.app, ["apply-test-receipts"])

    assert result.exit_code != 0
    assert "inside the isolated TEST state directory" in result.output


ICT = ZoneInfo("Asia/Ho_Chi_Minh")


class FakeClock:
    def __init__(self, value: datetime) -> None:
        self.current_ms = int(value.timestamp() * 1000)

    def now_ms(self) -> int:
        return self.current_ms

    def advance(self, seconds: float) -> None:
        self.current_ms += round(seconds * 1000)


def _ict_time(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000, timezone.utc).astimezone(ICT).strftime(
        "%a %H:%M"
    )


def test_jobs_worker_runs_ict_cron_tasks_at_the_scheduled_times_for_a_week():
    clock = FakeClock(datetime(2026, 11, 1, 17, 0, tzinfo=timezone.utc))  # Mon 00:00 ICT
    seen: dict[str, list[str]] = {
        "ensure_slots": [], "weekly": [], "fast": [], "replacement": []
    }
    tasks = build_jobs_tasks(
        {
            name: (lambda key=name: seen[key].append(_ict_time(clock.now_ms())))
            for name in seen
        }
    )
    loop = WorkerLoop(tasks, clock, sleep=clock.advance)

    loop.run_until(clock.now_ms() + 7 * 24 * 60 * 60 * 1000)

    assert seen["ensure_slots"] == [
        "Mon 00:10",
        "Tue 00:10",
        "Wed 00:10",
        "Thu 00:10",
        "Fri 00:10",
        "Sat 00:10",
        "Sun 00:10",
    ]
    assert seen["weekly"] == ["Mon 06:00", "Mon 07:00"]
    assert "Mon 07:40" in seen["fast"] and "Mon 22:40" in seen["fast"]
    assert len(seen["fast"]) == 16 * 6
    assert not any(run.startswith("Sun") for run in seen["fast"])
    assert seen["replacement"][0] == "Mon 00:15"
    assert len(seen["replacement"]) == 4 * 24 * 7


def test_notification_jobs_use_reminder_interval_and_ict_digest_time():
    calls: list[str] = []
    tasks = build_jobs_tasks({
        "ensure_slots": lambda: None,
        "weekly": lambda: None,
        "fast": lambda: None,
        "reminders": lambda: calls.append("reminders"),
        "daily_digest": lambda: calls.append("daily-digest"),
    })
    by_name = {task.name: task for task in tasks}

    assert by_name["review-reminders"].interval_s == 15 * 60
    assert by_name["daily-digest"].cron_ict == "20:00"
    by_name["review-reminders"].fn()
    by_name["daily-digest"].fn()
    assert calls == ["reminders", "daily-digest"]


class FakeLaneStore:
    def __init__(self, targets: list[LaneTarget], recent: tuple[str, ...] = ()) -> None:
        self.targets = {target.target_id: target for target in targets}
        self.recent = recent
        self.refreshed: list[str] = []
        self.ensure_calls: list[tuple[int, int]] = []

    def ensure_slots(self, now_ms: int, *, horizon_days: int) -> None:
        self.ensure_calls.append((now_ms, horizon_days))

    def select_targets(self, lane: str, *, now_ms: int, horizon_days: int) -> list[LaneTarget]:
        self.selection_modes = getattr(self, "selection_modes", []) + [lane]
        return list(self.targets.values())

    def list_recent_topic_keys(self, since_ms: int, *, exclude_slot_id: str | None = None) -> tuple[str, ...]:
        self.excluded_slots = getattr(self, "excluded_slots", []) + [exclude_slot_id]
        return self.recent

    def never_reserved(self, slot_id: str) -> bool:
        return getattr(self, "fresh", False)

    def slot_package_count(self, slot_id: str) -> int:
        return getattr(self, "package_count", 1)

    def refresh_target(self, target_id: str) -> LaneTarget | None:
        self.refreshed.append(target_id)
        return self.targets.get(target_id)


class FakePackageFactory:
    def __init__(self, packages: list[LanePackage]) -> None:
        self.packages = iter(packages)
        self.requests: list[tuple[str, str, tuple[str, ...]]] = []

    def create(
        self, slot_id: str, lane: str, *, excluded_topic_keys: tuple[str, ...], attempt: int = 0
    ) -> LanePackage:
        self.requests.append((slot_id, lane, excluded_topic_keys))
        self.attempts = getattr(self, "attempts", []) + [attempt]
        return next(self.packages)


class FakeReserveTarget:
    def __init__(self, *, lose_for: str | None = None) -> None:
        self.lose_for = lose_for
        self.calls: list[tuple[str, str, str]] = []

    def execute(self, target_id: str, *, package_id: str, lane: str, correlation_id: str) -> object:
        self.calls.append((target_id, package_id, lane))
        if target_id == self.lose_for:
            raise TargetAlreadyReserved("another worker reserved this target")
        return object()


def _target(
    target_id: str,
    channel_id: str,
    *,
    state: DeliveryState | None = None,
    live_execution: bool = False,
    lane: str = "fast",
) -> LaneTarget:
    delivery = Delivery(f"delivery-{target_id}", state) if state is not None else None
    return LaneTarget(
        target_id=target_id,
        slot_id="slot-1",
        channel_id=channel_id,
        lane=lane,
        delivery=delivery,
        live_execution=live_execution,
    )


def _runner(store, package_factory, reserve, clock):
    return RunLanes(store, package_factory, reserve, clock)


def test_fast_lane_skips_published_page_a_and_reserves_only_unprocessed_page_b():
    clock = FakeClock(datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc))
    store = FakeLaneStore(
        [
            _target("target-a", "fb_hanoi", state=DeliveryState.PUBLISHED, lane="regular"),
            _target("target-b", "fb_venho", lane="regular"),
            _target("target-c", "ig_venho", state=DeliveryState.DRAFT, live_execution=True, lane="regular"),
        ]
    )
    packages = FakePackageFactory([LanePackage("package-1", "topic-new")])
    reserve = FakeReserveTarget()

    result = _runner(store, packages, reserve, clock).run_fast(horizon_days=14)

    assert result.reserved_target_ids == ("target-b",)
    assert result.skipped_target_ids == ("target-a", "target-c")
    assert reserve.calls == [("target-b", "package-1", "regular")]
    assert store.ensure_calls == []


def test_fast_lane_rereads_target_after_reservation_race_without_creating_a_slot():
    clock = FakeClock(datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc))
    store = FakeLaneStore([_target("target-b", "fb_venho", lane="regular")])
    packages = FakePackageFactory([LanePackage("package-1", "topic-new")])
    reserve = FakeReserveTarget(lose_for="target-b")

    result = _runner(store, packages, reserve, clock).run_fast(horizon_days=14)

    assert result.raced_target_ids == ("target-b",)
    assert store.refreshed == ["target-b"]
    assert store.ensure_calls == []


def test_topic_key_used_in_last_120_days_is_not_reserved():
    clock = FakeClock(datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc))
    store = FakeLaneStore(
        [_target("target-b", "fb_venho", lane="regular")], recent=("topic-recent",)
    )
    packages = FakePackageFactory([LanePackage("package-1", "topic-recent")])
    reserve = FakeReserveTarget()

    result = _runner(store, packages, reserve, clock).run_fast(horizon_days=14)

    assert result.reserved_target_ids == ()
    assert result.duplicate_topic_slot_ids == ("slot-1",)
    assert packages.requests[0][2] == ("topic-recent",)
    assert reserve.calls == []


def test_unreserved_slot_with_a_duplicate_topic_gets_exactly_one_retry():
    clock = FakeClock(datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc))
    for second, reserved, duplicates in (
        ("topic-new", ("target-a",), ()),
        ("topic-recent", (), ("slot-1",)),
    ):
        store = FakeLaneStore([_target("target-a", "fb_hanoi", lane="regular")], recent=("topic-recent",))
        store.fresh = True
        packages = FakePackageFactory([LanePackage("p1", "topic-recent"), LanePackage("p2", second)])
        reserve = FakeReserveTarget()

        result = _runner(store, packages, reserve, clock).run_fast(horizon_days=14)

        assert packages.attempts == [0, 1]
        assert store.excluded_slots == ["slot-1"]
        assert result.reserved_target_ids == reserved
        assert result.duplicate_topic_slot_ids == duplicates
        assert [call[1] for call in reserve.calls] == (["p2"] if reserved else [])


def test_slot_with_delivery_history_never_retries_a_repeated_topic():
    clock = FakeClock(datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc))
    store = FakeLaneStore(
        [_target("target-a", "fb_hanoi", state=DeliveryState.SUPERSEDED, lane="regular")],
        recent=("topic-recent",),
    )
    packages = FakePackageFactory([LanePackage("p1", "topic-recent")])
    result = _runner(store, packages, FakeReserveTarget(), clock).run_fast(horizon_days=14)
    assert packages.attempts == [0]
    assert store.excluded_slots == [None]
    assert result.duplicate_topic_slot_ids == ("slot-1",)


def test_replacement_asks_for_a_new_package_and_never_retries_a_repeat():
    # attempt 0 is the rejected package's own key; reusing it would return the rejected topic.
    clock = FakeClock(datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc))
    store = FakeLaneStore(
        [_target("target-a", "fb_hanoi", state=DeliveryState.SUPERSEDED, lane="regular")],
        recent=("topic-rejected",),
    )
    store.fresh = True
    store.package_count = 1
    packages = FakePackageFactory([LanePackage("p2", "topic-rejected")])
    result = _runner(store, packages, FakeReserveTarget(), clock).run_replacement(horizon_days=14)
    assert packages.attempts == [1]
    assert packages.requests[0][2] == ("topic-rejected",)
    assert store.excluded_slots == [None]
    assert result.duplicate_topic_slot_ids == ("slot-1",)


def test_replacement_stops_paying_after_three_new_packages_for_a_slot():
    clock = FakeClock(datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc))
    store = FakeLaneStore(
        [_target("target-a", "fb_hanoi", state=DeliveryState.SUPERSEDED, lane="regular")],
        recent=(),
    )
    store.package_count = 4
    packages = FakePackageFactory([])
    reserve = FakeReserveTarget()
    result = _runner(store, packages, reserve, clock).run_replacement(horizon_days=14)
    assert packages.requests == []
    assert reserve.calls == []
    assert result.duplicate_topic_slot_ids == ("slot-1",)


def test_replacement_lane_never_replaces_target_with_live_execution_or_published_delivery():
    clock = FakeClock(datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc))
    store = FakeLaneStore(
        [
            _target("live", "fb_hanoi", state=DeliveryState.UNKNOWN, live_execution=True, lane="replacement"),
            _target("published", "fb_venho", state=DeliveryState.PUBLISHED, lane="replacement"),
        ]
    )
    packages = FakePackageFactory([])
    reserve = FakeReserveTarget()

    result = _runner(store, packages, reserve, clock).run_replacement(horizon_days=14)

    assert result.skipped_target_ids == ("live", "published")
    assert reserve.calls == []
    assert packages.requests == []


def test_weekly_lane_ensures_two_weeks_and_reuses_one_package_for_all_page_targets():
    clock = FakeClock(datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc))
    store = FakeLaneStore(
        [
            _target("target-a", "fb_hanoi", lane="regular"),
            _target("target-b", "fb_venho", lane="regular"),
        ]
    )
    packages = FakePackageFactory([LanePackage("package-1", "topic-weekly")])
    reserve = FakeReserveTarget()

    result = _runner(store, packages, reserve, clock).run_weekly(horizon_days=14)

    assert store.ensure_calls == [(clock.now_ms(), 14)]
    assert store.selection_modes == ["weekly"]
    assert result.reserved_target_ids == ("target-a", "target-b")
    assert reserve.calls == [
        ("target-a", "package-1", "regular"),
        ("target-b", "package-1", "regular"),
    ]
    assert len(packages.requests) == 1


def test_replacement_lane_reserves_only_superseded_non_live_target():
    clock = FakeClock(datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc))
    store = FakeLaneStore(
        [
            _target("replacement", "fb_venho", state=DeliveryState.SUPERSEDED, lane="regular"),
            _target("live", "fb_hanoi", state=DeliveryState.EXECUTING, lane="regular"),
        ]
    )
    packages = FakePackageFactory([LanePackage("package-1", "replacement-topic")])
    reserve = FakeReserveTarget()

    result = _runner(store, packages, reserve, clock).run_replacement(horizon_days=14)

    assert result.reserved_target_ids == ("replacement",)
    assert result.skipped_target_ids == ("live",)
    assert reserve.calls == [("replacement", "package-1", "regular")]


def test_worker_records_task_errors_and_continues_to_next_task():
    clock = FakeClock(datetime(2026, 11, 1, 16, 0, tzinfo=timezone.utc))
    seen: list[str] = []
    errors: list[tuple[str, str]] = []
    tasks = (
        PeriodicTask("broken", lambda: (_ for _ in ()).throw(RuntimeError("boom")), interval_s=5),
        PeriodicTask("healthy", lambda: seen.append("ok"), interval_s=5),
    )
    loop = WorkerLoop(tasks, clock, sleep=clock.advance, on_error=lambda task, error: errors.append((task.name, str(error))))

    loop.run_until(clock.now_ms() + 5_000)

    assert seen == ["ok"]
    assert errors == [("broken", "boom")]


class FakeWeekend:
    def __init__(self, bindings: dict[str, tuple[str, object | None]]) -> None:
        self.bindings = bindings
        self.used: list[tuple[str, str]] = []

    def slot_binding(self, slot_id: str):
        return self.bindings.get(slot_id)

    def mark_candidate_used(self, candidate_id: str, *, slot_id: str, now_ms: int, correlation_id: str) -> bool:
        self.used.append((candidate_id, slot_id))
        return True


class BindingPackageFactory(FakePackageFactory):
    def create(self, slot_id, lane, *, excluded_topic_keys, attempt=0, binding=None):
        self.bindings = getattr(self, "bindings", []) + [binding]
        return super().create(slot_id, lane, excluded_topic_keys=excluded_topic_keys, attempt=attempt)


def _saturday_targets():
    return [_target("target-a", "fb_hanoi", lane="special")]


def test_saturday_slot_without_an_approved_event_is_never_written():
    from types import SimpleNamespace as NS

    clock = FakeClock(datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc))
    for binding in (("wait", None), ("skip", NS(candidate_id="c-skip", payload={}))):
        packages = BindingPackageFactory([LanePackage("package-1", "topic-new")])
        reserve = FakeReserveTarget()
        runner = RunLanes(FakeLaneStore(_saturday_targets()), packages, reserve, clock, weekend=FakeWeekend({"slot-1": binding}))

        result = runner.run_weekly(horizon_days=14)

        assert result.waiting_event_slot_ids == ("slot-1",)
        assert packages.requests == [] and reserve.calls == []


def test_saturday_slot_is_written_from_the_approved_event_and_consumes_it():
    from types import SimpleNamespace as NS

    clock = FakeClock(datetime(2026, 12, 9, 4, 40, tzinfo=timezone.utc))
    weekend = FakeWeekend({"slot-1": ("event", NS(candidate_id="cand-1", payload={"name": "TIX3"}))})
    packages = BindingPackageFactory([LanePackage("package-1", "weekend-event:cand-1")])
    reserve = FakeReserveTarget()

    result = RunLanes(FakeLaneStore(_saturday_targets()), packages, reserve, clock, weekend=weekend).run_fast(horizon_days=14)

    assert result.reserved_target_ids == ("target-a",)
    assert packages.bindings[0].kind == "event" and packages.bindings[0].candidate_id == "cand-1"
    assert weekend.used == [("cand-1", "slot-1")]


def test_fallback_is_only_written_when_harry_chose_it_and_regular_slots_are_unaffected():
    from types import SimpleNamespace as NS

    clock = FakeClock(datetime(2026, 12, 10, 5, 40, tzinfo=timezone.utc))
    weekend = FakeWeekend({"slot-1": ("fallback", NS(candidate_id="fb-1", payload={"choice": "fallback"}))})
    packages = BindingPackageFactory([LanePackage("package-1", "saturday:topic")])
    result = RunLanes(FakeLaneStore(_saturday_targets()), packages, FakeReserveTarget(), clock, weekend=weekend).run_fast(horizon_days=14)
    assert result.reserved_target_ids == ("target-a",)
    assert packages.bindings[0].kind == "fallback"

    regular = FakeWeekend({})
    packages = FakePackageFactory([LanePackage("package-2", "topic-regular")])
    result = RunLanes(
        FakeLaneStore([_target("target-b", "fb_hanoi", lane="regular")]), packages, FakeReserveTarget(), clock, weekend=regular
    ).run_fast(horizon_days=14)
    assert result.reserved_target_ids == ("target-b",)
    assert regular.used == []


def test_weekend_tasks_are_scheduled_monday_thursday_and_thursday_noon():
    noop = lambda: None  # noqa: E731
    tasks = build_jobs_tasks(
        {"ensure_slots": noop, "weekly": noop, "fast": noop, "weekend_scan": noop, "weekend_check": noop}
    )
    schedule = {task.name: task.cron_ict for task in tasks if task.name.startswith("weekend")}
    assert schedule == {
        "weekend-scan-mon": "MON 07:00",
        "weekend-scan-thu": "THU 07:00",
        "weekend-check-thu": "THU 12:00",
    }

from concurrent.futures import ThreadPoolExecutor

import pytest

from core.production_scheduler import (
    LeaseError,
    ProductionScheduler,
    SchedulerCorruption,
    SchedulerError,
    TaskConflict,
)


def _task(scheduler, task_id, mode, created=None, stage=None):
    if created is not None:
        scheduler._clock = lambda: created
    return scheduler.enqueue(
        task_id=task_id,
        session_id=f"session-{task_id}",
        chat_id="42",
        mode=mode,
        stage=stage or ("PIPELINE" if mode == "AUTO" else "A"),
    )


def test_active_manual_session_task_query_matches_queued_and_running_only(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    scheduler.enqueue(
        task_id="manual-queued", session_id="target-session", chat_id="42",
        mode="MANUEL", stage="A",
    )
    scheduler.enqueue(
        task_id="manual-running", session_id="target-session", chat_id="42",
        mode="MANUEL", stage="B",
    )
    scheduler.enqueue(
        task_id="other-session", session_id="other-session", chat_id="42",
        mode="MANUEL", stage="C",
    )
    scheduler.enqueue(
        task_id="auto-task", session_id="target-session", chat_id="42",
        mode="AUTO", stage="PIPELINE",
    )

    assert scheduler.has_active_manual_session_tasks("target-session") is True
    running = scheduler.claim_next("worker")
    assert running["task_id"] == "auto-task"  # AUTO priority remains unchanged
    scheduler.complete(running["task_id"], "worker", running["lease_token"])
    assert scheduler.has_active_manual_session_tasks("target-session") is True

    manual = scheduler.claim_next("worker-2")
    assert manual["task_id"] == "manual-queued"
    assert scheduler.has_active_manual_session_tasks("target-session") is True
    scheduler.complete(manual["task_id"], "worker-2", manual["lease_token"])
    assert scheduler.has_active_manual_session_tasks("target-session") is True
    final_manual = scheduler.claim_next("worker-3")
    assert final_manual["task_id"] == "manual-running"
    assert scheduler.has_active_manual_session_tasks("target-session") is True
    scheduler.complete(final_manual["task_id"], "worker-3", final_manual["lease_token"])
    assert scheduler.has_active_manual_session_tasks("target-session") is False

def test_auto_is_claimed_before_older_manual_and_each_mode_is_fifo(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=3, auto_reserved_slots=1)
    _task(scheduler, "m1", "MANUEL", created=1)
    _task(scheduler, "m2", "MANUEL", created=2)
    _task(scheduler, "a2", "AUTO", created=4)
    _task(scheduler, "a1", "AUTO", created=3)

    first = scheduler.claim_next("worker-1")
    second = scheduler.claim_next("worker-2")
    third = scheduler.claim_next("worker-3")

    assert [first["task_id"], second["task_id"], third["task_id"]] == ["a1", "a2", "m1"]


def test_manual_cannot_consume_reserved_auto_capacity(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    _task(scheduler, "m1", "MANUEL", created=1)
    _task(scheduler, "m2", "MANUEL", created=2)

    first = scheduler.claim_next("worker-manual")
    assert first["task_id"] == "m1"
    assert scheduler.claim_next("worker-manual-2") is None

    _task(scheduler, "a1", "AUTO", created=3)
    auto = scheduler.claim_next("worker-auto")
    assert auto["task_id"] == "a1"
    assert scheduler.snapshot()["running_manual"] == 1
    assert scheduler.snapshot()["running_auto"] == 1


def test_auto_can_use_all_available_capacity(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    _task(scheduler, "a1", "AUTO")
    _task(scheduler, "a2", "AUTO")
    assert scheduler.claim_next("w1")["task_id"] == "a1"
    assert scheduler.claim_next("w2")["task_id"] == "a2"


def test_enqueue_is_idempotent_but_rejects_task_id_reuse(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    first = _task(scheduler, "same", "AUTO")
    again = _task(scheduler, "same", "AUTO")
    assert first == again
    with pytest.raises(TaskConflict):
        scheduler.enqueue(
            task_id="same", session_id="different", chat_id="42",
            mode="AUTO", stage="PIPELINE",
        )


def test_claim_is_exclusive_across_concurrent_workers(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=8, auto_reserved_slots=1)
    _task(scheduler, "only-one", "AUTO")
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda i: scheduler.claim_next(f"worker-{i}"), range(8)))
    winners = [claim for claim in claims if claim is not None]
    assert len(winners) == 1
    assert winners[0]["task_id"] == "only-one"


def test_lease_renew_complete_and_stale_token_rejection(tmp_path):
    now = [100.0]
    scheduler = ProductionScheduler(
        tmp_path, max_concurrent=2, auto_reserved_slots=1,
        lease_seconds=10, clock=lambda: now[0],
    )
    _task(scheduler, "a1", "AUTO")
    claim = scheduler.claim_next("worker-1")
    assert scheduler.lease_is_valid("a1", "worker-1", claim["lease_token"])

    renewed = scheduler.renew("a1", "worker-1", claim["lease_token"], lease_seconds=20)
    assert renewed["lease_expires_at"] == 120.0
    completed = scheduler.complete("a1", "worker-1", claim["lease_token"])
    assert completed["state"] == "completed"
    with pytest.raises(LeaseError):
        scheduler.complete("a1", "worker-1", claim["lease_token"])


def test_expired_lease_is_requeued_and_old_worker_is_fenced(tmp_path):
    now = [100.0]
    scheduler = ProductionScheduler(
        tmp_path, max_concurrent=2, auto_reserved_slots=1,
        lease_seconds=5, clock=lambda: now[0],
    )
    _task(scheduler, "a1", "AUTO")
    first = scheduler.claim_next("worker-old")
    now[0] = 106.0

    assert scheduler.reap_expired() == 1
    second = scheduler.claim_next("worker-new")
    assert second["task_id"] == "a1"
    assert second["lease_token"] != first["lease_token"]
    assert not scheduler.lease_is_valid("a1", "worker-old", first["lease_token"])
    with pytest.raises(LeaseError):
        scheduler.complete("a1", "worker-old", first["lease_token"])


def test_release_retries_only_until_attempt_limit(tmp_path):
    scheduler = ProductionScheduler(
        tmp_path, max_concurrent=2, auto_reserved_slots=1, max_attempts=2,
    )
    _task(scheduler, "a1", "AUTO")
    first = scheduler.claim_next("w1")
    released = scheduler.release("a1", "w1", first["lease_token"], error="temporary")
    assert released["state"] == "queued"

    second = scheduler.claim_next("w2")
    failed = scheduler.release("a1", "w2", second["lease_token"], error="still failing")
    assert failed["state"] == "failed"


def test_cancel_only_accepts_queued_tasks(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    _task(scheduler, "a1", "AUTO")
    claim = scheduler.claim_next("w1")
    with pytest.raises(SchedulerError):
        scheduler.cancel("a1")
    scheduler.release("a1", "w1", claim["lease_token"], retry=False)
    _task(scheduler, "a2", "AUTO")
    assert scheduler.cancel("a2")["state"] == "cancelled"


def test_queue_survives_scheduler_restart(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    _task(scheduler, "a1", "AUTO")
    scheduler2 = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    assert scheduler2.get("a1")["state"] == "queued"
    assert scheduler2.claim_next("worker")["task_id"] == "a1"


def test_corrupt_queue_fails_closed_without_overwriting_data(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    scheduler.queue_path.write_text("{broken", encoding="utf-8")
    with pytest.raises(SchedulerCorruption):
        scheduler.enqueue(
            task_id="a1", session_id="s1", chat_id="42", mode="AUTO", stage="PIPELINE",
        )
    assert scheduler.queue_path.read_text(encoding="utf-8") == "{broken"


def test_mode_and_stage_contract_is_strict(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    with pytest.raises(ValueError):
        scheduler.enqueue(task_id="m1", session_id="s1", chat_id="42", mode="MANUEL", stage="PIPELINE")
    with pytest.raises(ValueError):
        scheduler.enqueue(task_id="a1", session_id="s1", chat_id="42", mode="AUTO", stage="C")
    with pytest.raises(ValueError):
        scheduler.enqueue(task_id="x", session_id="s1", chat_id="42", mode="BOTH", stage="A")


def test_snapshot_separates_auto_and_manual_work(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    _task(scheduler, "a1", "AUTO")
    _task(scheduler, "m1", "MANUEL")
    snapshot = scheduler.snapshot()
    assert snapshot["queued_auto"] == 1
    assert snapshot["queued_manual"] == 1
    assert snapshot["running_auto"] == snapshot["running_manual"] == 0



def test_expired_lease_respects_max_attempts(tmp_path):
    now = [100.0]
    scheduler = ProductionScheduler(
        tmp_path, max_concurrent=2, auto_reserved_slots=1,
        lease_seconds=5, max_attempts=1, clock=lambda: now[0],
    )
    _task(scheduler, "a1", "AUTO")
    claim = scheduler.claim_next("worker")
    now[0] = 106.0

    assert scheduler.reap_expired() == 1
    assert scheduler.get("a1")["state"] == "failed"
    assert scheduler.claim_next("replacement-worker") is None
    assert claim["attempts"] == 1


def test_non_finite_lease_durations_are_rejected(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    _task(scheduler, "a1", "AUTO")
    for value in (float("nan"), float("inf"), float("-inf"), 0, -1):
        with pytest.raises(ValueError):
            scheduler.claim_next("worker", lease_seconds=value)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), 0, -1])
def test_renew_rejects_invalid_durations_without_changing_lease(tmp_path, value):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    _task(scheduler, "a1", "AUTO")
    claim = scheduler.claim_next("worker")
    before = scheduler.get("a1")["lease_expires_at"]

    with pytest.raises(ValueError):
        scheduler.renew("a1", "worker", claim["lease_token"], lease_seconds=value)

    assert scheduler.get("a1")["lease_expires_at"] == before


def test_queue_and_lock_symlinks_are_rejected(tmp_path):
    queue_root = tmp_path / "queue-root"
    queue_root.mkdir()
    outside_queue = tmp_path / "outside-queue.json"
    outside_queue.write_text('{"untouched": true}', encoding="utf-8")
    (queue_root / "queue.json").symlink_to(outside_queue)
    with pytest.raises(SchedulerError):
        ProductionScheduler(queue_root, max_concurrent=2, auto_reserved_slots=1)
    assert outside_queue.read_text(encoding="utf-8") == '{"untouched": true}'

    lock_root = tmp_path / "lock-root"
    lock_root.mkdir()
    outside_lock = tmp_path / "outside-lock"
    outside_lock.write_text("", encoding="utf-8")
    (lock_root / ".queue.lock").symlink_to(outside_lock)
    with pytest.raises(SchedulerError):
        ProductionScheduler(lock_root, max_concurrent=2, auto_reserved_slots=1)


@pytest.mark.parametrize("payload", [
    '{"schema_version": true, "revision": 0, "tasks": {}}',
    '{"schema_version": 1, "revision": 0, "tasks": {"x": {"task_id":"x","mode":"AUTO","stage":"PIPELINE","state":"queued","session_id":"s","chat_id":"1","created_at":"bad","updated_at":1,"attempts":0}}}',
    '{"schema_version": 1, "revision": 0, "tasks": {"x": {"task_id":"x","mode":"AUTO","stage":"PIPELINE","state":"queued","session_id":"s","chat_id":"1","created_at":NaN,"updated_at":1,"attempts":0}}}',
    '{"schema_version": 1, "revision": 0, "tasks": {"x": {"task_id":"x","mode":"AUTO","stage":"PIPELINE","state":"queued","session_id":"s","chat_id":"1","created_at":1,"updated_at":1,"attempts":true}}}',
    '{"schema_version": 1, "revision": 0, "tasks": {"x": {"task_id":"x","mode":"AUTO","stage":"PIPELINE","state":"running","session_id":"s","chat_id":"1","created_at":1,"updated_at":1,"attempts":1,"lease_owner":"w","lease_token":"t","lease_expires_at":null}}}',
    '{"schema_version": 1, "revision": 0, "tasks": {"x": {"task_id":"x","mode":"AUTO","stage":"PIPELINE","state":"running","session_id":"s","chat_id":"1","created_at":1,"updated_at":1,"attempts":1,"lease_owner":"w","lease_token":"t","lease_expires_at":NaN}}}',
    '{"schema_version": 1, "revision": 0, "tasks": {"x": {"task_id":"x","mode":"AUTO","stage":"queued","session_id":"s","chat_id":"1","created_at":1,"updated_at":1,"attempts":0}}}',
    '{"schema_version": 1, "revision": 0, "tasks": {"x": {"task_id":"x","mode":"MANUEL","stage":"PIPELINE","state":"queued","session_id":"s","chat_id":"1","created_at":1,"updated_at":1,"attempts":0}}}',
])
def test_invalid_queue_schema_fails_closed_without_rewriting(tmp_path, payload):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    scheduler.queue_path.write_text(payload, encoding="utf-8")

    with pytest.raises(SchedulerCorruption):
        scheduler.snapshot()

    assert scheduler.queue_path.read_text(encoding="utf-8") == payload


def test_noop_operations_do_not_advance_revision_or_write_queue(tmp_path, monkeypatch):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=2, auto_reserved_slots=1)
    initial = scheduler.snapshot()["revision"]
    writes = []
    original_write = scheduler._write_unlocked

    def track_write(state):
        writes.append(state["revision"])
        return original_write(state)

    monkeypatch.setattr(scheduler, "_write_unlocked", track_write)
    assert scheduler.claim_next("idle-worker") is None
    assert scheduler.reap_expired() == 0
    assert scheduler.snapshot()["revision"] == initial

    _task(scheduler, "same", "AUTO")
    after_enqueue = scheduler.snapshot()["revision"]
    before_noop_writes = len(writes)
    _task(scheduler, "same", "AUTO")
    assert scheduler.snapshot()["revision"] == after_enqueue
    assert len(writes) == before_noop_writes


def test_claim_reaps_expired_task_and_advances_revision(tmp_path):
    now = [100.0]
    scheduler = ProductionScheduler(
        tmp_path, max_concurrent=1, auto_reserved_slots=0,
        lease_seconds=5, clock=lambda: now[0],
    )
    _task(scheduler, "a1", "AUTO")
    claim = scheduler.claim_next("worker")
    before = scheduler.snapshot()["revision"]
    now[0] = 106.0

    replacement = scheduler.claim_next("replacement-worker")
    assert replacement["task_id"] == "a1"
    assert scheduler.snapshot()["revision"] == before + 1
    assert claim["lease_token"] != replacement["lease_token"]


def test_cleanup_terminal_tasks_removes_only_expired_terminal_records(tmp_path):
    now = [1000.0]
    scheduler = ProductionScheduler(
        tmp_path, max_concurrent=2, auto_reserved_slots=0,
        lease_seconds=10, clock=lambda: now[0],
    )
    _task(scheduler, "old-completed", "AUTO")
    completed = scheduler.claim_next("worker")
    scheduler.complete("old-completed", "worker", completed["lease_token"])

    _task(scheduler, "old-failed", "AUTO")
    failed = scheduler.claim_next("worker")
    scheduler.release("old-failed", "worker", failed["lease_token"], retry=False, error="failed")

    _task(scheduler, "old-cancelled", "AUTO")
    scheduler.cancel("old-cancelled")

    now[0] = 1990.0
    _task(scheduler, "active", "AUTO")
    active = scheduler.claim_next("active-worker")

    _task(scheduler, "recent", "AUTO")
    recent = scheduler.claim_next("recent-worker")
    scheduler.complete("recent", "recent-worker", recent["lease_token"])

    now[0] = 1999.0
    scheduler.renew("active", "active-worker", active["lease_token"])
    now[0] = 2000.0
    removed = scheduler.cleanup_terminal_tasks(retention_seconds=500)

    assert set(removed) == {"old-completed", "old-failed", "old-cancelled"}
    snapshot = scheduler.snapshot()
    assert snapshot["running_auto"] == 1
    assert snapshot["queued_auto"] == 0
    assert scheduler.get("active")["state"] == "running"
    assert scheduler.get("recent")["state"] == "completed"


def test_cleanup_terminal_tasks_rejects_invalid_retention(tmp_path):
    scheduler = ProductionScheduler(tmp_path, max_concurrent=1, auto_reserved_slots=0)
    with pytest.raises(ValueError):
        scheduler.cleanup_terminal_tasks(retention_seconds=-1)
    with pytest.raises(ValueError):
        scheduler.cleanup_terminal_tasks(retention_seconds=float("nan"))

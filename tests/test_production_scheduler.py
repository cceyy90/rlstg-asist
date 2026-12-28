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

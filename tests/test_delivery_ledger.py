from unittest.mock import patch

from telegram.delivery_ledger import delivery_context_from_env


def test_delivery_ledger_identity_can_be_stable_while_scheduler_lease_is_attempt_scoped(tmp_path):
    calls = []

    class Scheduler:
        def __init__(self, **kwargs):
            calls.append(("init", kwargs))

        def lease_is_valid(self, task_id, worker_id, lease_token):
            calls.append(("lease", task_id, worker_id, lease_token))
            return True

    env = {
        "DELIVERY_TASK_ID": "scheduler-attempt-17",
        "DELIVERY_LEDGER_ID": "controlled-session-stage-e",
        "DELIVERY_WORKER_ID": "worker-1",
        "DELIVERY_LEASE_TOKEN": "lease-token",
        "DELIVERY_QUEUE_ROOT": str(tmp_path),
    }
    with patch.dict("os.environ", env, clear=False), \
         patch("core.production_scheduler.ProductionScheduler", Scheduler):
        context = delivery_context_from_env()

    assert context is not None
    ledger, validator = context
    assert ledger.task_id == "controlled-session-stage-e"
    assert validator() is True
    assert calls[-1] == ("lease", "scheduler-attempt-17", "worker-1", "lease-token")

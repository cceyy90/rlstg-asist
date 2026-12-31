import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("TELEGRAM_CHAT_ID", "42")

from telegram.delivery_ledger import (
    DeliveryConflict,
    DeliveryLedger,
    PayloadConflict,
    TaskPayloadStore,
    start_lease_watchdog,
)
from telegram import telegram_pipeline_worker as pipeline_worker
from telegram import vds_bot


def test_payload_store_is_durable_and_rejects_task_id_reuse(tmp_path):
    store = TaskPayloadStore(tmp_path)
    payload = {"chat_id": 42, "update_id": "7", "type": "text", "text": "örnek", "tone": "dengeli"}
    store.put("tg_auto_42_7", payload)
    assert store.get("tg_auto_42_7") == payload
    with pytest.raises(PayloadConflict):
        store.put("tg_auto_42_7", {**payload, "tone": "teknik"})


def test_delivery_ledger_tracks_every_part_and_recovery_is_fail_closed(tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_7")
    ledger.initialize_assets({"caption": "pending", "threads": "pending"})
    ledger.begin("caption", 0, 2, lease_valid=lambda: True)
    ledger.finish("caption", 0, "delivered", message_id=101)
    assert ledger.summary()["overall"] == "partial"

    ledger.begin("caption", 1, 2, lease_valid=lambda: True)
    recovered = ledger.recover()
    assert recovered["overall"] == "ambiguous"
    assert recovered["assets"]["caption"]["parts"]["1"]["status"] == "ambiguous"
    with pytest.raises(DeliveryConflict):
        ledger.begin("caption", 1, 2, lease_valid=lambda: True)


def test_delivery_ledger_allows_only_explicit_definitive_fallback(tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_8")
    ledger.initialize_assets({"video": "pending"})
    ledger.begin("video", 0, 1, lease_valid=lambda: True)
    ledger.finish("video", 0, "failed_definitive", http_status=413)
    with pytest.raises(DeliveryConflict):
        ledger.begin("video", 0, 1, lease_valid=lambda: True)
    ledger.begin("video", 0, 1, lease_valid=lambda: True, allow_retry=True)
    ledger.finish("video", 0, "delivered", message_id=202)
    assert ledger.summary()["overall"] == "delivered"


def test_delivery_ledger_rejects_send_when_lease_is_invalid(tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_9")
    ledger.initialize_assets({"video": "pending"})
    with pytest.raises(RuntimeError, match="lease"):
        ledger.begin("video", 0, 1, lease_valid=lambda: False)
    assert ledger.summary()["overall"] == "not_started"


class _Response:
    def __init__(self, *, ok=True, status_code=200, payload=None):
        self.ok = ok
        self.status_code = status_code
        self._payload = payload if payload is not None else {
            "ok": True, "result": {"message_id": 321},
        }

    def json(self):
        return self._payload


def test_worker_send_message_records_success(monkeypatch, tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_10")
    ledger.initialize_assets({"caption": "pending"})
    monkeypatch.setattr(pipeline_worker, "_DELIVERY_CONTEXT", (ledger, lambda: True))
    monkeypatch.setattr(pipeline_worker.requests, "post", lambda *_a, **_k: _Response())
    response = pipeline_worker.send_message("caption", delivery_key="caption")
    assert response["result"]["message_id"] == 321
    assert ledger.summary()["overall"] == "delivered"


def test_worker_does_not_retry_ambiguous_telegram_response(monkeypatch, tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_11")
    ledger.initialize_assets({"caption": "pending"})
    monkeypatch.setattr(pipeline_worker, "_DELIVERY_CONTEXT", (ledger, lambda: True))
    calls = []
    monkeypatch.setattr(
        pipeline_worker.requests, "post",
        lambda *_a, **_k: calls.append(True) or _Response(payload={"ok": False, "description": "unknown"}),
    )
    with pytest.raises(pipeline_worker.TelegramDeliveryError):
        pipeline_worker.send_message("caption", delivery_key="caption")
    assert ledger.summary()["overall"] == "ambiguous"
    with pytest.raises(DeliveryConflict):
        pipeline_worker.send_message("caption", delivery_key="caption")
    assert len(calls) == 1


def test_worker_http_413_is_definitive_and_explicit_retry_is_possible(monkeypatch, tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_12")
    ledger.initialize_assets({"video": "pending"})
    monkeypatch.setattr(pipeline_worker, "_DELIVERY_CONTEXT", (ledger, lambda: True))
    responses = iter([
        _Response(ok=False, status_code=413, payload={"ok": False, "description": "too large"}),
        _Response(),
    ])
    monkeypatch.setattr(pipeline_worker.requests, "post", lambda *_a, **_k: next(responses))
    with pytest.raises(pipeline_worker.TelegramDeliveryError) as error:
        pipeline_worker.send_message("video", delivery_key="video")
    assert error.value.status_code == 413
    pipeline_worker.send_message("video", delivery_key="video", allow_retry=True)
    assert ledger.summary()["overall"] == "delivered"


def test_worker_calistir_cancellation_kills_child_process_group(tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    child_script = tmp_path / "child.py"
    child_script.write_text(
        "import os, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(600)'])\n"
        "open(os.environ['GRANDCHILD_PID'], 'w').write(str(p.pid))\n"
        "time.sleep(600)\n",
        encoding="utf-8",
    )
    cancel = threading.Event()
    timer = threading.Timer(0.5, cancel.set)
    timer.start()
    try:
        with pytest.raises(vds_bot.LeaseLostError):
            vds_bot._worker_calistir(
                {**os.environ, "GRANDCHILD_PID": str(pid_file)},
                timeout=10, komut=[sys.executable, str(child_script)],
                cancel_event=cancel, poll_interval=0.05,
            )
    finally:
        timer.cancel()
    assert pid_file.exists()
    pid = int(pid_file.read_text())
    assert not vds_bot._pid_yasiyor(pid)


def test_scheduler_recovery_never_restarts_an_ambiguous_delivery(monkeypatch, tmp_path):
    task_id = "tg_auto_42_13"
    ledger = DeliveryLedger(tmp_path, task_id)
    ledger.initialize_assets({"video": "pending"})
    ledger.begin("video", 0, 1, lease_valid=lambda: True)

    class Scheduler:
        def __init__(self):
            self.released = []
            self.completed = []

        def release(self, *args, **kwargs):
            self.released.append((args, kwargs))

        def complete(self, *args, **kwargs):
            self.completed.append(args)

    class Payloads:
        def get(self, _task_id):
            return {"chat_id": 42, "progress_message_id": 9}

    scheduler = Scheduler()
    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", tmp_path)
    monkeypatch.setattr(vds_bot, "job_calistir", lambda *_a, **_k: pytest.fail("ambiguous task must not rerun"))
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "delete_message", lambda *_a, **_k: None)
    vds_bot._scheduled_task_run(
        {"task_id": task_id, "chat_id": "42", "lease_token": "token"},
        scheduler, Payloads(), "worker",
    )
    assert scheduler.released
    assert scheduler.released[0][1]["retry"] is False
    assert not scheduler.completed


def test_child_watchdog_kills_orphaned_process_group(monkeypatch, tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_14")
    killed = []
    monkeypatch.setenv("DELIVERY_PARENT_PID", "999999")
    monkeypatch.setattr("telegram.delivery_ledger.os.getppid", lambda: 1)
    monkeypatch.setattr("telegram.delivery_ledger.os.killpg", lambda pgid, sig: killed.append((pgid, sig)))
    watchdog = start_lease_watchdog((ledger, lambda: True), interval=0.01)
    assert watchdog is not None
    watchdog[1].join(timeout=1)
    watchdog[0].set()
    assert killed and killed[0][1] == __import__("signal").SIGKILL


def test_worker_long_text_tracks_each_telegram_message(monkeypatch, tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_15")
    ledger.initialize_assets({"caption": "pending"})
    monkeypatch.setattr(pipeline_worker, "_DELIVERY_CONTEXT", (ledger, lambda: True))
    ids = iter([401, 402])

    def response(*_args, **_kwargs):
        return _Response(payload={"ok": True, "result": {"message_id": next(ids)}})

    monkeypatch.setattr(pipeline_worker.requests, "post", response)
    sent = pipeline_worker._send_telegram_text("x" * 5000, "caption")
    assert len(sent) == 2
    summary = ledger.summary()
    assert summary["overall"] == "delivered"
    assert len(summary["assets"]["caption"]["parts"]) == 2


def test_worker_http_5xx_is_ambiguous_not_retryable(monkeypatch, tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_16")
    ledger.initialize_assets({"video": "pending"})
    monkeypatch.setattr(pipeline_worker, "_DELIVERY_CONTEXT", (ledger, lambda: True))
    monkeypatch.setattr(
        pipeline_worker.requests, "post",
        lambda *_a, **_k: _Response(ok=False, status_code=502, payload={"ok": False}),
    )
    with pytest.raises(pipeline_worker.TelegramDeliveryError):
        pipeline_worker.send_message("video", delivery_key="video")
    assert ledger.summary()["overall"] == "ambiguous"


def test_parent_heartbeat_renews_lease_during_child_execution(monkeypatch, tmp_path):
    job_dir = tmp_path / "heartbeat-job"
    renewals = []
    class Scheduler:
        def renew(self, *args):
            renewals.append(args)

    def fake_mkdtemp(**_kwargs):
        job_dir.mkdir()
        return str(job_dir)

    def fake_worker(_env, cancel_event=None):
        assert cancel_event is not None
        time.sleep(0.06)
        return 0

    monkeypatch.setattr(vds_bot.tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(vds_bot, "SCHEDULER_HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(vds_bot, "SCHEDULER_HEARTBEAT_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(vds_bot, "_worker_calistir", fake_worker)
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "delete_message", lambda *_a, **_k: None)
    result = vds_bot.job_calistir(
        {"chat_id": 42, "update_id": "17", "type": "text", "text": "test", "tone": "dengeli"},
        lease_context={"scheduler": Scheduler(), "task_id": "tg_auto_42_17",
                       "worker_id": "worker", "lease_token": "lease"},
    )
    assert result == 0
    assert renewals, "heartbeat should renew the lease while child work is active"


def test_startup_recovers_payload_saved_before_scheduler_enqueue(monkeypatch, tmp_path):
    store = TaskPayloadStore(tmp_path)
    payload = {"chat_id": 42, "update_id": "18", "type": "text",
               "text": "accepted text", "tone": "bilgi"}
    store.put("tg_auto_42_18", payload)

    class Scheduler:
        def __init__(self):
            self.enqueued = []

        def get(self, _task_id):
            raise vds_bot.TaskNotFound(_task_id)

        def enqueue(self, **kwargs):
            self.enqueued.append(kwargs)

    scheduler = Scheduler()
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (scheduler, store, "worker"))
    monkeypatch.setattr(vds_bot, "log", lambda *_a, **_k: None)
    vds_bot._recover_durable_payloads()
    assert len(scheduler.enqueued) == 1
    assert scheduler.enqueued[0]["task_id"] == "tg_auto_42_18"
    assert scheduler.enqueued[0]["mode"] == "AUTO"


def test_completed_payload_can_be_removed_without_touching_delivery_ledger(tmp_path):
    store = TaskPayloadStore(tmp_path)
    payload = {"chat_id": 42, "update_id": "19", "type": "text",
               "text": "completed text", "tone": "dengeli"}
    store.put("tg_auto_42_19", payload)
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_19")
    ledger.initialize_assets({"final_report": "not_available"})
    ledger.set_report_update_status("failed", error_type="OSError")
    store.delete("tg_auto_42_19")
    with pytest.raises(FileNotFoundError):
        store.get("tg_auto_42_19")
    summary = ledger.summary()
    assert summary["overall"] == "delivered"
    assert summary["report_update_status"]["status"] == "failed"


def test_413_fallback_ambiguous_upload_is_not_masked_by_original_413(monkeypatch, tmp_path):
    original = tmp_path / "original.mp4"
    fallback = tmp_path / "fallback.mp4"
    original.write_bytes(b"original")
    fallback.write_bytes(b"fallback")
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_20")
    ledger.initialize_assets({"video": "pending"})
    monkeypatch.setattr(pipeline_worker, "_DELIVERY_CONTEXT", (ledger, lambda: True))
    monkeypatch.setattr(pipeline_worker, "_chat_id", lambda: 42)
    monkeypatch.setattr(pipeline_worker, "telegram_limitine_sigdir", lambda *_a, **_k: fallback)
    monkeypatch.setattr(pipeline_worker, "dosya_boyutu_mb", lambda _p: 1.0)
    responses = iter([
        _Response(ok=False, status_code=413, payload={"ok": False, "description": "too large"}),
        _Response(ok=False, status_code=502, payload={"ok": False, "description": "gateway timeout"}),
    ])
    monkeypatch.setattr(pipeline_worker.requests, "post", lambda *_a, **_k: next(responses))

    with pytest.raises(pipeline_worker.TelegramDeliveryError) as error:
        pipeline_worker._send_video_with_fallback(str(original), "caption", lambda *_a: None, [])

    assert error.value.status_code == 502
    assert error.value.ambiguous is True
    assert ledger.summary()["overall"] == "ambiguous"


def test_scheduled_nonzero_worker_exit_sends_one_ledger_aware_message(monkeypatch, tmp_path):
    task_id = "tg_auto_42_21"
    sent = []

    class Scheduler:
        def renew(self, *_args):
            return None

        def release(self, *args, **kwargs):
            self.released = (args, kwargs)

        def complete(self, *_args, **_kwargs):
            pytest.fail("failed worker must not complete")

    class Payloads:
        def get(self, _task_id):
            return {"chat_id": 42, "update_id": "21", "type": "text",
                    "text": "test input", "tone": "dengeli"}

    scheduler = Scheduler()
    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", tmp_path)
    monkeypatch.setattr(vds_bot, "SCHEDULER_HEARTBEAT_SECONDS", 60)
    monkeypatch.setattr(vds_bot, "_worker_calistir", lambda *_a, **_k: 1)
    monkeypatch.setattr(vds_bot, "send", lambda _chat, message, **_kwargs: sent.append(message))
    monkeypatch.setattr(vds_bot, "delete_message", lambda *_a, **_k: None)

    vds_bot._scheduled_task_run(
        {"task_id": task_id, "chat_id": "42", "lease_token": "lease"},
        scheduler, Payloads(), "worker",
    )

    assert len(sent) == 1
    assert "Üretim doğrulanamadı" in sent[0]
    assert "tekrar deneyebilirsin" not in sent[0]
    assert scheduler.released[1]["retry"] is False


def test_payload_list_skips_corrupt_file_and_recovers_other_valid_payloads(tmp_path, caplog):
    store = TaskPayloadStore(tmp_path)
    payload = {"chat_id": 42, "update_id": "22", "type": "text",
               "text": "valid task", "tone": "bilgi"}
    store.put("tg_auto_42_22", payload)
    (store.root / "broken.json").write_text("{not valid json", encoding="utf-8")

    recovered = store.list()

    assert recovered == [("tg_auto_42_22", payload)]
    assert "Skipping invalid durable task payload broken.json" in caplog.text


def test_production_outcome_is_separate_from_telegram_delivery(tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_30")
    ledger.initialize_assets({"final_report": "pending", "video": "not_available"})
    ledger.begin("final_report", 0, 1, lease_valid=lambda: True)
    ledger.finish("final_report", 0, "delivered", message_id=700)
    ledger.set_production_status("failed", error_type="RuntimeError", error="render\nfailed")
    summary = ledger.summary()
    assert summary["overall"] == "delivered"
    assert summary["production_status"]["status"] == "failed"
    assert summary["production_status"]["error"] == "render failed"


@pytest.mark.parametrize(
    ("report_update_status", "expected_messages"),
    [("not_attempted", 1), ("delivered", 0)],
)
def test_reported_task_with_pending_video_gets_one_missing_media_notice(
    monkeypatch, tmp_path, report_update_status, expected_messages,
):
    task_id = "tg_auto_42_30b"
    ledger = DeliveryLedger(tmp_path, task_id)
    ledger.initialize_assets({"final_report": "pending", "video": "pending"})
    ledger.begin("final_report", 0, 1, lease_valid=lambda: True)
    ledger.finish("final_report", 0, "delivered", message_id=700)
    ledger.set_production_status("running")
    if report_update_status != "not_attempted":
        ledger.set_report_update_status(report_update_status)

    sent = []

    class Scheduler:
        def release(self, *_args, **_kwargs):
            return None

    class Payloads:
        def get(self, _task_id):
            return {"chat_id": 42, "update_id": "30b", "type": "video", "tone": "dengeli"}

    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", tmp_path)
    monkeypatch.setattr(vds_bot, "send", lambda _chat, message, **_kwargs: sent.append(message))
    monkeypatch.setattr(vds_bot, "delete_message", lambda *_a, **_k: None)

    vds_bot._scheduled_task_run(
        {"task_id": task_id, "chat_id": "42", "lease_token": "lease"},
        Scheduler(), Payloads(), "worker",
    )

    assert len(sent) == expected_messages
    if expected_messages:
        assert sent[0] == "⚠️ Rapordaki bekleyen parçalar tamamlanamadı; sohbeti kontrol et."


def test_report_retry_is_allowed_only_after_definitive_rejection(monkeypatch, tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_31")
    ledger.initialize_assets({"final_report": "pending"})
    monkeypatch.setattr(pipeline_worker, "_DELIVERY_CONTEXT", (ledger, lambda: True))

    def reject(*_args, **_kwargs):
        raise pipeline_worker.TelegramDeliveryError("bad request", status_code=400)

    monkeypatch.setattr(pipeline_worker, "edit_message", reject)
    with pytest.raises(pipeline_worker.TelegramDeliveryError):
        pipeline_worker._send_final_report(701, "report")
    assert pipeline_worker._final_report_retry_allowed() is True

    monkeypatch.setattr(pipeline_worker, "edit_message", lambda *_a, **_k: {"ok": True})
    sent = pipeline_worker._send_final_report(
        701, "report", allow_retry=pipeline_worker._final_report_retry_allowed(),
    )
    assert sent == [701]
    assert ledger.summary()["assets"]["final_report"]["status"] == "delivered"


def test_ambiguous_report_edit_is_never_retried(monkeypatch, tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_32")
    ledger.initialize_assets({"final_report": "pending"})
    monkeypatch.setattr(pipeline_worker, "_DELIVERY_CONTEXT", (ledger, lambda: True))
    monkeypatch.setattr(
        pipeline_worker, "edit_message",
        lambda *_a, **_k: (_ for _ in ()).throw(
            pipeline_worker.TelegramDeliveryError("timeout", status_code=502, ambiguous=True)
        ),
    )
    with pytest.raises(pipeline_worker.TelegramDeliveryError):
        pipeline_worker._send_final_report(702, "report")
    assert pipeline_worker._final_report_retry_allowed() is False
    with pytest.raises(DeliveryConflict):
        pipeline_worker._send_final_report(702, "report")


@pytest.mark.parametrize("report_outcome", ["delivered", "ambiguous"])
def test_report_delivery_does_not_complete_failed_production(monkeypatch, tmp_path, report_outcome):
    task_id = "tg_auto_42_33"
    ledger = DeliveryLedger(tmp_path, task_id)
    ledger.initialize_assets({"final_report": "pending", "video": "not_available"})
    ledger.begin("final_report", 0, 1, lease_valid=lambda: True)
    if report_outcome == "delivered":
        ledger.finish("final_report", 0, "delivered", message_id=703)
    else:
        ledger.recover()
    ledger.set_production_status("failed", error_type="RuntimeError", error="no final video")

    class Scheduler:
        def __init__(self):
            self.completed = []
            self.released = []
        def complete(self, *args):
            self.completed.append(args)
        def release(self, *args, **kwargs):
            self.released.append((args, kwargs))

    class Payloads:
        deleted = False
        def get(self, _task_id):
            return {"chat_id": 42, "update_id": "33", "type": "text",
                    "text": "input", "tone": "dengeli"}
        def delete(self, _task_id):
            self.deleted = True

    scheduler, payloads, sent = Scheduler(), Payloads(), []
    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", tmp_path)
    monkeypatch.setattr(vds_bot, "job_calistir", lambda *_a, **_k: pytest.fail("failed task must not rerun"))
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: sent.append(_a))
    monkeypatch.setattr(vds_bot, "delete_message", lambda *_a, **_k: None)

    vds_bot._scheduled_task_run(
        {"task_id": task_id, "chat_id": "42", "lease_token": "lease"},
        scheduler, payloads, "worker",
    )

    assert not scheduler.completed
    assert scheduler.released
    assert not payloads.deleted
    assert not sent, "already-delivered final report must not trigger a second message"


def test_parent_heartbeat_retries_one_transient_renew_failure(monkeypatch, tmp_path):
    job_dir = tmp_path / "heartbeat-retry-job"
    renewals = []
    class Scheduler:
        def renew(self, *args):
            renewals.append(args)
            if len(renewals) == 1:
                raise OSError("temporary local I/O failure")

    def fake_mkdtemp(**_kwargs):
        job_dir.mkdir()
        return str(job_dir)

    def fake_worker(_env, cancel_event=None):
        assert cancel_event is not None
        time.sleep(0.08)
        return 0

    monkeypatch.setattr(vds_bot.tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(vds_bot, "SCHEDULER_HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(vds_bot, "SCHEDULER_HEARTBEAT_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(vds_bot, "_worker_calistir", fake_worker)
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "delete_message", lambda *_a, **_k: None)
    result = vds_bot.job_calistir(
        {"chat_id": 42, "update_id": "34", "type": "text", "text": "test", "tone": "dengeli"},
        lease_context={"scheduler": Scheduler(), "task_id": "tg_auto_42_34",
                       "worker_id": "worker", "lease_token": "lease"},
    )
    assert result == 0
    assert len(renewals) >= 2


def test_nonzero_worker_exit_after_report_delivery_is_failed_and_payload_is_kept(monkeypatch, tmp_path):
    task_id = "tg_auto_42_35"
    ledger = DeliveryLedger(tmp_path, task_id)
    ledger.initialize_assets({"final_report": "pending", "video": "not_available"})
    ledger.begin("final_report", 0, 1, lease_valid=lambda: True)
    ledger.finish("final_report", 0, "delivered", message_id=704)

    class Scheduler:
        def __init__(self):
            self.completed = []
            self.released = []
        def complete(self, *args):
            self.completed.append(args)
        def release(self, *args, **kwargs):
            self.released.append((args, kwargs))

    class Payloads:
        deleted = False
        def get(self, _task_id):
            return {"chat_id": 42, "update_id": "35", "type": "text",
                    "text": "input", "tone": "dengeli"}
        def delete(self, _task_id):
            self.deleted = True

    scheduler, payloads, sent = Scheduler(), Payloads(), []
    def failed_production(*_args, **_kwargs):
        ledger.set_production_status("failed", error_type="RuntimeError", error="pipeline crashed")
        return 1

    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", tmp_path)
    monkeypatch.setattr(vds_bot, "job_calistir", failed_production)
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: sent.append(_a))
    monkeypatch.setattr(vds_bot, "delete_message", lambda *_a, **_k: None)
    vds_bot._scheduled_task_run(
        {"task_id": task_id, "chat_id": "42", "lease_token": "lease"},
        scheduler, payloads, "worker",
    )
    assert not scheduler.completed
    assert scheduler.released
    assert not payloads.deleted
    assert not sent, "the already-delivered report is the only user-facing failure notice"


def test_exhausted_lease_task_is_notified_once(monkeypatch, tmp_path):
    task_id = "tg_auto_42_36"
    payload = {"chat_id": 42, "update_id": "36", "type": "text",
               "text": "input", "tone": "dengeli"}
    class Scheduler:
        def get(self, _task_id):
            return {"state": "failed", "last_error": "worker_lease_expired"}
        def tasks_with_state(self, state):
            assert state == "failed"
            return [{"task_id": task_id, "state": "failed",
                     "last_error": "worker_lease_expired", "chat_id": "42",
                     "mode": "AUTO", "stage": "PIPELINE", "session_id": "tg_36"}]
    class Payloads:
        def list(self):
            return [(task_id, payload)]
        def get(self, _task_id):
            return payload

    sent = []
    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (Scheduler(), Payloads(), "worker"))
    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", tmp_path)
    monkeypatch.setattr(vds_bot, "api",
                        lambda *_a, **_k: sent.append(True) or {"message_id": 900})
    vds_bot._notify_exhausted_tasks()
    vds_bot._notify_exhausted_tasks()
    assert len(sent) == 1
    assert DeliveryLedger(tmp_path, task_id).summary()["assets"]["scheduler_failure_notice"]["status"] == "delivered"


def test_durable_parent_failure_keeps_specific_reason_in_ledger(monkeypatch, tmp_path):
    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", tmp_path)
    monkeypatch.setattr(vds_bot.tempfile, "mkdtemp",
                        lambda **_k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    monkeypatch.setattr(vds_bot, "delete_message", lambda *_a, **_k: None)
    result = vds_bot.job_calistir(
        {"chat_id": 42, "update_id": "37", "type": "text", "text": "input",
         "tone": "dengeli", "progress_message_id": 10},
        lease_context={"scheduler": object(), "task_id": "tg_auto_42_37",
                       "worker_id": "worker", "lease_token": "lease"},
    )
    assert result is None
    status = DeliveryLedger(tmp_path, "tg_auto_42_37").summary()["production_status"]
    assert status["status"] == "failed"
    assert "No space left on device" in status["error"]


def test_terminal_retention_cleanup_removes_payload_and_ledger_only_for_expired_ids(monkeypatch, tmp_path):
    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", tmp_path)
    task_id = "tg_auto_42_38"
    store = TaskPayloadStore(tmp_path)
    store.put(task_id, {"chat_id": 42, "update_id": "38", "type": "text",
                        "text": "old task", "tone": "bilgi"})
    ledger = DeliveryLedger(tmp_path, task_id)
    ledger.initialize_assets({"final_report": "not_available"})
    ledger.set_production_status("failed", error_type="RuntimeError")
    ledger_path = ledger._store.path
    assert store._path(task_id).exists()
    assert ledger_path.exists()

    class Scheduler:
        def cleanup_terminal_tasks(self, *, retention_seconds):
            assert retention_seconds == vds_bot.DURABLE_TASK_RETENTION_SECONDS
            return [task_id]

    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (Scheduler(), store, "worker"))
    assert vds_bot._eski_kalici_gorevleri_temizle() == 1
    assert not store._path(task_id).exists()
    assert not ledger_path.exists()


def test_ledger_delete_preserves_lock_file_for_safe_future_locking(tmp_path):
    ledger = DeliveryLedger(tmp_path, "tg_auto_42_39")
    ledger.initialize_assets({"final_report": "not_available"})
    path, lock_path = ledger._store.path, ledger._store.lock_path
    ledger.delete()
    assert not path.exists()
    assert lock_path.exists()


def test_startup_recovery_does_not_resurrect_expired_orphan_payload(monkeypatch, tmp_path):
    store = TaskPayloadStore(tmp_path)
    task_id = "tg_auto_42_40"
    store.put(task_id, {"chat_id": 42, "update_id": "40", "type": "text",
                        "text": "expired", "tone": "bilgi"})
    old = time.time() - vds_bot.DURABLE_TASK_RETENTION_SECONDS - 10
    os.utime(store._path(task_id), (old, old))

    class Scheduler:
        def get(self, _task_id):
            raise vds_bot.TaskNotFound(_task_id)
        def enqueue(self, **_kwargs):
            pytest.fail("expired orphan payload must not be re-enqueued")

    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (Scheduler(), store, "worker"))
    monkeypatch.setattr(vds_bot, "log", lambda *_a, **_k: None)
    vds_bot._recover_durable_payloads()
    assert not store._path(task_id).exists()


def test_exhausted_lease_notice_does_not_retry_definitively_rejected_message(monkeypatch, tmp_path):
    task_id = "tg_auto_42_41"
    payload = {"chat_id": 42, "update_id": "41", "type": "text",
               "text": "input", "tone": "bilgi"}
    store = TaskPayloadStore(tmp_path)
    store.put(task_id, payload)
    ledger = DeliveryLedger(tmp_path, task_id)
    ledger.initialize_assets({"scheduler_failure_notice": "pending"})
    ledger.begin("scheduler_failure_notice", 0, 1, lease_valid=lambda: True)
    ledger.finish("scheduler_failure_notice", 0, "failed_definitive", http_status=400)

    class Scheduler:
        def get(self, _task_id):
            return {"state": "failed", "last_error": "worker_lease_expired"}
        def tasks_with_state(self, state):
            assert state == "failed"
            return [{"task_id": task_id, "state": "failed",
                     "last_error": "worker_lease_expired", "chat_id": "42",
                     "mode": "AUTO", "stage": "PIPELINE", "session_id": "tg_41"}]

    sent = []
    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (Scheduler(), store, "worker"))
    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", tmp_path)
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: sent.append(True))
    vds_bot._notify_exhausted_tasks()
    assert not sent

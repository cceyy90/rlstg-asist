import os
from unittest.mock import Mock

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-only")
from telegram import telegram_pipeline_worker as worker


class Log:
    def __call__(self, _message):
        pass

    def close_stage(self):
        pass

    def flush_progress(self):
        pass

    def finish_timing(self, _status):
        pass


def video_worker(monkeypatch, tmp_path, report_failure=None, failed_asset=None):
    source, final = tmp_path / "input.mp4", tmp_path / "output.mp4"
    source.write_bytes(b"input")
    final.write_bytes(b"output")
    result = {"final_video": str(final), "qa_pass": True,
              "reels_aciklamasi": "caption value", "reels_hashtagleri": ["tag"],
              "threads_aciklamasi": "threads value"}
    pipeline = Mock(return_value=result)
    documents, calls, report_updates = [], [], []

    def send(text):
        if "pipeline başlatılıyor" in str(text):
            return {"result": {"message_id": 4}}
        kind = "threads" if "threads value" in text else "caption"
        calls.append(kind)
        if kind == failed_asset:
            raise RuntimeError(kind + " failed")
        return {"ok": True}

    def send_video(*_args):
        calls.append("video")
        if failed_asset == "video":
            raise RuntimeError("video failed")

    monkeypatch.setattr(worker, "send_message", send)
    monkeypatch.setattr(worker, "edit_message", lambda *_: calls.append("report"))
    monkeypatch.setattr(worker, "SmartRouter", lambda: object())
    monkeypatch.setattr(worker, "_setup_env", lambda *_: ({}, [], [], "dengeli", "tone", Log(), lambda *_: None))
    monkeypatch.setattr(worker, "pipeline_calistir", pipeline)
    monkeypatch.setattr(worker, "_gemini_analiz_girdisi", lambda *_: (None, {"dikey": False}))
    monkeypatch.setattr(worker, "video_duration", lambda *_: 30)
    monkeypatch.setattr(worker, "_telegram_video_boyutunu_dogrula_ve_sikistir", lambda path, *_: path)
    monkeypatch.setattr(worker, "_send_video_with_fallback", send_video)
    monkeypatch.setattr(worker, "_send_final_report", lambda *_: (calls.append("report") or [55]))
    monkeypatch.setattr(worker, "_update_final_report", lambda ids, text, log=None: report_updates.append(text))
    monkeypatch.setattr(worker, "_write_pipeline_result", lambda doc, *_: documents.append(doc))
    if report_failure == "build":
        monkeypatch.setattr(worker, "_final_report", Mock(side_effect=ValueError("build failed")))
    if report_failure == "send":
        def fail_report(*_args):
            calls.append("report")
            raise RuntimeError("send failed")
        monkeypatch.setattr(worker, "_send_final_report", Mock(side_effect=fail_report))
    worker.process(source)
    return pipeline, calls, documents[0], report_updates


@pytest.mark.parametrize("failure", ["build", "send"])
def test_report_failure_does_not_repeat_or_fail_video_production(monkeypatch, tmp_path, failure):
    pipeline, calls, document, report_updates = video_worker(monkeypatch, tmp_path, report_failure=failure)
    pipeline.assert_called_once()
    expected = ["video", "caption", "threads"] if failure == "build" else ["report", "video", "caption", "threads"]
    assert calls == expected
    assert document["run_status"] == "success"
    assert document["telegram_delivery_status"] == {
        "video": "delivered", "caption": "delivered", "threads": "delivered", "final_report": "failed"}


@pytest.mark.parametrize("asset", ["video", "caption", "threads"])
def test_failed_delivery_does_not_hide_or_prevent_other_assets(monkeypatch, tmp_path, asset):
    pipeline, calls, document, report_updates = video_worker(monkeypatch, tmp_path, failed_asset=asset)
    pipeline.assert_called_once()
    assert calls == ["report", "video", "caption", "threads"]
    statuses = document["telegram_delivery_status"]
    assert statuses[asset] == "failed"
    for other in {"video", "caption", "threads"} - {asset}:
        assert statuses[other] == "delivered"
    assert statuses["final_report"] == "delivered"
    assert document["qa_pass"] is True
    assert len(report_updates) == 1
    assert "❌ HATALAR" in report_updates[0]
    expected_label = {"video": "Telegram video", "caption": "Telegram Caption",
                      "threads": "Telegram Threads metni"}[asset]
    assert f"{expected_label}: RuntimeError:" in report_updates[0]


def test_delivery_report_does_not_claim_threads_publication():
    lines = worker._video_delivery_lines({"threads": "delivered"})
    assert any("Threads metni (Telegram)" in line for line in lines)

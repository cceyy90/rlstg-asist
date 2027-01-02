"""PR #63 — direct MANUEL social text edits and package integrity."""
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("TELEGRAM_CHAT_ID", "42")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core.controlled_pipeline import ControlledPipeline  # noqa: E402


def _flow():
    store = Mock()
    store.read.return_value = {
        "session_id": "session-63",
        "revision": 7,
        "status": "THREADS_BEKLIYOR",
        "metadata": {"controlled_pipeline": True},
    }
    store.update_stage_feedback.return_value = {"revision": 8}
    flow = ControlledPipeline(store)
    flow._load_json = Mock(return_value={"model_threads": "gemini-2.5"})
    flow._apply_threads_candidate = Mock(return_value={"qa_pass": True})
    return flow, store


def test_pr63_manual_caption_is_normalized_and_keeps_hashtags_separate():
    flow, store = _flow()

    result = flow.set_manual_caption(
        "session-63", object(), "Güçlü açıklama metni #Otomobil #Test",
        task_id="caption-task-63",
    )

    assert result["qa_pass"] is True
    store.update_stage_feedback.assert_called_once_with(
        "session-63", 7, "caption", "Güçlü açıklama metni #Otomobil #Test",
    )
    call = flow._apply_threads_candidate.call_args
    assert call.args[2] is None
    assert call.kwargs["candidate_caption"] == {
        "reels_aciklamasi": "Güçlü açıklama metni",
        "reels_hashtagleri": ["#Otomobil", "#Test"],
    }
    assert call.kwargs["task_id"] == "caption-task-63"
    assert call.kwargs["revision_stage"] == "caption"


def test_pr63_manual_threads_is_normalized_and_does_not_touch_tts():
    flow, store = _flow()

    result = flow.set_manual_threads(
        "session-63", object(), "Threads için benim yazdığım metin",
        task_id="threads-task-63",
    )

    assert result["qa_pass"] is True
    store.update_stage_feedback.assert_called_once_with(
        "session-63", 7, "threads", "Threads için benim yazdığım metin",
    )
    call = flow._apply_threads_candidate.call_args
    assert call.args[2]["threads_aciklamasi"] == "Threads için benim yazdığım metin"
    assert call.args[3] == "manual"
    assert call.kwargs["task_id"] == "threads-task-63"
    assert call.kwargs["revision_stage"] == "threads"


@pytest.mark.parametrize("method", ["set_manual_caption", "set_manual_threads"])
def test_pr63_manual_social_text_rejects_empty_input(method):
    flow, store = _flow()
    with pytest.raises(ValueError, match="boş"):
        getattr(flow, method)("session-63", object(), "   ")
    store.update_stage_feedback.assert_not_called()

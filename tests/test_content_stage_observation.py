import os
from unittest.mock import patch

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-only")
from core import agentic, pipeline


class Log:
    def __init__(self):
        self.events = []

    def __call__(self, _message):
        pass

    def stage(self, key, status, detail=""):
        self.events.append((key, status, detail))


def test_writer_and_critic_timed_calls_observe_success_and_failure():
    log = Log()
    assert agentic._run_timed(log, "📝 Script Writer Ajan", lambda: ("result", "model")) == ("result", "model")
    with pytest.raises(ValueError):
        agentic._run_timed(log, "🔥 Critic Ajan", lambda: (_ for _ in ()).throw(ValueError("failure")))
    assert [event[:2] for event in log.events] == [("writer", "running"), ("writer", "done"),
                                                  ("critic", "running"), ("critic", "failed")]


def test_threads_stage_tracks_real_social_generation():
    log = Log()
    with patch.object(pipeline, "_threads_model", return_value=({"threads_aciklamasi": "Örnek."}, "model")):
        state, _ = pipeline._threads_calistir(object(), {}, {}, {}, log)
    assert state["threads_aciklamasi"] == "Örnek."
    assert [event[:2] for event in log.events] == [("threads", "running"), ("threads", "done")]


def test_stage_observation_failure_cannot_change_timed_call():
    class BadLog(Log):
        def stage(self, *_args):
            raise RuntimeError("observer failure")
    assert agentic._run_timed(BadLog(), "📝 Script Writer Ajan", lambda: 42) == 42

import os
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-only")
from core import pipeline as pl


class Log:
    def __init__(self):
        self.events = []

    def __call__(self, _text):
        pass

    def stage(self, name, status, detail=""):
        self.events.append((name, status, detail))


def run_pipeline(tmp_path, *, qa=True, tts=True, cover=True, subtitles=True, attempts=(True,)):
    wav = tmp_path / "audio.wav"
    wav.write_bytes(b"RIFF")
    video = tmp_path / "in.mp4"
    video.write_bytes(b"video")
    output = tmp_path / "out.mp4"
    values = iter(attempts)
    logger = Log()
    qa_result = ({}, "m", {}, {}, tts, None, "DUO", str(wav) if tts else "", {}, {},
                 {"overall": "PASS" if qa else "FAIL"}, 0, "m", "m", qa)

    def render(*args, **kwargs):
        ok = next(values)
        if ok:
            Path(args[2]).write_bytes(b"render")
        return ok

    def temp_path(name, ext):
        return str(output if name == "output" else tmp_path / f"{name}.{ext}")

    cover_value = {"genislik": 720, "yukseklik": 1280} if cover else None
    with ExitStack() as stack:
        for name, value in {
            "_resolve_video_duration_strict": 30,
            "_forensic_analiz_calistir": ({}, "m"),
            "_research_calistir": ({}, "m"),
            "_editorial_calistir": ({}, "m"),
            "_qa_regeneration_loop": qa_result,
            "kapak_hazirla": cover_value,
            "altyazi_hazirla": "sub.ass" if subtitles else None,
            "altyazi_filtresi": "sub-filter" if subtitles else None,
            "gorunen_boyut": (720, 1280),
            "medya_raporu": {"width": 720, "height": 1280},
        }.items():
            stack.enter_context(patch.object(pl, name, return_value=value))
        stack.enter_context(patch.object(pl, "KAPAK_AKTIF", True))
        stack.enter_context(patch.object(pl, "ALTYAZI_AKTIF", True))
        stack.enter_context(patch.object(pl, "gecici_dosya_yolu", side_effect=temp_path))
        stack.enter_context(patch.object(pl, "video_ve_sesi_birlestir", side_effect=render))
        result = pl.pipeline_calistir(object(), b"video", "video/mp4", str(video), "", "", 30,
                                     "dengeli", "Autonoe", logger)
    return result, logger.events


def statuses(events, name):
    return [status for key, status, _ in events if key == name]


def test_normal_media_stages(tmp_path):
    result, events = run_pipeline(tmp_path)
    assert result["final_video"]
    for key in ("cover", "subtitles", "render", "media"):
        assert statuses(events, key) == ["running", "done"]
    assert statuses(events, "fallback") == []


@pytest.mark.parametrize("qa,tts", [(False, False), (True, False)])
def test_no_render_after_qa_or_tts_failure(tmp_path, qa, tts):
    result, events = run_pipeline(tmp_path, qa=qa, tts=tts)
    assert not result["final_video"]
    assert statuses(events, "render") == []


def test_cover_and_subtitle_failure_continue_without_assets(tmp_path):
    result, events = run_pipeline(tmp_path, cover=False, subtitles=False)
    assert result["final_video"]
    assert statuses(events, "cover")[-1] == "warning"
    assert statuses(events, "subtitles")[-1] == "warning"
    assert statuses(events, "render")[-1] == "done"


def test_fallback_render_and_complete_render_failure(tmp_path):
    result, events = run_pipeline(tmp_path, attempts=(False, True))
    assert result["final_video"]
    assert statuses(events, "render")[-1] == "failed"
    assert statuses(events, "fallback") == ["running", "done"]
    assert statuses(events, "subtitles")[-1] == "warning"
    result, events = run_pipeline(tmp_path, attempts=(False, False, False))
    assert not result["final_video"]
    assert statuses(events, "fallback")[-1] == "failed"
    assert statuses(events, "media") == ["skipped"]

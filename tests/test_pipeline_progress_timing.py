"""Regression tests for PR #1 — Pipeline Progress & Timing (items 1–9).

Exercises real `_setup_env` (not mocked) and the real `dual_format_selection=True`
video path (`worker.process` -> `pipeline.pipeline_calistir` ->
`agentic.agentic_icerik_uretimi` -> `candidate_selection.select_candidates`)
with only external LLM, TTS, FFmpeg, and Telegram boundaries stubbed.
"""
import json
import os
import re
from unittest.mock import patch

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core import agentic
from core import candidate_selection as cs
from core import pipeline
from core import production_metrics as pm
from core.schema_validation import StructuredOutputValidationError
from telegram import telegram_pipeline_worker as worker


class _SyncEditor:
    """Deterministic stand-in for _LoadingEditor that captures every submitted card."""

    def __init__(self, message_id, on_error=None):
        self.message_id = message_id
        self.on_error = on_error
        self.cards = []
        self.flushed = 0

    def submit(self, text):
        self.cards.append(text)

    def flush(self):
        self.flushed += 1


def _duo_script(tag, secret=""):
    return {
        "segments": [
            {"speaker": "female", "tts_tag": "[meraklı]", "text": f"Görülen araç {tag} {secret}. Detay hemen öne çıkıyor.".strip()},
            {"speaker": "male", "tts_tag": "[vurgulu]", "text": "Evet, görüntüde net biçimde izliyoruz. Sonuç gayet açık."},
        ],
        "yorum_tetikleyici_soru": "Sizce bu detay nasıl?",
    }


def _solo_script(tag):
    return {
        "segments": [
            {"speaker": "female", "tts_tag": "[meraklı]", "text": f"Görülen araç {tag}. Detay görüntüde açıkça izleniyor."},
        ],
        "yorum_tetikleyici_soru": "Siz ne düşünürsünüz?",
    }


class _DualFormatRouter:
    """Fake SmartRouter driving real select_candidates / _critic / _selector / _recover."""

    def __init__(self, *, duo_outcomes=None, solo_outcomes=None, selector_error=False,
                 recovery_error=False, pick_first=True, retry_first_duo_critic=False):
        self.duo_outcomes = duo_outcomes or {}
        self.solo_outcomes = solo_outcomes or {}
        self.selector_error = selector_error
        self.recovery_error = recovery_error
        self.pick_first = pick_first
        self.retry_first_duo_critic = retry_first_duo_critic
        self.duo_critic_calls = 0
        self.solo_critic_calls = 0
        self.duo_first_failed = False

    def metin_uret(self, content, prompt, schema, log, **kwargs):
        if schema is cs.RECOVERY_SCHEMA:
            if self.recovery_error:
                raise TimeoutError("recovery_timeout")
            import ast
            records = ast.literal_eval(content.split("### REDDEDİLEN ADAYLAR\n", 1)[1])
            eligible = [r for r in records if r["fallback_eligible"]]
            return {
                "winner_id": "",
                "reason": "Bağımsız kurtarma güvenli aday bulamadı.",
                "weakness": "Yeterli kalite yok.",
                "assessments": [
                    {
                        "id": r["id"],
                        "classification": "writer_quality",
                        "reason": "Metin yeterince güçlü değil.",
                        "safety": "SAFE" if r in eligible else "UNSAFE",
                        "usable": False,
                    }
                    for r in records
                ],
            }, "recovery-model"
        if schema is cs.SELECTOR_SCHEMA:
            if self.selector_error:
                raise TimeoutError("selector_timeout")
            ids = list(dict.fromkeys(re.findall(r"'id':\s*'((?:DUO|SOLO)-\d-\d)'", content)))
            winner = ids[0] if self.pick_first else ids[-1]
            return {
                "winner_id": winner,
                "reason": "En net ve doğal kurgu.",
                "weakness": "Kısa kapanış.",
                "other_candidates": [{"id": i, "reason": "Daha az güçlü."} for i in ids if i != winner],
            }, "selector-model"
        if schema is cs.DUO_CANDIDATE_CRITIC_SCHEMA:
            self.duo_critic_calls += 1
            if self.retry_first_duo_critic and not self.duo_first_failed:
                self.duo_first_failed = True
                raise ValueError("bozuk json")
            idx = self.duo_critic_calls - (1 if self.duo_first_failed else 0)
            outcome = self.duo_outcomes.get(idx, "approved")
            dims = {n: {"score": 8, "reason": "İyi."} for n in cs.DUO_DIMENSIONS}
            if outcome == "rejected":
                dims["hook"]["score"] = 4
            return {
                "score": 8 if outcome == "approved" else 5,
                "dimensions": dims,
                "approved": outcome == "approved",
                "safety": "UNSAFE" if outcome == "unsafe" else "SAFE",
                "safety_reason": "Görüntüyle uyumlu.",
                "feedback": "Kanca güçlendirilebilir.",
            }, "critic-duo"
        if schema is cs.SOLO_CANDIDATE_CRITIC_SCHEMA:
            self.solo_critic_calls += 1
            outcome = self.solo_outcomes.get(self.solo_critic_calls, "rejected")
            dims = {n: {"score": 8, "reason": "İyi."} for n in cs.SOLO_DIMENSIONS}
            if outcome == "rejected":
                dims["hook"]["score"] = 4
            return {
                "score": 8 if outcome == "approved" else 5,
                "dimensions": dims,
                "approved": outcome == "approved",
                "safety": "SAFE",
                "safety_reason": "Uyumlu.",
                "feedback": "Zayıf.",
            }, "critic-solo"
        raise AssertionError(f"Unexpected schema in _DualFormatRouter: {schema}")


def _run_real_dual_format_video(monkeypatch, tmp_path, *, router, writer_fn, qa_response=None,
                                render_ok=True, render_fallback_ok=False, duration=20.0,
                                report_fails=False, threads_fails=False, final_size_mb=10.0,
                                compressed_size_mb=None, research_model="gemini-research"):
    src = tmp_path / "input.mp4"
    src.write_bytes(b"fake-video-bytes")
    wav = tmp_path / "voice.wav"
    wav.write_bytes(b"RIFF....WAVE")
    comp = tmp_path / "compressed.mp4"
    comp.write_bytes(b"small")

    clock = [100.0]

    def tick(dt):
        clock[0] += dt

    editors = []

    def make_editor(message_id, on_error=None):
        ed = _SyncEditor(message_id, on_error=on_error)
        editors.append(ed)
        return ed

    sent_messages = []
    edited_reports = []
    written_docs = []

    def fake_send_message(text):
        if "pipeline başlatılıyor" in str(text):
            return {"result": {"message_id": 77}}
        tick(1.0)
        if threads_fails and str(text).strip() == "Threads metni hazır.":
            raise RuntimeError("threads send failed")
        sent_messages.append(str(text))
        return {"ok": True}

    def fake_edit_message(mid, text):
        tick(0.5)
        if report_fails:
            raise RuntimeError("report edit failed")
        edited_reports.append((mid, str(text)))
        return {"ok": True}

    def fake_send_video(path, caption):
        tick(3.0)
        return {"ok": True}

    render_calls = []

    def fake_render(in_p, wav_p, out_p, log, kapak=None, dikey_filtre=None, altyazi_filtre=None):
        render_calls.append({"kapak": kapak, "altyazi": altyazi_filtre})
        tick(10.0)
        if len(render_calls) == 1 and not render_ok:
            return False
        if len(render_calls) > 1 and not render_fallback_ok:
            return False
        if render_ok or render_fallback_ok:
            with open(out_p, "wb") as fh:
                fh.write(b"rendered-mp4")
            return True
        return False

    def fake_forensic(*a, **kw):
        tick(2.0)
        return {"video_identity": {"brand": "Test", "exact_model": "X1", "confidence": "high"},
                "observed_facts": ["Araç duruyor."], "unknowns": [], "timeline": []}, "gemini-forensic"

    def fake_research(*a, **kw):
        tick(3.0)
        return {"facts": [{"status": "OBSERVED", "fact": "Araç duruyor."}], "uncertainties": []}, research_model

    def fake_editorial(*a, **kw):
        tick(2.0)
        return {"selected_story_category": "inceleme", "main_story": "Araç detayı"}, "gemini-editorial"

    def fake_tts(router_, duo_script, full_text, legacy_voice, log, ses_dosyasi):
        tick(4.0)
        with open(ses_dosyasi, "wb") as fh:
            fh.write(b"RIFF....WAVE")
        return True, "tts-2.5", duo_script["contract"]["mode"]

    def fake_qa(*a, **kw):
        tick(2.0)
        if qa_response is not None:
            return dict(qa_response), "qa-model"
        return {"overall": "PASS", "regeneration_targets": [], "reason": "Uygun."}, "qa-model"

    def fake_size_mb(p):
        if str(p) == str(comp):
            return compressed_size_mb if compressed_size_mb is not None else 20.0
        if "output" in str(p):
            return final_size_mb
        return 2.0

    monkeypatch.setattr(worker, "_LoadingEditor", make_editor)
    monkeypatch.setattr(worker.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(worker, "send_message", fake_send_message)
    monkeypatch.setattr(worker, "edit_message", fake_edit_message)
    monkeypatch.setattr(worker, "send_video", fake_send_video)
    monkeypatch.setattr(worker, "SmartRouter", lambda: router)
    monkeypatch.setattr(worker, "_gemini_analiz_girdisi", lambda p, log: (None, {"gerekli": False, "dikey": False}))
    monkeypatch.setattr(worker, "video_duration", lambda p: duration)
    monkeypatch.setattr(worker, "dosya_boyutu_mb", fake_size_mb)
    monkeypatch.setattr(worker, "telegram_limitine_sigdir", lambda p, log, limit_mb=45: str(comp) if compressed_size_mb is not None else p)
    monkeypatch.setattr(worker, "_write_pipeline_result", lambda doc, *a, **k: written_docs.append(doc) or True)

    monkeypatch.setattr(pipeline, "_forensic_analiz_calistir", fake_forensic)
    monkeypatch.setattr(pipeline, "_research_calistir", fake_research)
    monkeypatch.setattr(pipeline, "_editorial_calistir", fake_editorial)
    monkeypatch.setattr(pipeline, "_threads_model", lambda *a, **kw: (tick(1.5) or {"threads_aciklamasi": "Threads metni hazır."}, "threads-model"))
    monkeypatch.setattr(pipeline, "_caption_model", lambda *a, **kw: (tick(1.0) or {"reels_aciklamasi": "Caption metni hazır.", "reels_hashtagleri": ["#test"]}, "caption-model"))
    monkeypatch.setattr(pipeline, "_kapak_qa_icin_sec", lambda router_, reels, *a, **kw: reels)
    monkeypatch.setattr(pipeline, "_qa_calistir", fake_qa)
    monkeypatch.setattr(pipeline, "KAPAK_AKTIF", False)
    monkeypatch.setattr(pipeline, "ALTYAZI_AKTIF", True if render_fallback_ok else False)
    monkeypatch.setattr(pipeline, "gorunen_boyut", lambda p: (1080, 1920))
    monkeypatch.setattr(pipeline, "altyazi_hazirla", lambda *a, **kw: str(tmp_path / "sub.ass"))
    monkeypatch.setattr(pipeline, "altyazi_filtresi", lambda p: "ass=sub.ass" if p else None)
    monkeypatch.setattr(pipeline, "video_ve_sesi_birlestir", fake_render)
    monkeypatch.setattr(pipeline, "medya_raporu", lambda p, label, log: {"width": 1080, "height": 1920, "fps": 30.0, "duration": 20.0})

    monkeypatch.setattr(agentic, "_detective_calistir", lambda *a, **kw: ({}, "det-model"))
    monkeypatch.setattr(agentic, "_hook_gen_calistir", lambda *a, **kw: ({"kapak_metni": "TEST | DETAY", "ilk_3_saniye_kanca": "Bak!"}, "hook-model"))
    monkeypatch.setattr(agentic, "_metadata_gen_calistir", lambda *a, **kw: ({"reels_baslik": "Test Başlık", "reels_aciklamasi": "Caption metni hazır.", "reels_hashtagleri": ["#test"]}, "meta-model"))
    monkeypatch.setattr(agentic, "_reels_kelime_ayarlarini_hazirla", lambda *a, **kw: (12, 1, 999, 2.5, 5))
    monkeypatch.setattr(agentic, "_duo_ritim_kontrolu", lambda script: {"passed": True, "reason": "ok", "turn_count": 2, "single_sentence_ratio": 0.0, "alternation_ratio": 1.0})
    monkeypatch.setattr(agentic, "_script_writer_calistir", writer_fn)
    monkeypatch.setattr(agentic, "_duo_ses_veya_legacy_uret", fake_tts)
    monkeypatch.setattr(agentic, "_ses_sure_uyumlu_mu", lambda p, s: (True, 19.5, 0.975))

    exc = None
    try:
        worker.process(str(src))
    except Exception as err:
        exc = err
    return {
        "exc": exc,
        "editor": editors[0] if editors else None,
        "sent_messages": sent_messages,
        "edited_reports": edited_reports,
        "doc": written_docs[-1] if written_docs else None,
        "docs": written_docs,
        "tick": tick,
    }


# --- Item 1, 2, 4, 5, 6, 7, 8, 9: Real dual_format_selection=True E2E -------

def test_real_dual_format_video_success_populated_duo_diagnostics_and_all_9_steps(monkeypatch, tmp_path):
    """Real dual_format_selection=True flow populates DUO diagnostics, never freezes at step 4,
    marks all 9 steps completed, never shows 'Final rapor: Bekliyor', and leaks no script/WAV path."""
    secret_phrase = "GIZLI_SENARYO_METNI_999"
    counter = [0]

    def writer(*args, **kwargs):
        counter[0] += 1
        mode = kwargs["mod"]
        if mode == "DUO":
            return _duo_script(f"D{counter[0]}", secret=secret_phrase), "writer-duo"
        return _solo_script(f"S{counter[0]}"), "writer-solo"

    router = _DualFormatRouter(
        duo_outcomes={1: "approved", 2: "rejected", 3: "approved"},
        solo_outcomes={1: "approved", 2: "rejected", 3: "rejected"},
        retry_first_duo_critic=True,
    )
    run = _run_real_dual_format_video(monkeypatch, tmp_path, router=router, writer_fn=writer)
    assert run["exc"] is None
    doc = run["doc"]
    assert doc is not None
    assert doc["run_status"] == "success"

    # Item 2: DUO diagnostics populated from real selection["candidates"]
    diag = doc["duo_quality_diagnostics"]
    assert len(diag["candidates"]) == 3
    assert diag["candidate_summary"]["total"] == 3
    assert diag["candidate_summary"]["writer_calls"] == 3
    assert diag["candidate_summary"]["candidate_budget"] == 6
    assert diag["candidate_summary"]["accepted_candidate"] == "DUO-1-1"
    assert diag["candidate_summary"]["critic_evaluated"] == 3
    assert diag["candidate_summary"]["critic_retried"] == 1
    assert diag["candidates"][0]["decision"] == "accepted"
    assert diag["candidates"][0]["critic_attempts"] if "critic_attempts" in diag["candidates"][0] else diag["candidates"][0]["critic_api_calls"] == 2
    assert "critic_first_error" in diag["candidates"][0]
    assert diag["candidates"][0]["writer_error_type"] is None

    # No stale error_type on selection candidate that succeeded on retry
    duo1 = next(c for c in doc["candidate_selection"]["candidates"] if c["id"] == "DUO-1-1")
    assert "error_type" not in duo1
    assert "critic_error_reason" not in duo1

    # No raw script or local WAV path leaked into diagnostics JSON
    dumped = json.dumps(doc, ensure_ascii=False)
    assert secret_phrase not in json.dumps(diag, ensure_ascii=False)
    assert secret_phrase not in json.dumps(doc["candidate_selection"], ensure_ascii=False)
    assert secret_phrase not in json.dumps(doc["stage_results"], ensure_ascii=False)
    assert "wav_path" not in dumped

    # Item 1 & 7: Sent report has all 9/9 steps green, exact QA PASS, no 'Bekliyor'
    assert len(run["edited_reports"]) == 1
    extra_parts = [m for m in run["sent_messages"] if re.match(r"^\d+/\d+\n", m)]
    report = "\n".join([run["edited_reports"][0][1]] + extra_parts)
    for i in range(1, 10):
        assert f"🟢 {i}/9 " in report, f"Step {i}/9 not green in report:\n{report}"
    assert "✅ QA final: PASS" in report
    assert "Final rapor: ⏳ Bekliyor" not in report
    assert "Bu rapor gönderiliyor" in report
    assert doc["telegram_delivery_status"]["final_report"] == "delivered"
    assert "3 aday (en fazla 6) · Writer çağrısı: 3" in report

    # Item 4: Live progress card progressed past step 4 and wasn't overwritten after final report
    cards = run["editor"].cards
    assert any("⏳ İLERLEME (0/9)" in c for c in cards)
    assert any("⏳ İLERLEME (9/9)" in c for c in cards)
    assert all("1/9 " in c and "9/9 " in c for c in cards)
    assert not any("Yedek render" in c for c in cards)  # optional, untriggered

    # Item 5 & 8: All 9 stages in timing, compression skipped -> None, disjoint phases
    timing = doc["production_metrics"]["timing"]
    assert len(timing["stages"]) == 9
    step4 = next(s for s in timing["stages"] if s["index"] == 4)
    assert step4["seconds"] == pytest.approx(timing["agentic_loop_wall_seconds"])
    assert step4["seconds"] > 0
    assert doc["stage_results"]["writer"]["runs"] == 6
    assert timing["compression_seconds"] is None
    assert doc["stage_results"]["compression"]["status"] == "skipped"
    assert doc["stage_results"]["threads"]["status"] == "done"
    assert timing["delivery_seconds"] is not None and timing["delivery_seconds"] > 0
    assert timing["final_report_seconds"] == pytest.approx(0.5 + len(extra_parts) * 1.0)
    assert timing["production_seconds"] + timing["delivery_seconds"] <= timing["wall_time_seconds"] + 1e-6


def test_real_dual_format_two_rounds_no_safe_candidate_and_6_duo_lines(monkeypatch, tmp_path):
    """When all 12 candidates fail across 2 rounds, all 6 DUO candidates are preserved
    without truncation, triage vs final recovery are separated, and QA is explicitly skipped."""
    counter = [0]

    def writer(*args, **kwargs):
        counter[0] += 1
        mode = kwargs["mod"]
        if mode == "DUO":
            return _duo_script(f"R{counter[0]}"), "writer-duo"
        return _solo_script(f"S{counter[0]}"), "writer-solo"

    router = _DualFormatRouter(
        duo_outcomes={i: "rejected" for i in range(1, 7)},
        solo_outcomes={i: "rejected" for i in range(1, 7)},
    )
    run = _run_real_dual_format_video(monkeypatch, tmp_path, router=router, writer_fn=writer)
    assert isinstance(run["exc"], RuntimeError)
    doc = run["doc"]
    assert doc["run_status"] == "no_final_video"
    assert doc["failure_reason"] == "qa_skipped"
    assert doc["qa"]["qa_skipped"] is True
    assert doc["stage_results"]["qa"]["status"] == "skipped"
    assert doc["stage_results"]["candidates"]["status"] == "failed"

    # Triage and final recovery counted separately while preserving recovery_calls == 2
    metrics = doc["candidate_selection"]["metrics"]
    assert metrics["recovery_calls"] == 2
    assert metrics["triage_calls"] == 1
    assert metrics["final_recovery_calls"] == 1

    # All 6 DUO candidates populated & not truncated in report
    diag = doc["duo_quality_diagnostics"]
    assert len(diag["candidates"]) == 6
    assert diag["candidate_summary"]["writer_calls"] == 6
    report = "\n".join([run["edited_reports"][0][1]] + [m for m in run["sent_messages"] if re.match(r"^\d+/\d+\n", m)])
    assert "DUO-2-3" in report
    assert "⏭️ 7/9 " in report
    assert "⏭️ QA final: FAIL (QA atlandı:" in report
    assert "✅ QA final:" not in report
    assert "Final rapor: ⏳ Bekliyor" not in report
    assert "Bilinmiyor" not in "\n".join(worker._video_delivery_lines(doc["telegram_delivery_status"]))
    assert doc["telegram_delivery_status"]["final_report"] == "delivered"


def test_empty_duo_selection_does_not_emit_duo_quality_diagnostics():
    """No DUO candidates -> do not emit misleading empty duo_quality_diagnostics."""
    doc_empty = worker._pipeline_result_document(
        "video.mp4", "dengeli",
        result={"duo_script": {
            "contract": {"mode": "DUO"},
            "critic": {"status": "approved", "score": 8},
            "candidate_diagnostics": [],
            "selection": {"status": "approved", "candidates": [{"id": "SOLO-1-1", "format": "SOLO"}]},
        }},
    )
    assert "duo_quality_diagnostics" not in doc_empty

    doc_solo_fail = worker._pipeline_result_document(
        "video.mp4", "dengeli",
        result={"duo_script": {
            "status": "quality_failed",
            "contract": {"mode": "SOLO_FEMALE"},
            "quality_failure": {"reason": "no_safe_candidate"},
            "selection": {"status": "no_safe_candidate", "candidates": []},
        }},
    )
    assert "duo_quality_diagnostics" not in doc_solo_fail


def test_render_fallback_marks_step_9_warning_and_deterministic_selector_marks_step_4_warning(monkeypatch, tmp_path):
    """When primary render fails and subtitle-less fallback succeeds, step 9 is warning (not red).
    When selector falls back deterministically, step 4 is warning (not green)."""
    counter = [0]

    def writer(*args, **kwargs):
        counter[0] += 1
        return (_duo_script(f"D{counter[0]}") if kwargs["mod"] == "DUO" else _solo_script(f"S{counter[0]}")), "w"

    # Approve all 3 DUO and 1 SOLO in round 1 so 2nd round isn't triggered and selector runs with deterministic fallback.
    router = _DualFormatRouter(
        selector_error=True,
        duo_outcomes={1: "approved", 2: "approved", 3: "approved"},
        solo_outcomes={1: "approved", 2: "rejected", 3: "rejected"},
    )
    run = _run_real_dual_format_video(
        monkeypatch, tmp_path, router=router, writer_fn=writer,
        render_ok=False, render_fallback_ok=True, research_model="forensic-fallback",
    )
    assert run["exc"] is None
    doc = run["doc"]
    assert doc["stage_results"]["research"]["status"] == "warning"
    assert doc["stage_results"]["selector"]["status"] == "warning"
    assert doc["stage_results"]["candidates"]["status"] == "warning"
    assert doc["stage_results"]["render"]["status"] == "failed"
    assert doc["stage_results"]["fallback"]["status"] == "done"
    assert doc["stage_results"]["fallback"]["attempts"][0]["fallback_kind"] == "no_subtitles"
    report = run["edited_reports"][0][1]
    assert "⚠️ 2/9 " in report
    assert "⚠️ 4/9 " in report
    assert "⚠️ 9/9 " in report
    assert "🔴 9/9 " not in report


# --- Item 3: log() classification ------------------------------------------

def test_log_classification_mutually_exclusive_and_word_bounded(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "_LoadingEditor", _SyncEditor)
    _, warnings, errors, _, _, log, _ = worker._setup_env(worker.PIPELINE_STEPS, 1)

    log("⚠️ API geçici hata verdi; tekrar deneniyor")
    log("❌ Kritik uyarı: üretim durdu")
    log("❌⚠️ Çift işaretli durum")
    log("⚠️ 🎚️ senkron uyarısı")
    log("İşlem hatasız tamamlandı")
    log("📐 Dikey kompozisyon aktif")
    log("Plain error without emoji")
    log("Plain warning without emoji")
    log("✅ Video sıkıştırılarak 20.0 MB'e indirildi (limit 45 MB).")

    assert len(errors) == 3  # ❌ uyarı, ❌⚠️, Plain error
    assert len(warnings) == 4  # ⚠️ hata, ⚠️ 🎚️ (once!), 📐, Plain warning
    assert not any("hatasız" in e for e in errors)
    assert not any("sıkıştırılarak" in w for w in warnings)
    # No message appears in both lists
    assert set(warnings).isdisjoint(set(errors))

    # Text mode does NOT classify 📐 as warning
    _, t_warn, t_err, _, _, t_log, _ = worker._setup_env(worker.TEXT_PIPELINE_STEPS, 2)
    t_log("📐 Dikey kompozisyon")
    assert t_warn == [] and t_err == []

    # _log_and_ensure avoids duplicates with real log, works with no-op stub
    before = len(errors)
    worker._log_and_ensure(log, errors, "❌ Tek seferlik hata")
    assert len(errors) == before + 1
    stub_bucket = []
    worker._log_and_ensure(lambda _m: None, stub_bucket, "❌ Stub hata")
    assert len(stub_bucket) == 1

    # _telegram_video_boyutunu_dogrula_ve_sikistir does not add ✅ success to warnings
    big = tmp_path / "big.mp4"
    small = tmp_path / "small.mp4"
    big.write_bytes(b"a")
    small.write_bytes(b"b")
    monkeypatch.setattr(worker, "dosya_boyutu_mb", lambda p: 60.0 if str(p) == str(big) else 20.0)
    monkeypatch.setattr(worker, "telegram_limitine_sigdir", lambda p, log_, limit_mb=45: str(small))
    w_list = []
    out = worker._telegram_video_boyutunu_dogrula_ve_sikistir(str(big), lambda m: None, w_list)
    assert out == str(small)
    assert not any(w.startswith("✅") for w in w_list)


# --- Item 4, 5, 8: Nested/parallel merging, 413 separation, lock_live ------

def test_interval_merging_prevents_double_counting_and_finish_details_not_started(monkeypatch):
    clock = [100.0]
    editors = []
    monkeypatch.setattr(worker, "_LoadingEditor", lambda mid, on_error=None: editors.append(_SyncEditor(mid, on_error)) or editors[-1])
    monkeypatch.setattr(worker.time, "perf_counter", lambda: clock[0])

    step_status, _, _, _, _, log, progress = worker._setup_env(worker.PIPELINE_STEPS, 10)
    clock[0] = 105.0
    progress(1, 9, "forensic")
    log.stage("forensic", "running")
    clock[0] = 110.0
    log.stage("forensic", "done")

    # Nested agentic stages: candidates [110, 140] contains writer [112, 120], critic [120, 125], selector [130, 138]
    progress(4, 9, "agentic")
    log.stage("candidates", "running")
    clock[0] = 112.0
    log.stage("writer", "running")
    clock[0] = 115.0
    log.stage("threads", "running")  # parallel
    clock[0] = 120.0
    log.stage("writer", "done")
    log.stage("critic", "running")
    clock[0] = 125.0
    log.stage("critic", "done")
    log.stage("caption", "running")  # parallel
    clock[0] = 130.0
    log.stage("selector", "running")
    clock[0] = 132.0
    log.stage("caption", "done")
    clock[0] = 135.0
    log.stage("threads", "done")
    clock[0] = 138.0
    log.stage("selector", "done")
    clock[0] = 140.0
    log.stage("candidates", "done")
    progress(5, 9, "caption")

    log.mark_production_end()
    log.finish_details()
    snap = log.detail_snapshot()
    timing = log.timing_snapshot()

    # Untouched pending stages become not_started, NOT skipped
    assert snap["render"]["status"] == "not_started"
    assert "fallback" not in snap  # untriggered optional stage omitted
    # Step 4 merged union is 30.0s (NOT 30+8+5+8=51s)
    step4 = next(s for s in timing["stages"] if s["index"] == 4)
    assert step4["seconds"] == pytest.approx(30.0)
    assert timing["agentic_loop_wall_seconds"] == pytest.approx(30.0)
    assert timing["parallel_steps"] == [5, 6]
    assert timing["production_seconds"] == pytest.approx(40.0)
    assert step_status[0] == "🟢"
    assert step_status[3] == "🟢"
    assert step_status[8] == "⚪"

    # lock_live prevents overwriting the sent final report
    count_before = len(editors[0].cards)
    log.lock_live()
    log.stage("delivery", "done", "after report")
    assert len(editors[0].cards) == count_before

    # mark_finalized freezes wall_time_seconds
    clock[0] = 150.0
    log.mark_finalized()
    clock[0] = 199.0
    assert log.timing_snapshot()["wall_time_seconds"] == pytest.approx(50.0)


def test_http_413_compression_excluded_from_video_delivery_and_updates_final_video(monkeypatch, tmp_path):
    clock = [100.0]
    monkeypatch.setattr(worker, "_LoadingEditor", _SyncEditor)
    monkeypatch.setattr(worker.time, "perf_counter", lambda: clock[0])

    orig = tmp_path / "out.mp4"
    shrunk = tmp_path / "out_413.mp4"
    orig.write_bytes(b"big")
    shrunk.write_bytes(b"small")

    _, warnings, _, _, _, log, _ = worker._setup_env(worker.PIPELINE_STEPS, 11)
    log.mark_production_end()

    attempts = [0]

    def fake_send_video(p, cap):
        attempts[0] += 1
        if attempts[0] == 1:
            clock[0] += 5.0
            raise RuntimeError("Telegram sendVideo başarısız: HTTP 413 Request Entity Too Large")
        clock[0] += 4.0
        return {"ok": True}

    def fake_compress(p, log_, limit_mb=45):
        clock[0] += 20.0
        return str(shrunk)

    monkeypatch.setattr(worker, "send_video", fake_send_video)
    monkeypatch.setattr(worker, "telegram_limitine_sigdir", fake_compress)
    monkeypatch.setattr(worker, "dosya_boyutu_mb", lambda p: 28.0)

    log.stage("delivery", "running")
    worker._send_video_with_fallback(str(orig), "", log, warnings)
    log.stage("delivery", "done")
    log.mark_finalized()

    timing = log.timing_snapshot()
    assert timing["compression_seconds"] is None
    assert timing["compression_413_seconds"] == pytest.approx(20.0)
    assert timing["delivery_assets"]["video"] == pytest.approx(9.0)
    assert timing["delivery_seconds"] == pytest.approx(9.0)
    assert log.get_delivered_video() == str(shrunk)
    assert log.detail_snapshot()["compression"]["seconds"] == pytest.approx(20.0)
    assert log.detail_snapshot()["delivery"]["seconds"] == pytest.approx(9.0)
    # 413 warning logged once, not twice
    assert sum(1 for w in warnings if "413" in w) == 1


# --- Item 6: Call completion vs quality/approval outcome -------------------

def test_select_remaining_tracks_duration_and_decision_history():
    prev = {
        "status": "approved",
        "selected": {"id": "DUO-1-1", "format": "DUO", "mode": "DUO", "approved": True, "script": _duo_script("A"), "critic": {}},
        "decision": {"winner_id": "DUO-1-1", "source": "ai", "reason": "İlk seçim"},
        "candidates": [
            {"id": "DUO-1-1", "format": "DUO", "mode": "DUO", "approved": True, "script": _duo_script("A"), "critic": {}},
            {"id": "DUO-1-2", "format": "DUO", "mode": "DUO", "approved": True, "script": _duo_script("B farklı metin"), "critic": {}},
        ],
        "metrics": {"selector_calls": 1, "selector_retries": 0, "duration_seconds": 5.0, "api_retries": 0},
    }
    router = _DualFormatRouter()
    clock = [10.0]

    def fake_pc():
        clock[0] += 1.0
        return clock[0]

    with patch.object(cs.time, "perf_counter", side_effect=fake_pc):
        nxt = cs.select_remaining(router, prev, {}, {}, lambda m: None, "QA reddi")
    assert nxt["status"] == "approved"
    assert nxt["selected"]["id"] == "DUO-1-2"
    assert len(nxt["decision_history"]) == 1
    assert nxt["decision_history"][0]["winner_id"] == "DUO-1-1"
    assert nxt["metrics"]["reselection_calls"] == 1
    assert nxt["metrics"]["reselection_duration_seconds"] > 0
    assert nxt["metrics"]["duration_seconds"] > 5.0
    assert nxt["decision"]["trigger"] == "qa_reselection"


def test_writer_schema_error_and_critic_unverified_and_overload_skip(monkeypatch):
    monkeypatch.setattr(worker, "_LoadingEditor", _SyncEditor)
    _, _, _, _, _, log, _ = worker._setup_env(worker.PIPELINE_STEPS, 12)

    # Writer schema error -> writer_result == 'schema_error', stage 'warning'
    def bad_writer(*a, **kw):
        raise StructuredOutputValidationError("bad schema")

    router = _DualFormatRouter(recovery_error=True)
    with patch.object(agentic, "_script_writer_calistir", side_effect=bad_writer), \
         patch.object(agentic, "_reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)):
        sel = cs.select_candidates(router, {}, {}, {}, {}, {}, 20, "SOLO_FEMALE", log)
    assert all(c["writer_result"] == "schema_error" for c in sel["candidates"])
    snap = log.detail_snapshot()
    assert snap["writer"]["status"] == "warning"
    assert snap["critic"]["status"] == "skipped"
    assert snap["recovery"]["status"] == "failed"

    # Critic overload_skip -> 'skipped', invalid response -> 'unverified'
    with patch.object(agentic, "_asiri_yukte_atla_mi", return_value=True):
        res = agentic._critic_kontrolu(router, {}, {}, log, "", 1)
    assert res["status"] == "skipped"
    assert log.detail_snapshot()["critic"]["status"] == "skipped"

    with patch.object(agentic, "_asiri_yukte_atla_mi", return_value=False), \
         patch.object(agentic, "_critic_calistir", return_value=({"bad": True}, "m")), \
         patch.object(agentic, "_critic_yanitini_dogrula", return_value=(None, "schema_error")):
        res2 = agentic._critic_kontrolu(router, {}, {}, log, "", 1)
    assert res2["status"] == "unverified"
    assert log.detail_snapshot()["critic"]["status"] == "unverified"


def test_qa_stage_reflects_post_override_tts_missing_and_unverified(monkeypatch):
    monkeypatch.setattr(worker, "_LoadingEditor", _SyncEditor)
    _, _, _, _, _, log, _ = worker._setup_env(worker.PIPELINE_STEPS, 13)
    pipeline._emit_qa_stage(log, 0, {"qa_unavailable": True, "qa_error_type": "parse_error"}, False)
    assert log.detail_snapshot()["qa"]["status"] == "unverified"
    pipeline._emit_qa_stage(log, 0, {"overall": "PASS", "social_asset_status": {"caption": {"status": "QUARANTINE_ASSET"}}}, True)
    assert log.detail_snapshot()["qa"]["status"] == "warning"
    pipeline._emit_qa_stage(log, 0, {"overall": "FAIL", "reason": "voice_missing"}, False)
    assert log.detail_snapshot()["qa"]["status"] == "failed"

    # TTS legacy fallback triggers warning when tts_wav_result marks fallback succeeded
    m = pm.tts_measurement("DUO", [], 1)
    with pm.tts_invocation(m):
        with pm.tts_api_phase("legacy_fallback"):
            pass
        pm.tts_wav_result(True)
    pm.tts_result(m, True, "legacy-2.5")
    assert m["fallback"]["status"] == "succeeded"

    # Caption/Threads preserved previous model output restores 'done' (not stale 'warning')
    pipeline._emit_caption_stage(log, {"reels_aciklamasi": "Eski caption"}, "local-fallback", preserved=True)
    assert log.detail_snapshot()["caption"]["status"] == "done"
    pipeline._emit_threads_stage(log, {"threads_aciklamasi": "Eski threads"}, "local-fallback", preserved=True)
    assert log.detail_snapshot()["threads"]["status"] == "done"

    # Recovery deterministic_diagnostic -> 'unverified' with readable/eligible counts
    router = _DualFormatRouter(recovery_error=True)
    metrics = {"recovery_calls": 0, "recovery_retries": 0}
    dims = {n: {"score": 8, "reason": "Yeterli."} for n in cs.DUO_DIMENSIONS}
    dims["hook"]["score"] = 4
    cands = [
        {"id": "DUO-1-1", "mode": "DUO", "approved": False, "script": _duo_script("X"),
         "rhythm_check": {"passed": True},
         "critic": {"status": "rejected", "approved": False, "score": 5, "safety": "SAFE",
                    "safety_reason": "Uyumlu.", "dimensions": dims, "feedback": "Kanca zayıf."},
         "rejection_reason": "quality_rejected"},
        {"id": "DUO-1-2", "mode": "DUO", "approved": False, "script": _duo_script("Y"),
         "rhythm_check": {"passed": True},
         "critic": {"status": "rejected", "approved": False, "score": 5, "safety": "UNSAFE",
                    "safety_reason": "Riskli.", "dimensions": dims, "feedback": "Güvensiz."},
         "rejection_reason": "unsafe"},
    ]
    rec = cs._recover(router, cands, {}, {}, log, metrics, trigger="final_fallback")
    assert rec["source"] == "deterministic_diagnostic"
    assert rec["readable_count"] == 2 and rec["eligible_count"] == 1
    assert log.detail_snapshot()["recovery"]["status"] == "unverified"


def test_qa_final_icon_never_green_on_fail_and_compression_statuses(monkeypatch, tmp_path):
    assert worker._qa_final_icon({"qa_pass": False, "qa_result": {"overall": "FAIL"}}) == "❌"
    assert worker._qa_final_icon({"qa_pass": False, "qa_result": {"qa_unavailable": True}}) == "❓"
    assert worker._qa_final_icon({"qa_pass": False, "qa_result": {"qa_skipped": True}}) == "⏭️"
    assert worker._qa_final_icon({"qa_pass": None, "qa_result": {}}) == "⚪"
    assert worker._qa_final_icon({"qa_pass": True, "qa_result": {"overall": "PASS"}}) == "✅"

    # Compression over-limit -> warning; failed -> failed
    counter = [0]

    def writer(*a, **kw):
        counter[0] += 1
        return (_duo_script(f"C{counter[0]}") if kw["mod"] == "DUO" else _solo_script(f"S{counter[0]}")), "w"

    router = _DualFormatRouter(duo_outcomes={1: "approved", 2: "approved", 3: "approved"}, solo_outcomes={1: "approved"})
    run_warn = _run_real_dual_format_video(monkeypatch, tmp_path, router=router, writer_fn=writer, final_size_mb=60.0, compressed_size_mb=48.0)
    assert run_warn["doc"]["stage_results"]["compression"]["status"] == "warning"

    router2 = _DualFormatRouter(duo_outcomes={1: "approved", 2: "approved", 3: "approved"}, solo_outcomes={1: "approved"})
    run_fail = _run_real_dual_format_video(monkeypatch, tmp_path, router=router2, writer_fn=writer, final_size_mb=60.0, compressed_size_mb=None)
    assert run_fail["doc"]["stage_results"]["compression"]["status"] == "failed"


# --- Item 1, 7, 9: Early exit, exception, partial delivery, text flow ------

def test_early_exit_duration_unavailable_and_pre_pipeline_exception(monkeypatch, tmp_path):
    router = _DualFormatRouter()
    run = _run_real_dual_format_video(monkeypatch, tmp_path, router=router, writer_fn=lambda *a, **k: (_duo_script("x"), "w"), duration=None)
    assert isinstance(run["exc"], RuntimeError)
    doc = run["doc"]
    assert doc["run_status"] == "no_final_video"
    assert doc["failure_reason"] == "video_duration_unavailable"
    assert doc["stage_results"]["forensic"]["status"] == "failed"
    assert doc["stage_results"]["qa"]["status"] == "skipped"
    assert doc["telegram_delivery_status"]["final_report"] == "delivered"

    # Pre-pipeline exception (SmartRouter raises) is caught, writes JSON, freezes production_seconds
    src = tmp_path / "in.mp4"
    src.write_bytes(b"v")
    clock = [50.0]
    docs, reports = [], []
    monkeypatch.setattr(worker, "_LoadingEditor", _SyncEditor)
    monkeypatch.setattr(worker.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(worker, "send_message", lambda t: {"result": {"message_id": 9}})
    monkeypatch.setattr(worker, "_gemini_analiz_girdisi", lambda p, log: (None, {"gerekli": False}))
    monkeypatch.setattr(worker, "video_duration", lambda p: 10.0)
    monkeypatch.setattr(worker, "dosya_boyutu_mb", lambda p: 1.0)

    def boom_router():
        clock[0] = 55.0
        raise RuntimeError("no api key")

    def slow_report(mid, text):
        clock[0] = 62.0
        reports.append(text)
        return {"ok": True}

    monkeypatch.setattr(worker, "SmartRouter", boom_router)
    monkeypatch.setattr(worker, "edit_message", slow_report)
    monkeypatch.setattr(worker, "_write_pipeline_result", lambda d, *a, **k: docs.append(d) or True)
    with pytest.raises(RuntimeError, match="no api key"):
        worker.process(str(src))
    assert len(docs) == 1
    assert docs[0]["run_status"] == "pipeline_error"
    assert docs[0]["failure_reason"] == "RuntimeError"
    assert docs[0]["production_metrics"]["timing"]["production_seconds"] == pytest.approx(5.0)
    assert docs[0]["production_metrics"]["timing"]["wall_time_seconds"] == pytest.approx(12.0)
    assert docs[0]["telegram_delivery_status"]["final_report"] == "delivered"
    assert "Çalıştırılmadı" in reports[0]
    assert "Final rapor: ⏳ Bekliyor" not in reports[0]


def test_partial_delivery_and_final_report_failure_contracts(monkeypatch, tmp_path):
    counter = [0]

    def writer(*a, **kw):
        counter[0] += 1
        return (_duo_script(f"P{counter[0]}") if kw["mod"] == "DUO" else _solo_script(f"S{counter[0]}")), "w"

    router = _DualFormatRouter(duo_outcomes={1: "approved", 2: "approved", 3: "approved"}, solo_outcomes={1: "approved"})
    run = _run_real_dual_format_video(monkeypatch, tmp_path, router=router, writer_fn=writer, threads_fails=True)
    assert run["doc"]["run_status"] == "telegram_delivery_error"
    assert run["doc"]["stage_results"]["delivery"]["status"] == "warning"
    assert run["doc"]["telegram_delivery_status"]["threads"] == "failed"
    assert run["doc"]["telegram_delivery_status"]["final_report"] == "delivered"

    # Final report failure recorded as failed while preserving video run_status == 'success'
    router2 = _DualFormatRouter(duo_outcomes={1: "approved", 2: "approved", 3: "approved"}, solo_outcomes={1: "approved"})
    run2 = _run_real_dual_format_video(monkeypatch, tmp_path, router=router2, writer_fn=writer, report_fails=True)
    assert run2["doc"]["run_status"] == "success"
    assert run2["doc"]["telegram_delivery_status"]["final_report"] == "failed"
    assert run2["doc"]["stage_results"]["delivery"]["status"] == "warning"


def test_text_mode_preserves_completed_tts_on_qa_fail_and_no_video_stages(monkeypatch):
    clock = [200.0]
    docs, reports = [], []
    progress_totals = []

    monkeypatch.setattr(worker, "_LoadingEditor", _SyncEditor)
    monkeypatch.setattr(worker.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(worker, "send_message", lambda t: {"result": {"message_id": 21}} if "başlatılıyor" in str(t) else {"ok": True})
    monkeypatch.setattr(worker, "edit_message", lambda mid, t: reports.append(str(t)) or {"ok": True})
    monkeypatch.setattr(worker, "SmartRouter", lambda: object())
    monkeypatch.setattr(worker, "_write_pipeline_result", lambda d, *a, **k: docs.append(d) or True)

    def fake_text_pipeline(router, metin, icerik_tonu, secilen_ses_ingilizce, log_ekle, ilerlemeyi_guncelle=None):
        def wrap_prog(n, total, msg):
            progress_totals.append(total)
            if ilerlemeyi_guncelle:
                ilerlemeyi_guncelle(n, total, msg)
        clock[0] += 1.0
        wrap_prog(1, 8, "text")
        log_ekle.stage("text_input", "running")
        log_ekle.stage("text_input", "done")
        clock[0] += 2.0
        log_ekle.stage("research", "running")
        log_ekle.stage("research", "done")
        log_ekle.stage("editorial", "running")
        log_ekle.stage("editorial", "done")
        log_ekle.stage("writer", "running")
        log_ekle.stage("writer", "done")
        log_ekle.stage("critic", "running")
        log_ekle.stage("critic", "done")
        clock[0] += 3.0
        log_ekle.stage("tts", "running")
        clock[0] += 2.0
        log_ekle.stage("tts", "done")
        log_ekle.stage("wav", "running")
        log_ekle.stage("wav", "done", "19.00 sn")
        log_ekle.stage("caption", "done")
        log_ekle.stage("threads", "done")
        log_ekle.stage("qa", "running")
        clock[0] += 1.0
        log_ekle.stage("qa", "failed", "QA turu 1: FAIL")
        wrap_prog(8, 8, "tts")
        return {
            "qa_pass": False,
            "qa_result": {"overall": "FAIL", "reason": "fact_mismatch"},
            "ses_basarili": False,
            "ses_dosyasi": "",
            "kapak_basliklari": [{"ust": "A", "alt": "B"}],
        }

    monkeypatch.setattr(worker, "metin_pipeline_calistir", fake_text_pipeline)
    worker.process_text("Örnek araç haberi")

    doc = docs[0]
    assert set(progress_totals) == {8}
    assert len(doc["production_metrics"]["timing"]["stages"]) == 8
    # No video-only stages in text mode
    for vid_key in ("vertical", "cover", "subtitles", "render", "fallback", "media", "compression", "analysis_copy"):
        assert vid_key not in doc["stage_results"]
    assert len(reports) == 1
    assert "🔴 7/8 " in reports[0]
    assert "🟢 8/8 " in reports[0]  # TTS ran before QA fail -> NOT overwritten with ⏭️
    assert "❌ QA final: FAIL" in reports[0]
    assert "✅ QA final:" not in reports[0]
    assert "Final rapor: ⏳ Bekliyor" not in reports[0]
    assert "Bu rapor gönderiliyor" in reports[0]
    assert doc["telegram_delivery_status"]["final_report"] == "delivered"


def test_text_pre_pipeline_exception_and_failed_render_and_metric_lines(monkeypatch, tmp_path):
    # Text pre-pipeline exception (SmartRouter raises) + failed final_report send is logged (not silent pass)
    docs = []
    monkeypatch.setattr(worker, "_LoadingEditor", _SyncEditor)
    monkeypatch.setattr(worker, "send_message", lambda t: {"result": {"message_id": 31}})
    monkeypatch.setattr(worker, "edit_message", lambda mid, t: (_ for _ in ()).throw(RuntimeError("telegram down")))
    monkeypatch.setattr(worker, "SmartRouter", lambda: (_ for _ in ()).throw(RuntimeError("router init failed")))
    monkeypatch.setattr(worker, "_write_pipeline_result", lambda d, *a, **k: docs.append(d) or True)
    with pytest.raises(RuntimeError, match="router init failed"):
        worker.process_text("Haber metni")
    assert len(docs) == 1
    assert docs[0]["run_status"] == "pipeline_error"
    assert docs[0]["failure_reason"] == "RuntimeError"
    assert docs[0]["telegram_delivery_status"] == {
        "caption": "not_available",
        "title_options": "not_available",
        "threads": "not_available",
        "voiceover": "not_available",
        "tts_wave": "not_available",
        "final_report": "failed",
    }
    assert any("Text-mode hata final raporu gönderilemedi" in w for w in docs[0]["warnings"])

    # Real _ilerleme with total=8 and failed render -> failure_reason == 'render_failed'
    seen_totals = []
    pipeline._ilerleme(lambda n, total, msg: seen_totals.append(total), 1, "Metin", total=8)
    assert seen_totals == [8]

    counter = [0]

    def writer(*a, **kw):
        counter[0] += 1
        return (_duo_script(f"F{counter[0]}") if kw["mod"] == "DUO" else _solo_script(f"S{counter[0]}")), "w"

    router = _DualFormatRouter(duo_outcomes={1: "approved", 2: "approved", 3: "approved"}, solo_outcomes={1: "approved"})
    run_rf = _run_real_dual_format_video(monkeypatch, tmp_path, router=router, writer_fn=writer, render_ok=False, render_fallback_ok=False)
    assert isinstance(run_rf["exc"], RuntimeError)
    assert run_rf["doc"]["failure_reason"] == "render_failed"
    assert run_rf["doc"]["stage_results"]["render"]["status"] == "failed"
    assert "🔴 9/9 " in run_rf["edited_reports"][0][1]

    # _production_metric_lines preserves 'Üretim: ... | duvar: ...' and adds disjoint phases
    lines = "\n".join(worker._production_metric_lines(
        {}, {"production_seconds": 5.0, "wall_time_seconds": 12.0, "compression_seconds": 3.0, "delivery_seconds": 4.0},
    ))
    assert "Üretim: 5.00s | duvar: 12.00s" in lines
    assert "Ayrı fazlar:" in lines and "sıkıştırma: 3.00s" in lines and "teslimat: 4.00s" in lines


# --- PR #29 review regressions --------------------------------------------

def test_writer_stage_records_running_and_separates_call_from_validation_timing(monkeypatch):
    """Real agentic._script_writer_calistir records writer running before each call,
    measures model call duration separately from schema/word/rhythm validation,
    does not duplicate inner _run_timed writer events, and preserves retry policy."""
    clock = [100.0]

    def tick(dt):
        clock[0] += dt

    monkeypatch.setattr(worker, "_LoadingEditor", _SyncEditor)
    monkeypatch.setattr(worker.time, "perf_counter", lambda: clock[0])
    _, _, _, _, _, log, _ = worker._setup_env(worker.PIPELINE_STEPS, 41)

    events = []
    orig_stage = log.stage

    def spy_stage(name, status, detail="", meta=None):
        events.append((clock[0], name, status, detail, dict(meta or {})))
        return orig_stage(name, status, detail, meta=meta)

    spy_stage.accepts_meta = True
    log.stage = spy_stage

    writer_calls = []

    class _WriterAndCriticRouter:
        def metin_uret(self, content, prompt, schema, call_log, **kwargs):
            if schema is agentic.SCRIPT_WRITER_SCHEMA:
                idx = len(writer_calls) + 1
                writer_calls.append(idx)
                assert log.detail_snapshot()["writer"]["status"] == "running"
                if idx == 1:
                    # Two router attempts for same request -> api_retries == 1
                    call_log("API #1 deneme START")
                    call_log("API #1 deneme START")
                    tick(3.0)
                    return _duo_script("W1"), "writer-duo"
                if idx == 2:
                    tick(2.0)
                    raise RuntimeError("503 UNAVAILABLE")
                if idx == 3:
                    tick(1.0)
                    return _duo_script("W3"), "writer-duo"
                if idx == 4:
                    tick(1.5)
                    return _solo_script("W4"), "writer-solo"
                if idx == 5:
                    tick(0.5)
                    return {"bad": "schema"}, "writer-solo"
                tick(0.8)
                return _solo_script("W6"), "writer-solo"
            if schema in (cs.DUO_CANDIDATE_CRITIC_SCHEMA, cs.SOLO_CANDIDATE_CRITIC_SCHEMA):
                names = cs.DUO_DIMENSIONS if schema is cs.DUO_CANDIDATE_CRITIC_SCHEMA else cs.SOLO_DIMENSIONS
                return {
                    "score": 8,
                    "dimensions": {n: {"score": 8, "reason": "İyi."} for n in names},
                    "approved": True,
                    "safety": "SAFE",
                    "safety_reason": "Uyumlu.",
                    "feedback": "Tamam.",
                }, "critic-m"
            if schema is cs.SELECTOR_SCHEMA:
                ids = list(dict.fromkeys(re.findall(r"'id':\s*'((?:DUO|SOLO)-\d-\d)'", content)))
                return {
                    "winner_id": ids[0],
                    "reason": "En iyi aday.",
                    "weakness": "Kısa.",
                    "other_candidates": [{"id": i, "reason": "Geride."} for i in ids if i != ids[0]],
                }, "selector-m"
            raise AssertionError(f"Unexpected schema: {schema}")

    orig_validate = cs.validate_structured_output
    val_writer_calls = [0]

    def timed_validate(data, schema, label):
        if schema is agentic.SCRIPT_WRITER_SCHEMA:
            assert log.detail_snapshot()["writer"]["status"] == "done"
            val_writer_calls[0] += 1
            if val_writer_calls[0] == 1:
                tick(0.5)
            elif val_writer_calls[0] == 4:
                tick(0.25)
                raise StructuredOutputValidationError("missing segments")
        return orig_validate(data, schema, label)

    word_calls = [0]

    def timed_words(text):
        word_calls[0] += 1
        if word_calls[0] == 1:
            tick(0.3)
            return 12
        if word_calls[0] == 3:
            tick(0.2)
            return 12
        if word_calls[0] == 4:
            tick(0.15)
            return 500  # outside tolerance
        return 12

    rhythm_calls = [0]

    def timed_rhythm(script):
        rhythm_calls[0] += 1
        if rhythm_calls[0] == 1:
            tick(0.7)
            return {"passed": True, "reason": "ok", "turn_count": 2, "single_sentence_ratio": 0.0, "alternation_ratio": 1.0}
        tick(0.4)
        return {"passed": False, "reason": "ping_pong", "turn_count": 4, "single_sentence_ratio": 1.0, "alternation_ratio": 1.0}

    monkeypatch.setattr(cs, "validate_structured_output", timed_validate)
    monkeypatch.setattr(agentic, "_reels_kelime_ayarlarini_hazirla", lambda *a, **kw: (12, 8, 16, 2.5, 5))
    monkeypatch.setattr(agentic, "_kelime_sayisi", timed_words)
    monkeypatch.setattr(agentic, "_duo_ritim_kontrolu", timed_rhythm)

    sel = cs.select_candidates(_WriterAndCriticRouter(), {}, {}, {}, {}, {}, 20, "SOLO_FEMALE", log)
    assert sel["status"] == "approved"
    assert sel["metrics"]["writer_calls"] == {"DUO": 3, "SOLO": 3}
    assert sel["metrics"]["api_retries"] == 1
    assert sel["metrics"]["writer_call_seconds"] == pytest.approx(8.8)
    assert sel["metrics"]["writer_validation_seconds"] == pytest.approx(2.5)

    by_id = {c["id"]: c for c in sel["candidates"]}
    assert by_id["DUO-1-1"]["writer_call_seconds"] == pytest.approx(3.0)
    assert by_id["DUO-1-1"]["writer_validation_seconds"] == pytest.approx(1.5)
    assert by_id["DUO-1-2"]["writer_call_seconds"] == pytest.approx(2.0)
    assert by_id["DUO-1-2"]["writer_validation_seconds"] is None
    assert by_id["DUO-1-3"]["writer_call_seconds"] == pytest.approx(1.0)
    assert by_id["DUO-1-3"]["writer_validation_seconds"] == pytest.approx(0.4)
    assert by_id["SOLO-1-1"]["writer_call_seconds"] == pytest.approx(1.5)
    assert by_id["SOLO-1-1"]["writer_validation_seconds"] == pytest.approx(0.2)
    assert by_id["SOLO-1-2"]["writer_call_seconds"] == pytest.approx(0.5)
    assert by_id["SOLO-1-2"]["writer_validation_seconds"] == pytest.approx(0.25)
    assert by_id["SOLO-1-3"]["writer_call_seconds"] == pytest.approx(0.8)
    assert by_id["SOLO-1-3"]["writer_validation_seconds"] == pytest.approx(0.15)

    snap = log.detail_snapshot()
    w = snap["writer"]
    assert w["runs"] == 6  # NOT 12 (inner _run_timed writer stage suppressed)
    assert w["seconds"] == pytest.approx(8.8)
    assert w["validation_seconds"] == pytest.approx(2.5)
    assert w["status"] == "warning"  # 1 api_error out of 6
    assert len(w["attempts"]) == 6
    assert [a["candidate_id"] for a in w["attempts"]] == [
        "DUO-1-1", "DUO-1-2", "DUO-1-3", "SOLO-1-1", "SOLO-1-2", "SOLO-1-3",
    ]
    assert all(a["status"] != "running" for a in w["attempts"])
    assert w["attempts"][0]["seconds"] == pytest.approx(3.0)
    assert w["attempts"][0]["call_seconds"] == pytest.approx(3.0)
    assert w["attempts"][0]["validation_seconds"] == pytest.approx(1.5)
    assert w["attempts"][0]["outcome"] == "validated"
    assert w["attempts"][1]["status"] == "failed"
    assert w["attempts"][1]["call_status"] == "failed"
    assert w["attempts"][1]["outcome"] == "api_error"
    assert w["attempts"][1]["seconds"] == pytest.approx(2.0)
    assert "validation_seconds" not in w["attempts"][1]
    assert w["attempts"][2]["status"] == "warning"
    assert w["attempts"][2]["reason"] == "rhythm_gate_failed"
    assert w["attempts"][2]["seconds"] == pytest.approx(1.0)
    assert w["attempts"][2]["validation_seconds"] == pytest.approx(0.4)
    assert w["attempts"][4]["outcome"] == "schema_error"
    assert w["attempts"][4]["seconds"] == pytest.approx(0.5)
    assert w["attempts"][4]["validation_seconds"] == pytest.approx(0.25)
    assert w["attempts"][5]["reason"] == "word_count_outside_tolerance"
    assert w["attempts"][5]["seconds"] == pytest.approx(0.8)
    assert w["attempts"][5]["validation_seconds"] == pytest.approx(0.15)

    # No duplicate candidate-less running event leaked from _run_timed
    running_writer_events = [e for e in events if e[1] == "writer" and e[2] == "running"]
    assert len(running_writer_events) == 6
    assert all(e[4].get("candidate_id") for e in running_writer_events)

    # Strict ordering for DUO-1-1: running -> done (call end, no outcome) -> done (validated)
    duo1_events = [e for e in events if e[1] == "writer" and e[4].get("candidate_id") == "DUO-1-1"]
    assert [(e[0], e[2], e[4].get("outcome")) for e in duo1_events] == [
        (100.0, "running", None),
        (103.0, "done", None),
        (104.5, "done", "validated"),
    ]

    # _sanitize_stage_results keeps validation_seconds and per-attempt split
    sanitized = worker._sanitize_stage_results(snap)["writer"]
    assert sanitized["seconds"] == pytest.approx(8.8)
    assert sanitized["validation_seconds"] == pytest.approx(2.5)
    assert sanitized["attempts"][0]["call_seconds"] == pytest.approx(3.0)
    assert sanitized["attempts"][0]["validation_seconds"] == pytest.approx(1.5)

    # Plain log callable without .stage works through _wrap_without_stage
    plain_wrapped = cs._wrap_without_stage(lambda m: None, "writer")
    assert getattr(plain_wrapped, "stage", None) is None


def test_step4_timing_includes_full_agentic_loop_without_double_counting(monkeypatch):
    """Step 4 duration merges the full Agentic loop span (progress 4 -> 5) with child
    stage intervals without double-counting, while preserving separate child durations."""
    monkeypatch.setattr(worker, "_LoadingEditor", _SyncEditor)

    # A. Nested children + uninstrumented loop work (Detective/Hook) + parallel steps 5-8
    clock = [0.0]
    monkeypatch.setattr(worker.time, "perf_counter", lambda: clock[0])
    _, _, _, _, _, log, progress = worker._setup_env(worker.PIPELINE_STEPS, 42)
    clock[0] = 10.0
    progress(4, 9, "agentic")
    clock[0] = 11.0
    log.stage("threads", "running")  # parallel step 6
    clock[0] = 15.0
    log.stage("candidates", "running")  # after 5s uninstrumented Detective/Hook
    clock[0] = 16.0
    log.stage("writer", "running")
    clock[0] = 19.0
    log.stage("writer", "done")
    log.stage("critic", "running")
    clock[0] = 21.0
    log.stage("threads", "done")
    clock[0] = 22.0
    log.stage("critic", "done")
    log.stage("selector", "running")
    clock[0] = 25.0
    log.stage("selector", "done")
    log.stage("candidates", "done")
    log.stage("tts", "running")
    log.stage("caption", "running")  # parallel step 5
    clock[0] = 28.0
    log.stage("caption", "done")
    clock[0] = 31.0
    log.stage("tts", "done")
    log.stage("qa", "running")
    clock[0] = 34.0
    log.stage("qa", "done")
    clock[0] = 35.0
    progress(5, 9, "caption")
    log.mark_production_end()

    timing = log.timing_snapshot()
    by_idx = {s["index"]: s for s in timing["stages"]}
    assert by_idx[4]["seconds"] == pytest.approx(25.0)  # full 10..35, NOT 10.0 or 35.0
    assert timing["agentic_loop_wall_seconds"] == pytest.approx(25.0)
    assert by_idx[5]["seconds"] == pytest.approx(3.0)
    assert by_idx[6]["seconds"] == pytest.approx(10.0)
    assert by_idx[7]["seconds"] == pytest.approx(3.0)
    assert by_idx[8]["seconds"] == pytest.approx(6.0)
    assert timing["production_seconds"] == pytest.approx(35.0)
    details = log.detail_snapshot()
    assert details["candidates"]["seconds"] == pytest.approx(10.0)
    assert details["writer"]["seconds"] == pytest.approx(3.0)
    assert details["critic"]["seconds"] == pytest.approx(3.0)
    assert details["selector"]["seconds"] == pytest.approx(3.0)

    # B. Partially overlapping child extending past progress(5) -> overlap counted once
    clock[0] = 0.0
    _, _, _, _, _, log_b, progress_b = worker._setup_env(worker.PIPELINE_STEPS, 43)
    clock[0] = 10.0
    progress_b(4, 9, "agentic")
    clock[0] = 15.0
    log_b.stage("candidates", "running")
    clock[0] = 20.0
    progress_b(5, 9, "caption")
    clock[0] = 26.0
    log_b.stage("candidates", "done")
    step4_b = next(s for s in log_b.timing_snapshot()["stages"] if s["index"] == 4)
    assert step4_b["seconds"] == pytest.approx(16.0)  # union of [10,20] and [15,26]
    assert log_b.detail_snapshot()["candidates"]["seconds"] == pytest.approx(11.0)

    # C. No child stages started inside step 4 (e.g. Detective failed early) -> NOT None
    clock[0] = 0.0
    _, _, _, _, _, log_c, progress_c = worker._setup_env(worker.PIPELINE_STEPS, 44)
    clock[0] = 10.0
    progress_c(4, 9, "agentic")
    clock[0] = 18.0
    log_c.mark_production_end()
    step4_c = next(s for s in log_c.timing_snapshot()["stages"] if s["index"] == 4)
    assert step4_c["seconds"] == pytest.approx(8.0)

    # D. Step 4 still active mid-run -> includes open span without double-counting child
    clock[0] = 0.0
    _, _, _, _, _, log_d, progress_d = worker._setup_env(worker.PIPELINE_STEPS, 45)
    clock[0] = 10.0
    progress_d(4, 9, "agentic")
    clock[0] = 12.0
    log_d.stage("writer", "running")
    clock[0] = 15.0
    log_d.stage("writer", "done")
    clock[0] = 22.0
    step4_d = next(s for s in log_d.timing_snapshot()["stages"] if s["index"] == 4)
    assert step4_d["seconds"] == pytest.approx(12.0)
    assert log_d.detail_snapshot()["writer"]["seconds"] == pytest.approx(3.0)

    # E. Text mode 4/8 also includes full Agentic loop span
    clock[0] = 0.0
    _, _, _, _, _, log_t, progress_t = worker._setup_env(worker.TEXT_PIPELINE_STEPS, 46)
    clock[0] = 5.0
    progress_t(4, 8, "agentic")
    clock[0] = 10.0
    log_t.stage("writer", "running")
    clock[0] = 13.0
    log_t.stage("writer", "done")
    clock[0] = 19.0
    progress_t(5, 8, "caption")
    step4_t = next(s for s in log_t.timing_snapshot()["stages"] if s["index"] == 4)
    assert step4_t["seconds"] == pytest.approx(14.0)
    assert log_t.detail_snapshot()["writer"]["seconds"] == pytest.approx(3.0)


def test_critic_summary_status_partial_unverified_and_no_approval_distinction(monkeypatch):
    """Critic summary is 'warning' when approved candidates coexist with unverified Critic
    calls, while preserving failed/unverified/warning/done behavior in all other cases."""
    monkeypatch.setattr(worker, "_LoadingEditor", _SyncEditor)
    monkeypatch.setattr(agentic, "_reels_kelime_ayarlarini_hazirla", lambda *a, **kw: (12, 1, 999, 2.5, 5))
    monkeypatch.setattr(agentic, "_duo_ritim_kontrolu", lambda s: {"passed": True, "reason": "ok", "turn_count": 2, "single_sentence_ratio": 0.0, "alternation_ratio": 1.0})

    def _run_case(behavior_fn):
        _, _, _, _, _, log, _ = worker._setup_env(worker.PIPELINE_STEPS, 50)
        attempts_by_id = {}
        counter = [0]

        def writer(*a, **kw):
            counter[0] += 1
            mode = kw["mod"]
            return (_duo_script(f"C{counter[0]}") if mode == "DUO" else _solo_script(f"C{counter[0]}")), "w"

        def critic_call(router, cand, video, fact, hook, clog):
            cid = cand["id"]
            n = attempts_by_id.get(cid, 0) + 1
            attempts_by_id[cid] = n
            outcome = behavior_fn(cid, n)
            if isinstance(outcome, Exception):
                raise outcome
            names = cs.DUO_DIMENSIONS if cand["mode"] == "DUO" else cs.SOLO_DIMENSIONS
            return {
                "score": 8 if outcome == "approved" else 5,
                "dimensions": {k: {"score": 8 if outcome == "approved" else 4, "reason": "Not."} for k in names},
                "approved": outcome == "approved",
                "status": outcome,
                "safety": "SAFE",
                "safety_reason": "Uyumlu.",
                "feedback": "Geri bildirim.",
                "evaluations": 1,
                "model": "critic-m",
            }

        router = _DualFormatRouter(recovery_error=True)
        with patch.object(agentic, "_script_writer_calistir", side_effect=writer), \
             patch.object(cs, "_critic", side_effect=critic_call):
            cs.select_candidates(router, {}, {}, {}, {}, {}, 20, "SOLO_FEMALE", log)
        return log.detail_snapshot()["critic"]

    # 1. Approved + 1 unverified (schema/parse error on both attempts) -> warning
    c1 = _run_case(lambda cid, n: ValueError("parse") if cid == "DUO-1-2" else "approved")
    assert c1["status"] == "warning"
    assert "1 doğrulanamadı" in c1["detail"]

    # 2. Approved + 1 unverified (api_error on both attempts) -> warning
    c2 = _run_case(lambda cid, n: RuntimeError("503 UNAVAILABLE") if cid == "SOLO-1-2" else "approved")
    assert c2["status"] == "warning"
    assert "1 doğrulanamadı" in c2["detail"]

    # 3. 0 approved + some evaluated (rejected) + some unverified -> warning
    c3 = _run_case(lambda cid, n: "rejected" if cid == "DUO-1-1" else ValueError("parse"))
    assert c3["status"] == "warning"

    # 4. 0 approved + 0 evaluated + all api_error -> failed
    c4 = _run_case(lambda cid, n: RuntimeError("503 UNAVAILABLE"))
    assert c4["status"] == "failed"

    # 5. 0 approved + 0 evaluated + all parse/schema error -> unverified
    c5 = _run_case(lambda cid, n: ValueError("parse"))
    assert c5["status"] == "unverified"

    # 6. 0 approved + 0 evaluated + mixed api_error and parse error -> unverified
    c6 = _run_case(lambda cid, n: RuntimeError("503 UNAVAILABLE") if cid.startswith("DUO") else ValueError("parse"))
    assert c6["status"] == "unverified"

    # 7. Approved + 0 unverified (attempt 1 failed, attempt 2 succeeded) -> done
    c7 = _run_case(lambda cid, n: ValueError("parse") if (cid == "DUO-1-1" and n == 1) else "approved")
    assert c7["status"] == "done"
    assert "doğrulanamadı" not in c7["detail"]


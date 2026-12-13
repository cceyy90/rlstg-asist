"""Two-format candidate selection without external API or TTS calls."""
import copy
import os
from unittest.mock import patch

os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import agentic
from core import candidate_selection as selection


class Router:
    def __init__(self, outcomes=None, selector_error=False):
        self.outcomes = outcomes or {}
        self.selector_error = selector_error
        self.critics = []
        self.selectors = []
        self.solo_prompt = ""
        self.duo_prompt = ""

    def metin_uret(self, content, prompt, schema, log, **kwargs):
        if schema is selection.SELECTOR_SCHEMA:
            self.selectors.append(content)
            if self.selector_error:
                raise TimeoutError("selector")
            # Extract identifiers from the finalist JSON embedded in content.
            import re
            ids = list(dict.fromkeys(re.findall(r"\x27id\x27:\s*\x27((?:DUO|SOLO)-\d-\d)\x27", content)))
            return {"winner_id": ids[-1], "reason": "Daha anlaşılır", "weakness": "Kısa final",
                    "other_candidates": [{"id": i, "reason": "Daha az akıcı"} for i in ids[:-1]]}, "selector-model"
        label = "DUO" if schema is selection.DUO_CANDIDATE_CRITIC_SCHEMA else "SOLO"
        if label == "SOLO":
            self.solo_prompt = prompt
        else:
            self.duo_prompt = prompt
        self.critics.append(label)
        index = sum(1 for v in self.critics if v == label)
        outcome = self.outcomes.get((label, index), "approved")
        if outcome == "error":
            raise TimeoutError("critic")
        names = selection.DUO_DIMENSIONS if label == "DUO" else selection.SOLO_DIMENSIONS
        dimensions = {n: {"score": 8, "reason": "Somut değerlendirme yeterli."} for n in names}
        if outcome == "rejected":
            dimensions["hook"]["score"] = 4
        return {"score": 8, "dimensions": dimensions, "approved": outcome == "approved",
                "safety": "UNSAFE" if outcome == "unsafe" else "SAFE",
                "safety_reason": "Kaynak karşılaştırıldı.", "feedback": "Düzelt."}, "critic-model"


def script_for(mode, number):
    if mode == "DUO":
        segments = [{"speaker": "female", "tts_tag": "[meraklı]", "text": f"Görülen olay {number}. Açıkça izliyoruz."},
                    {"speaker": "male", "tts_tag": "[vurgulu]", "text": "Evet, bu görüntüde belirgin. Sonucu görüyoruz."}]
    else:
        segments = [{"speaker": "female", "tts_tag": "[meraklı]", "text": f"Görülen olay {number}. Sonucu dikkatle izliyoruz."}]
    return {"segments": segments, "yorum_tetikleyici_soru": "Sizce nasıl?"}


def run_selection(router, writer_calls):
    def writer(*args, **kwargs):
        mode = kwargs["mod"]
        writer_calls.append((mode, kwargs.get("feedback"), kwargs.get("mevcut_script")))
        return script_for(mode, len(writer_calls)), "writer-model"
    with patch.object(agentic, "_script_writer_calistir", side_effect=writer), \
         patch.object(agentic, "_reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)):
        return selection.select_candidates(router, {"observed_facts": ["Olay görülüyor."]},
            {"facts": [{"status": "OBSERVED", "fact": "Olay görülüyor."}]}, {}, {}, {}, 30,
            "SOLO_FEMALE", lambda *_: None)


def test_six_independent_candidates_and_selector():
    calls = []
    router = Router()
    result = run_selection(router, calls)
    assert len(calls) == 6
    assert all(not feedback and previous is None for _, feedback, previous in calls)
    assert len(result["candidates"]) == 6
    assert len(router.critics) == 6
    assert result["status"] == "approved"
    assert result["selected"]["id"] == "SOLO-1-3"
    assert len(router.selectors) == 1
    assert result["metrics"]["writer_calls"] == {"DUO": 3, "SOLO": 3}
    assert "atışma ölçütü uygulama" in router.solo_prompt
    assert "karşılıklılık" in router.duo_prompt


def test_only_failed_format_gets_independent_second_round():
    outcomes = {("SOLO", n): "rejected" for n in range(1, 4)}
    calls = []
    result = run_selection(Router(outcomes), calls)
    assert result["metrics"]["writer_calls"] == {"DUO": 3, "SOLO": 6}
    assert len(result["candidates"]) == 9
    second = calls[6:]
    assert all(mode == "SOLO_FEMALE" and feedback and previous is None for mode, feedback, previous in second)
    assert len({feedback for _, feedback, _ in second}) == 1
    assert result["selected"]["round"] == 2


def test_both_formats_fail_twice_produces_honest_fallback():
    outcomes = {(kind, n): "rejected" for kind in ("SOLO", "DUO") for n in range(1, 7)}
    result = run_selection(Router(outcomes), [])
    assert result["status"] == "fallback_selected"
    assert result["selected"]["critic"]["safety"] == "SAFE"
    assert not result["selected"]["approved"]
    assert result["metrics"]["writer_calls"] == {"DUO": 6, "SOLO": 6}


def test_unsafe_candidates_never_become_fallback():
    outcomes = {(kind, n): "unsafe" for kind in ("SOLO", "DUO") for n in range(1, 7)}
    result = run_selection(Router(outcomes), [])
    assert result["status"] == "no_safe_candidate"
    assert result["selected"] is None


def test_selector_timeout_retries_then_deterministic_fallback():
    router = Router(selector_error=True)
    first = run_selection(router, [])
    second = run_selection(Router(selector_error=True), [])
    assert first["decision"]["source"] == "deterministic_fallback"
    assert first["selected"]["id"] == second["selected"]["id"]
    assert first["metrics"]["selector_calls"] == 2
    assert first["metrics"]["selector_retries"] == 1


def test_critic_timeout_retries_same_candidate_and_counts_separately():
    result = run_selection(Router({("DUO", 1): "error"}), [])
    assert result["metrics"]["writer_calls"] == {"DUO": 3, "SOLO": 3}
    assert result["metrics"]["critic_calls"]["DUO"] == 4
    assert result["metrics"]["critic_retries"] == 1
    assert result["candidates"][0]["approved"]


def test_selected_script_alone_goes_to_tts(tmp_path):
    chosen = script_for("DUO", 1)
    critic = {"status": "approved", "approved": True, "score": 8, "evaluations": 1,
              "dimensions": {n: {"score": 8, "reason": "uygun"} for n in agentic.CRITIC_BOYUT_ETIKETLERI}}
    picked = {"status": "approved", "selected": {"id": "DUO-1-1", "mode": "DUO", "script": chosen,
              "writer_model": "w", "critic": critic, "rhythm_check": {"passed": True}},
              "decision": {"reason": "iyi"}, "candidates": [], "metrics": {}}
    heard = []
    def tts(_router, script, _text, _voice, _log, output):
        heard.append(copy.deepcopy(script))
        with open(output, "wb") as stream:
            stream.write(b"wav")
        return True, "tts", "DUO"
    with patch.object(selection, "select_candidates", return_value=picked), \
         patch.object(agentic, "_istege_bagli_ajan", return_value=({}, "atlandi")), \
         patch.object(agentic, "_hook_uret", return_value=({"kapak_basliklari": []}, [], True)), \
         patch.object(agentic, "_reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)), \
         patch.object(agentic, "_duo_ses_veya_legacy_uret", side_effect=tts), \
         patch.object(agentic, "_ses_sure_uyumlu_mu", return_value=(True, 30, 1)), \
         patch.object(agentic, "_metadata_arka_planda_baslat", return_value=None), \
         patch.object(agentic, "_metadata_sonucu_al", return_value={}):
        result = agentic.agentic_icerik_uretimi(object(), {}, {}, {}, 30, "dengeli", "Autonoe",
                                                 lambda *_: None, baglam={"dual_format_selection": True})
    assert result[4] is True
    assert len(heard) == 1
    assert heard[0]["contract"]["mode"] == "DUO"
    assert result[3]["selection"]["winner_id"] == "DUO-1-1"


def test_final_qa_reselects_without_new_writers():
    router = Router()
    calls = []
    initial = run_selection(router, calls)
    replacement = selection.select_remaining(router, initial, {}, {}, lambda *_: None, "Açılış zayıf")
    assert len(calls) == 6
    assert replacement["status"] == "approved"
    assert replacement["selected"]["id"] != initial["selected"]["id"]
    assert "Açılış zayıf" in router.selectors[-1]


def test_schema_error_on_writer_does_not_stop_other_candidates():
    calls = []
    def writer(*args, **kwargs):
        calls.append(kwargs["mod"])
        if len(calls) == 1:
            return {"segments": "invalid"}, "w"
        return script_for(kwargs["mod"], len(calls)), "w"
    with patch.object(agentic, "_script_writer_calistir", side_effect=writer), \
         patch.object(agentic, "_reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)):
        result = selection.select_candidates(Router(), {}, {}, {}, {}, {}, 30, "SOLO_FEMALE", lambda *_: None)
    assert len(calls) == 6
    assert result["candidates"][0]["rejection_reason"] == "writer_unverified"
    assert result["status"] == "approved"


def test_actual_selection_to_single_tts_and_final_qa():
    from core import pipeline
    router = Router()
    writers = []
    heard = []
    qa_calls = []
    def writer(*args, **kwargs):
        writers.append(kwargs["mod"])
        return script_for(kwargs["mod"], len(writers)), "w"
    def tts(_router, script, _text, _voice, _log, output):
        heard.append(copy.deepcopy(script))
        with open(output, "wb") as stream:
            stream.write(b"wav")
        return True, "tts", script["contract"]["mode"]
    def qa(*args, **kwargs):
        qa_calls.append(args)
        return {"overall": "PASS", "regeneration_targets": []}, "qa"
    with patch.object(agentic, "_script_writer_calistir", side_effect=writer), \
         patch.object(agentic, "_istege_bagli_ajan", return_value=({}, "atlandi")), \
         patch.object(agentic, "_hook_uret", return_value=({"kapak_basliklari": []}, [], True)), \
         patch.object(agentic, "_reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)), \
         patch.object(agentic, "_duo_ses_veya_legacy_uret", side_effect=tts), \
         patch.object(agentic, "_ses_sure_uyumlu_mu", return_value=(True, 30, 1)), \
         patch.object(agentic, "_metadata_arka_planda_baslat", return_value=None), \
         patch.object(agentic, "_metadata_sonucu_al", return_value={}), \
         patch.object(pipeline, "_threads_calistir", return_value=({}, "mock")), \
         patch.object(pipeline, "_caption_eksikse_tamamla", return_value=({}, "mock")), \
         patch.object(pipeline, "_qa_calistir", side_effect=qa), \
         patch.object(pipeline, "_qa_sonucunu_coz", return_value=("PASS", [], [])):
        result = pipeline._qa_regeneration_loop(router, {}, {}, {}, {}, {}, {}, {}, {}, 30,
                   "dengeli", "Autonoe", lambda *_: None, dual_format_selection=True)
    assert len(writers) == 6
    assert len(heard) == 1
    assert len(qa_calls) == 1
    assert result[-1] is True
    assert result[2]["mode"] == "SOLO_FEMALE"
    assert result[3]["selection"]["winner_id"] == "SOLO-1-3"


def test_fallback_never_reaches_tts_and_reports_text():
    picked = {"status": "fallback_selected", "selected": {"id": "SOLO-2-1", "mode": "SOLO_FEMALE",
              "script": script_for("SOLO_FEMALE", 9)}, "decision": {"reason": "zayıf"},
              "candidates": [], "metrics": {}}
    with patch.object(selection, "select_candidates", return_value=picked), \
         patch.object(agentic, "_istege_bagli_ajan", return_value=({}, "atlandi")), \
         patch.object(agentic, "_hook_uret", return_value=({"kapak_basliklari": []}, [], True)), \
         patch.object(agentic, "_duo_ses_veya_legacy_uret") as tts:
        result = agentic.agentic_icerik_uretimi(object(), {}, {}, {}, 30, "dengeli", "Autonoe",
                                                 lambda *_: None, baglam={"dual_format_selection": True})
    assert not result[4]
    assert result[3]["quality_failure"]["reason"] == "fallback_selected"
    assert result[3]["selection"]["winner_id"] == "SOLO-2-1"
    assert result[0]["seslendirme_metni"]
    tts.assert_not_called()


def test_result_document_preserves_selection_without_candidate_text():
    from telegram.telegram_pipeline_worker import _pipeline_result_document, _candidate_selection_lines
    result = {"duo_script": {"selection": {"status": "fallback_selected", "winner_id": "SOLO-2-1",
              "decision": {"reason": "Kalite eşiği altında"}, "metrics": {},
              "candidates": [{"id": "SOLO-2-1", "script": {"segments": ["private"]},
                              "rejection_reason": "quality_rejected"}]}},
              "seslendirme_metni": "Seçilmiş fallback metni", "qa_pass": False}
    doc = _pipeline_result_document("video", "dengeli", result=result)
    assert doc["candidate_selection"]["status"] == "fallback_selected"
    assert "script" not in doc["candidate_selection"]["candidates"][0]
    assert doc["seslendirme"] == result["seslendirme_metni"]
    assert "fallback_selected" in " ".join(_candidate_selection_lines(result))

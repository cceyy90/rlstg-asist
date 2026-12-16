"""Two-format candidate selection without external API or TTS calls."""
import copy
import os
from unittest.mock import patch

os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import agentic
from core import candidate_selection as selection


class Router:
    def __init__(self, outcomes=None, selector_error=False, recovery_error=False):
        self.outcomes = outcomes or {}
        self.selector_error = selector_error
        self.recovery_error = recovery_error
        self.recovery_calls = []
        self.critics = []
        self.selectors = []
        self.solo_prompt = ""
        self.duo_prompt = ""

    def metin_uret(self, content, prompt, schema, log, **kwargs):
        if schema is selection.RECOVERY_SCHEMA:
            self.recovery_calls.append(content)
            if self.recovery_error:
                raise TimeoutError("recovery")
            import ast
            records = ast.literal_eval(content.split("### REDDEDİLEN ADAYLAR\n", 1)[1])
            eligible = [r for r in records if r["fallback_eligible"]]
            return {"winner_id": eligible[0]["id"] if eligible else "", "reason": "Bağımsız değerlendirme.",
                    "weakness": "Açılış zayıf.", "assessments": [
                        {"id": r["id"], "classification": "critic_false_rejection" if r["fallback_eligible"] else "fact_lock_rejection",
                         "reason": "Gerekçe ve görüntü karşılaştırıldı.",
                         "safety": "SAFE" if r["fallback_eligible"] else "UNSAFE",
                         "usable": r["fallback_eligible"]} for r in records]}, "independent-model"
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
    assert result[3]["status"] == "quality_failed"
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


def test_recovery_classifies_false_rejection_and_preserves_independence():
    outcomes = {(kind, n): "rejected" for kind in ("SOLO", "DUO") for n in range(1, 7)}
    router = Router(outcomes)
    result = run_selection(router, [])
    assert result["status"] == "fallback_selected"
    assert result["selected"]["approved"] is False
    assert result["decision"]["source"] == "independent_ai"
    assert result["selected"]["recovery_assessment"]["classification"] == "critic_false_rejection"
    assert "Olay görülüyor" in router.recovery_calls[0]
    assert "fallback_eligible" in router.recovery_calls[0]
    assert result["metrics"]["recovery_calls"] == 2


def test_recovery_api_error_deterministic_diagnostic_not_tts_consent():
    outcomes = {(kind, n): "rejected" for kind in ("SOLO", "DUO") for n in range(1, 7)}
    router = Router(outcomes, recovery_error=True)
    result = run_selection(router, [])
    assert result["status"] == "no_safe_candidate"
    assert result["decision"]["source"] == "deterministic_diagnostic"
    assert result["decision"]["diagnostic_id"]
    assert result["metrics"]["recovery_calls"] == 4
    assert result["metrics"]["recovery_retries"] == 2
    assert result["selected"] is None


def test_no_recovery_call_if_normal_candidate_passes():
    router = Router()
    result = run_selection(router, [])
    assert result["status"] == "approved"
    assert router.recovery_calls == []
    assert result["metrics"]["recovery_calls"] == 0


def test_full_recovery_fallback_tts_and_final_qa():
    from core import pipeline
    outcomes = {(kind, n): "rejected" for kind in ("SOLO", "DUO") for n in range(1, 7)}
    router = Router(outcomes)
    writers, heard, qa_inputs = [], [], []
    def writer(*args, **kwargs):
        writers.append(kwargs["mod"])
        return script_for(kwargs["mod"], len(writers)), "w"
    def tts(_router, script, _text, _voice, _log, output):
        heard.append(copy.deepcopy(script))
        with open(output, "wb") as stream:
            stream.write(b"wav")
        return True, "tts", script["contract"]["mode"]
    def qa(*args, **kwargs):
        qa_inputs.append(args)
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
        result = pipeline._qa_regeneration_loop(router, {"observed_facts": ["Olay görülüyor."]},
                   {"facts": [{"status": "OBSERVED", "fact": "Olay görülüyor."}]},
                   {}, {}, {}, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
                   dual_format_selection=True)
    assert len(writers) == 12
    assert len(heard) == 1
    assert len(qa_inputs) == 1
    assert result[-1] is True
    assert result[3]["critic"]["status"] == "rejected"
    assert result[3]["selection"]["status"] == "fallback_selected"
    assert result[10]["narration_quality_status"] == "fallback_selected"
    assert result[10]["quality_warning"]
    assert selection.fallback_authorized(result[3])
    altered = copy.deepcopy(result[3])
    altered["segments"][0]["text"] += " Uydurma."
    assert not selection.fallback_authorized(altered)
    altered = copy.deepcopy(result[3])
    altered["segments"][0]["speaker"] = "male" if altered["segments"][0]["speaker"] == "female" else "female"
    assert not selection.fallback_authorized(altered)
    altered = copy.deepcopy(result[3])
    winner = altered["selection"]["winner_id"]
    candidate = next(c for c in altered["selection"]["candidates"] if c["id"] == winner)
    candidate["critic"]["safety"] = "UNSAFE"
    assert not selection.fallback_authorized(altered)


def _recovered_result():
    outcomes = {(kind, n): "rejected" for kind in ("SOLO", "DUO") for n in range(1, 7)}
    return run_selection(Router(outcomes), [])


def test_fact_lock_and_visual_dimension_veto_fallback():
    candidate = copy.deepcopy(_recovered_result()["selected"])
    for dimension in ("fact_fidelity", "visual_match"):
        altered = copy.deepcopy(candidate)
        altered["critic"]["dimensions"][dimension]["score"] = 2
        assert not selection._quality_only_candidate(altered)
    for safety in ("UNSAFE", "UNKNOWN"):
        altered = copy.deepcopy(candidate)
        altered["critic"]["safety"] = safety
        assert not selection._quality_only_candidate(altered)


def test_technical_and_rhythm_rejection_cannot_be_fallback():
    candidate = copy.deepcopy(_recovered_result()["selected"])
    for reason in ("rhythm_gate_failed", "word_count_outside_tolerance", "critic_unverified", "writer_unverified"):
        altered = copy.deepcopy(candidate)
        altered["rejection_reason"] = reason
        assert not selection._quality_only_candidate(altered)
    duo = next(c for c in _recovered_result()["candidates"] if c["mode"] == "DUO")
    duo["rhythm_check"]["passed"] = False
    assert not selection._quality_only_candidate(duo)


def test_recovery_rejects_unsafe_or_wrong_winner_even_when_model_selects_it():
    result = _recovered_result()
    candidate = result["selected"]
    metrics = {"recovery_calls": 0, "recovery_retries": 0}
    class BadRouter:
        def metin_uret(self, *args, **kwargs):
            return {"winner_id": candidate["id"], "reason": "bad", "weakness": "",
                    "assessments": [{"id": candidate["id"], "classification": "fact_lock_rejection",
                        "reason": "İddia doğrulanmadı", "safety": "UNSAFE", "usable": True}]}, "model"
    decision = selection._recover(BadRouter(), [candidate], {}, {}, lambda *_: None, metrics)
    assert decision["winner_id"] == ""
    assert decision["source"] == "deterministic_diagnostic"
    assert metrics["recovery_calls"] == 2


def test_missing_assessment_and_invalid_schema_fail_closed():
    candidate = _recovered_result()["selected"]
    class BadRouter:
        def metin_uret(self, *args, **kwargs):
            return {"winner_id": candidate["id"], "reason": "bad", "weakness": "", "assessments": []}, "model"
    metrics = {"recovery_calls": 0, "recovery_retries": 0}
    decision = selection._recover(BadRouter(), [candidate], {}, {}, lambda *_: None, metrics)
    assert not decision["winner_id"]
    assert metrics["recovery_retries"] == 1


def test_recovery_rejects_every_candidate_when_fact_is_unsafe():
    outcomes = {(kind, n): "unsafe" for kind in ("SOLO", "DUO") for n in range(1, 7)}
    router = Router(outcomes)
    result = run_selection(router, [])
    assert result["status"] == "no_safe_candidate"
    assert result["selected"] is None
    assert result["decision"]["assessments"]
    assert all(v["classification"] == "fact_lock_rejection" for v in result["decision"]["assessments"])


def test_recovery_false_rejection_is_not_fed_back_as_writer_defect():
    outcomes = {(kind, n): "rejected" for kind in ("SOLO", "DUO") for n in range(1, 7)}
    calls = []
    result = run_selection(Router(outcomes), calls)
    assert all(c["round_one_assessment"]["classification"] == "critic_false_rejection"
               for c in result["candidates"] if c["round"] == 1)
    assert all(feedback == "" for _, feedback, _ in calls[6:])


def test_recovery_writer_defect_strengthens_second_round_diagnosis():
    class WriterDefectRouter(Router):
        def metin_uret(self, content, prompt, schema, log, **kwargs):
            result, model = super().metin_uret(content, prompt, schema, log, **kwargs)
            if schema is selection.RECOVERY_SCHEMA:
                for item in result["assessments"]:
                    item["classification"] = "writer_quality"
                    item["reason"] = "Giriş görsel olayı somutlaştırmıyor."
            return result, model
    outcomes = {(kind, n): "rejected" for kind in ("SOLO", "DUO") for n in range(1, 7)}
    calls = []
    run_selection(WriterDefectRouter(outcomes), calls)
    assert all("Giriş görsel olayı somutlaştırmıyor" in feedback for _, feedback, _ in calls[6:])


def _kisa_solo_script(mode, number):
    """5 kelimelik SOLO adayı: hedef 10'a göre tolerans dışı kısa üretim."""
    if mode != "SOLO_FEMALE":
        return script_for(mode, number)
    return {"segments": [{"speaker": "female", "tts_tag": "[meraklı]", "text": f"Görülen olay {number}."}],
            "yorum_tetikleyici_soru": "Sizce nasıl?"}


def _run_with_word_range(minimum, maximum, outcomes=None, script_fn=None):
    """Hedef 10 kelimeli, kontrol edilen aralıkla selection; writer kwargs'ları kaydedilir."""
    calls = []

    def writer(*args, **kwargs):
        calls.append(dict(kwargs))
        return (script_fn or script_for)(kwargs["mod"], len(calls)), "writer-model"

    router = Router(outcomes)
    with patch.object(agentic, "_script_writer_calistir", side_effect=writer), \
         patch.object(agentic, "_reels_kelime_ayarlarini_hazirla", return_value=(10, minimum, maximum, 2.5, 5)):
        result = selection.select_candidates(router, {"observed_facts": ["Olay görülüyor."]},
            {"facts": [{"status": "OBSERVED", "fact": "Olay görülüyor."}]},
            {}, {}, {}, 30, "SOLO_FEMALE", lambda *_: None)
    return result, calls, router


def test_over_max_candidate_enters_second_round_feedback():
    """13 kelimelik DUO adayı üst sınırı aşıyor: ikinci tur teşhisine girer."""
    # script_for: DUO=13, SOLO=8 kelime. Aralık 7-12 → yalnız DUO üst sınırı aşar.
    result, calls, _ = _run_with_word_range(7, 12)
    assert result["metrics"]["second_round_writer_calls"] == 3
    assert result["metrics"]["writer_calls"] == {"DUO": 6, "SOLO": 3}
    second = calls[6:]
    assert len(second) == 3 and all(kw["mod"] == "DUO" for kw in second)
    feedback = second[0]["feedback"]
    assert "DUO-1-1=13" in feedback and "DUO-1-3=13" in feedback
    assert "kabul aralığı 7-12 kelime" in feedback
    assert "KISALT" in feedback and "üst sınır 12" in feedback
    # Birinci tur geri bildirimsiz ve bağımsız aday üretimi korunur.
    assert all(not kw["feedback"] for kw in calls[:6])
    assert all(kw.get("mevcut_script") is None and kw.get("independent_candidate") for kw in calls)
    assert result["status"] == "approved"


def test_under_min_candidate_enters_second_round_feedback():
    """5 kelimelik SOLO adayı alt sınırın altında (tolerans dışı): ikinci tur teşhisine girer."""
    # script_for: DUO=13 kelime (9-20 içinde); kısa SOLO=5 kelime alt sınırın altında.
    result, calls, _ = _run_with_word_range(9, 20, script_fn=_kisa_solo_script)
    assert result["metrics"]["second_round_writer_calls"] == 3
    assert result["metrics"]["writer_calls"] == {"DUO": 3, "SOLO": 6}
    second = calls[6:]
    assert len(second) == 3 and all(kw["mod"] == "SOLO_FEMALE" for kw in second)
    feedback = second[0]["feedback"]
    assert "SOLO-1-1=5" in feedback and "SOLO-1-3=5" in feedback
    assert "kabul aralığı 9-20 kelime" in feedback
    assert "GENİŞLET" in feedback and "alt sınır 9" in feedback
    assert all(kw.get("mevcut_script") is None and kw.get("independent_candidate") for kw in calls)
    assert result["status"] == "approved"


def test_second_round_prompt_contains_target_range():
    """İkinci tur Writer çağrısı ve gerçek prompt hedef aralığını açıkça taşır."""
    _, calls, _ = _run_with_word_range(7, 12)
    second = calls[6:]
    assert second
    for kwargs in second:
        assert kwargs["hedef_kelime_bilgisi"] == "Hedef 10 kelime. Kesin aralık 7-12 kelime."

    captured = []

    class CaptureRouter:
        def metin_uret(self, content, prompt, schema, log, **kwargs):
            captured.append(prompt)
            return {"segments": [], "yorum_tetikleyici_soru": ""}, "capture-model"

    agentic._script_writer_calistir(
        CaptureRouter(), {}, {}, {}, {}, {}, 30, lambda *_: None,
        feedback=second[0]["feedback"],
        hedef_kelime_bilgisi=second[0]["hedef_kelime_bilgisi"],
        mod="DUO", hedef_kelime=10, segment_butcesi="", independent_candidate=True,
    )
    prompt = captured[0]
    assert "Kesin aralık 7-12 kelime" in prompt
    assert "HEDEF ARALIK HER İKİ YÖNDEN ZORUNLU" in prompt
    assert "Maksimumu aşan metin" in prompt
    assert "1. tur kelime sayıları" in prompt and "KISALT" in prompt


def test_valid_word_count_candidates_keep_existing_critic_flow():
    """Geçerli uzunluktaki adaylar kelime teşhisi almaz; Critic/kalite akışı değişmez."""
    outcomes = {(kind, n): "rejected" for kind in ("SOLO", "DUO") for n in range(1, 4)}
    result, calls, router = _run_with_word_range(1, 999, outcomes=outcomes)
    assert result["status"] == "approved"
    assert result["selected"]["round"] == 2
    assert result["metrics"]["second_round_writer_calls"] == 6
    assert result["metrics"]["writer_calls"] == {"DUO": 6, "SOLO": 6}
    assert result["metrics"]["critic_calls"] == {"DUO": 6, "SOLO": 6}
    assert len(router.critics) == 12
    # Kelime aralığı geçerli: ikinci turda kelime geri bildirimi üretilmez.
    assert all(kw["feedback"] == "" for kw in calls[6:])
    # Her geçerli aday mevcut Critic kapısından geçer; onaysız aday seçilmez.
    assert all(c.get("critic") for c in result["candidates"] if c.get("writer_result") == "received")
    assert result["selected"]["approved"] is True
    assert all(kw.get("mevcut_script") is None for kw in calls)


def test_report_and_qa_distinguish_fallback_from_normal_approval():
    from telegram.telegram_pipeline_worker import _candidate_selection_lines, _qa_final_label
    result = _recovered_result()
    summary = {k: v for k, v in result.items() if k != "selected"}
    summary["winner_id"] = result["selected"]["id"]
    report = {"duo_script": {"selection": summary}, "qa_pass": True,
              "qa_result": {"narration_quality_status": "fallback_selected"}}
    assert "uyarılı" in _qa_final_label(report)
    lines = "\n".join(_candidate_selection_lines(report))
    assert "fallback_selected" in lines and "kalite eşiği geçilmedi" in lines
    assert "critic_false_rejection" in lines


def test_fallback_qa_rejection_does_not_create_new_writer_budget():
    result = _recovered_result()
    after = selection.select_remaining(Router(), result, {}, {}, lambda *_: None, "Görüntü uyumsuz")
    assert after["status"] == "qa_rejected_no_alternative"
    assert after["selected"] is None
    assert after["metrics"]["writer_calls"] == {"DUO": 6, "SOLO": 6}

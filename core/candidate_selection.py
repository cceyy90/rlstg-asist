"""Bounded two-format script selection, before any TTS is requested.

The existing writer, normalization and DUO rhythm gate remain the authorities.
Calls are deliberately serial: SmartRouter shares clients, cooldowns and wait
budgets across threads and does not provide a global request semaphore.
"""
import hashlib
import json
import re
import time

from core.prompts import durumu_metne_donustur, girdi_birlestir
from core.schema_validation import validate_structured_output

DUO_DIMENSIONS = ("hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff", "visual_match", "fact_fidelity")
SOLO_DIMENSIONS = ("hook", "visual_match", "curiosity", "clarity", "fluency", "payoff", "fact_fidelity")


def _critic_schema(names):
    dimension = {
        "type": "object", "properties": {
            "score": {"type": "integer", "minimum": 1, "maximum": 10},
            "reason": {"type": "string", "minLength": 1},
        }, "required": ["score", "reason"],
    }
    return {
        "type": "object", "properties": {
            "score": {"type": "integer", "minimum": 1, "maximum": 10},
            "dimensions": {"type": "object", "properties": {n: dimension for n in names}, "required": list(names)},
            "approved": {"type": "boolean"},
            "safety": {"type": "string", "enum": ["SAFE", "UNSAFE", "UNKNOWN"]},
            "safety_reason": {"type": "string", "minLength": 1},
            "feedback": {"type": "string"},
        }, "required": ["score", "dimensions", "approved", "safety", "safety_reason", "feedback"],
    }


DUO_CANDIDATE_CRITIC_SCHEMA = _critic_schema(DUO_DIMENSIONS)
SOLO_CANDIDATE_CRITIC_SCHEMA = _critic_schema(SOLO_DIMENSIONS)
SELECTOR_SCHEMA = {
    "type": "object", "properties": {
        "winner_id": {"type": "string", "minLength": 1},
        "reason": {"type": "string", "minLength": 1},
        "weakness": {"type": "string"},
        "other_candidates": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"}, "reason": {"type": "string", "minLength": 1},
        }, "required": ["id", "reason"]}},
    }, "required": ["winner_id", "reason", "weakness", "other_candidates"],
}


def _critic(router, candidate, video, fact, hook, log):
    duo = candidate["mode"] == "DUO"
    names = DUO_DIMENSIONS if duo else SOLO_DIMENSIONS
    schema = DUO_CANDIDATE_CRITIC_SCHEMA if duo else SOLO_CANDIDATE_CRITIC_SCHEMA
    instructions = (
        "Sen tarafsız ve titiz bir Reels editörüsün. Şablon değil, videoya uygun gerçek "
        "izlenebilirliği değerlendir. Her boyutu 1-10 puanla ve somut gerekçesini yaz. "
        "Görselde olmayan olay veya doğrulanmamış teknik iddia, Fact Lock ihlali, "
        "uydurma, ciddi tutarsızlık veya olayla bağın kopması varsa safety UNSAFE; "
        "doğrulayamıyorsan UNKNOWN; yalnız doğruladıysan SAFE. "
        "approved yalnız genel skor >=7, her boyut >=6 ve safety SAFE ise true. "
        "Hook, merak gelişimi, görsel uyum, bilginin sırası, kapanış, doğal seslendirme "
        "ve gereksiz tekrarı içerikle değerlendir. Şaşırtıcı ama cevabı olmayan soru uydurma. "
        "Tek bir hikâye veya final formülü zorunlu değildir.\n"
        + ("DUO: Gerçek karşılıklılık, doğal tepki ve ritmi değerlendir; sırayla monolog okuma "
           "diyalog değildir. Önceki söz silinince cevap değişmeden duruyorsa karşılıklılık en fazla 5. "
           "Açılışın somut merakı geliştirilmeden konu başka yere kayarsa curiosity_arc 6'nın altında; "
           "final açılış vaadini karşılamıyorsa payoff 6'nın altında. Son soru tek başına payoff değildir. "
           "Tek cümleli mekanik salınımı, gerçek kısa tepki veya doğal kısa videodan ayır. "
           "Kaynağı olmayan teknik nedenleri gerçek sayma. Yapay atışma veya sabit tur düzeni isteme."
           if duo else
           "SOLO: tek anlatıcının açıklığını, doğal merakını ve dinlenebilirliğini değerlendir. "
           "İkinci konuşmacı, karşılıklı konuşma veya atışma ölçütü uygulama.")
    )
    content = girdi_birlestir(
        durumu_metne_donustur("VIDEO", video), durumu_metne_donustur("FACT LOCK", fact),
        durumu_metne_donustur("HOOK", hook), durumu_metne_donustur("SCRIPT", candidate["script"]),
    )
    state, model = router.metin_uret(content, instructions, schema, log, arama_kullan=False)
    validate_structured_output(state, schema, "Aday Critic")
    if not all(str(state["dimensions"][n]["reason"]).strip() for n in names) or not str(state["safety_reason"]).strip():
        raise ValueError("Boş Critic gerekçesi")
    score = state["score"]
    if type(score) is not int or any(type(state["dimensions"][n]["score"]) is not int for n in names):
        raise ValueError("Geçersiz Critic puanı")
    passed = score >= 7 and all(state["dimensions"][n]["score"] >= 6 for n in names) and state["safety"] == "SAFE"
    # A false approval can be an additional legitimate rejection. A false
    # positive is never promoted by the model's scalar score.
    state["approved"] = bool(state["approved"] and passed)
    state["status"] = "approved" if state["approved"] else "rejected"
    state["evaluations"] = 1
    state["model"] = model
    return state


def _selector(router, finalists, video, fact, log, metrics, qa_feedback=""):
    content = girdi_birlestir(
        durumu_metne_donustur("VIDEO", video), durumu_metne_donustur("FACT LOCK", fact),
        durumu_metne_donustur("FINAL QA ÖNCEKİ ADAY GERİ BİLDİRİMİ", qa_feedback),
        durumu_metne_donustur("FİNALİST ADAYLAR", [
            {"id": c["id"], "format": c["mode"], "script": c["script"], "critic": c["critic"]}
            for c in finalists
        ]),
    )
    prompt = (
        "Adayları tam metinleriyle karşılaştıran tarafsız Reels editörüsün. DUO veya SOLO'yu "
        "kayırma; Critic puanlarını farklı formatlar arasında doğrudan karşılaştırma. "
        "Videoyu anlatma, hook, doğal merak gelişimi, görsel uyum, akıcılık, tekrarsızlık, "
        "seslendirilebilirlik, tatmin edici sonuç ve Fact Lock sadakatini birlikte değerlendir. "
        "En iyi adayın ID'sini, somut seçilme nedenini, zayıf yönünü ve diğer HER adayın "
        "neden geride kaldığını döndür; yeni aday veya bilgi uydurma."
    )
    ids = {c["id"] for c in finalists}
    for attempt in range(2):
        metrics["selector_calls"] += 1
        if attempt:
            metrics["selector_retries"] += 1
        try:
            result, model = router.metin_uret(content, prompt, SELECTOR_SCHEMA, log, arama_kullan=False)
            validate_structured_output(result, SELECTOR_SCHEMA, "Final Selector")
            others = result["other_candidates"]
            if (result["winner_id"] not in ids or not result["reason"].strip()
                    or {x["id"] for x in others} != ids - {result["winner_id"]}
                    or len(others) != len(ids) - 1
                    or any(not x["reason"].strip() for x in others)):
                raise ValueError("Final selector adayları doğrulanamadı")
            return {**result, "model": model, "source": "ai"}
        except Exception as exc:
            log(f"⚠️ Son seçici doğrulanamadı ({type(exc).__name__}); {'tekrar deneniyor' if not attempt else 'deterministik yedek kullanılıyor'}.")
    # Compare common gate outcomes, not raw DUO versus SOLO scores. Within
    # each format use the critic's own score to produce an ordinal percentile.
    # Remaining ties use a stable, format-neutral digest. This is a fallback,
    # not a claim that the winner is objectively the best script.
    def common_passes(c):
        dims = c["critic"]["dimensions"]
        return sum(dims[n]["score"] >= 6 for n in ("hook", "visual_match", "payoff", "fact_fidelity"))
    def order_key(c):
        same_format = [x for x in finalists if x["format"] == c["format"]]
        scores = [x["critic"]["score"] for x in same_format]
        ordinal = sum(score < c["critic"]["score"] for score in scores) / max(1, len(scores) - 1)
        digest = hashlib.sha256(json.dumps(c["script"], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        return (-common_passes(c), -ordinal, digest)
    winner = min(finalists, key=order_key)
    return {"winner_id": winner["id"], "reason": "Son seçici kullanılamadı; ortak kapılar ve format içi sıralamayla deterministik yedek.",
            "weakness": "Karşılaştırmalı AI değerlendirmesi alınamadı.", "source": "deterministic_fallback",
            "other_candidates": [{"id": c["id"], "reason": "Kararlı yedek sıralamada seçilmedi."}
                                 for c in finalists if c["id"] != winner["id"]]}


def select_candidates(router, video, fact, editorial, hook, detective, duration, solo_mode, log,
                      production_notes="", qa_feedback=""):
    """Return selection and diagnostics. Never synthesize speech here."""
    # Local import avoids an agentic -> selector -> agentic import cycle.
    from core import agentic as a
    started = time.monotonic()
    target, minimum, maximum, _, _ = a._reels_kelime_ayarlarini_hazirla(duration, a.KELIME_HIZI_ORANI)
    metrics = {"writer_calls": {"DUO": 0, "SOLO": 0}, "critic_calls": {"DUO": 0, "SOLO": 0},
               "selector_calls": 0, "selector_retries": 0, "critic_retries": 0, "second_round_writer_calls": 0,
               "api_retries": None, "tokens": None}
    # Router logs each visible key/model attempt. SDK-internal retries are not
    # exposed by the SDK and remain explicitly unknown, never guessed.
    original_log = log
    attempts = {}
    def tracked_log(message):
        match = re.search(r"API #(\d+) deneme START", str(message))
        if match:
            request = match.group(1)
            attempts[request] = attempts.get(request, 0) + 1
        original_log(message)
    log = tracked_log
    metrics["sdk_internal_retries"] = None
    candidates = []
    modes = (("DUO", "DUO"), ("SOLO", solo_mode))
    for round_number in (1, 2):
        for label, mode in modes:
            previous = [c for c in candidates if c["format"] == label]
            if round_number == 2 and any(c.get("approved") for c in previous):
                continue
            # Shared diagnosis is based on verified rejection reasons only; no previous
            # script text or individual candidate revisions are passed to the writer.
            reasons = []
            if round_number == 2:
                for c in previous:
                    if c.get("rejection_reason") == "rhythm_gate_failed":
                        reasons.append("Doğal düşünce blokları ve mekanik olmayan ritim kur.")
                    crit = c.get("critic") or {}
                    if crit.get("status") == "rejected":
                        reasons.extend(f"{n}: {d['reason']}" for n, d in crit.get("dimensions", {}).items() if d.get("score", 10) < 6)
                        if crit.get("safety") != "SAFE":
                            reasons.append("Yalnız video ve Fact Lock ile desteklenen bilgileri kullan.")
            diagnosis = "; ".join(dict.fromkeys(reasons))[:1200]
            for number in range(1, 4):
                c = {"id": f"{label}-{round_number}-{number}", "format": label, "mode": mode,
                     "round": round_number, "approved": False, "rejection_reason": "", "critic": None}
                candidates.append(c)
                metrics["writer_calls"][label] += 1
                if round_number == 2:
                    metrics["second_round_writer_calls"] += 1
                try:
                    script, model = a._script_writer_calistir(
                        router, hook, detective, fact, editorial, video, duration, log,
                        feedback=diagnosis, hedef_kelime_bilgisi=f"Hedef {target} kelime. Kesin aralık {minimum}-{maximum} kelime.",
                        mod=mode, qa_geri_bildirimi=qa_feedback, hedef_kelime=target,
                        segment_butcesi=a._segment_butcesi_olustur(target, minimum, maximum, mode),
                        production_notes=production_notes, independent_candidate=True,
                    )
                    validate_structured_output(script, a.SCRIPT_WRITER_SCHEMA, "Writer")
                    script = a._scripti_tts_icin_hazirla(a._kapanis_sorusunu_ayristir(script, log), fact, log, mode)
                    if not script.get("segments"):
                        raise ValueError("Boş senaryo")
                    c.update(script=script, writer_model=model)
                except Exception as exc:
                    c.update(rejection_reason="writer_unverified", error_type=type(exc).__name__)
                    continue
                words = a._kelime_sayisi(a._senaryo_metni(script))
                c["word_count"] = words
                if (words < minimum or words > maximum) and abs(words - target) / float(target or 1) > a.VOICE_WORD_TOLERANCE_RATIO:
                    c["rejection_reason"] = "word_count_outside_tolerance"
                    continue
                if mode == "DUO":
                    rhythm = a._duo_ritim_kontrolu(script)
                    c["rhythm_check"] = rhythm
                    if not rhythm["passed"]:
                        c["rejection_reason"] = "rhythm_gate_failed"
                        continue
                    if {str(s.get("speaker", "")).lower() for s in script["segments"]} != {"female", "male"}:
                        c["rejection_reason"] = "duo_speakers_invalid"
                        continue
                critic = None
                for attempt in range(2):
                    metrics["critic_calls"][label] += 1
                    if attempt:
                        metrics["critic_retries"] += 1
                    try:
                        critic = _critic(router, c, video, fact, hook, log)
                        break
                    except Exception as exc:
                        c.update(rejection_reason="critic_unverified", error_type=type(exc).__name__)
                if critic is None:
                    continue
                c["critic"] = critic
                c["approved"] = critic["approved"]
                c["rejection_reason"] = "" if c["approved"] else (
                    "unsafe" if critic["safety"] == "UNSAFE" else
                    "safety_unverified" if critic["safety"] == "UNKNOWN" else "quality_rejected")
    finalists = [c for c in candidates if c["approved"]]
    safe_rejected = [c for c in candidates if c.get("critic") and c["critic"].get("safety") == "SAFE"]
    if finalists:
        decision = _selector(router, finalists, video, fact, log, metrics)
        selected = next(c for c in finalists if c["id"] == decision["winner_id"])
        status = "approved"
    elif safe_rejected:
        decision = _selector(router, safe_rejected, video, fact, log, metrics)
        selected = next(c for c in safe_rejected if c["id"] == decision["winner_id"])
        status = "fallback_selected"
    else:
        selected = None
        decision = {"source": "none", "reason": "Güvenliği doğrulanmış aday yok."}
        status = "no_safe_candidate"
    metrics["api_retries"] = sum(max(0, count - 1) for count in attempts.values())
    metrics["duration_seconds"] = round(time.monotonic() - started, 3)
    return {"status": status, "selected": selected, "decision": decision, "candidates": candidates, "metrics": metrics}


def select_remaining(router, previous, video, fact, log, qa_feedback):
    """After final QA rejects a winner, try a different already-approved finalist.

    No new Writer candidates are created: the two rounds are a per-video budget,
    not a per-QA-pass budget. Final QA must assess the replacement independently.
    """
    old_id = (previous.get("selected") or {}).get("id")
    finalists = [c for c in previous.get("candidates", []) if c.get("approved") and c.get("id") != old_id]
    metrics = dict(previous.get("metrics") or {})
    if not finalists:
        return {**previous, "status": "qa_rejected_no_alternative", "selected": None,
                "decision": {"source": "none", "reason": "Final QA reddi sonrası başka onaylı aday yok."},
                "metrics": metrics}
    decision = _selector(router, finalists, video, fact, log, metrics, qa_feedback=qa_feedback)
    return {**previous, "selected": next(c for c in finalists if c["id"] == decision["winner_id"]),
            "decision": decision, "metrics": metrics, "status": "approved"}

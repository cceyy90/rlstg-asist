"""Bounded two-format script selection, before any TTS is requested.

The existing writer, normalization and DUO rhythm gate remain the authorities.
Calls are deliberately serial: SmartRouter shares clients, cooldowns and wait
budgets across threads and does not provide a global request semaphore.
"""
import hashlib
import json
import re
import time

from core.gemini_observation import observe_agent
from core.prompts import durumu_metne_donustur, girdi_birlestir
from core.schema_validation import StructuredOutputValidationError, validate_structured_output

DUO_DIMENSIONS = ("hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff", "visual_match", "fact_fidelity")
SOLO_DIMENSIONS = ("hook", "visual_match", "curiosity", "clarity", "fluency", "payoff", "fact_fidelity")


def _fact_lock_contradiction(script, fact):
    """Veto only explicit, unqualified standalone opposite-state assertions.

    This deliberately does not infer paraphrases, tense, questions or context.
    Conflicting source assertions are ignored rather than arbitrarily choosing one.
    """
    pattern = re.compile(r"^([\wçğıöşü]+)\s+(açık|kapalı)(?:dır|dir|dur|dür)?[.!]?$", re.IGNORECASE)
    def assertion(text):
        match = pattern.fullmatch(str(text or '').strip())
        return (match.group(1).casefold(), match.group(2).casefold()) if match else None
    locked = {}
    for item in (fact.get('facts') or []) if isinstance(fact, dict) else []:
        if not isinstance(item, dict) or str(item.get('status', '')).upper() not in {'OBSERVED', 'VERIFIED'}:
            continue
        pair = assertion(item.get('fact'))
        if pair:
            locked.setdefault(pair[0], set()).add(pair[1])
    segments = list(script.get('segments') or []) if isinstance(script, dict) else []
    if isinstance(script, dict):
        segments.append({'text': script.get('yorum_tetikleyici_soru')})
    spoken = {}
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        # Keep question marks: a question is not an assertion.
        for sentence in re.findall(r'[^.!?]+[.!?]?', str(segment.get('text') or '')):
            pair = assertion(sentence)
            if pair:
                spoken.setdefault(pair[0], set()).add(pair[1])
    # Both states in the script may describe different times. Without temporal
    # information, do not convert that ambiguity into a deterministic veto.
    return any(len(states) == 1 and len(locked.get(subject, set())) == 1
               and states != locked[subject] for subject, states in spoken.items())


def _spoken_key(script):
    from core.agentic import _senaryo_metni
    return ' '.join(_senaryo_metni(script or {}).casefold().split())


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


RECOVERY_SCHEMA = {
    "type": "object", "properties": {
        "winner_id": {"type": "string"},
        "reason": {"type": "string", "minLength": 1},
        "weakness": {"type": "string"},
        "assessments": {"type": "array", "items": {
            "type": "object", "properties": {
                "id": {"type": "string"},
                "classification": {"type": "string", "enum": [
                    "writer_quality", "critic_false_rejection", "technical_rejection",
                    "fact_lock_rejection", "indeterminate"]},
                "reason": {"type": "string", "minLength": 1},
                "safety": {"type": "string", "enum": ["SAFE", "UNSAFE", "UNKNOWN"]},
                "usable": {"type": "boolean"},
            }, "required": ["id", "classification", "reason", "safety", "usable"],
        }},
    }, "required": ["winner_id", "reason", "weakness", "assessments"],
}


def _quality_only_candidate(candidate):
    """Fallback requires a real quality rejection and a verified safety gate.

    Technical/rhythm/length failures, inconsistent score-only false rejections,
    low factual/visual dimensions and UNKNOWN never become fallback consent.
    """
    if not isinstance(candidate, dict) or candidate.get("approved") is not False:
        return False
    if candidate.get("rejection_reason") != "quality_rejected" or not candidate.get("script"):
        return False
    critic = candidate.get("critic")
    if not isinstance(critic, dict) or critic.get("status") != "rejected" or critic.get("safety") != "SAFE":
        return False
    mode = candidate.get("mode")
    if mode not in ("DUO", "SOLO_FEMALE", "SOLO_MALE"):
        return False
    if mode == "DUO" and not (candidate.get("rhythm_check") or {}).get("passed"):
        return False
    names = DUO_DIMENSIONS if mode == "DUO" else SOLO_DIMENSIONS
    try:
        validate_structured_output(critic, DUO_CANDIDATE_CRITIC_SCHEMA if mode == "DUO" else SOLO_CANDIDATE_CRITIC_SCHEMA, "Fallback Critic")
        dimensions = critic["dimensions"]
        if not str(critic["safety_reason"]).strip():
            return False
        if any(not str(dimensions[name]["reason"]).strip() or type(dimensions[name]["score"]) is not int for name in names):
            return False
        if dimensions["fact_fidelity"]["score"] < 6 or dimensions["visual_match"]["score"] < 6:
            return False
        return type(critic["score"]) is int and (
            critic["score"] < 7 or any(dimensions[name]["score"] < 6 for name in names)
        )
    except (KeyError, TypeError, ValueError):
        return False


def _agent_obs(router, log, agent, call_kind, outcome, **extra):
    """Selection diagnostics only. Does not authorize TTS or add a model call."""
    try:
        observe_agent(router, log, agent, call_kind, outcome, **extra)
    except Exception:
        return


def _rejection_category(candidate):
    reason = candidate.get("rejection_reason")
    if reason in ("unsafe", "fact_lock_contradiction"):
        return "safety_or_fact_veto"
    if reason == "quality_rejected":
        return "quality_unadjudicated"
    if reason in ("rhythm_gate_failed", "word_count_outside_tolerance", "duo_speakers_invalid", "writer_unverified", "critic_unverified"):
        return "technical_rejection"
    return "indeterminate"


def _wrap_tracked_log(original_log, attempts):
    """Count visible router attempt retries while forwarding all log observer hooks."""
    class _TrackedLog:
        def __call__(self, message):
            match = re.search(r"API #(\d+) deneme START", str(message))
            if match:
                request = match.group(1)
                attempts[request] = attempts.get(request, 0) + 1
            original_log(message)

        def __getattr__(self, name):
            return getattr(original_log, name)

    return _TrackedLog()


def _wrap_without_stage(original_log, suppressed_stage):
    """Forward log calls/hooks while suppressing duplicate inner stage events."""
    class _FilteredStageLog:
        def __call__(self, message):
            return original_log(message)

        def __getattr__(self, name):
            attr = getattr(original_log, name)
            if name != "stage" or not callable(attr):
                return attr

            def _stage_proxy(stage_name, *args, **kwargs):
                if stage_name == suppressed_stage:
                    return None
                return attr(stage_name, *args, **kwargs)

            if getattr(attr, "accepts_meta", False):
                _stage_proxy.accepts_meta = True
            return _stage_proxy

    return _FilteredStageLog()


def _recover(router, candidates, video, fact, log, metrics, trigger="final_fallback"):
    """Independent second opinion; model/API failure can never authorize TTS."""
    from core import agentic as a
    readable = [c for c in candidates if c.get("script") and not c.get("approved")]
    eligible = [c for c in readable if _quality_only_candidate(c)]
    # Include rejected scripts and the initial critic in full, including hard
    # vetoes, but only eligible ids can be chosen for fallback TTS.
    content = girdi_birlestir(
        durumu_metne_donustur("FORENSIC VIDEO", video), durumu_metne_donustur("FACT LOCK", fact),
        durumu_metne_donustur("REDDEDİLEN ADAYLAR", [
            {"id": c["id"], "format": c["mode"], "script": c["script"],
             "critic": c.get("critic"), "rejection_reason": c.get("rejection_reason"),
             "rhythm_check": c.get("rhythm_check"), "fallback_eligible": c in eligible}
            for c in readable]),
    )
    prompt = (
        "Bağımsız kurtarma editörüsün: önceki Critic kararını onaylamakla görevli değilsin. "
        "Tüm metinleri video gözlemleri ve Fact Lock ile karşılaştır, ret gerekçelerini sorgula. "
        "Her aday için writer_quality, critic_false_rejection, technical_rejection, "
        "fact_lock_rejection veya indeterminate sınıfı, somut gerekçe, güvenlik ve kullanılabilirlik ver. "
        "Yanlış ret, gerçek Writer kusuru, ritim/şema ölçüm sorunu ve olgusal ihlali ayır. "
        "DUO ve SOLO ham puanlarını karşılaştırma; görsel uyum, merak, doğallık ve payoff açısından "
        "en iyi metni değerlendir. Yalnız fallback_eligible=true, safety=SAFE, usable=true olan "
        "bir adayı seç; emin değilsen winner_id boş olsun. Yeni olgu veya teknik neden uydurma."
    )
    counts = {"readable_count": len(readable), "eligible_count": len(eligible), "trigger": trigger}
    if not readable:
        a._stage(log, "recovery", "warning" if trigger == "round_one_triage" else "failed",
                 "Değerlendirilebilir aday yok", meta={**counts, "call_status": "skipped", "outcome": "not_available"})
        _agent_obs(router, log, "recovery", "skipped", "not_called", skip_reason="not_available")
        return {"winner_id": "", "source": "not_available", "reason": "Bağımsız güvenlik ve teknik koşulları sağlayan aday yok.", "assessments": [], **counts}
    ids = {c["id"] for c in readable}
    allowed_ids = {c["id"] for c in eligible}
    a._stage(log, "recovery", "running",
             f"1. tur triyaj ({len(readable)} aday)" if trigger == "round_one_triage" else f"Kurtarma ({len(eligible)}/{len(readable)} uygun)",
             meta={**counts, "call_status": "running"})
    counter_key = "triage_calls" if trigger == "round_one_triage" else "final_recovery_calls"
    for attempt in range(2):
        metrics["recovery_calls"] = metrics.get("recovery_calls", 0) + 1
        metrics[counter_key] = metrics.get(counter_key, 0) + 1
        if attempt:
            metrics["recovery_retries"] = metrics.get("recovery_retries", 0) + 1
        try:
            result, model = a._run_timed(
                log, f"Bağımsız Kurtarma ({trigger})",
                lambda: router.metin_uret(content, prompt, RECOVERY_SCHEMA, log, arama_kullan=False),
            )
            validate_structured_output(result, RECOVERY_SCHEMA, "Kurtarma değerlendirmesi")
            items = result["assessments"]
            if (len(items) != len(ids) or {x["id"] for x in items} != ids
                    or not result["reason"].strip() or any(not x["reason"].strip() for x in items)):
                raise ValueError("Eksik kurtarma değerlendirmesi")
            winner = result["winner_id"]
            if winner:
                verdict = next((x for x in items if x["id"] == winner), None)
                if (winner not in allowed_ids or not verdict or verdict["safety"] != "SAFE"
                        or verdict["usable"] is not True
                        or verdict["classification"] not in ("writer_quality", "critic_false_rejection")):
                    raise ValueError("Kurtarma adayı güvenlik koşullarını sağlamıyor")
            if trigger == "round_one_triage":
                a._stage(log, "recovery", "done", f"1. tur triyaj tamamlandı ({len(readable)} aday)",
                         meta={**counts, "call_status": "completed", "outcome": "triage_completed", "retries": attempt})
            elif winner:
                a._stage(log, "recovery", "warning", f"Güvenli fallback seçildi: {winner} ({len(eligible)}/{len(readable)} uygun)",
                         meta={**counts, "call_status": "completed", "outcome": "fallback_selected", "candidate_id": winner, "retries": attempt})
            else:
                a._stage(log, "recovery", "warning", f"Güvenli fallback adayı yok ({len(eligible)}/{len(readable)} uygun)",
                         meta={**counts, "call_status": "completed", "outcome": "no_safe_candidate", "retries": attempt})
            _agent_obs(router, log, "recovery", "called", "valid_response", attempt=attempt + 1)
            return {**result, "source": "independent_ai", "model": model, **counts}
        except Exception as exc:
            log(f"⚠️ Kurtarma değerlendirmesi doğrulanamadı ({type(exc).__name__}); "
                f"{'tekrar deneniyor' if not attempt else 'TTS izni verilmiyor'}.")
            _agent_obs(router, log, "recovery", "called", "api_error", error_type=type(exc).__name__, attempt=attempt + 1)
    # Deterministic diagnostic only: do not replace a missing independent safety
    # review with a score-based guess or send an unverified script to TTS.
    diagnostic = min(eligible, key=lambda c: hashlib.sha256(c["id"].encode()).hexdigest()) if eligible else None
    a._stage(log, "recovery", "unverified", "Bağımsız kurtarma doğrulanamadı; TTS yetkisi yok",
             meta={**counts, "call_status": "completed", "outcome": "deterministic_diagnostic", "retries": 1})
    _agent_obs(
        router, log, "recovery", "deterministic", "deterministic_fallback",
        source="deterministic_diagnostic", tts_authorized=False,
        candidate_id=diagnostic["id"] if diagnostic else None,
    )
    return {"winner_id": "", "source": "deterministic_diagnostic", "diagnostic_id": diagnostic["id"] if diagnostic else "",
            "reason": "Bağımsız kurtarma doğrulanamadı; aday yalnız teşhis amaçlıdır, TTS yetkisi yok.",
            "assessments": [], **counts}


def fallback_authorized(duo_script):
    """Validate stored recovery, both safety verdicts and exact spoken text."""
    if not isinstance(duo_script, dict):
        return False
    sel = duo_script.get("selection")
    if not isinstance(sel, dict) or sel.get("status") != "fallback_selected":
        return False
    decision = sel.get("decision") or {}
    winner_id = sel.get("winner_id")
    candidates = [c for c in sel.get("candidates", []) if isinstance(c, dict) and c.get("id") == winner_id]
    if len(candidates) != 1 or not _quality_only_candidate(candidates[0]):
        return False
    candidate = candidates[0]
    if decision.get("source") != "independent_ai" or decision.get("winner_id") != winner_id:
        return False
    try:
        validate_structured_output(decision, RECOVERY_SCHEMA, "Kayıtlı kurtarma")
    except (TypeError, ValueError):
        return False
    verdicts = [v for v in decision.get("assessments", []) if v.get("id") == winner_id]
    if (len(verdicts) != 1 or verdicts[0].get("safety") != "SAFE" or verdicts[0].get("usable") is not True
            or verdicts[0].get("classification") not in ("writer_quality", "critic_false_rejection")):
        return False
    if (duo_script.get("contract") or {}).get("mode") != candidate.get("mode"):
        return False
    from core.agentic import _senaryo_metni, replik_tts_hazirla
    script = candidate["script"]
    expected = _senaryo_metni(script)
    actual_segments = duo_script.get("segments") or []
    actual = " ".join(str(s.get("text") or "").strip() for s in actual_segments if isinstance(s, dict)).strip()
    if not expected or expected != actual or any(not isinstance(s, dict) for s in actual_segments):
        return False
    # Text equality alone misses turn changes, which could bypass DUO rhythm.
    mode = candidate["mode"]
    turns = []
    for segment in script.get("segments") or []:
        if not isinstance(segment, dict) or not str(segment.get("text") or "").strip():
            continue
        text = str(segment["text"]).strip()
        speech, _ = replik_tts_hazirla(text, segment.get("tts_tag"))
        speaker = ("female" if mode == "SOLO_FEMALE" else "male" if mode == "SOLO_MALE"
                   else str(segment.get("speaker") or "female").strip().lower())
        speaker = speaker if speaker in {"female", "male"} else "female"
        turns.append((speaker, speech or text))
    question = str(script.get("yorum_tetikleyici_soru") or "").strip()
    if question:
        speaker = ("female" if mode == "SOLO_FEMALE" else "male" if mode == "SOLO_MALE"
                   else "male" if (turns[-1][0] if turns else "female") == "female" else "female")
        speech, _ = replik_tts_hazirla(question, "[vurgulu]")
        turns.append((speaker, speech or question))
    return turns == [(s.get("speaker"), s.get("text")) for s in actual_segments]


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


def _selector(router, finalists, video, fact, log, metrics, qa_feedback="", trigger="initial"):
    from core import agentic as a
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
    evaluated_ids = [c["id"] for c in finalists]
    ids = set(evaluated_ids)
    a._stage(log, "selector", "running", f"{len(finalists)} finalist karşılaştırılıyor",
             meta={"call_status": "running", "trigger": trigger, "candidate_count": len(finalists)})
    for attempt in range(2):
        metrics["selector_calls"] = metrics.get("selector_calls", 0) + 1
        if attempt:
            metrics["selector_retries"] = metrics.get("selector_retries", 0) + 1
        try:
            result, model = a._run_timed(
                log, f"Final Seçici ({trigger})",
                lambda: router.metin_uret(content, prompt, SELECTOR_SCHEMA, log, arama_kullan=False),
            )
            validate_structured_output(result, SELECTOR_SCHEMA, "Final Selector")
            others = result["other_candidates"]
            if (result["winner_id"] not in ids or not result["reason"].strip()
                    or {x["id"] for x in others} != ids - {result["winner_id"]}
                    or len(others) != len(ids) - 1
                    or any(not x["reason"].strip() for x in others)):
                raise ValueError("Final selector adayları doğrulanamadı")
            a._stage(log, "selector", "done", f"{len(finalists)} finalistten {result['winner_id']} seçildi (AI)",
                     meta={"call_status": "completed", "outcome": "ai_selected", "source": "ai",
                           "trigger": trigger, "candidate_count": len(finalists),
                           "candidate_id": result["winner_id"], "retries": attempt})
            _agent_obs(router, log, "selector", "called", "valid_response", candidate_id=result["winner_id"], attempt=attempt + 1)
            return {**result, "model": model, "source": "ai", "trigger": trigger,
                    "candidate_count": len(finalists), "evaluated_candidate_ids": evaluated_ids}
        except Exception as exc:
            log(f"⚠️ Son seçici doğrulanamadı ({type(exc).__name__}); {'tekrar deneniyor' if not attempt else 'deterministik yedek kullanılıyor'}.")
            _agent_obs(router, log, "selector", "called", "api_error", error_type=type(exc).__name__, attempt=attempt + 1)
    # A shared text-only repetition measure is independent of format, number
    # of finalists and uncalibrated format-specific Critic scores.
    def order_key(c):
        text = _spoken_key(c['script'])
        sentences = [s.strip() for s in re.split(r'[.!?]+', text) if s.strip()]
        repetitions = len(sentences) - len(set(sentences))
        digest = hashlib.sha256(json.dumps(c['script'], sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
        return (repetitions, digest)
    # Pick one best text per format first. On equal shared quality, choose the
    # format using the video/fact context rather than running a hash lottery for
    # every finalist (which would favor the group with more entries).
    by_format = {}
    for candidate in finalists:
        by_format.setdefault(candidate["format"], []).append(candidate)
    representatives = {fmt: min(group, key=order_key) for fmt, group in by_format.items()}
    best_repetitions = min(order_key(c)[0] for c in representatives.values())
    tied_formats = sorted(fmt for fmt, c in representatives.items() if order_key(c)[0] == best_repetitions)
    context = json.dumps([video, fact], sort_keys=True, ensure_ascii=False, default=str)
    tie_index = int(hashlib.sha256(context.encode("utf-8")).hexdigest(), 16) % len(tied_formats)
    winner = representatives[tied_formats[tie_index]]
    a._stage(log, "selector", "warning", f"AI seçici doğrulanamadı; yedek seçim: {winner['id']}",
             meta={"call_status": "completed", "outcome": "deterministic_fallback",
                   "source": "deterministic_fallback", "trigger": trigger,
                   "candidate_count": len(finalists), "candidate_id": winner["id"], "retries": 1})
    _agent_obs(
        router, log, "selector", "deterministic", "deterministic_fallback",
        source="deterministic_fallback", candidate_id=winner["id"],
    )
    return {"winner_id": winner["id"], "reason": "Son seçici kullanılamadı; ortak tekrar ölçümü ve kararlı eşitlik bozmayla deterministik yedek.",
            "weakness": "Karşılaştırmalı AI değerlendirmesi alınamadı.", "source": "deterministic_fallback",
            "trigger": trigger, "candidate_count": len(finalists), "evaluated_candidate_ids": evaluated_ids,
            "other_candidates": [{"id": c["id"], "reason": "Kararlı yedek sıralamada seçilmedi."}
                                 for c in finalists if c["id"] != winner["id"]]}


def select_candidates(router, video, fact, editorial, hook, detective, duration, solo_mode, log,
                      production_notes="", qa_feedback=""):
    """Return selection and diagnostics. Never synthesize speech here."""
    # Local import avoids an agentic -> selector -> agentic import cycle.
    from core import agentic as a
    started = time.perf_counter()
    target, minimum, maximum, _, _ = a._reels_kelime_ayarlarini_hazirla(duration, a.KELIME_HIZI_ORANI)
    metrics = {"writer_calls": {"DUO": 0, "SOLO": 0}, "critic_calls": {"DUO": 0, "SOLO": 0},
               "selector_calls": 0, "selector_retries": 0, "critic_retries": 0, "second_round_writer_calls": 0,
               "recovery_calls": 0, "recovery_retries": 0, "triage_calls": 0, "final_recovery_calls": 0,
               "api_retries": None, "tokens": None}
    # Router logs each visible key/model attempt. SDK-internal retries are not
    # exposed by the SDK and remain explicitly unknown, never guessed.
    attempts = {}
    log = _wrap_tracked_log(log, attempts)
    writer_log = _wrap_without_stage(log, "writer")
    metrics["sdk_internal_retries"] = None
    candidates = []
    modes = (("DUO", "DUO"), ("SOLO", solo_mode))
    for round_number in (1, 2):
        # When neither format has a normal finalist, independently distinguish
        # false Critic rejections from Writer defects before forming feedback.
        # This is diagnostic only: it never promotes a first-round candidate.
        if round_number == 2 and not any(c.get("approved") for c in candidates):
            triage = _recover(router, candidates, video, fact, log, metrics, trigger="round_one_triage")
            for verdict in triage.get("assessments", []):
                candidate = next((c for c in candidates if c["id"] == verdict["id"]), None)
                if candidate is not None:
                    candidate["round_one_assessment"] = verdict
        for label, mode in modes:
            previous = [c for c in candidates if c["format"] == label]
            if round_number == 2 and any(c.get("approved") for c in previous):
                continue
            # Shared diagnosis is based on verified rejection reasons only; no previous
            # script text or individual candidate revisions are passed to the writer.
            reasons = []
            if round_number == 2:
                rhythm_failures = [c.get("rhythm_check") or {} for c in previous
                                   if c.get("rejection_reason") == "rhythm_gate_failed"]
                if rhythm_failures:
                    def signature(r):
                        return (r.get("reason"), r.get("turn_count"), round(float(r.get("single_sentence_ratio") or 0), 2))
                    last = rhythm_failures[-1]
                    repeats = sum(signature(r) == signature(last) for r in rhythm_failures[:-1])
                    reasons.append(a._duo_ritim_geri_bildirimi(last, hedef_kelime=target, tekrar_sayisi=repeats))
                # word_count_outside_tolerance: ilk tur adaylarının GERÇEK kelime
                # sayıları ve hesaplanmış hedef aralık tek kısa geri bildirimde
                # taşınır. Aday metinleri birbirine karıştırılmaz; tur başına aday
                # ve API çağrısı bütçesi değişmez.
                word_failures = [c for c in previous
                                 if c.get("rejection_reason") == "word_count_outside_tolerance"]
                if word_failures:
                    sayimlar = ", ".join(f"{c['id']}={c['word_count']}" for c in previous
                                         if isinstance(c.get("word_count"), int))
                    if sayimlar:
                        reasons.append(f"1. tur kelime sayıları: {sayimlar}; hedef {target}, "
                                       f"kabul aralığı {minimum}-{maximum} kelime.")
                    for c in word_failures:
                        words = c.get("word_count")
                        if not isinstance(words, int):
                            continue
                        if words > maximum:
                            reasons.append(
                                f"{c['id']} {words} kelime yazdı (üst sınır {maximum}): metni {target} kelime "
                                "hedefine KISALT; gereksiz açıklama, aynı fikrin tekrarı ve uzun diyalog "
                                "turlarını çıkar; DUO düşünce bloklarını ve karşılıklılığı bozma.")
                        elif words < minimum:
                            reasons.append(
                                f"{c['id']} {words} kelime yazdı (alt sınır {minimum}): metni {target} kelime "
                                "hedefine KONTROLLÜ GENİŞLET; Fact Lock'tan yeni somut ayrıntı ekle, "
                                "aynı fikri tekrarlama ve dolgu yapma.")
                for c in previous:
                    crit = c.get("critic") or {}
                    classification = (c.get("round_one_assessment") or {}).get("classification")
                    if classification == "writer_quality":
                        reasons.append((c["round_one_assessment"].get("reason") or "")[:300])
                    if crit.get("status") == "rejected" and classification != "critic_false_rejection":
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
                segment_budget = a._segment_butcesi_olustur(target, minimum, maximum, mode)
                cand_meta = {"candidate_id": c["id"], "round": round_number, "mode": mode}
                a._stage(log, "writer", "running", f"Aday {c['id']}",
                         meta={"call_status": "running", **cand_meta})
                writer_call_started = time.perf_counter()
                try:
                    script, model = a._script_writer_calistir(
                        router, hook, detective, fact, editorial, video, duration, writer_log,
                        feedback=diagnosis, hedef_kelime_bilgisi=f"Hedef {target} kelime. Kesin aralık {minimum}-{maximum} kelime.",
                        mod=mode, qa_geri_bildirimi=qa_feedback, hedef_kelime=target,
                        segment_butcesi=segment_budget,
                        production_notes=production_notes, independent_candidate=True,
                    )
                except Exception as exc:
                    writer_call_seconds = round(max(0.0, time.perf_counter() - writer_call_started), 6)
                    c["writer_call_seconds"] = writer_call_seconds
                    c["writer_validation_seconds"] = None
                    wres = "schema_error" if isinstance(exc, StructuredOutputValidationError) else "api_error"
                    c.update(rejection_reason="writer_unverified", writer_result=wres, error_type=type(exc).__name__)
                    a._stage(log, "writer", "failed" if wres == "api_error" else "warning",
                             f"Aday {c['id']}: {wres}",
                             meta={"call_status": "failed" if wres == "api_error" else "completed",
                                   "outcome": wres, "error_type": type(exc).__name__,
                                   "call_seconds": writer_call_seconds, **cand_meta})
                    _agent_obs(router, log, "critic", "skipped", "not_called", candidate_id=c["id"], skip_reason="writer_unverified")
                    continue
                writer_call_seconds = round(max(0.0, time.perf_counter() - writer_call_started), 6)
                c["writer_call_seconds"] = writer_call_seconds
                a._stage(log, "writer", "done", f"Aday {c['id']}: model çağrısı tamamlandı",
                         meta={"call_status": "completed", "call_seconds": writer_call_seconds, **cand_meta})
                validation_started = time.perf_counter()

                def _finish_validation(status, detail, **extra):
                    val_sec = round(max(0.0, time.perf_counter() - validation_started), 6)
                    c["writer_validation_seconds"] = val_sec
                    a._stage(log, "writer", status, detail,
                             meta={"call_status": "completed", "call_seconds": writer_call_seconds,
                                   "validation_seconds": val_sec, **cand_meta, **extra})

                try:
                    validate_structured_output(script, a.SCRIPT_WRITER_SCHEMA, "Writer")
                    script = a._scripti_tts_icin_hazirla(a._kapanis_sorusunu_ayristir(script, log), fact, log, mode)
                    if not script.get("segments"):
                        raise ValueError("Boş senaryo")
                    c.update(script=script, writer_model=model, writer_result="received")
                except Exception as exc:
                    if isinstance(exc, StructuredOutputValidationError):
                        wres = "schema_error"
                    elif "Boş senaryo" in str(exc):
                        wres = "empty_response"
                    else:
                        wres = "validation_error"
                    c.update(rejection_reason="writer_unverified", writer_result=wres, error_type=type(exc).__name__)
                    _finish_validation("warning", f"Aday {c['id']}: {wres}",
                                       outcome=wres, error_type=type(exc).__name__)
                    _agent_obs(router, log, "critic", "skipped", "not_called", candidate_id=c["id"], skip_reason="writer_unverified")
                    continue
                words = a._kelime_sayisi(a._senaryo_metni(script))
                c["word_count"] = words
                if (words < minimum or words > maximum) and abs(words - target) / float(target or 1) > a.VOICE_WORD_TOLERANCE_RATIO:
                    c["rejection_reason"] = "word_count_outside_tolerance"
                    _finish_validation("warning", f"Aday {c['id']}: çağrı tamamlandı; kelime toleransı dışında",
                                       outcome="validation_failed", reason="word_count_outside_tolerance")
                    _agent_obs(router, log, "critic", "skipped", "not_called", candidate_id=c["id"], skip_reason="word_count_outside_tolerance")
                    continue
                if mode == "DUO":
                    rhythm = a._duo_ritim_kontrolu(script)
                    c["rhythm_check"] = rhythm
                    if not rhythm["passed"]:
                        c["rejection_reason"] = "rhythm_gate_failed"
                        _finish_validation("warning", f"Aday {c['id']}: çağrı tamamlandı; ritim kapısı reddi",
                                           outcome="validation_failed", reason="rhythm_gate_failed")
                        _agent_obs(router, log, "critic", "skipped", "not_called", candidate_id=c["id"], skip_reason="rhythm_gate_failed")
                        continue
                    if {str(s.get("speaker", "")).lower() for s in script["segments"]} != {"female", "male"}:
                        c["rejection_reason"] = "duo_speakers_invalid"
                        _finish_validation("warning", f"Aday {c['id']}: çağrı tamamlandı; DUO konuşmacı geçersiz",
                                           outcome="validation_failed", reason="duo_speakers_invalid")
                        _agent_obs(router, log, "critic", "skipped", "not_called", candidate_id=c["id"], skip_reason="duo_speakers_invalid")
                        continue
                _finish_validation("done", f"Aday {c['id']}: çağrı tamamlandı; doğrulandı", outcome="validated")
                critic = None
                first_critic_error = None
                c["critic_attempts"] = 0
                c["critic_retry_called"] = False
                for attempt in range(2):
                    metrics["critic_calls"][label] += 1
                    c["critic_attempts"] += 1
                    if attempt:
                        metrics["critic_retries"] += 1
                        c["critic_retry_called"] = True
                    try:
                        a._stage(log, "critic", "running", f"Aday {c['id']}",
                                 meta={"call_status": "running", **cand_meta})
                        critic = a._run_timed(
                            log, f"Aday Critic ({c['id']})",
                            lambda: _critic(router, c, video, fact, hook, log),
                        )
                        if first_critic_error:
                            c["critic_first_error"] = first_critic_error
                        c.pop("error_type", None)
                        c.pop("critic_error_reason", None)
                        _agent_obs(router, log, "critic", "called", "valid_response", candidate_id=c["id"], attempt=c["critic_attempts"])
                        break
                    except Exception as exc:
                        reason = a._critic_hata_nedeni(exc)
                        if not first_critic_error:
                            first_critic_error = f"{reason}:{type(exc).__name__}"
                        c.update(rejection_reason="critic_unverified", critic_error_reason=reason, error_type=type(exc).__name__)
                        a._stage(log, "critic", "failed" if reason == "api_error" else "unverified",
                                 f"Aday {c['id']}: doğrulanamadı ({reason})",
                                 meta={"call_status": "failed" if reason == "api_error" else "completed",
                                       "outcome": reason, "error_type": type(exc).__name__, **cand_meta})
                        _agent_obs(
                            router, log, "critic", "called", reason, candidate_id=c["id"],
                            error_type=type(exc).__name__, attempt=c["critic_attempts"],
                        )
                if critic is None:
                    continue
                c["critic"] = critic
                if _fact_lock_contradiction(script, fact):
                    c.update(approved=False, rejection_reason="fact_lock_contradiction")
                    a._stage(log, "critic", "done", f"Aday {c['id']}: Fact Lock çelişkisi (red)",
                             meta={"call_status": "completed", "outcome": "fact_lock_contradiction", **cand_meta})
                    continue
                c["approved"] = critic["approved"]
                c["rejection_reason"] = "" if c["approved"] else (
                    "unsafe" if critic["safety"] == "UNSAFE" else
                    "safety_unverified" if critic["safety"] == "UNKNOWN" else "quality_rejected")
                if c["approved"]:
                    a._stage(log, "critic", "done", f"Aday {c['id']}: onaylandı (skor {critic.get('score', '?')})",
                             meta={"call_status": "completed", "outcome": "approved", **cand_meta})
                elif c["rejection_reason"] == "safety_unverified":
                    a._stage(log, "critic", "unverified", f"Aday {c['id']}: güvenlik doğrulanamadı (red)",
                             meta={"call_status": "completed", "outcome": "safety_unverified", **cand_meta})
                else:
                    a._stage(log, "critic", "done",
                             f"Aday {c['id']}: reddedildi ({c['rejection_reason']}, skor {critic.get('score', '?')})",
                             meta={"call_status": "completed", "outcome": c["rejection_reason"], **cand_meta})

    total_candidates = len(candidates)
    writer_api_failed = sum(1 for c in candidates if c.get("writer_result") == "api_error")
    writer_validated = sum(1 for c in candidates if c.get("writer_result") == "received"
                           and c.get("rejection_reason") not in {"word_count_outside_tolerance", "rhythm_gate_failed", "duo_speakers_invalid"})
    writer_rejected = total_candidates - writer_api_failed - writer_validated
    writer_call_samples = [c["writer_call_seconds"] for c in candidates if isinstance(c.get("writer_call_seconds"), (int, float))]
    writer_val_samples = [c["writer_validation_seconds"] for c in candidates if isinstance(c.get("writer_validation_seconds"), (int, float))]
    metrics["writer_call_seconds"] = round(sum(writer_call_samples), 6) if writer_call_samples else None
    metrics["writer_validation_seconds"] = round(sum(writer_val_samples), 6) if writer_val_samples else None
    if total_candidates:
        writer_status = (
            "failed" if writer_api_failed == total_candidates
            else "warning" if (writer_api_failed > 0 or writer_validated == 0)
            else "done"
        )
        writer_summary_meta = {
            "outcome": "summary",
            "candidate_count": total_candidates,
            "eligible_count": writer_validated,
        }
        if metrics["writer_call_seconds"] is not None:
            writer_summary_meta["call_seconds"] = metrics["writer_call_seconds"]
        if metrics["writer_validation_seconds"] is not None:
            writer_summary_meta["validation_seconds"] = metrics["writer_validation_seconds"]
        a._stage(log, "writer", writer_status,
                 f"{total_candidates - writer_api_failed}/{total_candidates} çağrı tamamlandı; "
                 f"{writer_validated} doğrulandı, {writer_rejected} teknik red",
                 meta=writer_summary_meta)
    critic_attempted = [c for c in candidates if c.get("critic_attempts")]
    critic_evaluated = [c for c in critic_attempted if isinstance(c.get("critic"), dict)]
    critic_approved = sum(1 for c in critic_evaluated if c.get("approved"))
    critic_unverified = len(critic_attempted) - len(critic_evaluated)
    critic_api_failed = sum(1 for c in critic_attempted if c.get("critic") is None and c.get("critic_error_reason") == "api_error")
    if not critic_attempted:
        a._stage(log, "critic", "skipped", "Geçerli aday olmadığı için çağrılmadı",
                 meta={"call_status": "skipped", "outcome": "not_run", "candidate_count": 0})
    else:
        critic_parts = [f"{len(critic_evaluated)} değerlendirildi ({critic_approved} onay, {len(critic_evaluated) - critic_approved} red)"]
        if critic_unverified:
            critic_parts.append(f"{critic_unverified} doğrulanamadı")
        critic_summary_status = (
            "done" if (critic_approved > 0 and critic_unverified == 0)
            else "warning" if len(critic_evaluated) > 0
            else "failed" if critic_api_failed == len(critic_attempted)
            else "unverified"
        )
        a._stage(log, "critic", critic_summary_status, ", ".join(critic_parts),
                 meta={"outcome": "summary", "candidate_count": len(critic_attempted), "eligible_count": critic_approved})

    finalists = [c for c in candidates if c["approved"]]
    for candidate in candidates:
        if not candidate.get("approved"):
            candidate["rejection_category"] = _rejection_category(candidate)
    if finalists:
        decision = _selector(router, finalists, video, fact, log, metrics, trigger="initial")
        selected = next(c for c in finalists if c["id"] == decision["winner_id"])
        status = "approved"
    else:
        decision = _recover(router, candidates, video, fact, log, metrics, trigger="final_fallback")
        for verdict in decision.get("assessments", []):
            candidate = next((c for c in candidates if c["id"] == verdict["id"]), None)
            if candidate is not None:
                candidate["recovery_assessment"] = verdict
        selected = next((c for c in candidates if c["id"] == decision.get("winner_id")), None)
        status = "fallback_selected" if selected is not None else "no_safe_candidate"
    metrics["api_retries"] = sum(max(0, count - 1) for count in attempts.values())
    metrics["duration_seconds"] = round(time.perf_counter() - started, 3)
    return {"status": status, "selected": selected, "decision": decision, "candidates": candidates, "metrics": metrics}


def select_remaining(router, previous, video, fact, log, qa_feedback):
    """After final QA rejects a winner, try a different already-approved finalist.

    No new Writer candidates are created: the two rounds are a per-video budget,
    not a per-QA-pass budget. Final QA must assess the replacement independently.
    """
    from core import agentic as a
    started = time.perf_counter()
    attempts = {}
    log = _wrap_tracked_log(log, attempts)
    old = previous.get("selected") or {}
    old_id = old.get("id")
    rejected_ids = set(previous.get("qa_rejected_ids") or []) | ({old_id} if old_id else set())
    rejected_hashes = set(previous.get("qa_rejected_hashes") or [])
    def text_hash(script):
        return hashlib.sha256(_spoken_key(script).encode("utf-8")).hexdigest()
    if _spoken_key(old.get("script")):
        rejected_hashes.add(text_hash(old.get("script")))
    decision_history = list(previous.get("decision_history") or [])
    if isinstance(previous.get("decision"), dict):
        decision_history.append(dict(previous["decision"]))
    previous = {**previous, "qa_rejected_ids": sorted(rejected_ids),
                "qa_rejected_hashes": sorted(rejected_hashes), "decision_history": decision_history}
    finalists = [c for c in previous.get("candidates", []) if c.get("approved")
                 and c.get("id") not in rejected_ids and text_hash(c.get("script")) not in rejected_hashes]
    metrics = dict(previous.get("metrics") or {})
    metrics["reselection_calls"] = int(metrics.get("reselection_calls") or 0) + 1

    def _finish_metrics():
        elapsed = round(time.perf_counter() - started, 3)
        metrics["reselection_duration_seconds"] = round(float(metrics.get("reselection_duration_seconds") or 0.0) + elapsed, 3)
        if isinstance(metrics.get("duration_seconds"), (int, float)):
            metrics["duration_seconds"] = round(float(metrics["duration_seconds"]) + elapsed, 3)
        new_retries = sum(max(0, count - 1) for count in attempts.values())
        if isinstance(metrics.get("api_retries"), int):
            metrics["api_retries"] += new_retries
        elif attempts:
            metrics["api_retries"] = new_retries

    if not finalists:
        a._stage(log, "selector", "failed", "QA reddi sonrası alternatif finalist yok",
                 meta={"call_status": "skipped", "trigger": "qa_reselection",
                       "outcome": "no_alternative", "candidate_count": 0})
        _finish_metrics()
        return {**previous, "status": "qa_rejected_no_alternative", "selected": None,
                "decision": {"source": "none", "trigger": "qa_reselection", "candidate_count": 0,
                             "reason": "Final QA reddi sonrası başka onaylı aday yok."},
                "metrics": metrics}
    decision = _selector(router, finalists, video, fact, log, metrics, qa_feedback=qa_feedback, trigger="qa_reselection")
    _finish_metrics()
    return {**previous, "selected": next(c for c in finalists if c["id"] == decision["winner_id"]),
            "decision": decision, "metrics": metrics, "status": "approved"}

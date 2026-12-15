"""Best-effort runtime diagnostics; no model calls or media transformation."""
import math
import os
import sys
import wave
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter


_ACTIVE_TTS = ContextVar("production_tts_measurement", default=None)
_LAST_SILENCE = ContextVar("production_wav_silence", default=None)
_FORMATS = {"DUO", "SOLO_FEMALE", "SOLO_MALE"}
_USAGE_NUMBERS = (
    "prompt_token_count", "candidates_token_count", "total_token_count", "cached_content_token_count",
    "thoughts_token_count", "tool_use_prompt_token_count",
)
_USAGE_DETAILS = ("prompt_tokens_details", "candidates_tokens_details", "cache_tokens_details", "tool_use_prompt_tokens_details")


def _get(value, name):
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _seconds(value):
    try:
        value = float(value)
        return round(value, 6) if math.isfinite(value) and value >= 0 else None
    except (TypeError, ValueError):
        return None


def _elapsed(started):
    return _seconds(perf_counter() - started)


def _add_elapsed(record, key, started):
    elapsed = _elapsed(started)
    if elapsed is not None:
        record[key] = round((record.get(key) or 0) + elapsed, 6)


def _model_key(info):
    if not isinstance(info, str) or not info.strip():
        return None, None, None
    info = info.strip()
    key, separator, model = info.partition("+")
    return (info, key or None, model or None) if separator else (info, None, info)


def _set_model(record, info, source):
    label, key, model = _model_key(info)
    if label:
        record.update(model_key=label, key_label=key, model=model, model_key_source=source)


def _usage_field(value, name):
    item = _get(value, name)
    if item is None:
        parts = name.split("_")
        item = _get(value, parts[0] + "".join(part.title() for part in parts[1:]))
    return item


def _usage(value):
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        value = value.model_dump(exclude_none=True)
    result = {}
    for name in _USAGE_NUMBERS:
        item = _usage_field(value, name)
        if isinstance(item, int) and not isinstance(item, bool) and item >= 0:
            result[name] = item
    for name in _USAGE_DETAILS:
        items = _usage_field(value, name)
        if not isinstance(items, (list, tuple)):
            continue
        details = []
        for item in items:
            modality = _get(item, "modality")
            modality = getattr(modality, "value", modality)
            count = _usage_field(item, "token_count")
            if isinstance(modality, str) and isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                details.append({"modality": modality, "token_count": count})
        if details:
            result[name] = details
    traffic = _get(value, "traffic_type")
    traffic = getattr(traffic, "value", traffic)
    if isinstance(traffic, str):
        result["traffic_type"] = traffic
    return result or None


def response_usage(response):
    try:
        if isinstance(response, dict):
            return _usage(response.get("usage_metadata") or response.get("usageMetadata"))
        return _usage(getattr(response, "usage_metadata", None))
    except Exception:
        return None


def usage_snapshot(router):
    try:
        getter = getattr(router, "usage_snapshot", None)
        return getter() if callable(getter) else None
    except Exception:
        return None


def record_router_usage(router, request_id, attempt, key, model, profile, response):
    usage = response_usage(response)
    if usage is None:
        return
    try:
        lock = getattr(router, "_usage_lock", None)
        if lock is None:
            import threading
            lock = router.__dict__.setdefault("_usage_lock", threading.Lock())
        with lock:
            records = getattr(router, "_usage_records", None)
            if records is None:
                records = router._usage_records = []
            entry = {"request_id": request_id, "router_attempt": attempt, "profile": profile,
                     "model": model, "key_label": key, "usage": usage}
            if not any(item.get("request_id") == request_id and item.get("router_attempt") == attempt for item in records):
                records.append(entry)
    except Exception:
        return


def router_usage_snapshot(router):
    lock = getattr(router, "_usage_lock", None)
    if lock is None:
        records = list(getattr(router, "_usage_records", []) or [])
    else:
        with lock:
            records = list(getattr(router, "_usage_records", []) or [])
    if not records:
        return empty_usage()
    return {"status": "partial", "records": records, "sdk_internal_retries": None}


def empty_usage():
    return {"status": "unknown", "records": [], "sdk_internal_retries": None}


def empty_tts():
    return {
        "status": "not_started", "agentic_invocation": None, "format": None,
        "segment_count": None, "tts_part_count": None, "model_key": None, "model": None,
        "key_label": None, "model_key_source": None, "route": None,
        "api_seconds": None, "wav_preparation_seconds": None, "elapsed_seconds": None,
        "wav_duration_seconds": None, "error_type": None, "wav_validation": None,
        "fallback": {"attempted": None, "status": "unknown", "model_key": None,
                     "model": None, "key_label": None, "error_type": None},
        "router_visible_attempts": [], "previous_attempts": [], "sdk_internal_retries": None,
        "attempt_scope": "router-visible generate_content invocations; SDK-internal retries unknown",
        "api_seconds_scope": "router wall time including attempts/waits; excludes WAV/atempo",
        "wav_preparation_scope": "WAV write/PCM wrapping and existing atempo; excludes API",
    }


def tts_measurement(format_name, segments, invocation):
    from core.tts_delivery import dusunce_bloklarini_birlestir, segment_konusma

    record = empty_tts()
    record.update(agentic_invocation=invocation, format=format_name)
    valid = [s for s in (segments if isinstance(segments, (list, tuple)) else []) if isinstance(s, dict) and segment_konusma(s)[0]]
    record["segment_count"] = len(valid)
    if format_name == "DUO":
        valid = [s for s in valid if str(s.get("speaker") or "").strip().lower() in {"female", "male"}]
        record["tts_part_count"] = len(dusunce_bloklarini_birlestir(valid))
    elif format_name in _FORMATS:
        record["tts_part_count"] = 1 if valid else 0
    return record


@contextmanager
def tts_invocation(record):
    token = _ACTIVE_TTS.set(record)
    started = perf_counter()
    try:
        yield record
    except Exception as exc:
        record.update(status="failed", error_type=type(exc).__name__)
        raise
    finally:
        record["elapsed_seconds"] = _elapsed(started)
        _ACTIVE_TTS.reset(token)


@contextmanager
def tts_api_phase(route):
    record = _ACTIVE_TTS.get()
    if record is None:
        yield
        return
    record["route"] = route
    if route == "legacy_fallback":
        record["fallback"].update(attempted=True, status="attempted")
    elif route == "modern":
        record["fallback"].update(attempted=False, status="not_attempted")
    elif route == "legacy_direct":
        record["fallback"].update(attempted=False, status="not_applicable")
    started = perf_counter()
    try:
        yield
    except Exception as exc:
        if route == "legacy_fallback":
            record["fallback"].update(status="failed", error_type=type(exc).__name__)
        elif route == "modern":
            record["modern_error_type"] = type(exc).__name__
        raise
    finally:
        _add_elapsed(record, "api_seconds", started)


def tts_response(info, response, route):
    record = _ACTIVE_TTS.get()
    if record is None:
        return
    _set_model(record, info, "response")
    if route == "legacy_fallback":
        label, key, model = _model_key(info)
        record["fallback"].update(model_key=label, key_label=key, model=model)
    usage = response_usage(response)
    if usage is not None:
        record["usage"] = usage


@contextmanager
def tts_wav_phase():
    record = _ACTIVE_TTS.get()
    if record is None:
        yield
        return
    started = perf_counter()
    try:
        yield
    except Exception as exc:
        record["error_type"] = type(exc).__name__
        raise
    finally:
        _add_elapsed(record, "wav_preparation_seconds", started)


def tts_wav_result(ok):
    record = _ACTIVE_TTS.get()
    if record is not None and record["fallback"]["attempted"]:
        record["fallback"]["status"] = "succeeded" if ok else "failed"


def tts_failure(exc):
    record = _ACTIVE_TTS.get()
    if record is not None:
        record["error_type"] = type(exc).__name__
        if record["fallback"]["attempted"] and record["fallback"]["status"] != "succeeded":
            record["fallback"].update(status="failed", error_type=type(exc).__name__)


def tts_result(record, ok, info):
    record["status"] = "succeeded" if ok else "failed"
    if info and not record.get("model_key"):
        _set_model(record, info, "caller")
    if not ok and record["fallback"]["attempted"] and record["fallback"]["status"] != "succeeded":
        record["fallback"]["status"] = "failed"


def tts_router_attempt(request_id, attempt, key, model, round_no):
    record = _ACTIVE_TTS.get()
    if record is None:
        return
    record["router_visible_attempts"].append({
        "request_id": request_id, "router_attempt": attempt, "round": round_no, "key_label": key, "model": model,
        "route": record.get("route"), "status": "started", "elapsed_seconds": None, "error_type": None,
    })
    if record.get("model_key_source") != "response":
        _set_model(record, f"{key}+{model}", "attempt")
    if record["route"] == "modern":
        record["modern_model_key"] = f"{key}+{model}"
    if record["route"] == "legacy_fallback":
        record["fallback"].update(model_key=f"{key}+{model}", key_label=key, model=model)


def tts_router_result(request_id, attempt, elapsed, exc=None):
    record = _ACTIVE_TTS.get()
    if record is None:
        return
    for item in reversed(record["router_visible_attempts"]):
        if item["request_id"] == request_id and item["router_attempt"] == attempt:
            item.update(status="exception" if exc is not None else "response", elapsed_seconds=_seconds(elapsed),
                        error_type=type(exc).__name__ if exc is not None else None)
            break


def tts_router_usage(request_id, attempt, key, model, response):
    record = _ACTIVE_TTS.get()
    usage = response_usage(response)
    if record is None or usage is None:
        return
    for item in reversed(record["router_visible_attempts"]):
        if item["request_id"] == request_id and item["router_attempt"] == attempt:
            item["usage"] = usage
            break
    record["usage"] = usage


def wav_duration(record, seconds):
    if record is not None:
        value = _seconds(seconds)
        record["wav_duration_seconds"] = value if value else None


def _silence_summary(duration, speech, silence, source):
    duration = _seconds(duration)
    if not duration or not (speech or silence):
        return None
    from core.altyazi import SESSIZLIK_MIN

    internal = []
    if speech:
        first, last = speech[0][0], speech[-1][1]
        leading, trailing = max(0, first), max(0, duration - last)
        for start, end in silence:
            if start > first + 1e-6 and end < last - 1e-6:
                internal.append({"start_seconds": round(start, 6), "end_seconds": round(end, 6),
                                 "duration_seconds": round(end - start, 6)})
    else:
        leading = trailing = None
    internal_total = sum(item["duration_seconds"] for item in internal)
    return {
        "source": source, "status": "measured" if speech else "no_speech",
        "minimum_seconds": SESSIZLIK_MIN, "duration_seconds": duration,
        "leading_seconds": _seconds(leading), "trailing_seconds": _seconds(trailing),
        "speech_seconds": _seconds(sum(end - start for start, end in speech)),
        "internal": internal, "internal_count": len(internal),
        "internal_total_seconds": _seconds(internal_total),
        "max_internal_seconds": max((item["duration_seconds"] for item in internal), default=0.0),
        "silence_total_seconds": _seconds((leading or 0) + (trailing or 0) + internal_total) if speech else duration,
    }


def _file_stamp(path):
    try:
        stat = os.stat(path)
        return stat.st_size, stat.st_mtime_ns
    except OSError:
        return None


def remember_silence(path, duration, speech, silence):
    if path:
        result = _silence_summary(duration, speech, silence, "wav_silencedetect")
        if result is not None:
            path = os.fspath(path)
            _LAST_SILENCE.set((path, _file_stamp(path), result))


def _pcm_silence(path):
    """Read-only fallback for PCM16 WAV when subtitles did not already measure it."""
    from array import array
    from core.altyazi import SESSIZLIK_MIN

    with wave.open(path, "rb") as wav:
        rate, channels, width = wav.getframerate(), wav.getnchannels(), wav.getsampwidth()
        if not rate or channels < 1 or width != 2 or wav.getcomptype() != "NONE":
            return None
        duration = wav.getnframes() / float(rate)
        if duration <= 0:
            return None
        window = max(1, round(rate * 0.01))
        rms, peak = [], 0
        while data := wav.readframes(window):
            samples = array("h")
            samples.frombytes(data)
            if sys.byteorder != "little":
                samples.byteswap()
            if not samples:
                continue
            peak = max(peak, max(abs(sample) for sample in samples))
            channel_rms = []
            for channel in range(channels):
                values = samples[channel::channels]
                if values:
                    channel_rms.append(math.sqrt(sum(sample * sample for sample in values) / len(values)))
            rms.append(max(channel_rms, default=0.0))
    threshold = max(-55.0, min(-30.0, (20.0 * math.log10(peak / 32768.0) if peak else -91.0) - 34.0))
    threshold_amplitude = 32768.0 * 10.0 ** (threshold / 20.0)
    silence, speech = [], []
    start = None
    for index, value in enumerate(rms):
        position = index * window / rate
        if value <= threshold_amplitude:
            if start is None:
                start = position
        elif start is not None:
            if position - start + 1e-6 >= SESSIZLIK_MIN:
                silence.append((start, position))
            start = None
    if start is not None and duration - start + 1e-6 >= SESSIZLIK_MIN:
        silence.append((start, duration))
    cursor = 0.0
    for start, end in silence:
        if start - cursor > 0.02:
            speech.append((cursor, start))
        cursor = max(cursor, end)
    if duration - cursor > 0.02:
        speech.append((cursor, duration))
    if not speech and not silence:
        return None
    return _silence_summary(duration, speech, silence, "wav_pcm")


def wav_silence(path, duration=None):
    try:
        if not path or not os.path.isfile(path):
            return None
        path = os.fspath(path)
    except (OSError, TypeError, ValueError):
        return None
    cached = _LAST_SILENCE.get()
    stamp = _file_stamp(path)
    if cached and cached[0] == path and cached[1] == stamp:
        return cached[2]
    try:
        result = _pcm_silence(path)
        if result is not None:
            _LAST_SILENCE.set((path, stamp, result))
        return result
    except (OSError, ValueError, TypeError, EOFError, wave.Error):
        return None


def _score(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def _index(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def editorial_trace(editorial_state):
    """Summarize the model's selection without changing it or exposing all candidates."""
    state = editorial_state if isinstance(editorial_state, dict) else {}
    prior = state.get("_runtime_priority_audit") if isinstance(state.get("_runtime_priority_audit"), dict) else {}
    options = state.get("story_options") if isinstance(state.get("story_options"), list) else []
    scored, invalid_scores, invalid_candidates = [], [], []
    for index, option in enumerate(options):
        if not isinstance(option, dict):
            invalid_candidates.append(index)
            continue
        score = _score(option.get("toplam_oncelik"))
        if score is None or not 0 <= score <= 10:
            invalid_scores.append(index)
        if score is not None:
            scored.append((score, index, option))
    raw_index = state.get("selected_story_index", prior.get("selected_index"))
    selected_index = _index(raw_index)
    selected = options[selected_index] if selected_index is not None and 0 <= selected_index < len(options) and isinstance(options[selected_index], dict) else {}
    invalid_index = selected_index is None or not (0 <= selected_index < len(options)) or not selected
    selected_score = _score(selected.get("toplam_oncelik")) if selected else None
    highest_score = max((item[0] for item in scored), default=None)
    tied = [index for score, index, _ in scored if highest_score is not None and score == highest_score]
    top = next((item for item in scored if item[0] == highest_score), None)
    top_index = top[1] if top else None
    top_option = top[2] if top else {}
    raw_rationale = state.get("selection_rationale")
    rationale = (raw_rationale.strip() or None) if isinstance(raw_rationale, str) else None
    diagnostics = []
    raw_options = "story_options" in state
    if not options and (raw_options or not prior):
        diagnostics.append("missing_candidates")
    elif options and len(options) - len(invalid_candidates) < 3:
        diagnostics.append("few_candidates")
    if invalid_candidates:
        diagnostics.append("invalid_candidate")
    if invalid_scores:
        diagnostics.append("invalid_score")
    if selected_index in invalid_scores:
        diagnostics.append("invalid_selected_score")
    if not scored and (raw_options or not prior or prior.get("status") == "no_scored_options"):
        diagnostics.append("no_scored_options")
    if invalid_index and (raw_options or not prior):
        diagnostics.append("invalid_index")
    if not rationale and ("selection_rationale" in state or not prior):
        diagnostics.append("empty_rationale")
    if len(tied) > 1:
        diagnostics.append("tied_highest")
    if not scored:
        status = "no_scored_options"
    elif invalid_index or selected_index != top_index:
        status = "review"
    else:
        status = "aligned"
    if not options and prior and "story_options" not in state:
        # Older/mocked documents may only carry the existing audit.
        top_index = prior.get("top_index", top_index)
        top_option = {"isim": prior.get("top_name"), "kategori": prior.get("top_category")}
        highest_score = _score(prior.get("top_score", prior.get("highest_score")))
        selected_score = _score(prior.get("selected_score"))
        if not selected:
            selected = {"isim": prior.get("selected_name"), "kategori": prior.get("selected_category")}
        if not rationale:
            rationale = str(prior.get("selection_rationale") or "").strip() or None
        if isinstance(prior.get("diagnostics"), list):
            diagnostics = list(prior["diagnostics"])
        if isinstance(prior.get("tied_highest_indices"), list):
            tied = list(prior["tied_highest_indices"])
        status = prior.get("status") or status
    selected_category = str(selected.get("kategori") or state.get("selected_story_category") or "").strip() or None
    selected_name = str(selected.get("isim") or state.get("selected_story_name") or "").strip() or None
    if selected_score is None:
        selected_score = _score(state.get("selected_story_score"))
    gap = round(highest_score - selected_score, 2) if highest_score is not None and selected_score is not None else None
    if gap is None and prior and "story_options" not in state:
        gap = _score(prior.get("score_gap"))
    highest_valid = max((score for score, _, _ in scored if 0 <= score <= 10), default=None)
    if not options and prior and "story_options" not in state:
        highest_valid = _score(prior.get("highest_valid_score"))
        if highest_valid is None and highest_score is not None and 0 <= highest_score <= 10:
            highest_valid = highest_score
    return {
        "status": status, "selected_index": selected_index,
        "selected_name": selected_name,
        "selected_category": selected_category,
        "selected_score": selected_score, "selection_rationale": rationale,
        "highest_score": highest_score, "score_gap": gap,
        "highest_valid_score": highest_valid,
        "top_index": top_index, "top_name": str(top_option.get("isim") or "").strip() or None,
        "top_category": str(top_option.get("kategori") or "").strip() or None,
        "top_score": highest_score, "tied_highest_indices": tied,
        "diagnostics": diagnostics,
        "repetition_risk_basis": "model_estimate; no publication history supplied",
        "diagnostic_details": {
            "candidate_count": len(options) if "story_options" in state else None,
            "valid_candidate_count": len(options) - len(invalid_candidates) if "story_options" in state else None,
            "scored_candidate_count": len(scored) if "story_options" in state else None,
            "invalid_candidate_indices": invalid_candidates if "story_options" in state else None,
            "invalid_score_indices": invalid_scores if "story_options" in state else None,
            "invalid_index": invalid_index if "story_options" in state else None,
            "empty_rationale": not bool(rationale) if "selection_rationale" in state else None,
            "tied_highest": len(tied) > 1 if "story_options" in state else None,
        },
    }


def attach_tts_history(script, history):
    if not history:
        return script
    result = dict(script) if isinstance(script, dict) else {}
    result["tts_measurements"] = list(history)
    if "tts_selected_index" not in result:
        result["tts_selected_index"] = None
    return result


def _known_format(value):
    value = str(value or "").strip().upper()
    return value if value in _FORMATS else None


def _public_tts(record):
    defaults = empty_tts()
    public = {**defaults, **{k: v for k, v in record.items() if k not in {"usage", "previous_attempts"}}}
    fallback = record.get("fallback") if isinstance(record.get("fallback"), dict) else {}
    public["fallback"] = {**defaults["fallback"], **fallback}
    attempts = record.get("router_visible_attempts")
    public["router_visible_attempts"] = [
        {k: v for k, v in item.items() if k != "usage"}
        for item in (attempts if isinstance(attempts, (list, tuple)) else []) if isinstance(item, dict)
    ]
    return public


def _tts_usage(history):
    records = []
    for record in history:
        raw_attempts = record.get("router_visible_attempts")
        attempts = [item for item in (raw_attempts if isinstance(raw_attempts, (list, tuple)) else [])
                    if isinstance(item, dict) and item.get("usage")]
        for item in attempts:
            records.append({"request_id": item.get("request_id"), "router_attempt": item.get("router_attempt"),
                            "profile": "tts", "model": item.get("model"), "key_label": item.get("key_label"),
                            "agentic_invocation": record.get("agentic_invocation"), "usage": item["usage"]})
        if record.get("usage") and not any(item.get("usage") == record["usage"] and item.get("model") == record.get("model") for item in attempts):
            records.append({"profile": "tts", "model": record.get("model"), "key_label": record.get("key_label"),
                            "agentic_invocation": record.get("agentic_invocation"), "usage": record["usage"]})
    if not records:
        return empty_usage()
    return {"status": "partial", "records": records, "sdk_internal_retries": None}


def _merge_usage(router_usage, tts_usage):
    if not isinstance(router_usage, dict) or not router_usage.get("records"):
        return tts_usage
    records = list(router_usage["records"])
    for item in tts_usage.get("records", []):
        if any((item.get("request_id") is not None and item.get("request_id") == old.get("request_id")
                and item.get("router_attempt") == old.get("router_attempt"))
               or (item.get("profile") == old.get("profile") and item.get("model") == old.get("model")
                   and item.get("key_label") == old.get("key_label") and item.get("usage") == old.get("usage"))
               for old in records):
            continue
        records.append(item)
    return {**router_usage, "records": records}


def production_metrics(duo_script=None, duo_plan=None, voice_mode=None, wav_path=None, timing=None, usage=None,
                       tts_model=None, tts_success=None):
    script = duo_script if isinstance(duo_script, dict) else {}
    plan = duo_plan if isinstance(duo_plan, dict) else {}
    contract = script.get("contract") if isinstance(script.get("contract"), dict) else {}
    selected = _known_format(contract.get("mode")) or _known_format(plan.get("mode")) or _known_format(voice_mode)
    raw_history = script.get("tts_measurements")
    history = [item for item in (raw_history if isinstance(raw_history, (list, tuple)) else []) if isinstance(item, dict)]
    selection = script.get("selection") if isinstance(script.get("selection"), dict) else {}
    selection_metrics = selection.get("metrics") if isinstance(selection.get("metrics"), dict) else {}
    legacy_metrics = script.get("production_metrics") if isinstance(script.get("production_metrics"), dict) else {}
    counters = {**legacy_metrics, **selection_metrics}
    if history:
        counters["tts_attempts"] = len(history)
    selected_index = script.get("tts_selected_index")
    matched_index = next((i for i in reversed(range(len(history))) if history[i].get("model_key") == tts_model and history[i].get("status") == "succeeded"), None) if tts_model and history else None
    if isinstance(selected_index, int) and not isinstance(selected_index, bool) and 0 <= selected_index < len(history):
        current_index = selected_index
        resolved_selected_index = selected_index
    elif matched_index is not None:
        current_index = resolved_selected_index = matched_index
    else:
        current_index = len(history) - 1
        resolved_selected_index = None
    latest = history[current_index] if current_index >= 0 else empty_tts()
    selected = selected or _known_format(latest.get("format"))
    tts = _public_tts(latest)
    tts["selected_index"] = resolved_selected_index
    tts["selection_status"] = "selected" if resolved_selected_index is not None else "not_selected" if history and "tts_selected_index" in script and selected_index is None else "unknown" if history else "not_started"
    tts["previous_attempts"] = [_public_tts(item) for item in history[:current_index]] if current_index >= 0 else []
    tts["subsequent_attempts"] = [_public_tts(item) for item in history[current_index + 1:]] if current_index >= 0 else []
    raw_segments = script.get("segments")
    segments = [s for s in (raw_segments if isinstance(raw_segments, list) else []) if isinstance(s, dict) and str(s.get("text") or "").strip()]
    if not history:
        if selected:
            inferred = tts_measurement(selected, segments, None)
            tts.update(format=selected, segment_count=inferred["segment_count"] if isinstance(raw_segments, list) else None,
                       tts_part_count=inferred["tts_part_count"] if isinstance(raw_segments, list) else None)
        if tts_model:
            _set_model(tts, tts_model, "caller")
        tts["status"] = "succeeded" if tts_success is True else "failed" if tts_success is False and (tts_model or script.get("quality_failure")) else "not_started" if script.get("status") == "quality_failed" else "unknown"
    timing = timing if isinstance(timing, dict) else {"production_seconds": None, "wall_time_seconds": None, "pipeline_seconds": None, "stages": []}
    usage = _merge_usage(usage, _tts_usage(history))
    return {
        "timing": timing, "selected_format": selected,
        "segment_count": len(segments) if isinstance(raw_segments, list) else latest.get("segment_count"),
        "segment_count_scope": "spoken script segments including the closing question when present",
        "segment_timestamps": None, "segment_timestamps_scope": "not measured; subtitle allocation is not ASR",
        "tts": tts, "tts_selected_index": resolved_selected_index,
        "wav_silence": wav_silence(wav_path, latest.get("wav_duration_seconds")), "usage": usage,
        "cost": {"status": "unknown", "amount": None, "currency": None,
                 "reason": "No verified model pricing supplied; SDK-internal retries and token coverage may be unknown."},
        "logical_counters": counters, "selection_status": selection.get("status"),
        "counter_scope": "Existing selection counters are logical invocations; router-visible attempts exclude SDK-internal retries.",
    }

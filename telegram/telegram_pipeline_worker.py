import json
import mimetypes
import os
import re
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

# Add repository root to search path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

from core.config import SES_HIZ_CARPANI, TON_DENGELI, TON_EGLENCE, TON_BILGI, TON_TEKNIK, TELEGRAM_VIDEO_MAX_MB, TELEGRAM_INPUT_WARN_MB
from core.agentic import _selection_duo_candidate_diagnostics
from core.pipeline import CAPTION_AZAM_KARAKTER, MAX_QA_REGEN, SOCIAL_QA_EXTRA_REGEN, pipeline_calistir, metin_pipeline_calistir
from core.router import INLINE_VIDEO_MAKS_MB, SmartRouter
from core.media import video_suresini_al, dosya_boyutu_mb, telegram_limitine_sigdir
from core.prompts import kullanici_notu_temizle
from core.production_metrics import diagnostic, editorial_trace, production_metrics, usage_snapshot
from core.dikey import analiz_kopyasi_olustur
from core.social_fallbacks import looks_like_artifact, text as _text


def _token():
    return os.environ["TELEGRAM_BOT_TOKEN"]


_TOKEN_RE = re.compile(r"bot(\d+):[A-Za-z0-9_\-]{15,}")


def _scrub(metin) -> str:
    """Log, rapor ve tanı metinlerinden bot token'ını maskeleyerek çıkarır.

    requests'in HTTPError metni "… for url: https://api.telegram.org/bot<TOKEN>/…"
    biçimindedir; bu metin loga, hata listesine ve Telegram raporuna aksın token
    ele geçirilmiş olur. Tüm kullanıcıya/loga giden metinler bu yardımcıdan geçer.
    """
    ham = str(metin or "")
    try:
        token = _token()
    except Exception:
        token = ""
    if token:
        ham = ham.replace(token, "bot***")
    return _TOKEN_RE.sub(r"bot\1:***", ham)


def _telegram_api_hatasi(r, eylem: str) -> RuntimeError:
    """URL/token içermeyen güvenli bir API hata mesajı üretir."""
    try:
        aciklama = str((r.json() or {}).get("description") or "")
    except Exception:
        aciklama = ""
    return RuntimeError(f"Telegram {eylem} başarısız: HTTP {r.status_code} {aciklama[:200]}".strip())


def _chat_id():
    return os.environ["TELEGRAM_CHAT_ID"]


def _telegram_update_id(value=None):
    raw = os.environ.get("TELEGRAM_UPDATE_ID", "") if value is None else value
    update_id = str(raw or "").strip()
    return update_id if update_id.isdigit() and len(update_id) <= 32 else ""


def _base():
    return f"https://api.telegram.org/bot{_token()}"


PIPELINE_STEPS = [
    "🎥 Forensic video analizi", "🔎 Research / Fact Lock", "🧠 Editorial Brain",
    "🎙️ Agentic üretim döngüsü + gerçek voice mode", "📝 Caption + Hashtag", "🧵 Threads", "🔍 QA + kontrollü regeneration",
    "🎧 TTS + gerçek süre doğrulaması", "🎬 Kapak + FFmpeg video render",
]
TEXT_PIPELINE_STEPS = [
    "📝 Metin girdisi", "🔎 Research / Fact Lock", "🧠 Editorial Brain",
    "🎙️ Agentic üretim döngüsü + gerçek voice mode", "📝 Caption + Hashtag", "🧵 Threads", "🔍 QA + kontrollü regeneration",
    "🎧 TTS + gerçek süre doğrulaması",
]
TON_MAP = {"eglence": TON_EGLENCE, "dengeli": TON_DENGELI, "bilgi": TON_BILGI, "teknik": TON_TEKNIK}
TON_LABELS = {"eglence": "🎭 Eğlence Ağırlıklı", "dengeli": "⚖️ Dengeli", "bilgi": "🧠 Bilgi Ağırlıklı", "teknik": "📊 Teknik / Detaylı"}
TELEGRAM_TEXT_LIMIT = 4096
TELEGRAM_VIDEO_CAPTION_LIMIT = 1024


_STAGE_SYMBOLS = {
    "not_started": "⚪ Başlamadı",
    "pending": "⏳ Bekliyor",
    "running": "🔄 Çalışıyor",
    "done": "✅ Tamamlandı",
    "warning": "⚠️ Uyarıyla tamamlandı",
    "skipped": "⏭️ Atlandı",
    "unverified": "❓ Doğrulanamadı",
    "failed": "❌ Başarısız",
}
_STEP_STATUS_ICONS = {
    "not_started": "⚪",
    "running": "🔄",
    "done": "🟢",
    "warning": "⚠️",
    "skipped": "⏭️",
    "unverified": "❓",
    "failed": "🔴",
}
# (key, label, parent_step_index_or_None, optional, parallel, modes)
_STAGE_SPECS = (
    ("analysis_copy", "Gemini analiz kopyası", None, True, False, ("video",)),
    ("forensic", "Forensic video analizi", 0, False, False, ("video",)),
    ("text_input", "Metin girdisi", 0, False, False, ("text",)),
    ("research", "Research / Fact Lock", 1, False, False, ("video", "text")),
    ("editorial", "Editorial Brain", 2, False, False, ("video", "text")),
    ("candidates", "Aday üretimi ve seçimi", 3, True, False, ("video",)),
    ("writer", "Writer", 3, False, False, ("video", "text")),
    ("critic", "Critic", 3, False, False, ("video", "text")),
    ("selector", "Final seçici", 3, True, False, ("video",)),
    ("recovery", "Bağımsız kurtarma", 3, True, False, ("video",)),
    ("caption", "Caption üretimi", 4, False, True, ("video", "text")),
    ("threads", "Threads metni üretimi", 5, False, True, ("video", "text")),
    ("qa", "Final QA", 6, False, False, ("video", "text")),
    ("tts", "TTS üretimi", 7, False, False, ("video", "text")),
    ("wav", "WAV süre kontrolü", 7, False, False, ("video", "text")),
    ("vertical", "Dikey kompozisyon", 8, False, False, ("video",)),
    ("cover", "Kapak seçimi ve sekansı", 8, False, False, ("video",)),
    ("subtitles", "Altyazı zamanlama ve ASS", 8, False, False, ("video",)),
    ("render", "FFmpeg video + ses render", 8, False, False, ("video",)),
    ("fallback", "Yedek render", 8, True, False, ("video",)),
    ("media", "Son medya kontrolü", 8, False, False, ("video",)),
    ("compression", "Telegram boyut kontrolü", None, False, False, ("video",)),
    ("delivery", "Telegram teslimatı", None, False, False, ("video", "text")),
)
_SAFE_META_KEYS = frozenset({
    "candidate_id", "round", "mode", "trigger", "source", "candidate_count",
    "readable_count", "eligible_count", "retries", "error_type", "reason",
    "qa_round", "fallback_kind", "call_seconds", "validation_seconds",
})
_ERROR_WORD_RE = re.compile(
    r"\b(?:error|errors|hata|hatası|hatasi|hatalar|hataları|hatalari|hatalı|hatali)\b",
    re.IGNORECASE,
)
_WARNING_WORD_RE = re.compile(
    r"\b(?:warning|warnings|uyarı|uyari|uyarılar|uyarilar)\b",
    re.IGNORECASE,
)


def _utc_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _merged_intervals_seconds(intervals):
    """Return total duration of the union of (start, end) intervals without double-counting."""
    cleaned = sorted((float(s), float(e)) for s, e in intervals if e is not None and s is not None and e >= s)
    if not cleaned:
        return 0.0
    total = 0.0
    cur_s, cur_e = cleaned[0]
    for s, e in cleaned[1:]:
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            total += cur_e - cur_s
            cur_s, cur_e = s, e
    return total + (cur_e - cur_s)


def _derive_step_state(step_idx, child_states):
    """Derive a top-level step state from its child stage (key, status) pairs."""
    by_key = {k: ("not_started" if s == "pending" else s) for k, s in child_states}
    if not by_key or all(s == "not_started" for s in by_key.values()):
        return "not_started"
    if step_idx == 8 and by_key.get("render") == "failed" and by_key.get("fallback") == "done":
        by_key["render"] = "warning"
    if step_idx == 3 and by_key.get("candidates") in {"done", "warning", "failed"}:
        cand = by_key["candidates"]
        if cand == "done" and by_key.get("selector") != "warning":
            return "done"
        if cand == "warning":
            return "warning"
        return "failed"
    states = set(by_key.values())
    for candidate in ("failed", "running", "unverified", "warning", "done", "skipped"):
        if candidate in states:
            return candidate
    return "not_started"


def _resolve_step_status(step_status, result, steps):
    """Return step icon mapping, filling missing entries from result['stage_results']."""
    resolved = dict(step_status or {})
    stages = result.get("stage_results") if isinstance(result, dict) and isinstance(result.get("stage_results"), dict) else {}
    if not stages or (steps != PIPELINE_STEPS and steps != TEXT_PIPELINE_STEPS):
        return resolved
    mode = "text" if steps == TEXT_PIPELINE_STEPS else "video"
    for idx in range(len(steps)):
        if resolved.get(idx) not in (None, "⚪"):
            continue
        children = []
        for key, _label, parent, optional, _par, modes in _STAGE_SPECS:
            if parent != idx or mode not in modes:
                continue
            info = stages.get(key)
            st = info.get("status") if isinstance(info, dict) else "not_started"
            if optional and st in {"pending", "not_started"}:
                continue
            children.append((key, st))
        if children:
            resolved[idx] = _STEP_STATUS_ICONS.get(_derive_step_state(idx, children), "⚪")
    return resolved


def _sanitize_stage_results(stages):
    """Return a scrubbed, script-free copy of stage_results for pipeline_result.json."""
    clean = {}
    for key, data in stages.items():
        if not isinstance(data, dict):
            continue
        entry = {
            "label": _scrub(data.get("label") or key),
            "parent_step": data.get("parent_step"),
            "parallel": bool(data.get("parallel")),
            "status": str(data.get("status") or "not_started"),
            "detail": _scrub(data.get("detail") or "")[:300],
            "seconds": data.get("seconds"),
            "runs": int(data.get("runs") or 0),
        }
        if data.get("call_status"):
            entry["call_status"] = str(data["call_status"])
        if data.get("outcome"):
            entry["outcome"] = str(data["outcome"])
        if isinstance(data.get("validation_seconds"), (int, float)) and not isinstance(data.get("validation_seconds"), bool):
            entry["validation_seconds"] = round(float(data["validation_seconds"]), 6)
        if isinstance(data.get("attempts"), list) and data["attempts"]:
            safe_attempts = []
            for att in data["attempts"][:64]:
                if not isinstance(att, dict):
                    continue
                item = {
                    k: (_scrub(v)[:200] if isinstance(v, str) else v)
                    for k, v in att.items()
                    if k in {"index", "status", "call_status", "outcome", "detail", "seconds"} or k in _SAFE_META_KEYS
                }
                safe_attempts.append(item)
            if safe_attempts:
                entry["attempts"] = safe_attempts
        clean[str(key)] = entry
    return clean


def _log_and_ensure(log, bucket, message):
    """Log message and append to bucket only if log did not already record it."""
    before = len(bucket)
    if callable(log):
        log(message)
    if len(bucket) == before:
        bucket.append(_scrub(message))


def _infer_no_video_reason(result):
    result = result if isinstance(result, dict) else {}
    pstate = result.get("pipeline_state") if isinstance(result.get("pipeline_state"), dict) else {}
    qa = result.get("qa_result") if isinstance(result.get("qa_result"), dict) else {}
    if pstate.get("duration_error") == "video_duration_unavailable" or qa.get("reason") == "video_duration_unavailable":
        return "video_duration_unavailable"
    if qa.get("qa_unavailable"):
        return "qa_unverified"
    if qa.get("qa_skipped"):
        return "qa_skipped"
    if result.get("qa_pass") is False:
        return "qa_failed"
    if not result.get("ses_basarili"):
        return "tts_unavailable"
    return "render_failed"


def _delivery_stage_status(delivery_status, exclude=()):
    """Aggregate Telegram delivery status across attempted assets."""
    if not isinstance(delivery_status, dict):
        return "skipped", "Teslimat kaydı yok"
    attempted = [v for k, v in delivery_status.items() if k not in exclude and v in {"delivered", "failed"}]
    if not attempted:
        return "skipped", "Gönderilecek varlık yok"
    failed = sum(1 for v in attempted if v == "failed")
    if failed == len(attempted):
        return "failed", f"Tüm teslimatlar başarısız ({failed}/{len(attempted)})"
    if failed > 0:
        return "warning", f"Kısmi teslimat ({len(attempted) - failed}/{len(attempted)} gönderildi, {failed} başarısız)"
    return "done", f"Tüm uygun varlıklar gönderildi ({len(attempted)}/{len(attempted)})"


def _timed_action(log, label, callback):
    started = time.perf_counter()
    log(f"⏱️ START | {label}")
    try:
        result = callback()
    except Exception as exc:
        elapsed = time.perf_counter() - started
        log(f"⏱️ FAIL  | {label} | {elapsed:.2f}s ({elapsed/60:.2f} dk) | {type(exc).__name__}: {str(exc)[:180]}")
        raise
    elapsed = time.perf_counter() - started
    log(f"⏱️ END   | {label} | {elapsed:.2f}s ({elapsed/60:.2f} dk)")
    return result


def _worker_stage(log, name, status, detail="", meta=None):
    callback = getattr(log, "stage", None)
    if callable(callback):
        if meta is not None and getattr(callback, "accepts_meta", False):
            diagnostic(callback, name, status, detail, meta=meta)
        else:
            diagnostic(callback, name, status, detail)


def _worker_finish_details(log):
    callback = getattr(log, "finish_details", None)
    if callable(callback):
        diagnostic(callback)


def _worker_detail_snapshot(log):
    callback = getattr(log, "detail_snapshot", None)
    snap = diagnostic(callback) if callable(callback) else None
    return snap if isinstance(snap, dict) else {}


def _worker_timing(log):
    getter = diagnostic(getattr, log, "timing_snapshot", None)
    return diagnostic(getter) if callable(getter) else None


def _mark_production_end(log):
    marker = diagnostic(getattr, log, "mark_production_end", None)
    if callable(marker):
        diagnostic(marker)


def _worker_lock_live(log):
    locker = diagnostic(getattr, log, "lock_live", None)
    if callable(locker):
        diagnostic(locker)
    else:
        flusher = diagnostic(getattr, log, "flush_progress", None)
        if callable(flusher):
            diagnostic(flusher)


def _worker_mark_finalized(log):
    marker = diagnostic(getattr, log, "mark_finalized", None)
    if callable(marker):
        diagnostic(marker)


def _worker_record_delivery(log, asset, start, end):
    rec = diagnostic(getattr, log, "record_delivery", None)
    if callable(rec):
        diagnostic(rec, asset, start, end)


def _worker_record_compression_413(log, start, end):
    rec = diagnostic(getattr, log, "record_compression_413", None)
    if callable(rec):
        diagnostic(rec, start, end)


def _worker_has_delivery_asset(log, asset):
    checker = diagnostic(getattr, log, "has_delivery_asset", None)
    return bool(diagnostic(checker, asset)) if callable(checker) else False


def _pipeline_result_document(source, tone_key, result=None, warnings=None, errors=None,
                              run_status="success", video_note="", caption=None,
                              caption_telegram=None, threads=None,
                              telegram_delivery_status=None, telegram_update_id=None, timing=None, router=None,
                              failure_reason=None):
    """Success and failure runs share one downloadable diagnostics format."""
    result = result if isinstance(result, dict) else {}
    editorial = result.get("editorial_brief") if isinstance(result.get("editorial_brief"), dict) else {}
    pipeline_state = result.get("pipeline_state") if isinstance(result.get("pipeline_state"), dict) else {}
    reels_state = pipeline_state.get("reels_state") if isinstance(pipeline_state.get("reels_state"), dict) else {}
    qa_result = result.get("qa_result") if isinstance(result.get("qa_result"), dict) else {}
    if isinstance(pipeline_state.get("editorial_state"), dict):
        editorial = {**pipeline_state["editorial_state"], **editorial}
    trace = diagnostic(editorial_trace, editorial) if editorial else None
    trace = trace if isinstance(trace, dict) else {}
    priority = diagnostic(dict, editorial.get("_runtime_priority_audit")) if isinstance(editorial.get("_runtime_priority_audit"), dict) else {}
    priority = priority if isinstance(priority, dict) else {}
    if trace:
        for key, value in trace.items():
            priority.setdefault(key, value)
    document = {
        "source": source,
        "content_tone": tone_key,
        "run_status": run_status,
        "selected_story_category": editorial.get("selected_story_category") or (trace.get("selected_category") if trace else None),
        "selected_story_index": None, "selected_index": None, "selected_story_name": None, "selected_story_score": None,
        "selected_candidate_name": None, "selected_candidate_category": None, "selected_candidate_score": None,
        "selection_rationale": None, "highest_score": None, "selection_gap": None, "audit_status": None,
        "priority_audit": priority or None,
        "editorial_selection": trace or None,
        "editorial_diagnostics": trace.get("diagnostics", []) if isinstance(trace.get("diagnostics"), list) else [],
        "turkiye_ilgi_kancasi": reels_state.get("turkiye_ilgi_kancasi"),
        "qa": qa_result,
        "qa_pass": result.get("qa_pass"),
        "reels_title": result.get("reels_baslik", ""),
        "social_asset_provenance": result.get("social_asset_provenance") or qa_result.get("social_asset_provenance", {}),
        "social_output_diagnostics": result.get("social_output_diagnostics") or qa_result.get("social_output_diagnostics", {}),
        "warnings": [_scrub(x) for x in (warnings or [])],
        "errors": [_scrub(x) for x in (errors or [])],
    }
    duo_script = result.get("duo_script") if isinstance(result.get("duo_script"), dict) else {}
    if not duo_script and isinstance(pipeline_state.get("duo_script"), dict):
        duo_script = pipeline_state["duo_script"]
    if trace:
        document.update({
            "selected_story_index": trace.get("selected_index"), "selected_index": trace.get("selected_index"),
            "selected_story_name": trace.get("selected_name"), "selected_story_score": trace.get("selected_score"),
            "selected_candidate_name": trace.get("selected_name"), "selected_candidate_category": trace.get("selected_category"),
            "selected_candidate_score": trace.get("selected_score"), "selection_rationale": trace.get("selection_rationale"),
            "highest_score": trace.get("highest_score"), "selection_gap": trace.get("score_gap"), "audit_status": trace.get("status"),
        })
    existing_metrics = result.get("production_metrics") if isinstance(result.get("production_metrics"), dict) else None
    required_metrics = {"timing", "selected_format", "segment_count", "tts", "wav_silence", "usage", "cost"}
    if existing_metrics is not None and required_metrics.issubset(existing_metrics):
        metrics = dict(existing_metrics)
        if isinstance(timing, dict):
            existing_timing = metrics.get("timing") if isinstance(metrics.get("timing"), dict) else {}
            metrics["timing"] = {**existing_timing, **timing}
        existing_usage = metrics.get("usage") if isinstance(metrics.get("usage"), dict) else {}
        if router is not None and not existing_usage.get("records"):
            router_metrics = diagnostic(usage_snapshot, router)
            if isinstance(router_metrics, dict) and router_metrics.get("records"):
                metrics["usage"] = router_metrics
    else:
        plan = result.get("duo_plan") if isinstance(result.get("duo_plan"), dict) else pipeline_state.get("duo_plan")
        metrics = diagnostic(
            production_metrics, duo_script, plan, result.get("ses_modu") or pipeline_state.get("ses_modu"),
            result.get("ses_dosyasi") or pipeline_state.get("ses_dosyasi_son"), timing,
            diagnostic(usage_snapshot, router), result.get("kullanilan_ses_modeli"), result.get("ses_basarili"),
        )
        metrics = metrics if isinstance(metrics, dict) else {}
        if existing_metrics:
            for key, value in existing_metrics.items():
                if isinstance(value, dict) and isinstance(metrics.get(key), dict):
                    metrics[key] = {**metrics[key], **value}
                else:
                    metrics[key] = value
    document["production_metrics"] = metrics
    selection = duo_script.get("selection")
    if isinstance(selection, dict):
        sel_clean = {k: v for k, v in selection.items() if k not in {"candidates", "selected"}}
        if isinstance(selection.get("selected"), dict):
            sel_clean["selected"] = {k: v for k, v in selection["selected"].items() if k != "script"}
        elif "selected" in selection:
            sel_clean["selected"] = selection["selected"]
        document["candidate_selection"] = {
            **sel_clean,
            "counter_scope": "logical agent invocations; not network/API call counts or SDK-internal retries",
            "candidates": [
                {k: v for k, v in candidate.items() if k != "script"}
                for candidate in (selection.get("candidates") or []) if isinstance(candidate, dict)
            ],
        }
    contract = duo_script.get("contract") if isinstance(duo_script.get("contract"), dict) else {}
    plan = result.get("duo_plan") if isinstance(result.get("duo_plan"), dict) else {}
    duo_mode = str(contract.get("mode") or plan.get("mode") or "").upper() == "DUO"
    raw_diag = duo_script.get("candidate_diagnostics") if isinstance(duo_script.get("candidate_diagnostics"), list) else []
    if not raw_diag and isinstance(selection, dict):
        raw_diag = _selection_duo_candidate_diagnostics(selection)
    candidate_summary = _duo_aday_ozeti(result)
    emit_duo_diag = (
        (duo_mode and bool(raw_diag or candidate_summary is not None or (duo_script.get("quality_failure") and not isinstance(selection, dict))))
        or (duo_script.get("status") == "quality_failed" and bool(raw_diag))
    )
    if emit_duo_diag:
        document["duo_quality_diagnostics"] = {
            "counter_scope": "logical agent invocations; not network/API call counts or SDK-internal retries",
            "candidates": raw_diag,
            "candidate_summary": candidate_summary,
            "final_critic": duo_script.get("critic", {}),
            "quality_failure": duo_script.get("quality_failure", {}),
        }
    stage_results = result.get("stage_results") if isinstance(result.get("stage_results"), dict) else None
    if stage_results:
        document["stage_results"] = _sanitize_stage_results(stage_results)
    if failure_reason:
        document["failure_reason"] = str(failure_reason)
    if source == "text":
        document.update({
            "caption": caption if caption is not None else result.get("reels_aciklamasi", ""),
            "title_options": result.get("kapak_basliklari", []),
            "threads": threads if threads is not None else result.get("threads_aciklamasi", ""),
            "voiceover": result.get("seslendirme_metni", ""),
            "voice_mode": result.get("ses_modu"),
            "voice": result.get("ses_modu_sesi") or result.get("kullanilan_ses_modeli"),
            "tts_wave_ready": bool(result.get("ses_basarili") and result.get("ses_dosyasi") and os.path.isfile(result.get("ses_dosyasi"))),
        })
    else:
        final_video = str(result.get("final_video") or "")
        document.update({
            "final_video": Path(final_video).name if final_video else "",
            "video_note": video_note,
            "seslendirme": result.get("seslendirme_metni", ""),
            "caption": caption if caption is not None else result.get("reels_aciklamasi", ""),
            "caption_telegram": caption_telegram or "",
            "title_options": result.get("kapak_basliklari", []),
            "threads": threads if threads is not None else result.get("threads_aciklamasi", ""),
            "qa_regeneration_rounds": result.get("qa_regeneration_rounds", 0),
            "voice_mode": result.get("ses_modu"),
            "voice": result.get("ses_modu_sesi"),
            "input_media": result.get("input_media", {}),
            "output_media": result.get("output_media", {}),
            "kapak": result.get("kapak", {}),
        })
    if telegram_delivery_status is not None:
        document["telegram_delivery_status"] = dict(telegram_delivery_status)
    update_id = _telegram_update_id(telegram_update_id)
    if update_id:
        document["telegram_update_id"] = update_id
    return document


def _write_pipeline_result(document, log=None, path="pipeline_result.json"):
    """Best-effort atomic write; diagnostics must never mask a pipeline result."""
    destination = Path(path)
    temporary = None
    descriptor = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent or Path(".")),
        )
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = None
            json.dump(document, handle, ensure_ascii=False, indent=2, default=str)
            handle.write("\n")
        os.replace(temporary, destination)
        return True
    except Exception as exc:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        if callable(log):
            try:
                log(f"⚠️ Pipeline tanı dosyası yazılamadı: {type(exc).__name__}: {str(exc)[:160]}")
            except Exception:
                pass
        return False


def send_message(text):
    if len(text.encode("utf-16-le")) // 2 > TELEGRAM_TEXT_LIMIT:
        raise ValueError("Telegram mesajı çok uzun; parçalanmalı.")
    r = requests.post(f"{_base()}/sendMessage", data={"chat_id": _chat_id(), "text": text}, timeout=60)
    if not r.ok:
        raise _telegram_api_hatasi(r, "sendMessage")
    return r.json()


def edit_message(message_id, text):
    if len(text.encode("utf-16-le")) // 2 > TELEGRAM_TEXT_LIMIT:
        raise ValueError("Telegram mesajı çok uzun; parçalanmalı.")
    r = requests.post(f"{_base()}/editMessageText", data={"chat_id": _chat_id(), "message_id": message_id, "text": text}, timeout=60)
    if not r.ok:
        raise _telegram_api_hatasi(r, "editMessageText")


def send_video(path, caption):
    caption = str(caption or "")
    if len(caption) > TELEGRAM_VIDEO_CAPTION_LIMIT:
        raise ValueError("Video caption exceeds Telegram's limit; refusing to truncate QA-approved text.")
    with open(path, "rb") as fh:
        r = requests.post(f"{_base()}/sendVideo", data={"chat_id": _chat_id(), "caption": caption}, files={"video": (Path(path).name, fh, "video/mp4")}, timeout=300)
    if not r.ok:
        raise _telegram_api_hatasi(r, "sendVideo")


def send_document(path, caption=""):
    """Upload an arbitrary file as a document (not as assumed audio media)."""
    path = Path(path)
    mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    with path.open("rb") as handle:
        response = requests.post(
            f"{_base()}/sendDocument",
            data={"chat_id": _chat_id(), "caption": str(caption or "")[:TELEGRAM_VIDEO_CAPTION_LIMIT]},
            files={"document": (path.name, handle, mime_type)},
            timeout=300,
        )
    if not response.ok:
        raise _telegram_api_hatasi(response, "sendDocument")
    return response.json()


def video_duration(path):
    # Doğrudan ffprobe çağırmıyoruz: GitHub Actions ortamında ffprobe kurulmuyor
    # (ffmpeg yalnızca imageio-ffmpeg'den geliyor). core.media.video_suresini_al
    # ffprobe varsa onu, yoksa ffmpeg -i Duration çıktısını kullanır; böylece
    # süre her ortamda güvenle okunur. Pipeline iç düşüşüyle aynı mantık.
    try:
        sure = video_suresini_al(str(path))
        return sure if sure and sure > 0 else None
    except Exception:
        return None


def _format_title_options(titles):
    if not titles:
        return "🎯 KAPAK BAŞLIĞI ALTERNATİFLERİ\n\nBaşlık alternatifi üretilemedi."
    # [Kural: Reels Kapak Yazısı Formatı] — 5 farklı iki katmanlı alternatif:
    # Üst (2-4 kelime, TAMAMI BÜYÜK HARF) + Alt (4-7 kelime, cümle düzeni).
    lines = ["🎯 KAPAK BAŞLIĞI ALTERNATİFLERİ", ""]
    shown = 0
    for i, item in enumerate(titles, 1):
        if isinstance(item, dict):
            ust = str(item.get("ust") or item.get("ana") or item.get("kapak_ana") or "").strip()
            alt = str(item.get("alt") or "").strip()
        elif isinstance(item, str):
            ust, alt = item.strip(), ""
        else:
            continue
        if not ust and not alt:
            continue
        shown += 1
        # Üst katman TAMAMI BÜYÜK HARF, alt katman cümle düzeni olduğu için
        # "Üst:"/"Alt:" etiketine gerek yok; kullanıcıya etiketsiz sunulur.
        if ust and alt:
            lines.append(f"{shown}) {ust}")
            lines.append(alt)
        else:
            lines.append(f"{shown}) {ust or alt}")
        lines.append("")
    return "\n".join(lines).rstrip()


def _loading_text(done, current=None, warnings=0, errors=0, steps=None):
    steps = steps or PIPELINE_STEPS
    total = len(steps)
    filled = min(done, total)
    bar = "█" * filled + "░" * (total - filled)
    lines = ["⏳ REELS PIPELINE", "", f"{bar}  {done}/{total}"]
    if current:
        lines += ["", f"🔄 {current}"]
    if warnings or errors:
        lines += ["", f"⚠️ Uyarı: {warnings}   ❌ Hata: {errors}"]
    return "\n".join(lines)


def _extract_media_lines(warnings):
    return [x for x in warnings if x.startswith("📐 ") or x.startswith("🎚️ ")]


def _critic_gecerli_karar_mi(candidate):
    """Critic adaya GERÇEK bir karar (approved/rejected) verdi mi?

    `unverified`/`skipped` durumlarında değerlendirme yoktur: puan, boyutlar ve
    gerekçe üretilmemiştir. Bu ayrım raporda sayı ve metin olarak korunur.
    """
    if isinstance(candidate.get("critic_evaluated"), bool):
        return candidate["critic_evaluated"]
    critic = candidate.get("critic") if isinstance(candidate.get("critic"), dict) else {}
    return str(critic.get("status") or "").strip().lower() in {"approved", "rejected"}


def _duo_aday_ozeti(result):
    """Etiketli DUO aday sayısı (QA regeneration sayısından AYRI raporlanır).

    Kök neden (Ocak 2026): "QA regeneration: 0 / 1" satırı, üç DUO adayının
    üretildiği bir koşuda aday üretimi hiç olduğu izlenimini veriyordu. Aday
    üretimi (Writer/Critic kalite kapısı) ile QA yenileme turu farklı
    sayaçlardır; raporda ayrı gösterilir.
    """
    result = result if isinstance(result, dict) else {}
    script = result.get("duo_script") if isinstance(result.get("duo_script"), dict) else {}
    if not script:
        state = result.get("pipeline_state") if isinstance(result.get("pipeline_state"), dict) else {}
        script = state.get("duo_script") if isinstance(state.get("duo_script"), dict) else {}
    candidates = [c for c in (script.get("candidate_diagnostics") or []) if isinstance(c, dict)]
    selection = script.get("selection") if isinstance(script.get("selection"), dict) else None
    derived_from_selection = False
    if not candidates and selection is not None:
        candidates = _selection_duo_candidate_diagnostics(selection)
        derived_from_selection = bool(candidates)
    if not candidates:
        return None
    writer_only = sum(1 for c in candidates if c.get("writer_result") in {"api_error", "empty_response", "schema_error"})
    # ÇAĞRI GİRİŞİMİ ≠ GEÇERLİ DEĞERLENDİRME. `critic_called` yalnız "istek
    # atıldı" demektir; API hatası veya şema doğrulama hatasında sonuç
    # `status="unverified"` olur ve adayın puanı YOKTUR. Kök neden (Ocak 2026
    # raporu): kalitesiz reddedilen aday ile "Critic'e ulaşılamadı" adayı aynı
    # "Critic değerlendirdi" sayacında toplanıyordu.
    attempted = [c for c in candidates if c.get("critic_called")]
    evaluated = [c for c in attempted if _critic_gecerli_karar_mi(c)]
    # GERÇEK API ÇAĞRISI ≠ ATLANAN DENEME (Ocak 2026, ikinci denetim): ikinci
    # deneme aşırı yük nedeniyle atlanırsa ilk çağrı kaybolmamalı ve atlanan
    # deneme "yapılmış API çağrısı" gibi sayılmamalı.
    def _api_calls(c):
        return int(c.get("critic_api_calls", c.get("critic_attempted") or 0) or 0)

    def _skipped(c):
        return int(c.get("critic_skipped_attempts") or 0)

    # Ek deneme: ikinci API çağrısı gerçekten yapıldıysa (retry_called) sayılır.
    retried = [c for c in attempted if _api_calls(c) > 1 or c.get("critic_retry_called")]
    accepted = [c.get("candidate_id") or c.get("candidate_number") for c in candidates if c.get("decision") == "accepted"]
    # BULGU D: Writer çağrısı, GERÇEK aday sayısı ve TTS denemesi ayrı alanlardır.
    # TTS yeniden denemesi yeni aday üretmez; dış döngü bütçeyi sıfırlamaz.
    metrik = script.get("production_metrics") if isinstance(script.get("production_metrics"), dict) else {}
    writer_calls = metrik.get("writer_calls")
    if selection is not None and (writer_calls is None or writer_calls == 0):
        sel_wc = ((selection.get("metrics") or {}).get("writer_calls") or {}).get("DUO")
        if isinstance(sel_wc, int) and sel_wc > 0:
            writer_calls = sel_wc
        elif derived_from_selection:
            writer_calls = len(candidates)
    candidate_budget = metrik.get("candidate_budget")
    if candidate_budget is None and selection is not None and derived_from_selection:
        candidate_budget = 6
    tts_attempts = metrik.get("tts_attempts")
    return {
        "total": len(candidates),
        "writer_calls": int(writer_calls) if isinstance(writer_calls, int) else len(candidates),
        "candidate_budget": candidate_budget,
        "tts_attempts": int(tts_attempts) if isinstance(tts_attempts, int) else None,
        "writer_failed": writer_only,
        "critic_attempted": len(attempted),
        "critic_evaluated": len(evaluated),
        "critic_unverified": len(attempted) - len(evaluated),
        "critic_retried": len(retried),
        # Yalnız GERÇEKLEŞEN API çağrıları toplanır; atlanan deneme sayılmaz.
        "critic_calls": sum(_api_calls(c) for c in candidates),
        "critic_skipped": sum(_skipped(c) for c in candidates),
        "accepted_candidate": accepted[-1] if accepted else None,
    }


def _duo_aday_satiri(result):
    ozet = _duo_aday_ozeti(result)
    if not ozet:
        return ""
    budget = ozet.get("candidate_budget") or 3
    parcalar = [f"{ozet['total']} aday (en fazla {budget})", f"Writer çağrısı: {ozet['writer_calls']}",
                f"Critic değerlendirdi: {ozet['critic_evaluated']}"]
    if ozet.get("tts_attempts") is not None:
        # TTS tekrarı aynı onaylı metinle yapılır; yeni Writer adayı değildir.
        parcalar.insert(2, f"TTS denemesi: {ozet['tts_attempts']}")
    if ozet.get("critic_unverified"):
        # API hatası/geçersiz yanıt kalite reddi DEĞİLDİR; ayrı gösterilir.
        parcalar.append(f"Critic doğrulanamadı: {ozet['critic_unverified']}")
    if ozet.get("critic_retried"):
        parcalar.append(
            f"Critic ek deneme: {ozet['critic_retried']} aday "
            f"(toplam {ozet.get('critic_calls', 0)} çağrı)"
        )
    if ozet.get("critic_skipped"):
        # Aşırı yük nedeniyle HİÇ yapılmayan deneme API çağrısı gibi gösterilmez.
        parcalar.append(f"Critic erişilemedi (atlanan deneme): {ozet['critic_skipped']}")
    if ozet["writer_failed"]:
        parcalar.append(f"Writer hatası/boş: {ozet['writer_failed']}")
    parcalar.append(
        f"kabul edilen: {ozet['accepted_candidate']}" if ozet["accepted_candidate"] else "kabul edilen: yok"
    )
    return "🎭 DUO adayları: " + " · ".join(parcalar)


def _senkron_varsayilani(result):
    """Senkron satırının güvenli varsayılanı: doğrulanmamış iddia basmaz."""
    result = result if isinstance(result, dict) else {}
    if result.get("ses_basarili") and str(result.get("ses_dosyasi") or ""):
        return "TTS üretildi; süre uyumu kaydı yok"
    return "TTS üretilmedi; WAV süresi doğrulanamadı"


def _social_quarantined(result, asset):
    qa = result.get("qa_result") if isinstance(result, dict) else None
    statuses = qa.get("social_asset_status") if isinstance(qa, dict) else None
    state = statuses.get(asset) if isinstance(statuses, dict) else None
    return isinstance(state, dict) and state.get("status") == "QUARANTINE_ASSET"


def _qa_final_icon(result):
    qa = result.get("qa_result") if isinstance(result.get("qa_result"), dict) else {}
    if qa.get("qa_unavailable"):
        if qa.get("core_qa_from_previous_round") and result.get("qa_pass"):
            return "⚠️"
        return "❓"
    if qa.get("qa_skipped"):
        return "⏭️"
    if not qa and result.get("qa_pass") is None:
        return "⚪"
    if not result.get("qa_pass"):
        return "❌"
    quarantined = [asset for asset in ("caption", "threads") if _social_quarantined(result, asset)]
    if quarantined or qa.get("narration_quality_status") == "fallback_selected" or qa.get("nonblocking_targets"):
        return "⚠️"
    return "✅"


def _qa_final_label(result):
    qa = result.get("qa_result") if isinstance(result.get("qa_result"), dict) else {}
    if qa.get("qa_unavailable"):
        if qa.get("core_qa_from_previous_round") and result.get("qa_pass"):
            quarantined = [asset for asset in ("caption", "threads") if _social_quarantined(result, asset)]
            return f"KISMİ (son QA doğrulanamadı; {', '.join(quarantined)} karantinada, gönderilmedi)"
        return f"FAIL (QA doğrulanamadı: {qa.get('qa_error_type') or 'unknown'})"
    if qa.get("qa_skipped"):
        return f"FAIL (QA atlandı: {qa.get('reason') or 'önceki aşama'})"
    if not qa and result.get("qa_pass") is None:
        return "Çalıştırılmadı"
    if not result.get("qa_pass"):
        return "FAIL"
    quarantined = [asset for asset in ("caption", "threads") if _social_quarantined(result, asset)]
    if quarantined:
        return f"KISMİ (çekirdek devam; {', '.join(quarantined)} karantinada, gönderilmedi)"
    if qa.get("narration_quality_status") == "fallback_selected":
        return "PASS (uyarılı: normal Critic kalite eşiği geçilmedi; güvenli fallback)"
    nonblocking = qa.get("nonblocking_targets") or []
    if nonblocking:
        return f"PASS (uyarılı: {', '.join(str(x) for x in nonblocking)})"
    return "PASS"


def _social_provenance_lines(result):
    """Readable report lines for local fallbacks and lossy normalization."""
    result = result if isinstance(result, dict) else {}
    qa = result.get("qa_result") if isinstance(result.get("qa_result"), dict) else {}
    provenance = result.get("social_asset_provenance") or qa.get("social_asset_provenance") or {}
    diagnostics = result.get("social_output_diagnostics") or qa.get("social_output_diagnostics") or {}
    if not isinstance(provenance, dict):
        provenance = {}
    if not isinstance(diagnostics, dict):
        diagnostics = {}
    source_names = {"caption": "caption", "threads": "Threads"}
    sources = []
    truncations = []
    for asset, label in source_names.items():
        info = provenance.get(asset)
        if isinstance(info, dict) and info.get("source"):
            model = str(info.get("model") or "").strip()
            suffix = f" ({_scrub(model)[:80]})" if model else ""
            sources.append(f"{label}={_scrub(info['source'])}{suffix}")
        detail = diagnostics.get(asset)
        if not isinstance(detail, dict):
            continue
        if detail.get("incomplete") is True:
            status = "Metin tamamlanmadan kesildi"
        elif detail.get("truncated") is True:
            status = "Cümle sınırında kısaltıldı"
        elif detail.get("truncated") is False and detail.get("incomplete") is False:
            status = "Kısaltma yok"
        else:
            continue  # Missing diagnostics are not proof of an intact text.
        truncations.append(f"{label}: {status}")
    lines = []
    if sources:
        lines.append("🧩 Sosyal üretim kaynağı: " + "; ".join(sources))
    if truncations:
        lines.append("✂️ Sosyal metin kesim durumu: " + "; ".join(truncations))
    return lines


def _qa_issue_lines(qa, limit=6):
    """QA'nın FAIL dediği kontrolleri kısa satırlar hâlinde döndürür; render
    durduysa kullanıcı NEDENİNİ Telegram raporunda görür."""
    if not isinstance(qa, dict):
        return []
    lines = []
    if qa.get("qa_unavailable"):
        error_type = _scrub(str(qa.get("qa_error_type") or "unknown"))
        reason = _scrub(str(qa.get("reason") or "Final QA sonucu kullanılamıyor"))[:180]
        lines.append(f"• Final QA doğrulanamadı ({error_type}): {reason}")
    for key, value in qa.items():
        if not key.endswith("_check") or not isinstance(value, str):
            continue
        if value.strip().upper().startswith("FAIL"):
            lines.append(f"• {key}: {value.strip()[:220]}")
    targets = qa.get("regeneration_targets") or qa.get("nonblocking_targets") or []
    if targets:
        lines.append(f"• Hedefler: {', '.join(str(x) for x in targets)}")
    return lines[:limit]


def _tts_hiz_etiketi(carpan=SES_HIZ_CARPANI):
    """Rapor satırındaki hız, core.config'te SESLENDİRMEYİ gerçekten hızlandıran
    çarpanı gösterir.

    Kök neden (18.10.2026): bu satıra hız değeri SABİT metin olarak yazılmıştı.
    SES_HIZ_CARPANI her değiştiğinde rapor güncellenmediği için ses gerçekten
    yeni çarpanla hızlanırken Telegram raporunda eski değer yazmaya devam
    ediyordu. Değer artık tek kaynaktan (core.config) okunur; buraya sabit
    sayı yazmak yasak (tests/test_tts_hiz_raporu.py bunu denetler).
    """
    try:
        deger = float(carpan)
    except (TypeError, ValueError):
        deger = float(SES_HIZ_CARPANI)
    return f"⚡ TTS hız: {deger:.2f}x"


def _kullanici_notu_etiketi(kullanici_notu="", limit=300):
    """Raporda kullanıcının yazdığı açıklamanın pipeline'a ULAŞTIĞINI gösterir.

    Kullanıcı "açıklamam dikkate alınmıyor" dediğinde ilk soru notun gelip
    gelmediğidir; bu satır o soruyu Actions logunu açmadan cevaplar.
    """
    not_metni = _scrub(" ".join(str(kullanici_notu or "").split()))
    if not not_metni:
        return "📝 Kullanıcı notu: (gönderilmedi)"
    if len(not_metni) > limit:
        not_metni = not_metni[:limit].rstrip() + "…"
    return f"📝 Kullanıcı notu: {not_metni}"


def _kapak_dogrulanmadi(result):
    result = result if isinstance(result, dict) else {}
    qa = result.get("qa_result") if isinstance(result.get("qa_result"), dict) else {}
    cover = qa.get("cover_asset_status") if isinstance(qa.get("cover_asset_status"), dict) else {}
    return cover.get("status") == "UNVERIFIED"


def _secilen_kapak_etiketi(result):
    """Yalnız QA doğrulamasını aşan veya eski uyumlu seçilmiş başlığı gösterir."""
    if _kapak_dogrulanmadi(result):
        return "🏆 Seçilen kapak: (doğrulanmadı; kapak uygulanmadı)"
    basliklar = (result or {}).get("kapak_basliklari") or []
    if not basliklar or not isinstance(basliklar[0], dict) or not basliklar[0].get("secilen"):
        return "🏆 Seçilen kapak: (uzman seçimi yapılmadı)"
    ilk = basliklar[0]
    return f"🏆 Seçilen kapak: {ilk.get('ust', '')} — {ilk.get('alt', '')}"


def _kapak_karesi_etiketi(result):
    """Raporda kapak karesinin videodaki anını ve seçim kaynağını gösterir."""
    kapak = (result or {}).get("kapak")
    if _kapak_dogrulanmadi(result) or not isinstance(kapak, dict) or kapak.get("saniye") is None:
        return "🖼️ Kapak karesi: (kapak sekansı uygulanmadı)"
    kaynak = {"model": "AI seçimi", "skor": "AI skoru", "yerel": "yerel kalite skoru"}.get(kapak.get("kare_kaynagi"), kapak.get("kare_kaynagi") or "?")
    return f"🖼️ Kapak karesi: videonun {float(kapak['saniye']):.1f}. saniyesi ({kaynak})"


def _caption_mesaji(description, hashtags):
    """Video mesajından AYRI gönderilen, kopyalamaya hazır açıklama + hashtag metni."""
    govde = str(description or "").strip()
    etiketler = " ".join("#" + str(x).lstrip("#").strip() for x in (hashtags or []) if str(x).strip())
    if etiketler:
        govde = f"{govde}\n\n{etiketler}" if govde else etiketler
    return govde


def _duo_quality_lines(result):
    """DUO'nun aday bazlı, içerik metnini taşımayan kalite teşhisini raporla."""
    result = result if isinstance(result, dict) else {}
    script = result.get("duo_script") if isinstance(result.get("duo_script"), dict) else {}
    state = result.get("pipeline_state") if isinstance(result.get("pipeline_state"), dict) else {}
    if not script and isinstance(state.get("duo_script"), dict):
        script = state["duo_script"]
    candidates = script.get("candidate_diagnostics") or []
    if not candidates and isinstance(script.get("selection"), dict):
        candidates = _selection_duo_candidate_diagnostics(script["selection"])
    if not candidates:
        return []
    lines = ["🎭 DUO ADAY TEŞHİSİ"]
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        number = candidate.get("candidate_id") or candidate.get("candidate_number", "?")
        writer_result = candidate.get("writer_result", "unknown")
        rhythm = candidate.get("rhythm_check")
        if isinstance(rhythm, dict):
            rhythm_label = "PASS" if rhythm.get("passed") else "FAIL"
            rhythm_summary = (
                f"ritim {rhythm_label} (blok={rhythm.get('turn_count', '?')}, "
                f"tek-cümle={rhythm.get('single_sentence_ratio', '?')}, "
                f"geçiş={rhythm.get('alternation_ratio', '?')})"
            )
        else:
            rhythm_summary = "ritim ölçülmedi"
        critic = candidate.get("critic") if isinstance(candidate.get("critic"), dict) else {}
        if candidate.get("critic_called") and not _critic_gecerli_karar_mi(candidate):
            # Çağrı denendi ama geçerli karar yok: puan/gerekçe uydurulmaz.
            critic_summary = (
                f"Critic doğrulanamadı ({critic.get('reason') or 'unverified'}; puan yok)"
            )
        elif candidate.get("critic_called"):
            critic_summary = (
                f"Critic {critic.get('status', 'unknown')} score={critic.get('score', '?')} "
                f"reason={critic.get('reason', '')}"
            )
        else:
            critic_summary = f"Critic çağrılmadı: {candidate.get('critic_not_called_reason') or 'belirtilmedi'}"
        lines.append(
            f"• Aday {number}: Writer={writer_result}; {rhythm_summary}; {critic_summary}; "
            f"karar={candidate.get('decision', 'unknown')} ({candidate.get('rejection_reason') or '—'})"
        )
        dimensions = critic.get("dimensions") if isinstance(critic.get("dimensions"), dict) else {}
        for name, detail in dimensions.items():
            if isinstance(detail, dict):
                lines.append(
                    f"  - {name}: {detail.get('score', '?')}/10 — "
                    f"{_scrub(detail.get('reason', ''))[:180]}"
                )
        feedback = critic.get("feedback") or candidate.get("revision_feedback")
        if feedback:
            lines.append(f"  - Geri bildirim: {_scrub(feedback)[:240]}")
    final_critic = script.get("critic") if isinstance(script.get("critic"), dict) else {}
    failure = script.get("quality_failure") if isinstance(script.get("quality_failure"), dict) else {}
    # Son aday ile Critic'in GERÇEKTEN değerlendirdiği son aday ayrı gösterilir:
    # ritim kapısında kalan veya Writer'ı düşen bir aday için Critic puanı yoktur,
    # önceki adayın puanı "son adayın puanı" gibi okunmamalı.
    son_aday = candidates[-1] if candidates else {}
    son_aday_no = son_aday.get("candidate_number") if isinstance(son_aday, dict) else None
    critic_adaylari = [
        c for c in candidates
        if isinstance(c, dict) and c.get("critic_called") and _critic_gecerli_karar_mi(c)
    ]
    if critic_adaylari:
        critic_aday = critic_adaylari[-1]
        if critic_aday.get("candidate_number") != son_aday_no:
            lines.append(
                f"• Critic'in değerlendirdiği son aday: {critic_aday.get('candidate_number')} "
                f"(son aday {son_aday_no}; o aday için Critic puanı yok)"
            )
    if failure:
        lines.append(f"• Nihai red: {failure.get('reason') or 'quality_gate_failed'}")
    if final_critic:
        lines.append(
            f"• Nihai Critic: {final_critic.get('status', 'unknown')} "
            f"score={final_critic.get('score', '?')} reason={final_critic.get('reason', '')}"
        )
        if final_critic.get("feedback"):
            lines.append(f"  - Geri bildirim: {_scrub(final_critic['feedback'])[:240]}")
    return lines


def _production_metric_lines(result, timing=None):
    result = result if isinstance(result, dict) else {}
    metrics = result.get("production_metrics") if isinstance(result.get("production_metrics"), dict) else {}
    if not metrics and timing is None:
        return []
    if not metrics:
        metrics = diagnostic(production_metrics, timing=timing)
        metrics = metrics if isinstance(metrics, dict) else {}
    measured_timing = metrics.get("timing") if isinstance(metrics.get("timing"), dict) else {}
    if isinstance(timing, dict):
        measured_timing = {**measured_timing, **timing}
    tts = metrics.get("tts") if isinstance(metrics.get("tts"), dict) else {}
    fallback = tts.get("fallback") if isinstance(tts.get("fallback"), dict) else {}
    silence = metrics.get("wav_silence") if isinstance(metrics.get("wav_silence"), dict) else {}
    usage = metrics.get("usage") if isinstance(metrics.get("usage"), dict) else {}
    cost = metrics.get("cost") if isinstance(metrics.get("cost"), dict) else {}

    def seconds(value):
        return f"{value:.2f}s" if isinstance(value, (int, float)) and not isinstance(value, bool) else "?"

    def shown(value):
        return str(value) if value is not None and value != "" else "?"

    production = measured_timing.get("production_seconds")
    if production is None:
        production = measured_timing.get("pipeline_seconds")
    lines = [
        f"⏱️ Üretim: {seconds(production)} | duvar: {seconds(measured_timing.get('wall_time_seconds'))} | "
        f"format: {shown(metrics.get('selected_format'))} | segment: {shown(metrics.get('segment_count'))} | TTS Part: {shown(tts.get('tts_part_count'))}",
    ]
    phase_parts = []
    if measured_timing.get("compression_seconds") is not None:
        phase_parts.append(f"sıkıştırma: {seconds(measured_timing['compression_seconds'])}")
    if measured_timing.get("compression_413_seconds") is not None:
        phase_parts.append(f"413 sıkıştırma: {seconds(measured_timing['compression_413_seconds'])}")
    if measured_timing.get("delivery_seconds") is not None:
        phase_parts.append(f"teslimat: {seconds(measured_timing['delivery_seconds'])}")
    if measured_timing.get("final_report_seconds") is not None:
        phase_parts.append(f"final rapor: {seconds(measured_timing['final_report_seconds'])}")
    if phase_parts:
        lines.append("⏱️ Ayrı fazlar: " + " | ".join(phase_parts) + " (çift sayılmaz)")
    lines.append(
        f"🎙️ TTS: {shown(tts.get('status'))} | model: {shown(tts.get('model'))} | fallback: {shown(fallback.get('status'))} | "
        f"API: {seconds(tts.get('api_seconds'))} | WAV hazırlık: {seconds(tts.get('wav_preparation_seconds'))} | WAV: {seconds(tts.get('wav_duration_seconds'))}",
    )
    if silence:
        lines.append(f"🔇 WAV sessizlik: {shown(silence.get('internal_count'))} iç | {seconds(silence.get('internal_total_seconds'))} | token: {shown(usage.get('status'))} | maliyet: {shown(cost.get('status'))}")
    else:
        lines.append(f"🔇 WAV sessizlik: ? | token: {shown(usage.get('status'))} | maliyet: {shown(cost.get('status'))}")
    return lines


def _editorial_trace_lines(result):
    result = result if isinstance(result, dict) else {}
    editorial = result.get("editorial_brief") if isinstance(result.get("editorial_brief"), dict) else {}
    if isinstance(result.get("pipeline_state"), dict) and isinstance(result["pipeline_state"].get("editorial_state"), dict):
        editorial = {**result["pipeline_state"]["editorial_state"], **editorial}
    if not isinstance(editorial, dict) or not editorial:
        return []
    trace = diagnostic(editorial_trace, editorial)
    if not isinstance(trace, dict) or not trace:
        return []
    index = trace.get("selected_index") if trace.get("selected_index") is not None else "?"
    score = trace.get("selected_score") if trace.get("selected_score") is not None else "?"
    highest = trace.get("highest_score") if trace.get("highest_score") is not None else "?"
    gap = trace.get("score_gap") if trace.get("score_gap") is not None else "?"
    lines = [
        f"🧭 Editorial seçim: index={index} | {trace.get('selected_name') or 'Bilinmiyor'} "
        f"({trace.get('selected_category') or 'Bilinmiyor'}) | puan={score} | en yüksek={highest} | fark={gap} | {trace.get('status') or 'unknown'}",
        f"🧭 Seçim gerekçesi: {_scrub(trace.get('selection_rationale') or 'Bilinmiyor')[:180]}",
        "ℹ️ Tekrar riski: model tahmini; yayın geçmişi verilmedi.",
    ]
    codes = trace.get("diagnostics")
    if isinstance(codes, (list, tuple)):
        codes = [code for code in codes if isinstance(code, str)]
        if codes:
            lines.append("ℹ️ Editorial tanı: " + ", ".join(codes))
    return lines


def _candidate_selection_lines(result):
    script = (result or {}).get("duo_script") or {}
    if not isinstance(script, dict):
        return []
    selection = script.get("selection")
    if not isinstance(selection, dict):
        return []
    metrics = selection.get("metrics") or {}
    decision = selection.get("decision") or {}
    lines = [
        "🎬 ADAY SEÇİMİ",
        f"• Durum: {selection.get('status', 'unknown')} | aday: {selection.get('winner_id') or 'yok'}",
        f"• Gerekçe: {_scrub(decision.get('reason', ''))[:300]}",
        f"• Seçici: {decision.get('source', 'unknown')} | Writer: {metrics.get('writer_calls', {})} | Critic: {metrics.get('critic_calls', {})}",
    ]
    if selection.get("status") == "fallback_selected":
        lines.append("⚠️ Normal Critic kalite eşiği geçilmedi; bağımsız güvenlik kontrolüyle fallback seçildi.")
    recovery_parts = [f"Kurtarma çağrısı: {metrics.get('recovery_calls', 0)}"]
    if metrics.get("triage_calls") or metrics.get("final_recovery_calls"):
        recovery_parts.append(f"triyaj: {metrics.get('triage_calls', 0)}, final: {metrics.get('final_recovery_calls', 0)}")
    recovery_parts.append(f"retry: {metrics.get('recovery_retries', 0)}")
    if metrics.get("reselection_calls"):
        recovery_parts.append(f"QA yeniden seçim: {metrics.get('reselection_calls', 0)}")
    lines.append("• " + " | ".join(recovery_parts))
    for item in selection.get("candidates") or []:
        if isinstance(item, dict):
            verdict = item.get("recovery_assessment") or item.get("round_one_assessment") or {}
            category = verdict.get("classification") or item.get("rejection_category")
            lines.append(f"• {item.get('id', '?')}: {'approved' if item.get('approved') else item.get('rejection_reason', 'unverified')}" +
                         (f" | {_scrub(str(category))}" if category else ""))
    return lines


def _content_report_lines(result):
    lines = []
    facts = result.get("fact_lock")
    facts = facts.get("facts") if isinstance(facts, dict) else None
    if isinstance(facts, list):
        counts = {}
        for fact in facts:
            if isinstance(fact, dict):
                status = str(fact.get("status") or "UNKNOWN").upper()
                counts[status] = counts.get(status, 0) + 1
        lines.append("🔎 Research / Fact Lock: " + (", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "Kayıt yok"))
    for key, label in (("caption", "Caption"), ("threads", "Threads")):
        value = result.get("reels_aciklamasi" if key == "caption" else "threads_aciklamasi")
        if _social_quarantined(result, key):
            lines.append(f"⛔ {label}: karantinada; gönderilmedi")
        elif result.get("qa_pass") is True and value:
            lines.append(f"📝 {label}: {_scrub(str(value))}")
    return lines


def _stage_report_lines(result):
    stages = result.get("stage_results") if isinstance(result.get("stage_results"), dict) else {}
    lines = []
    for key, label, _parent, optional, default_parallel, _modes in _STAGE_SPECS:
        data = stages.get(key)
        if not isinstance(data, dict):
            continue
        status = data.get("status")
        if status not in _STAGE_SYMBOLS:
            continue
        if optional and status in {"pending", "not_started"} and not data.get("runs"):
            continue
        secs = data.get("seconds")
        dur = f" ({secs:.2f}s)" if isinstance(secs, (int, float)) and not isinstance(secs, bool) else ""
        par = " [paralel]" if data.get("parallel", default_parallel) and dur else ""
        note = f" — {_scrub(data['detail'])}" if data.get("detail") else ""
        lines.append(f"• {label}: {_STAGE_SYMBOLS[status]}{dur}{par}{note}")
    return lines


def _video_delivery_lines(delivery):
    if not isinstance(delivery, dict):
        return []
    labels = {"video": "Video", "caption": "Caption", "threads": "Threads metni (Telegram)", "final_report": "Final rapor"}
    states = {
        "not_started": "⚪ Başlatılmadı",
        "pending": "⏳ Bekliyor",
        "sending": "📤 Bu rapor gönderiliyor (kesin durum pipeline_result.json'da)",
        "delivered": "✅ Gönderildi",
        "failed": "❌ Gönderilemedi",
        "not_available": "⏭️ Üretilmedi",
        "quarantined": "⛔ Karantinada; gönderilmedi",
    }
    return [f"• {label}: {states.get(delivery.get(key), 'Bilinmiyor')}" for key, label in labels.items()]


def _final_report(step_status, warnings, errors, result, tone_key, kullanici_notu="", timing=None):
    warnings = [_scrub(x) for x in (warnings or [])]
    errors = [_scrub(x) for x in (errors or [])]
    resolved_steps = _resolve_step_status(step_status, result, PIPELINE_STEPS)
    lines = ["📊 PIPELINE RAPORU", "📌 ÜRETİM ÖZETİ", ""]
    for i, name in enumerate(PIPELINE_STEPS):
        lines.append(f"{resolved_steps.get(i, '⚪')} {i+1}/{len(PIPELINE_STEPS)} {name}")
    input_media = result.get("input_media") or {}
    output_media = result.get("output_media") or {}
    editorial = result.get("editorial_brief") if isinstance(result.get("editorial_brief"), dict) else {}
    reels = (result.get("pipeline_state") or {}).get("reels_state", {}) if isinstance(result.get("pipeline_state"), dict) else {}
    priority_audit = editorial.get("_runtime_priority_audit") if isinstance(editorial.get("_runtime_priority_audit"), dict) else {}
    lines += [
        "",
        f"🎯 İçerik tonu: {TON_LABELS.get(tone_key, tone_key)}",
        f"📝 Reels metadata başlığı: {str(result.get('reels_baslik') or 'Üretilmedi')[:120]}",
        _kullanici_notu_etiketi(kullanici_notu),
        _secilen_kapak_etiketi(result),
        _kapak_karesi_etiketi(result),
        f"🔥 Ana hikâye kategorisi: {editorial.get('selected_story_category') or 'Bilinmiyor'}",
        f"🧭 İlgi önceliği: {priority_audit.get('status') or 'Bilinmiyor'}",
        f"🇹🇷 Türkiye ilgi kancası: {str(reels.get('turkiye_ilgi_kancasi') or 'Bilinmiyor')[:180]}",
        f"🗣️ Gerçek voice mode: {result.get('ses_modu') or 'Bilinmiyor'}",
        f"🎙️ Gerçek TTS sesi: {result.get('ses_modu_sesi') or result.get('kullanilan_ses_modeli') or result.get('secilen_ses_ingilizce') or 'Bilinmiyor'}",
        _tts_hiz_etiketi(),
        f"🔁 QA regeneration: {result.get('qa_regeneration_rounds', 0)} / {MAX_QA_REGEN}"
        + (f" (+{SOCIAL_QA_EXTRA_REGEN} sosyal, ayrı sayaç)" if SOCIAL_QA_EXTRA_REGEN else ""),
        f"{_qa_final_icon(result)} QA final: {_qa_final_label(result)}",
        *([f"🚫 Durma nedeni: {_scrub(result['failure_reason'])}"] if result.get("failure_reason") else []),
        *_social_provenance_lines(result),
        *([_duo_aday_satiri(result)] if _duo_aday_satiri(result) else []),
        f"🎚️ Senkron: {result.get('sync_note') or _senkron_varsayilani(result)}",
    ]
    lines += ["", "📚 İÇERİK VE KALİTE", *_content_report_lines(result)]
    qa_lines = _qa_issue_lines(result.get("qa_result"))
    if qa_lines:
        lines += ["", "🔍 QA BULGULARI"] + qa_lines
    selection_lines = _candidate_selection_lines(result)
    if selection_lines:
        lines += ["", *selection_lines]
    duo_lines = _duo_quality_lines(result)
    if duo_lines:
        lines += ["", *duo_lines]
    editorial_lines = _editorial_trace_lines(result)
    if editorial_lines:
        lines += ["", *editorial_lines]
    lines += ["", "🎬 MEDYA VE TESLİMAT", *_stage_report_lines(result), *_video_delivery_lines(result.get("telegram_delivery_status"))]
    if input_media:
        lines.append(f"📥 Input: {input_media.get('width','?')}x{input_media.get('height','?')} | {input_media.get('fps',0):.3f} FPS | {input_media.get('duration',0):.2f}s")
    if output_media:
        lines.append(f"📤 Output: {output_media.get('width','?')}x{output_media.get('height','?')} | {output_media.get('fps',0):.3f} FPS | {output_media.get('duration',0):.2f}s")
    try:
        final_path = result.get("final_video") or ""
        if final_path and Path(final_path).exists():
            final_mb = dosya_boyutu_mb(final_path)
            lines.append(f"📦 Final video: {final_mb:.1f} MB (limit {TELEGRAM_VIDEO_MAX_MB} MB)")
            if final_mb > TELEGRAM_VIDEO_MAX_MB:
                lines.append("⚠️ Telegram limit aşıldı; otomatik sıkıştırma uygulandıysa yukarıdaki uyarılara bak.")
    except Exception:
        pass
    lines += [f"⚠️ Uyarı: {len(warnings)}", f"❌ Hata: {len(errors)}"]
    media_lines = _extract_media_lines(warnings)
    if media_lines:
        lines += ["", "🎥 MEDYA TEŞHİSİ"] + media_lines
    metric_lines = _production_metric_lines(result, timing)
    if metric_lines:
        lines += ["", *metric_lines]
    if warnings:
        lines += ["", "⚠️ UYARILAR"] + [f"• {x}" for x in warnings]
    if errors:
        lines += ["", "❌ HATALAR"] + [f"• {x}" for x in errors]
    return "\n".join(lines)


def _telegram_text_chunks(text, limit=TELEGRAM_TEXT_LIMIT):
    """Lossless plain-text chunks; count UTF-16 units conservatively for Telegram."""
    if limit < 2:
        raise ValueError("Telegram parça sınırı en az 2 olmalı.")
    remaining = str(text or "")
    chunks = []
    while remaining:
        units = 0
        end = 0
        for char in remaining:
            size = 2 if ord(char) > 0xFFFF else 1
            if units + size > limit:
                break
            units += size
            end += 1
        if end < len(remaining):
            split_at = remaining.rfind("\n", 0, end + 1)
            if split_at < end // 2:
                split_at = remaining.rfind(" ", 0, end + 1)
            if split_at > 0:
                end = min(split_at, end)
        chunks.append(remaining[:end])
        remaining = remaining[end:]
    return chunks


def _send_final_report(message_id, text):
    """Edit the progress message for part one, then send remaining plain-text parts.

    Reserve header space and recompute if the number of digits changes. Exceptions
    propagate so callers can record a partial delivery rather than claim success.
    """
    reserve = 16
    while True:
        parts = _telegram_text_chunks(text, TELEGRAM_TEXT_LIMIT - reserve)
        total = len(parts)
        if not parts:
            return
        headers = [f"{i}/{total}\n" for i in range(1, total + 1)]
        required = max(len(header) for header in headers)
        if required <= reserve:
            break
        reserve = required
    edit_message(message_id, headers[0] + parts[0])
    for header, part in zip(headers[1:], parts[1:]):
        send_message(header + part)


def _send_telegram_text(text):
    """Send all parts of a long result; `send_message` must never truncate it."""
    responses = []
    for part in _telegram_text_chunks(text):
        responses.append(send_message(part))
    return responses


def _text_caption_message(caption, hashtags):
    tags = [
        "#" + str(tag).lstrip("#").strip()
        for tag in (hashtags or [])
        if str(tag or "").strip()
    ]
    body = str(caption or "").strip()
    if tags:
        body = f"{body}\n\n{' '.join(tags)}" if body else " ".join(tags)
    return f"📝 INSTAGRAM CAPTION + HASHTAG\n\n{body}" if body else ""


def _text_voiceover_message(result):
    text = str((result or {}).get("seslendirme_metni") or "").strip()
    if not text:
        return ""
    mode = str((result or {}).get("ses_modu") or "Belirtilmedi")
    voice = str((result or {}).get("ses_modu_sesi") or (result or {}).get("kullanilan_ses_modeli") or "Belirtilmedi")
    return f"🎙️ SESLENDİRME METNİ\nMod: {mode} | Ses: {voice}\n\n{text}"


def _text_final_report(step_status, warnings, errors, result, tone_key, delivery_status, timing=None):
    warnings = [_scrub(x) for x in (warnings or [])]
    errors = [_scrub(x) for x in (errors or [])]
    delivery_status = delivery_status if isinstance(delivery_status, dict) else {}
    resolved_steps = _resolve_step_status(step_status, result, TEXT_PIPELINE_STEPS)
    lines = ["📊 TEXT-ONLY PIPELINE RAPORU", "📌 ÜRETİM ÖZETİ", ""]
    for index, name in enumerate(TEXT_PIPELINE_STEPS):
        lines.append(f"{resolved_steps.get(index, '⚪')} {index + 1}/{len(TEXT_PIPELINE_STEPS)} {name}")
    lines += [
        "",
        f"🎯 İçerik tonu: {TON_LABELS.get(tone_key, tone_key)}",
        f"📝 Reels metadata başlığı: {str(result.get('reels_baslik') or 'Üretilmedi')[:120]}",
        f"🗣️ Gerçek voice mode: {result.get('ses_modu') or 'Bilinmiyor'}",
        f"🎙️ Gerçek TTS sesi: {result.get('ses_modu_sesi') or result.get('kullanilan_ses_modeli') or result.get('secilen_ses_ingilizce') or 'Bilinmiyor'}",
        f"🔁 QA regeneration: {result.get('qa_regeneration_rounds', 0)} / {MAX_QA_REGEN}"
        + (f" (+{SOCIAL_QA_EXTRA_REGEN} sosyal, ayrı sayaç)" if SOCIAL_QA_EXTRA_REGEN else ""),
        f"{_qa_final_icon(result)} QA final: {_qa_final_label(result)}",
        *([f"🚫 Durma nedeni: {_scrub(result['failure_reason'])}"] if result.get("failure_reason") else []),
        *_social_provenance_lines(result),
        *([_duo_aday_satiri(result)] if _duo_aday_satiri(result) else []),
        _secilen_kapak_etiketi(result),
        f"🎧 WAV hazır: {'Evet' if delivery_status.get('tts_wave') != 'not_available' and result.get('ses_basarili') else 'Hayır'}",
        "",
        "📚 İÇERİK VE KALİTE",
        *_content_report_lines(result),
    ]
    qa_lines = _qa_issue_lines(result.get("qa_result"))
    if qa_lines:
        lines += ["", "🔍 QA BULGULARI"] + qa_lines
    selection_lines = _candidate_selection_lines(result)
    if selection_lines:
        lines += ["", *selection_lines]
    duo_lines = _duo_quality_lines(result)
    if duo_lines:
        lines += ["", *duo_lines]
    editorial_lines = _editorial_trace_lines(result)
    if editorial_lines:
        lines += ["", *editorial_lines]
    lines += ["", "📋 AŞAMALAR VE TESLİMAT", *_stage_report_lines(result), "📦 TELEGRAM TESLİMAT DURUMU"]
    delivery_labels = {
        "caption": "Caption + hashtag",
        "title_options": "Kapak başlığı alternatifleri",
        "threads": "Threads metni",
        "voiceover": "Seslendirme metni",
        "tts_wave": "TTS WAV dosyası",
        "final_report": "Final rapor",
    }
    display_status = {
        "not_started": "⚪ Başlatılmadı",
        "delivered": "✅ Gönderildi",
        "failed": "❌ Gönderilemedi",
        "not_available": "⏭️ Üretilmedi",
        "quarantined": "⛔ Karantinada; gönderilmedi",
        "pending": "⏳ Bekliyor",
        "sending": "📤 Bu rapor gönderiliyor (kesin durum pipeline_result.json'da)",
    }
    for key, label in delivery_labels.items():
        lines.append(f"• {label}: {display_status.get(delivery_status.get(key), 'Bilinmiyor')}")
    lines += [f"⚠️ Uyarı: {len(warnings)}", f"❌ Hata: {len(errors)}"]
    metric_lines = _production_metric_lines(result, timing)
    if metric_lines:
        lines += ["", *metric_lines]
    if warnings:
        lines += ["", "⚠️ UYARILAR"] + [f"• {item}" for item in warnings]
    if errors:
        lines += ["", "❌ HATALAR"] + [f"• {item}" for item in errors]
    return "\n".join(lines)


def _deliver_text_asset(key, label, callback, delivery_status, delivery_errors, log):
    try:
        callback()
        delivery_status[key] = "delivered"
        log(f"📨 Telegram teslim edildi: {label}")
    except Exception as exc:
        delivery_status[key] = "failed"
        detail = f"{label}: {type(exc).__name__}: {str(exc)[:180]}"
        delivery_errors.append(detail)
        log(f"⚠️ Telegram teslimat başarısız ({label}): {type(exc).__name__}: {str(exc)[:180]}")


def _qa_text(qa_result):
    if not qa_result:
        return "QA sonucu bulunamadı."
    try:
        return json.dumps(qa_result, ensure_ascii=False, indent=2)
    except Exception:
        return str(qa_result)


def _threads_message(threads):
    return str(threads or '').strip()


class _LoadingEditor:
    """İlerleme mesajı düzenlemelerini arka planda, sırayla ve birleştirerek
    gönderir. Her `editMessageText` ~0.4 sn sürüyor ve eskiden pipeline'ı
    senkron bekletiyordu (aşama başına bir kez). Bekleyen birden çok güncelleme
    varsa yalnız en sonuncusu gönderilir. `flush()` final rapor öncesi çağrılır;
    böylece geç kalan bir ilerleme mesajı final raporu ezmez."""

    def __init__(self, message_id, on_error=None):
        self.message_id = message_id
        self.on_error = on_error
        self._lock = threading.Lock()
        self._idle = threading.Event()
        self._idle.set()
        self._pending = None
        self._running = False

    def submit(self, text):
        with self._lock:
            self._pending = text
            if self._running:
                return
            self._running = True
            self._idle.clear()
        try:
            threading.Thread(target=self._drain, name="telegram-progress", daemon=True).start()
        except Exception:
            with self._lock:
                self._running = False
            self._drain_sync()

    def _send(self, text):
        try:
            edit_message(self.message_id, text)
        except Exception as exc:  # noqa: BLE001
            if callable(self.on_error):
                self.on_error(exc)

    def _drain(self):
        while True:
            with self._lock:
                text, self._pending = self._pending, None
                if text is None:
                    self._running = False
                    self._idle.set()
                    return
            self._send(text)

    def _drain_sync(self):
        with self._lock:
            text, self._pending = self._pending, None
        if text is not None:
            self._send(text)
        self._idle.set()

    def flush(self, timeout=15):
        self._idle.wait(timeout)


def _setup_env(steps, loading_id):
    """Ortam değişkenlerinden tone kurar ve log/progress callback'leri ile durum torbalarını hazırlar."""
    step_status, warnings, errors = {}, [], []
    tone_key = os.environ.get("CONTENT_TONE", "dengeli").strip().lower()
    tone_key = tone_key if tone_key in TON_MAP else "dengeli"
    selected_tone = TON_MAP[tone_key]
    is_video_steps = (steps == PIPELINE_STEPS)
    is_text_steps = (steps == TEXT_PIPELINE_STEPS)
    is_known_steps = is_video_steps or is_text_steps
    mode = "text" if is_text_steps else "video"
    capture_diagnostics = is_video_steps  # video path medya teşhisi satırlarını warnings'e ekler
    process_started = time.perf_counter()
    timing_utc = {"started_at": _utc_iso(), "production_ended_at": None, "finalized_at": None}
    active_stage = {"index": None, "started": None}
    stage_durations = {}
    stage_intervals = {}
    production_end = {"value": None}
    finalized_at = {"value": None}
    live_locked = {"value": False}
    current_label = {"value": ""}
    delivered_video = {"value": None}
    delivery_intervals = {}
    compression_413_intervals = []
    active_specs = tuple(spec for spec in _STAGE_SPECS if mode in spec[5])
    detail_records = {
        key: {
            "label": label,
            "parent_step": parent,
            "optional": optional,
            "parallel": parallel,
            "status": "pending",
            "detail": "",
            "call_status": "",
            "outcome": "",
            "runs": 0,
            "active_count": 0,
            "open_started": None,
            "intervals": [],
            "attempts": [],
            "validation_seconds": None,
        }
        for key, label, parent, optional, parallel, _modes in active_specs
    }
    step_state_names = {}
    detail_lock = threading.RLock()
    editor = _LoadingEditor(
        loading_id,
        on_error=lambda exc: log(f"⚠️ Loading mesajı güncellenemedi: {type(exc).__name__}: {str(exc)[:160]}"),
    )

    def _sync_step_status_locked():
        if not is_known_steps:
            return
        for idx in range(len(steps)):
            children = []
            for key, _label, parent, optional, _par, _modes in active_specs:
                if parent != idx:
                    continue
                rec = detail_records[key]
                if optional and rec["status"] in {"pending", "not_started"} and rec["runs"] == 0:
                    continue
                children.append((key, rec["status"]))
            state_name = _derive_step_state(idx, children)
            step_state_names[idx] = state_name
            step_status[idx] = _STEP_STATUS_ICONS.get(state_name, "⚪")

    def _render_live_card_locked():
        completed = sum(1 for i in range(len(steps)) if step_state_names.get(i) in {"done", "warning"})
        lines = [f"⏳ İLERLEME ({completed}/{len(steps)})", ""]
        if current_label["value"]:
            lines.append(f"Şu an: {current_label['value']}")
            lines.append("")
        for idx, name in enumerate(steps):
            lines.append(f"{step_status.get(idx, '⚪')} {idx + 1}/{len(steps)} {name}")
        lines += ["", "📋 AŞAMA DETAYI"]
        for key, label, _parent, optional, _par, _modes in active_specs:
            rec = detail_records[key]
            st = rec["status"]
            if optional and st in {"pending", "not_started"} and rec["runs"] == 0:
                continue
            dur = ""
            if rec["intervals"] and rec["active_count"] == 0:
                dur = f" ({_merged_intervals_seconds(rec['intervals']):.1f}s)"
            note = f" — {_scrub(rec['detail'])[:120]}" if rec["detail"] else ""
            lines.append(f"{_STAGE_SYMBOLS[st]} · {label}{dur}{note}")
        lines += ["", f"⚠️ Uyarı: {len(warnings)} | ❌ Hata: {len(errors)}"]
        card = "\n".join(lines)
        if len(card) > TELEGRAM_TEXT_LIMIT - 32:
            card = card[:TELEGRAM_TEXT_LIMIT - 40] + "\n…"
        return card

    def _submit_card(card):
        if card is not None:
            editor.submit(card)

    def log(msg):
        # Actions satırlarında UTC duvar saati + job başlangıcından itibaren süre.
        # Ham mesaj warning/error sınıflandırmasında korunur; API anahtar değeri,
        # prompt veya tam model çıktısı hiçbir zaman yazdırılmaz.
        text = _scrub(str(msg).strip())
        elapsed = time.perf_counter() - process_started
        stamp = _utc_iso()
        print(f"[{stamp}] [+{elapsed:8.2f}s] {text}", flush=True)
        with detail_lock:
            if "❌" in text:
                errors.append(text)
            elif "⚠️" in text:
                warnings.append(text)
            elif _ERROR_WORD_RE.search(text):
                errors.append(text)
            elif _WARNING_WORD_RE.search(text):
                warnings.append(text)
            elif capture_diagnostics and (text.startswith("📐 ") or text.startswith("🎚️ ")):
                warnings.append(text)

    def stage(name, status, detail="", meta=None):
        if name not in detail_records or status not in _STAGE_SYMBOLS:
            return
        now = time.perf_counter()
        card = None
        safe_meta = meta if isinstance(meta, dict) else {}
        filtered_meta = {
            k: (_scrub(v)[:200] if isinstance(v, str) else v)
            for k, v in safe_meta.items() if k in _SAFE_META_KEYS
        }
        detail_text = str(detail or "")
        with detail_lock:
            rec = detail_records[name]
            rec["status"] = status
            rec["detail"] = detail_text
            if safe_meta.get("call_status"):
                rec["call_status"] = str(safe_meta["call_status"])
            if safe_meta.get("outcome"):
                rec["outcome"] = str(safe_meta["outcome"])
            if safe_meta.get("outcome") == "summary":
                val_sec = safe_meta.get("validation_seconds")
                if isinstance(val_sec, (int, float)) and not isinstance(val_sec, bool):
                    rec["validation_seconds"] = round(float(val_sec), 6)
            if status == "running":
                rec["active_count"] += 1
                if rec["open_started"] is None:
                    rec["open_started"] = now
                rec["runs"] += 1
                if len(rec["attempts"]) < 64:
                    att = {
                        "index": rec["runs"],
                        "status": "running",
                        "call_status": str(safe_meta.get("call_status") or "running"),
                        "detail": _scrub(detail_text)[:200],
                        "seconds": None,
                        **filtered_meta,
                    }
                    rec["attempts"].append(att)
                current_label["value"] = rec["label"]
            elif status in {"done", "warning", "failed", "unverified", "skipped"}:
                just_closed = False
                closed_seconds = None
                if rec["active_count"] > 0:
                    rec["active_count"] -= 1
                    if rec["active_count"] == 0 and rec["open_started"] is not None:
                        closed_seconds = max(0.0, now - rec["open_started"])
                        rec["intervals"].append((rec["open_started"], now))
                        rec["open_started"] = None
                        just_closed = True
                if safe_meta.get("outcome") != "summary":
                    if rec["attempts"] and (
                        just_closed
                        or rec["attempts"][-1].get("status") == "running"
                        or (not rec["attempts"][-1].get("outcome") and (
                            not filtered_meta.get("candidate_id")
                            or not rec["attempts"][-1].get("candidate_id")
                            or rec["attempts"][-1].get("candidate_id") == filtered_meta.get("candidate_id")
                        ))
                    ):
                        att = rec["attempts"][-1]
                        att["status"] = status
                        att["detail"] = _scrub(detail_text)[:200]
                        if safe_meta.get("call_status"):
                            att["call_status"] = str(safe_meta["call_status"])
                        if safe_meta.get("outcome"):
                            att["outcome"] = str(safe_meta["outcome"])
                        if closed_seconds is not None:
                            att["seconds"] = round(closed_seconds, 6)
                        att.update(filtered_meta)
                    elif len(rec["attempts"]) < 64 and (
                        filtered_meta.get("candidate_id")
                        or filtered_meta.get("fallback_kind")
                        or (status == "skipped" and filtered_meta.get("reason"))
                    ):
                        rec["attempts"].append({
                            "index": len(rec["attempts"]) + 1,
                            "status": status,
                            "call_status": str(safe_meta.get("call_status") or ""),
                            "outcome": str(safe_meta.get("outcome") or ""),
                            "detail": _scrub(detail_text)[:200],
                            "seconds": None,
                            **filtered_meta,
                        })
            _sync_step_status_locked()
            if is_known_steps and not live_locked["value"]:
                card = _render_live_card_locked()
        _submit_card(card)

    stage.accepts_meta = True

    def finish_details():
        now = time.perf_counter()
        card = None
        with detail_lock:
            changed = False
            for rec in detail_records.values():
                if rec["status"] == "running":
                    if rec["open_started"] is not None:
                        closed = max(0.0, now - rec["open_started"])
                        rec["intervals"].append((rec["open_started"], now))
                        rec["open_started"] = None
                        if rec["attempts"] and rec["attempts"][-1].get("status") == "running":
                            rec["attempts"][-1]["status"] = "failed"
                            rec["attempts"][-1]["seconds"] = round(closed, 6)
                    rec["active_count"] = 0
                    rec["status"] = "failed"
                    changed = True
                elif rec["status"] == "pending":
                    rec["status"] = "not_started"
                    changed = True
            _sync_step_status_locked()
            if changed and is_known_steps and not live_locked["value"]:
                card = _render_live_card_locked()
        _submit_card(card)

    def detail_snapshot():
        now = time.perf_counter()
        with detail_lock:
            snap = {}
            for key, rec in detail_records.items():
                if rec["optional"] and rec["status"] in {"pending", "not_started"} and rec["runs"] == 0:
                    continue
                if key == "delivery" and delivery_intervals:
                    all_del = [iv for ivs in delivery_intervals.values() for iv in ivs]
                    secs = round(_merged_intervals_seconds(all_del), 6) if all_del else None
                else:
                    intervals = list(rec["intervals"])
                    if key == "compression" and compression_413_intervals:
                        intervals.extend(compression_413_intervals)
                    if rec["open_started"] is not None:
                        intervals.append((rec["open_started"], finalized_at["value"] or now))
                    secs = round(_merged_intervals_seconds(intervals), 6) if intervals else None
                entry = {
                    "label": rec["label"],
                    "parent_step": (rec["parent_step"] + 1) if rec["parent_step"] is not None else None,
                    "parallel": rec["parallel"],
                    "status": rec["status"],
                    "detail": rec["detail"],
                    "seconds": secs,
                    "runs": rec["runs"],
                }
                if rec["call_status"]:
                    entry["call_status"] = rec["call_status"]
                if rec["outcome"]:
                    entry["outcome"] = rec["outcome"]
                if rec["validation_seconds"] is not None:
                    entry["validation_seconds"] = rec["validation_seconds"]
                if rec["attempts"]:
                    entry["attempts"] = [dict(a) for a in rec["attempts"]]
                snap[key] = entry
            return snap

    def _close_active_stage(end=None):
        with detail_lock:
            idx = active_stage["index"]
            started = active_stage["started"]
            if idx is None or started is None:
                return
            stop = end if end is not None else time.perf_counter()
            elapsed = stop - started
            stage_durations[idx] = stage_durations.get(idx, 0.0) + elapsed
            if stop >= started:
                stage_intervals.setdefault(idx, []).append((float(started), float(stop)))
            active_stage["index"] = None
            active_stage["started"] = None
        log(f"📊 STAGE END   | {idx+1}/{len(steps)} {steps[idx]} | {elapsed:.2f}s ({elapsed/60:.2f} dk)")

    def progress(n, total, msg):
        done = max(0, min(n - 1, len(steps)))
        idx = n - 1 if 0 < n <= min(4, len(steps)) else None
        started_msg = None
        if idx != active_stage["index"]:
            _close_active_stage()
            if idx is not None:
                with detail_lock:
                    active_stage["index"] = idx
                    active_stage["started"] = time.perf_counter()
                started_msg = f"📊 STAGE START | {idx+1}/{len(steps)} {steps[idx]}"
        if started_msg:
            log(started_msg)
        card = None
        with detail_lock:
            if not is_known_steps:
                if 0 < done <= 3:
                    step_status[done - 1] = "🟢"
                if n <= 4:
                    current = steps[idx] if idx is not None else str(msg)
                    card = _loading_text(done, current, len(warnings), len(errors), steps=steps)
            else:
                if 0 < n <= len(steps):
                    current_label["value"] = steps[n - 1]
                elif msg:
                    current_label["value"] = str(msg)
                _sync_step_status_locked()
                if not live_locked["value"]:
                    card = _render_live_card_locked()
        _submit_card(card)

    def mark_production_end():
        end_to_close = None
        with detail_lock:
            if production_end["value"] is None:
                end = time.perf_counter()
                production_end["value"] = end
                timing_utc["production_ended_at"] = _utc_iso()
                end_to_close = end
        if end_to_close is not None:
            _close_active_stage(end_to_close)

    def mark_finalized():
        with detail_lock:
            if finalized_at["value"] is None:
                finalized_at["value"] = time.perf_counter()
                timing_utc["finalized_at"] = _utc_iso()

    def lock_live():
        with detail_lock:
            live_locked["value"] = True
        editor.flush()

    def record_stage_interval(name, start, end):
        with detail_lock:
            rec = detail_records.get(name)
            if rec is not None and end >= start:
                rec["intervals"].append((float(start), float(end)))
                rec["runs"] = max(rec["runs"], 1)

    def record_delivery(asset, start, end):
        with detail_lock:
            delivery_intervals.setdefault(str(asset), []).append((float(start), float(end)))

    def record_compression_413(start, end):
        with detail_lock:
            compression_413_intervals.append((float(start), float(end)))

    def has_delivery_asset(asset):
        with detail_lock:
            return bool(delivery_intervals.get(str(asset)))

    def set_delivered_video(video_path):
        with detail_lock:
            delivered_video["value"] = str(video_path) if video_path else None

    def get_delivered_video():
        with detail_lock:
            return delivered_video["value"]

    def _stage_seconds_locked(key, now):
        rec = detail_records.get(key)
        if not rec:
            return None
        intervals = list(rec["intervals"])
        if rec["open_started"] is not None:
            intervals.append((rec["open_started"], now))
        return round(_merged_intervals_seconds(intervals), 6) if intervals else None

    def timing_snapshot():
        with detail_lock:
            now = finalized_at["value"] if finalized_at["value"] is not None else time.perf_counter()
            if not is_known_steps:
                stages = dict(stage_durations)
                if active_stage["index"] is not None and active_stage["started"] is not None:
                    idx = active_stage["index"]
                    stages[idx] = stages.get(idx, 0.0) + now - active_stage["started"]
                return {
                    "production_seconds": round((production_end["value"] if production_end["value"] is not None else now) - process_started, 6),
                    "wall_time_seconds": round(now - process_started, 6),
                    "stages": [{"index": idx + 1, "name": steps[idx], "seconds": round(seconds, 6)} for idx, seconds in sorted(stages.items())],
                    "production_scope": "worker setup to pipeline return; excludes Telegram delivery",
                    "wall_scope": "worker setup to result document; may include Telegram delivery",
                }
            _sync_step_status_locked()
            loop_intervals = list(stage_intervals.get(3, ()))
            if active_stage["index"] == 3 and active_stage["started"] is not None and now >= active_stage["started"]:
                loop_intervals.append((active_stage["started"], now))
            stage_list = []
            for idx, name in enumerate(steps):
                intervals = []
                for key, _label, parent, _opt, _par, _modes in active_specs:
                    if parent != idx:
                        continue
                    rec = detail_records[key]
                    intervals.extend(rec["intervals"])
                    if rec["open_started"] is not None:
                        intervals.append((rec["open_started"], now))
                if idx == 3:
                    intervals.extend(loop_intervals)
                if intervals:
                    secs = round(_merged_intervals_seconds(intervals), 6)
                elif idx in (0, 1, 2):
                    legacy = stage_durations.get(idx)
                    if active_stage["index"] == idx and active_stage["started"] is not None:
                        legacy = (legacy or 0.0) + max(0.0, now - active_stage["started"])
                    secs = round(legacy, 6) if legacy is not None else None
                else:
                    secs = None
                stage_list.append({
                    "index": idx + 1,
                    "name": name,
                    "status": step_state_names.get(idx, "not_started"),
                    "seconds": secs,
                })
            loop_wall = stage_durations.get(3)
            if active_stage["index"] == 3 and active_stage["started"] is not None:
                loop_wall = (loop_wall or 0.0) + max(0.0, now - active_stage["started"])
            comp_secs = _stage_seconds_locked("compression", now) if is_video_steps else None
            comp_413_secs = round(_merged_intervals_seconds(compression_413_intervals), 6) if compression_413_intervals else None
            all_delivery = [iv for ivs in delivery_intervals.values() for iv in ivs]
            delivery_assets = {k: round(_merged_intervals_seconds(ivs), 6) for k, ivs in delivery_intervals.items() if ivs}
            delivery_secs = round(_merged_intervals_seconds(all_delivery), 6) if all_delivery else None
            if delivery_secs is None:
                delivery_secs = _stage_seconds_locked("delivery", now)
            final_report_secs = delivery_assets.get("final_report")
            analysis_copy_secs = _stage_seconds_locked("analysis_copy", now) if is_video_steps else None
            prod_end = production_end["value"] if production_end["value"] is not None else now
            return {
                "production_seconds": round(max(0.0, prod_end - process_started), 6),
                "compression_seconds": comp_secs,
                "compression_413_seconds": comp_413_secs,
                "delivery_seconds": delivery_secs,
                "delivery_assets": delivery_assets,
                "final_report_seconds": final_report_secs,
                "wall_time_seconds": round(max(0.0, now - process_started), 6),
                "setup_and_analysis_copy_seconds": analysis_copy_secs,
                "agentic_loop_wall_seconds": round(loop_wall, 6) if loop_wall is not None else None,
                "stages": stage_list,
                "parallel_steps": [5, 6],
                "timing_utc": dict(timing_utc),
                "production_scope": "worker setup to pipeline return; excludes Telegram compression and delivery (includes analysis_copy)",
                "wall_scope": "worker setup to finalized result; disjoint phases are production, compression, compression_413, delivery",
                "double_counting_note": (
                    "Composite steps merge overlapping child intervals. Step 4 merges the full Agentic loop span "
                    "(progress 4 to 5) with its child stages without double-counting. Steps 4-8 overlap in wall time "
                    "(Caption/Threads run in parallel with Agentic/QA/TTS), so summing per-step seconds "
                    "can exceed production_seconds. HTTP 413 retry compression is excluded from video delivery."
                ),
            }

    def finish_timing(status="SUCCESS"):
        mark_production_end()
        mark_finalized()
        _close_active_stage()
        editor.flush()
        snap = timing_snapshot()
        total_elapsed = snap["wall_time_seconds"]
        log("=" * 72)
        log(f"📈 PIPELINE TIMING SUMMARY | status={status}")
        if is_known_steps:
            for item in snap["stages"]:
                secs = item["seconds"]
                if secs is not None:
                    log(f"📈 {item['index']}/{len(steps)} {item['name']} [{item['status']}]: {secs:.2f}s ({secs/60:.2f} dk)")
                else:
                    log(f"📈 {item['index']}/{len(steps)} {item['name']} [{item['status']}]: —")
            log(f"📈 Faz — Üretim: {snap['production_seconds']:.2f}s")
            if snap.get("compression_seconds") is not None:
                log(f"📈 Faz — Sıkıştırma: {snap['compression_seconds']:.2f}s")
            if snap.get("compression_413_seconds") is not None:
                log(f"📈 Faz — 413 ek sıkıştırma: {snap['compression_413_seconds']:.2f}s")
            if snap.get("delivery_seconds") is not None:
                log(f"📈 Faz — Telegram teslimatı: {snap['delivery_seconds']:.2f}s")
        else:
            for idx, name in enumerate(steps):
                if idx in stage_durations:
                    seconds = stage_durations[idx]
                    log(f"📈 {idx+1}/{len(steps)} {name}: {seconds:.2f}s ({seconds/60:.2f} dk)")
        log(f"🏁 PIPELINE WALL TIME: {total_elapsed:.2f}s ({total_elapsed/60:.2f} dk)")
        log("=" * 72)

    log.stage = stage
    log.finish_details = finish_details
    log.detail_snapshot = detail_snapshot
    log.finish_timing = finish_timing
    log.close_stage = _close_active_stage
    log.flush_progress = editor.flush
    log.mark_production_end = mark_production_end
    log.mark_finalized = mark_finalized
    log.lock_live = lock_live
    log.record_stage_interval = record_stage_interval
    log.record_delivery = record_delivery
    log.record_compression_413 = record_compression_413
    log.has_delivery_asset = has_delivery_asset
    log.set_delivered_video = set_delivered_video
    log.get_delivered_video = get_delivered_video
    log.timing_snapshot = timing_snapshot
    return step_status, warnings, errors, tone_key, selected_tone, log, progress


def _ensure_social_outputs(result, warnings):
    """Teslimat için yalnız QA'nın gördüğü social text'i geçir; sonradan içerik üretme.

    Pipeline içindeki fallback'ler QA'dan ÖNCE çalışır ve kaynakları QA'ya
    bildirilir. Worker'da boş alanı doldurmak, QA'dan sonra yeni/denetlenmemiş
    içerik eklemek olur; bu sınırda eksik, artifact veya karantinadaki varlık
    gönderilmez. Diğer bağımsız varlıklar ve video etkilenmez.
    """
    result = result if isinstance(result, dict) else {}
    caption_quarantined = _social_quarantined(result, "caption")
    threads_quarantined = _social_quarantined(result, "threads")
    diagnostics = result.get("social_output_diagnostics")
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    caption_diagnostics = diagnostics.get("caption") if isinstance(diagnostics.get("caption"), dict) else {}
    threads_diagnostics = diagnostics.get("threads") if isinstance(diagnostics.get("threads"), dict) else {}
    caption = _text(result.get("reels_aciklamasi"))
    hashtags = result.get("reels_hashtagleri")
    hashtags = hashtags if isinstance(hashtags, list) else []
    threads = _text(result.get("threads_aciklamasi"))

    if result.get("qa_pass") is not True:
        caption, hashtags, threads = "", [], ""
        warnings.append("⚠️ Final QA PASS yok; QA tarafından onaylanmış sosyal metin teslim edilmedi.")
    else:
        if caption_quarantined:
            caption, hashtags = "", []
            warnings.append("⚠️ Caption reddedildi veya doğrulanamadı; karantinada, gönderilmedi.")
        elif len(caption) > CAPTION_AZAM_KARAKTER:
            caption, hashtags = "", []
            warnings.append(
                f"⚠️ QA sonrası caption {CAPTION_AZAM_KARAKTER} karakter sınırını aştı; kesilmeden teslim edilmedi."
            )
        elif caption_diagnostics.get("incomplete") or not caption or looks_like_artifact(caption):
            caption, hashtags = "", []
            warnings.append("⚠️ QA sonrası caption boş/eksik/artifact çıktı; yeni fallback üretilmedi ve teslim edilmedi.")
        elif not hashtags:
            caption = ""
            warnings.append("⚠️ Hashtag QA girdisi yok; post-QA hashtag fallback'i eklenmedi, caption teslim edilmedi.")

        if threads_quarantined:
            threads = ""
            warnings.append("⚠️ Threads reddedildi veya doğrulanamadı; karantinada, gönderilmedi.")
        elif threads_diagnostics.get("incomplete") or not threads or looks_like_artifact(threads):
            threads = ""
            warnings.append("⚠️ QA sonrası Threads boş/eksik/artifact çıktı; yeni fallback üretilmedi ve teslim edilmedi.")
        elif len(threads) > 500:
            threads = ""
            warnings.append("⚠️ QA'dan sonra Threads 500 karakter sınırını aştı; değiştirilmeyip teslim edilmedi.")

    result["reels_aciklamasi"], result["reels_hashtagleri"] = caption, hashtags
    result["threads_aciklamasi"] = threads
    return caption, hashtags, threads


def _telegram_video_limit_mb() -> float:
    """Gönderim için kullanılan tek limit kaynağı (varsayılan 45 MB < resmî 50 MB)."""
    try:
        return float(os.environ.get("TELEGRAM_VIDEO_MAX_MB", str(TELEGRAM_VIDEO_MAX_MB)))
    except Exception:
        return float(TELEGRAM_VIDEO_MAX_MB)


def _telegram_video_boyutunu_dogrula_ve_sikistir(final_path: str, log, warnings: list) -> str:
    limit_mb = _telegram_video_limit_mb()
    if not final_path or not Path(final_path).exists():
        return final_path
    orig_mb = dosya_boyutu_mb(final_path)
    log(f"📦 Final video boyutu: {orig_mb:.1f} MB (Telegram limiti: {limit_mb:.0f} MB)")
    if orig_mb <= limit_mb:
        return final_path
    warnings.append(f"⚠️ Final video {orig_mb:.1f} MB > Telegram {limit_mb:.0f} MB limiti; otomatik sıkıştırma uygulanacak.")
    yeni_yol = telegram_limitine_sigdir(final_path, log, limit_mb=limit_mb)
    if yeni_yol and Path(yeni_yol).exists():
        yeni_mb = dosya_boyutu_mb(yeni_yol)
        if yeni_mb < orig_mb:
            log(f"✅ Sıkıştırma sonucu: {orig_mb:.1f} MB → {yeni_mb:.1f} MB")
            if yeni_mb > limit_mb:
                warnings.append(f"⚠️ Sıkıştırma sonrası hâlâ {yeni_mb:.1f} MB > {limit_mb:.0f} MB; Telegram 413 riski sürüyor — kullanıcı bilgilendirilecek.")
            else:
                log(f"✅ Video sıkıştırılarak {yeni_mb:.1f} MB'e indirildi (limit {limit_mb:.0f} MB).")
            return yeni_yol
    return final_path


def _send_video_with_fallback(final_path: str, caption: str, log, warnings: list):
    t0 = time.perf_counter()
    try:
        resp = send_video(final_path, caption)
        _worker_record_delivery(log, "video", t0, time.perf_counter())
        return resp
    except RuntimeError as exc:
        _worker_record_delivery(log, "video", t0, time.perf_counter())
        msg = str(exc)
        if "413" in msg or "Too Large" in msg or "Entity Too Large" in msg:
            _log_and_ensure(log, warnings, f"⚠️ Telegram 413 (dosya çok büyük) alındı; ek sıkıştırma deneniyor: {msg[:180]}")
            try:
                # Hedef, yapılandırılmış limitin kendisidir (varsayılan 45 MB; resmî
                # sendVideo sınırı 50 MB ve multipart başlık payı bu tamponun içinde).
                c0 = time.perf_counter()
                fallback_path = _timed_action(
                    log, "Telegram 413 ek sıkıştırma",
                    lambda: telegram_limitine_sigdir(final_path, log, limit_mb=_telegram_video_limit_mb()),
                )
                c1 = time.perf_counter()
                _worker_record_compression_413(log, c0, c1)
                if fallback_path and Path(fallback_path).exists() and fallback_path != final_path:
                    new_mb = dosya_boyutu_mb(fallback_path)
                    log(f"🔁 Fallback sıkıştırma sonrası yeniden gönderiliyor: {new_mb:.1f} MB")
                    t2 = time.perf_counter()
                    try:
                        resp = send_video(fallback_path, caption)
                    finally:
                        _worker_record_delivery(log, "video", t2, time.perf_counter())
                    setter = diagnostic(getattr, log, "set_delivered_video", None)
                    if callable(setter):
                        diagnostic(setter, fallback_path)
                    _worker_stage(log, "compression", "done" if new_mb <= _telegram_video_limit_mb() else "warning",
                                  f"413 sonrası ek sıkıştırma: {new_mb:.1f} MB",
                                  meta={"outcome": "413_retry_succeeded"})
                    return resp
                _worker_stage(log, "compression", "failed", "413 sonrası ek sıkıştırma küçültemedi",
                              meta={"outcome": "413_retry_no_reduction"})
            except Exception as exc2:
                log(f"⚠️ Fallback sıkıştırma gönderimi de başarısız: {exc2}")
        raise


def _giris_videosu_uyarisi(path, log, warnings: list):
    try:
        size_mb = Path(path).stat().st_size / (1024 * 1024)
        if size_mb > float(TELEGRAM_INPUT_WARN_MB):
            _log_and_ensure(
                log, warnings,
                f"⚠️ Giriş videosu {size_mb:.1f} MB > {TELEGRAM_INPUT_WARN_MB} MB uyarı eşiği; çıkış videosu da büyük olma riski yüksek (kaynak: yüksek çözünürlük/uzun süre). Sıkıştırma gerekebilir.",
            )
    except Exception:
        pass


def _gemini_analiz_girdisi(path, log):
    """(analiz_yolu | None, bilgi) — Gemini'ye gidecek AYRI analiz kopyası.

    Orijinal dosya değişmez; kopya gerekmiyorsa/üretilemezse None döner ve
    çağıran orijinali kullanır. Final render/kapak bu kopyayı KULLANMAZ.
    """
    return _timed_action(
        log, "Gemini analiz kopyası",
        lambda: analiz_kopyasi_olustur(str(path), log),
    )


def _deliver_with_timing(key, label, callback, delivery_status, delivery_errors, log):
    started = time.perf_counter()
    _deliver_text_asset(key, label, callback, delivery_status, delivery_errors, log)
    ended = time.perf_counter()
    if not _worker_has_delivery_asset(log, key):
        _worker_record_delivery(log, key, started, ended)


def process(path):
    initial = send_message(_loading_text(0, "Video alındı, pipeline başlatılıyor..."))
    loading_id = initial["result"]["message_id"]
    step_status, warnings, errors, tone_key, selected_tone, log, progress = _setup_env(PIPELINE_STEPS, loading_id)

    # --- Kaynak ayrımı -------------------------------------------------------
    # orijinal  : render + kapak + süre + medya raporu (asla yeniden kodlanmaz)
    # analiz    : yalnızca Gemini'ye giden baytlar (gerekirse küçültülür)
    orijinal = Path(path)
    user_video_note = kullanici_notu_temizle(os.environ.get("VIDEO_ANALYSIS_NOTE", ""))
    router = None
    try:
        ac_started = time.perf_counter()
        analiz_yolu, analiz_bilgi = _gemini_analiz_girdisi(orijinal, log)
        analiz_bilgi = analiz_bilgi if isinstance(analiz_bilgi, dict) else {}
        if analiz_bilgi.get("gerekli"):
            ac_ended = time.perf_counter()
            rec_iv = diagnostic(getattr, log, "record_stage_interval", None)
            if callable(rec_iv):
                diagnostic(rec_iv, "analysis_copy", ac_started, ac_ended)
            _worker_stage(log, "analysis_copy", "done" if analiz_yolu else "warning",
                          f"{dosya_boyutu_mb(analiz_yolu):.1f} MB ({ac_ended - ac_started:.1f}s)" if analiz_yolu else "Üretilemedi; orijinal kullanılacak",
                          meta={"outcome": "created" if analiz_yolu else "fallback_original"})
        gemini_kaynagi = Path(analiz_yolu) if analiz_yolu else orijinal
        dikey_kompozisyon = bool(analiz_bilgi.get("dikey"))
        raw = gemini_kaynagi.read_bytes()
        duration = video_duration(orijinal)
        mime = mimetypes.guess_type(gemini_kaynagi.name)[0] or "video/mp4"
        log(
            f"🚀 PIPELINE INPUT | mode=video | file={orijinal.name} | gemini_kaynak={gemini_kaynagi.name} | "
            f"bytes={len(raw)} | duration={duration if duration is not None else 'unknown'}s | mime={mime} | "
            f"tone={tone_key} | update_id={_telegram_update_id() or 'unavailable'} | note_chars={len(user_video_note)}"
        )
        log(
            f"🎬 ÜRETİM KAYNAĞI: orijinal video ({dosya_boyutu_mb(orijinal):.1f} MB) — render ve kapak buradan üretilecek"
            + ("; 9:16 kompozisyon render sırasında uygulanacak." if dikey_kompozisyon else ".")
        )
        if analiz_yolu:
            log(f"🧪 GEMINI KAYNAĞI: analiz kopyası ({dosya_boyutu_mb(analiz_yolu):.1f} MB) — yalnızca analiz için, render kaynağı değil.")
        else:
            log("🧪 GEMINI KAYNAĞI: orijinal video (analiz kopyası gerekmedi/üretilemedi).")
            # Analiz kopyası yoksa Gemini orijinali alır; satır içi tavanı aşan dosya
            # sessizce inline denenmez, Files API ile yüklenir (bkz. core.router).
            if dosya_boyutu_mb(orijinal) > INLINE_VIDEO_MAKS_MB:
                log(f"☁️ Orijinal {dosya_boyutu_mb(orijinal):.1f} MB > {INLINE_VIDEO_MAKS_MB} MB satır içi tavanı: "
                    "Gemini analizi bu dosyayı Files API ile yükleyip aynı akışta kullanacak.")
        # Büyük giriş videosu erken uyarı: 413'ün en yaygın kaynağı yüksek çözünürlük + uzun süre
        _giris_videosu_uyarisi(orijinal, log, warnings)
        if user_video_note:
            # Not ham hâlde pipeline'a gider: etiket + öncelik kuralları tek kaynaktan
            # (core.prompts) üretilir ve her aşamanın promptuna aynı biçimde girer.
            log(f"📝 Kullanıcı notu alındı ({len(user_video_note)} karakter); Forensic→QA tüm aşamalara taşınacak.")
        else:
            log("📝 Kullanıcı notu gönderilmedi; üretim yalnız video gözlemi + araştırma ile ilerleyecek.")

        # SmartRouter analiz kopyasından SONRA kurulur: 12 dakikalık aşırı-yük
        # yeniden-deneme bütçesi (router._created_at) dönüşüm süresiyle erken tükenmez.
        router = SmartRouter()
        result = pipeline_calistir(router=router, video_bytes=raw, mime_type=mime, temp_input_video=str(orijinal), video_analiz_notlari=user_video_note, metin_uretim_notlari=user_video_note, sure_saniye=duration, icerik_tonu=selected_tone, secilen_ses_ingilizce="Autonoe", log_ekle=log, ilerlemeyi_guncelle=progress, dikey_kompozisyon=dikey_kompozisyon, gemini_dosya_yolu=str(gemini_kaynagi))
    except Exception as exc:
        _mark_production_end(log)
        _log_and_ensure(log, errors, f"❌ Pipeline exception: {type(exc).__name__}: {str(exc)[:300]}")
        _worker_finish_details(log)
        log.flush_progress()
        delivery_status = {"video": "not_available", "caption": "not_available", "threads": "not_available", "final_report": "sending"}
        err_result = {
            "secilen_ses_ingilizce": "Autonoe",
            "failure_reason": type(exc).__name__,
            "stage_results": _worker_detail_snapshot(log),
            "telegram_delivery_status": dict(delivery_status),
        }
        _worker_lock_live(log)
        fr_start = time.perf_counter()
        try:
            _send_final_report(loading_id, _final_report(step_status, warnings, errors, err_result, tone_key, kullanici_notu=user_video_note, timing=_worker_timing(log)))
            delivery_status["final_report"] = "delivered"
        except Exception as rep_exc:
            delivery_status["final_report"] = "failed"
            log(f"⚠️ Hata final raporu gönderilemedi: {type(rep_exc).__name__}: {str(rep_exc)[:180]}")
        finally:
            _worker_record_delivery(log, "final_report", fr_start, time.perf_counter())
        err_result["telegram_delivery_status"] = dict(delivery_status)
        del_st, del_det = _delivery_stage_status(delivery_status)
        _worker_stage(log, "delivery", del_st, del_det)
        err_result["stage_results"] = _worker_detail_snapshot(log)
        _worker_mark_finalized(log)
        _write_pipeline_result(
            _pipeline_result_document(
                orijinal.name, tone_key, result=err_result, warnings=warnings, errors=errors,
                run_status="pipeline_error", video_note=user_video_note,
                telegram_delivery_status=delivery_status,
                timing=_worker_timing(log), router=router, failure_reason=type(exc).__name__,
            ),
            log,
        )
        log.finish_timing("FAIL")
        raise

    # Pipeline çekirdek aşamalarını sosyal gönderim süresinden ayrı ölç.
    _mark_production_end(log)
    log.close_stage()
    log.flush_progress()
    final = result.get("final_video")
    if not final or not Path(final).exists():
        failure_reason = _infer_no_video_reason(result)
        _worker_finish_details(log)
        log.flush_progress()
        _log_and_ensure(log, errors, f"❌ Pipeline tamamlandı ancak final video üretilemedi ({failure_reason}).")
        delivery_status = {"video": "not_available", "caption": "not_available", "threads": "not_available", "final_report": "sending"}
        result["failure_reason"] = failure_reason
        result["stage_results"] = _worker_detail_snapshot(log)
        result["telegram_delivery_status"] = dict(delivery_status)
        _worker_lock_live(log)
        fr_start = time.perf_counter()
        try:
            _send_final_report(loading_id, _final_report(step_status, warnings, errors, result, tone_key, kullanici_notu=user_video_note, timing=_worker_timing(log)))
            delivery_status["final_report"] = "delivered"
        except Exception as exc:
            delivery_status["final_report"] = "failed"
            log(f"⚠️ Final rapor gönderilemedi: {type(exc).__name__}: {str(exc)[:180]}")
        finally:
            _worker_record_delivery(log, "final_report", fr_start, time.perf_counter())
        result["telegram_delivery_status"] = dict(delivery_status)
        del_st, del_det = _delivery_stage_status(delivery_status)
        _worker_stage(log, "delivery", del_st, del_det)
        result["stage_results"] = _worker_detail_snapshot(log)
        _worker_mark_finalized(log)
        _write_pipeline_result(
            _pipeline_result_document(
                orijinal.name, tone_key, result=result, warnings=warnings, errors=errors,
                run_status="no_final_video", video_note=user_video_note,
                telegram_delivery_status=delivery_status,
                timing=_worker_timing(log), router=router, failure_reason=failure_reason,
            ),
            log,
        )
        log.finish_timing("FAIL_NO_VIDEO")
        raise RuntimeError("Pipeline tamamlandı ancak final video üretilemedi.")

    # --- Telegram limiti için otomatik sıkıştırma (413'ün çözümü) ---
    try:
        limit_mb = _telegram_video_limit_mb()
        orig_mb = dosya_boyutu_mb(final)
        if orig_mb <= limit_mb:
            compressed = _telegram_video_boyutunu_dogrula_ve_sikistir(final, log, warnings)
            if compressed and compressed != final and Path(compressed).exists():
                final = compressed
                result["final_video"] = final
                try:
                    from core.media import medya_raporu as _medya_raporu
                    result["output_media"] = _medya_raporu(final, "OUTPUT (SIKIŞTIRILDI)", log)
                except Exception:
                    pass
                new_mb = dosya_boyutu_mb(final)
                _worker_stage(log, "compression", "done" if new_mb <= limit_mb else "warning",
                              f"{orig_mb:.1f} MB → {new_mb:.1f} MB",
                              meta={"outcome": "within_limit" if new_mb <= limit_mb else "over_limit"})
            else:
                _worker_stage(log, "compression", "skipped", f"Limit altında ({orig_mb:.1f} MB ≤ {limit_mb:.0f} MB)",
                              meta={"call_status": "skipped", "outcome": "passthrough"})
        else:
            _worker_stage(log, "compression", "running", f"{orig_mb:.1f} MB > {limit_mb:.0f} MB",
                          meta={"call_status": "running"})
            compressed = _timed_action(
                log, "Telegram video sıkıştırma",
                lambda: _telegram_video_boyutunu_dogrula_ve_sikistir(final, log, warnings),
            )
            if compressed and compressed != final and Path(compressed).exists():
                final = compressed
                result["final_video"] = final
                try:
                    from core.media import medya_raporu as _medya_raporu
                    result["output_media"] = _medya_raporu(final, "OUTPUT (SIKIŞTIRILDI)", log)
                except Exception:
                    pass
                new_mb = dosya_boyutu_mb(final)
                if new_mb <= limit_mb:
                    _worker_stage(log, "compression", "done", f"{orig_mb:.1f} MB → {new_mb:.1f} MB",
                                  meta={"call_status": "completed", "outcome": "within_limit"})
                else:
                    _worker_stage(log, "compression", "warning", f"{orig_mb:.1f} MB → {new_mb:.1f} MB (hâlâ > {limit_mb:.0f} MB)",
                                  meta={"call_status": "completed", "outcome": "over_limit"})
            else:
                _worker_stage(log, "compression", "failed", f"Sıkıştırılamadı ({orig_mb:.1f} MB > {limit_mb:.0f} MB)",
                              meta={"call_status": "failed", "outcome": "no_reduction"})
    except Exception as exc:
        _worker_stage(log, "compression", "failed", f"Boyut kontrolü başarısız ({type(exc).__name__})",
                      meta={"call_status": "failed", "outcome": "error", "error_type": type(exc).__name__})
        log(f"⚠️ Telegram sıkıştırma kontrolü atlandı: {type(exc).__name__}: {str(exc)[:180]}")

    # Kök neden (Ocak 2026 raporu): TTS/render hiç çalışmadığı halde rapor
    # "TTS gerçek WAV süresi doğrulandı" basıyordu. Varsayılan artık nötr;
    # yalnız gerçekten doğrulanmış bir ses dosyası varsa iddia edilir.
    senkron_uyarisi = next((x for x in warnings if "senkron" in x.lower() or "süre uyumu" in x.lower()), "")
    if senkron_uyarisi:
        result["sync_note"] = senkron_uyarisi
    elif result.get("sync_note"):
        # Üretim katmanı gerçek WAV ölçümünü yaptıysa kanıtı o taşır.
        result["sync_note"] = str(result["sync_note"])
    else:
        result["sync_note"] = _senkron_varsayilani(result)
    caption, hashtags, threads = _ensure_social_outputs(result, warnings)
    caption_mesaji = _caption_mesaji(caption, hashtags)
    delivery_status = {"video": "pending", "caption": "pending", "threads": "pending", "final_report": "pending"}
    delivery_errors = []
    _worker_stage(log, "delivery", "running")
    _deliver_with_timing("video", "Telegram video",
                         lambda: _timed_action(log, "Telegram final video upload", lambda: _send_video_with_fallback(final, "", log, warnings)),
                         delivery_status, delivery_errors, log)
    getter_dv = diagnostic(getattr, log, "get_delivered_video", None)
    alt_video = diagnostic(getter_dv) if callable(getter_dv) else None
    if alt_video and alt_video != final and Path(alt_video).exists():
        final = alt_video
        result["final_video"] = final
        try:
            from core.media import medya_raporu as _medya_raporu
            result["output_media"] = _medya_raporu(final, "OUTPUT (413 SIKIŞTIRILDI)", log)
        except Exception:
            pass
    if caption_mesaji and not _social_quarantined(result, "caption"):
        _deliver_with_timing("caption", "Telegram Caption",
                             lambda: _timed_action(log, "Telegram açıklama mesajı", lambda: _send_telegram_text(caption_mesaji)),
                             delivery_status, delivery_errors, log)
    else:
        delivery_status["caption"] = "quarantined" if _social_quarantined(result, "caption") else "not_available"
    if threads and not _social_quarantined(result, "threads"):
        _deliver_with_timing("threads", "Telegram Threads metni",
                             lambda: _timed_action(log, "Telegram Threads mesajı", lambda: _send_telegram_text(_threads_message(threads))),
                             delivery_status, delivery_errors, log)
    else:
        delivery_status["threads"] = "quarantined" if _social_quarantined(result, "threads") else "not_available"
    errors.extend(delivery_errors)
    del_st, del_det = _delivery_stage_status(delivery_status, exclude=("final_report",))
    _worker_stage(log, "delivery", del_st, del_det)
    _worker_finish_details(log)
    _worker_lock_live(log)
    delivery_status["final_report"] = "sending"
    result["stage_results"] = _worker_detail_snapshot(log)
    result["telegram_delivery_status"] = dict(delivery_status)
    fr_start = time.perf_counter()
    try:
        _timed_action(log, "Telegram final rapor mesajı", lambda: _send_final_report(loading_id, _final_report(step_status, warnings, errors, result, tone_key, kullanici_notu=user_video_note, timing=_worker_timing(log))))
        delivery_status["final_report"] = "delivered"
    except Exception as exc:
        delivery_status["final_report"] = "failed"
        log(f"⚠️ Final rapor tamamen gönderilemedi: {type(exc).__name__}: {str(exc)[:180]}")
    finally:
        _worker_record_delivery(log, "final_report", fr_start, time.perf_counter())
    result["telegram_delivery_status"] = dict(delivery_status)
    final_del_st, final_del_det = _delivery_stage_status(delivery_status)
    _worker_stage(log, "delivery", final_del_st, final_del_det)
    result["stage_results"] = _worker_detail_snapshot(log)
    _worker_mark_finalized(log)

    _write_pipeline_result(
        _pipeline_result_document(
            orijinal.name, tone_key, result=result, warnings=warnings, errors=errors,
            run_status="telegram_delivery_error" if delivery_errors else "success", video_note=user_video_note,
            caption=caption, caption_telegram=caption_mesaji, threads=threads,
            telegram_delivery_status=delivery_status,
            timing=_worker_timing(log), router=router,
        ),
        log,
    )
    log.finish_timing("SUCCESS_WITH_DELIVERY_ERRORS" if delivery_errors or delivery_status["final_report"] == "failed" else "SUCCESS")


def process_text(text):
    text = (text or "").strip()
    initial = send_message(_loading_text(0, "Metin alındı, text-only pipeline başlatılıyor...", steps=TEXT_PIPELINE_STEPS))
    loading_id = initial["result"]["message_id"]
    step_status, warnings, errors, tone_key, selected_tone, log, progress = _setup_env(TEXT_PIPELINE_STEPS, loading_id)
    log(f"🚀 PIPELINE INPUT | mode=text | text_chars={len(text)} | tone={tone_key} | update_id={_telegram_update_id() or 'unavailable'}")
    router = None
    try:
        router = SmartRouter()
        result = metin_pipeline_calistir(router=router, metin=text, icerik_tonu=selected_tone, secilen_ses_ingilizce="Autonoe", log_ekle=log, ilerlemeyi_guncelle=progress)
    except Exception as exc:
        _mark_production_end(log)
        _log_and_ensure(log, errors, f"❌ Text pipeline exception: {type(exc).__name__}: {str(exc)[:300]}")
        _worker_finish_details(log)
        log.flush_progress()
        delivery_status = {
            "caption": "not_available",
            "title_options": "not_available",
            "threads": "not_available",
            "voiceover": "not_available",
            "tts_wave": "not_available",
            "final_report": "sending",
        }
        err_result = {
            "secilen_ses_ingilizce": "Autonoe",
            "failure_reason": type(exc).__name__,
            "stage_results": _worker_detail_snapshot(log),
            "telegram_delivery_status": dict(delivery_status),
        }
        _worker_lock_live(log)
        fr_start = time.perf_counter()
        try:
            _send_final_report(
                loading_id,
                _text_final_report(step_status, warnings, errors, err_result, tone_key, delivery_status, timing=_worker_timing(log)),
            )
            delivery_status["final_report"] = "delivered"
        except Exception as rep_exc:
            delivery_status["final_report"] = "failed"
            log(f"⚠️ Text-mode hata final raporu gönderilemedi: {type(rep_exc).__name__}: {str(rep_exc)[:180]}")
        finally:
            _worker_record_delivery(log, "final_report", fr_start, time.perf_counter())
        err_result["telegram_delivery_status"] = dict(delivery_status)
        del_st, del_det = _delivery_stage_status(delivery_status)
        _worker_stage(log, "delivery", del_st, del_det)
        err_result["stage_results"] = _worker_detail_snapshot(log)
        _worker_mark_finalized(log)
        _write_pipeline_result(
            _pipeline_result_document(
                "text", tone_key, result=err_result, warnings=warnings, errors=errors,
                run_status="pipeline_error", telegram_delivery_status=delivery_status,
                timing=_worker_timing(log), router=router, failure_reason=type(exc).__name__,
            ),
            log,
        )
        log.finish_timing("FAIL")
        raise

    _mark_production_end(log)
    log.close_stage()
    log.flush_progress()
    caption, hashtags, threads = _ensure_social_outputs(result, warnings)
    qa_res = result.get("qa_result") if isinstance(result.get("qa_result"), dict) else {}
    if not result.get("qa_pass"):
        if qa_res.get("qa_skipped"):
            step_status[6] = "⏭️"
        elif qa_res.get("qa_unavailable"):
            step_status[6] = "❓"
        elif step_status.get(6) in (None, "⚪", "🟢"):
            step_status[6] = "🔴"
        # TTS zaten çalıştıysa adım 8 (index 7) ikonunu ⏭️ ile ezme.
        if step_status.get(7) in (None, "⚪"):
            step_status[7] = "⚪"
    elif not (result.get("ses_basarili") and result.get("ses_dosyasi") and os.path.isfile(result.get("ses_dosyasi"))):
        if step_status.get(7) in (None, "⚪", "🟢"):
            step_status[7] = "⚠️"

    delivery_status = {
        "caption": "pending",
        "title_options": "pending",
        "threads": "pending",
        "voiceover": "pending",
        "tts_wave": "pending",
    }
    delivery_errors = []

    _worker_stage(log, "delivery", "running")
    caption_message = _text_caption_message(caption, hashtags)
    if caption_message and not _social_quarantined(result, "caption"):
        _deliver_with_timing(
            "caption", "caption + hashtag",
            lambda: _timed_action(log, "Telegram caption + hashtag", lambda: _send_telegram_text(caption_message)),
            delivery_status, delivery_errors, log,
        )
    else:
        delivery_status["caption"] = "quarantined" if _social_quarantined(result, "caption") else "not_available"

    title_message = _format_title_options(result.get("kapak_basliklari") or [])
    if _kapak_dogrulanmadi(result):
        title_message += "\n\n⚠️ Kapak başlığı doğrulanmadı; bunlar yalnızca alternatiflerdir."
    _deliver_with_timing(
        "title_options", "kapak başlığı alternatifleri",
        lambda: _timed_action(log, "Telegram kapak başlığı alternatifleri", lambda: _send_telegram_text(title_message)),
        delivery_status, delivery_errors, log,
    )

    thread_message = _threads_message(threads)
    if thread_message and not _social_quarantined(result, "threads"):
        _deliver_with_timing(
            "threads", "Threads metni",
            lambda: _timed_action(log, "Telegram Threads metni", lambda: _send_telegram_text(thread_message)),
            delivery_status, delivery_errors, log,
        )
    else:
        delivery_status["threads"] = "quarantined" if _social_quarantined(result, "threads") else "not_available"

    voiceover_message = _text_voiceover_message(result)
    if voiceover_message:
        _deliver_with_timing(
            "voiceover", "seslendirme metni",
            lambda: _timed_action(log, "Telegram seslendirme metni", lambda: _send_telegram_text(voiceover_message)),
            delivery_status, delivery_errors, log,
        )
    else:
        delivery_status["voiceover"] = "not_available"

    tts_path = result.get("ses_dosyasi")
    if result.get("ses_basarili") and tts_path and os.path.isfile(tts_path):
        _deliver_with_timing(
            "tts_wave", "TTS WAV dosyası",
            lambda: _timed_action(
                log,
                "Telegram TTS WAV belge yükleme",
                lambda: send_document(
                    tts_path,
                    "Text-mode TTS WAV; dosya belge olarak eklendi, audio formatına dönüştürülmedi.",
                ),
            ),
            delivery_status, delivery_errors, log,
        )
    else:
        delivery_status["tts_wave"] = "not_available"

    del_st, del_det = _delivery_stage_status(delivery_status)
    _worker_stage(log, "delivery", del_st, del_det)
    _worker_finish_details(log)
    _worker_lock_live(log)
    errors.extend(delivery_errors)
    delivery_status["final_report"] = "sending"
    result["stage_results"] = _worker_detail_snapshot(log)
    result["telegram_delivery_status"] = dict(delivery_status)
    fr_start = time.perf_counter()
    try:
        final_report = _text_final_report(step_status, warnings, errors, result, tone_key, delivery_status, timing=_worker_timing(log))
        _timed_action(log, "Telegram text-only final raporu", lambda: _send_final_report(loading_id, final_report))
        delivery_status["final_report"] = "delivered"
    except Exception as exc:
        delivery_status["final_report"] = "failed"
        detail = f"Final rapor: {type(exc).__name__}: {str(exc)[:180]}"
        errors.append(detail)
        delivery_errors.append(detail)
        log(f"⚠️ Text-mode final rapor gönderilemedi: {type(exc).__name__}: {str(exc)[:180]}")
    finally:
        _worker_record_delivery(log, "final_report", fr_start, time.perf_counter())
    result["telegram_delivery_status"] = dict(delivery_status)
    final_del_st, final_del_det = _delivery_stage_status(delivery_status)
    _worker_stage(log, "delivery", final_del_st, final_del_det)
    result["stage_results"] = _worker_detail_snapshot(log)
    _worker_mark_finalized(log)

    run_status = "telegram_delivery_error" if delivery_errors else "success"
    _write_pipeline_result(
        _pipeline_result_document(
            "text", tone_key, result=result, warnings=warnings, errors=errors,
            run_status=run_status, caption=caption, threads=threads,
            telegram_delivery_status=delivery_status, timing=_worker_timing(log), router=router,
        ),
        log,
    )
    log.finish_timing("SUCCESS" if not delivery_errors else "SUCCESS_WITH_DELIVERY_ERRORS")


def main():
    video_files = [Path(x.strip()) for x in os.environ.get("VIDEO_FILES", "").split(",") if x.strip()]
    text_input = os.environ.get("TEXT_INPUT", "").strip()
    if video_files:
        for path in video_files:
            print(f"Processing video: {path}", flush=True)
            process(path)
    elif text_input:
        process_text(text_input)
    else:
        raise RuntimeError("VIDEO_FILES veya TEXT_INPUT bulunamadı.")


if __name__ == "__main__":
    main()

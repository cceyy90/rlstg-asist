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
from core.pipeline import CAPTION_AZAM_KARAKTER, MAX_QA_REGEN, SOCIAL_QA_EXTRA_REGEN, pipeline_calistir, metin_pipeline_calistir
from core.router import INLINE_VIDEO_MAKS_MB, SmartRouter
from core.media import video_suresini_al, dosya_boyutu_mb, telegram_limitine_sigdir
from core.prompts import kullanici_notu_temizle
from core.production_metrics import diagnostic, editorial_trace, production_metrics, usage_snapshot
from core.dikey import analiz_kopyasi_olustur
from core.social_fallbacks import looks_like_artifact, text as _text
from telegram.final_artifact import ArtifactConflictError

_DELIVERY_CONTEXT = None

# P1-4: kurtarılabilir final video deposu. Kök, DATA_DIR altındadır (geçici iş
# klasörünün DIŞINDA), böylece parent worker'ın güvenli rmtree temizliği final
# videoyu silemez. Testler bu değeri izole bir dizine yönlendirir.
FINAL_ARTIFACT_ROOT = Path(__file__).resolve().parent.parent / "data" / "final_artifacts"
_FINAL_ARTIFACT_STORE = None
# P1-4: parent worker'ın geçici klasörü silmeden ÖNCE okuyacağı işaret dosyası.
# İş klasörünün (TMPDIR) içine yazılır; parent temizliği final videoyu yalnız
# "preserved" durumunda silebilir.
PRESERVE_MARKER_NAME = ".rlstg_final_artifact.json"
MARKER_SCHEMA_VERSION = 1


def _final_artifact_store():
    """Depoyu tembel kurar; kurulamazsa None (üretim/teslimat asla durmaz)."""
    global _FINAL_ARTIFACT_STORE
    if _FINAL_ARTIFACT_STORE is None:
        try:
            from telegram.final_artifact import FinalArtifactStore
            _FINAL_ARTIFACT_STORE = FinalArtifactStore(FINAL_ARTIFACT_ROOT)
        except Exception as exc:
            _log_raw(f"Kurtarılabilir artefakt deposu açılamadı: {type(exc).__name__}: {exc}")
            return None
    return _FINAL_ARTIFACT_STORE


def _log_raw(text):
    """log() kullanılamayan yerlerde güvenli, token'sız düz log."""
    try:
        print(_scrub(text), flush=True)
    except Exception:
        pass


def _preserve_final_video(final_path, log):
    """Final videoyu teslimattan ÖNCE kurtarılabilir depoya alır (P1-4).

    Dönüş: manifest sözlüğü ya da None (zamanlanmış görev yok / depo kurulamadı).
    Kayıt, görev kimliğiyle delivery ledger'a da yazılır; böylece bot yeniden
    başlasa da dosya↔görev ilişkisi korunur.
    """
    context = _delivery_context()
    if not context:
        return None
    store = _final_artifact_store()
    if store is None:
        return None
    task_id = str(os.environ.get("DELIVERY_TASK_ID", "")).strip()
    if not task_id:
        return None
    try:
        basladi = time.monotonic()
        manifest = store.preserve(
            final_path, task_id,
            chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
            mode="AUTO",
            delivery_status="pending",
        )
        sure = time.monotonic() - basladi
        log(
            f"🗄️ Final video kurtarılabilir depoya alındı "
            f"({manifest.get('placement')}, {manifest.get('size_bytes', 0)} bayt, "
            f"sha256={str(manifest.get('sha256'))[:12]}…, {sure:.2f}s)."
        )
        try:
            from telegram.final_artifact import artifact_ledger_record
            context[0].record_recoverable_artifact(
                artifact_ledger_record(manifest, "preserved"), "preserved",
            )
        except Exception as exc:
            log(f"⚠️ Kurtarılabilir artefakt defteri yazılamadı: {type(exc).__name__}: {exc}")
        return manifest
    except ArtifactConflictError as exc:
        # P2-1: aynı görev için DOĞRULANMIŞ farklı bir artefakt var. Yeni içerik
        # kaydedilmedi; depodaki sağlam kopya korunur ve döndürülür ki işaret ve
        # teslimat defteri gerçekten korunan dosyayı göstersin. Üretim/teslimat
        # durmaz (kontrollü sonuç).
        log(f"⚠️ Final video kaydedilmedi: bu görev için doğrulanmış farklı bir kopya "
            f"zaten var; MEVCUT kopya korundu, yeni icerik reddedildi "
            f"(görev={task_id}): {_scrub(str(exc))[:200]}")
        try:
            return store.read(task_id)
        except Exception as okuma_exc:
            log(f"⚠️ Korunan artefakt kaydı okunamadı: {type(okuma_exc).__name__}")
            return None
    except Exception as exc:
        # Kurtarma kaydı kurulamazsa üretim/teslimat yine de devam eder.
        log(f"⚠️ Final video kurtarılabilir depoya alınamadı: {type(exc).__name__}: {exc}")
        return None


def _marker_path():
    """İş klasöründeki (TMPDIR) koruma işaretinin yolu.

    Parent worker iş klasörünü ``TMPDIR`` ile verir; işaret tam olarak o klasöre
    yazılmalıdır (aksi hâlde parent temizliği onu göremez).
    """
    kok = os.environ.get("TMPDIR") or tempfile.gettempdir()
    return Path(kok) / PRESERVE_MARKER_NAME


def _write_final_artifact_marker(final_path, manifest, log):
    """Final videonun koruma durumunu iş klasörüne yazar (P1-4).

    ``state``:
      * ``preserved``   — dosya kurtarılabilir depoda DOĞRULANMIŞ olarak duruyor;
        parent worker klasörü güvenle silebilir (mevcut temizlik korunur).
      * ``unprotected`` — koruma kurulamadı; parent temizliği dosyayı kurtarmadan
        SİLMEMELİ. İşaret, watchdog/başlangıç temizliği için de kanıttır.

    İşaret yazılamazsa üretim/teslimat durmaz: parent worker o durumda depoyu ve
    iş klasörünü kendisi denetler (fail-safe).
    """
    durum = "preserved" if manifest else "unprotected"
    try:
        kaynak = Path(final_path)
        sha = str((manifest or {}).get("sha256") or "")
        boyut = int((manifest or {}).get("size_bytes") or 0)
        # Ad, kayıttaki dosyayı gösterir: çakışma durumunda korunan dosya (A)
        # yeni aday (B) değil; işaret ad↔hash tutarlı kalır (P2-1).
        kaynak_adi = str((manifest or {}).get("source_name") or "") or kaynak.name
        if not sha:
            from telegram.final_artifact import sha256_of
            sha = sha256_of(kaynak)
            boyut = kaynak.stat().st_size
        from telegram.delivery_ledger import _atomic_json
        _atomic_json(_marker_path(), {
            "schema_version": MARKER_SCHEMA_VERSION,
            "state": durum,
            "task_id": str(os.environ.get("DELIVERY_TASK_ID", "")).strip(),
            "source_name": kaynak_adi,
            "sha256": sha,
            "size_bytes": boyut,
            "created_at": time.time(),
        })
        if durum == "unprotected":
            log("⚠️ Final video kurtarılabilir depoya alınamadı; iş klasörü "
                "parent worker tarafından korunacak (dosya silinmeyecek).")
    except Exception as exc:
        log(f"⚠️ Final video koruma işareti yazılamadı: {type(exc).__name__}: {exc}")


def _finalize_final_video_artifact(manifest, delivery_status, log):
    """Teslimat sonucuna göre korunan kopyayı bırakır ya da KORUR (P1-4).

    * Video teslim edildi  → korunan kopya silinir (mevcut güvenli temizlik).
    * Kesin ret / belirsiz → kopya KORUNUR; belirsiz sonuçta otomatik tekrar
      gönderim yapılmaz (çift gönderim riski).
    """
    if not manifest:
        return
    store = _final_artifact_store()
    if store is None:
        return
    task_id = str(manifest.get("task_id") or "")
    if not task_id:
        return
    video_status = str((delivery_status or {}).get("video") or "pending")
    try:
        from telegram.final_artifact import artifact_ledger_record
        if video_status == "delivered":
            guncel = store.mark_delivery(task_id, "delivered")
            store.release(task_id, reason="delivered")
            kayit = artifact_ledger_record(guncel, "released")
        else:
            durum = "failed_definitive" if video_status in {"failed"} else "ambiguous"
            if video_status not in {"failed", "ambiguous"}:
                durum = "pending"
            guncel = store.mark_delivery(task_id, durum)
            kayit = artifact_ledger_record(guncel, "preserved")
            retention_days = max(0.0, (float(guncel.get("retention_until") or 0.0) - time.time()) / 86400)
            log(
                f"🗄️ Final video teslim edilemedi ({video_status}); kurtarılabilir kopya "
                f"korundu (görev={task_id}, ~{retention_days:.0f} gün). Otomatik tekrar "
                "gönderim yapılmadı."
            )
        context = _delivery_context()
        if context:
            context[0].record_recoverable_artifact(kayit, kayit["status"])
    except Exception as exc:
        log(f"⚠️ Kurtarılabilir artefakt kapanışı yazılamadı: {type(exc).__name__}: {exc}")


def _delivery_context():
    global _DELIVERY_CONTEXT
    if _DELIVERY_CONTEXT is None:
        from telegram.delivery_ledger import delivery_context_from_env
        _DELIVERY_CONTEXT = delivery_context_from_env() or False
    return None if _DELIVERY_CONTEXT is False else _DELIVERY_CONTEXT


def _delivery_initialize_assets(statuses):
    context = _delivery_context()
    if context:
        context[0].initialize_assets(statuses)


def _delivery_set_report_update_status(status, error_type=None):
    context = _delivery_context()
    if context:
        context[0].set_report_update_status(status, error_type=error_type)


class TelegramDeliveryError(RuntimeError):
    def __init__(self, message, status_code=None, ambiguous=False):
        super().__init__(message)
        self.status_code = status_code
        self.ambiguous = ambiguous


def _require_current_lease():
    context = _delivery_context()
    if context and not context[1]():
        raise TelegramDeliveryError("Production lease is no longer valid; Telegram action blocked.", ambiguous=True)
    return context


def _tracked_telegram_request(endpoint, *, data, files=None, timeout=60,
                              delivery_key=None, part_index=0, part_count=1, allow_retry=False):
    context = _require_current_lease()
    ledger = validator = None
    started = False
    finished = False
    if context and delivery_key:
        ledger, validator = context
        ledger.begin(delivery_key, part_index, part_count, lease_valid=validator, allow_retry=allow_retry)
        started = True
    try:
        response = requests.post(f"{_base()}/{endpoint}", data=data, files=files, timeout=timeout)
        if not response.ok:
            error = _telegram_api_hatasi(response, endpoint)
            status = getattr(error, "status_code", None)
            result_status = "failed_definitive" if status in {400, 401, 403, 404, 413, 429} else "ambiguous"
            if ledger:
                ledger.finish(delivery_key, part_index, result_status, http_status=status,
                              error_type=type(error).__name__)
                finished = True
            raise error
        try:
            payload = response.json()
        except Exception as exc:
            raise TelegramDeliveryError(f"Telegram {endpoint}: invalid JSON response", ambiguous=True) from exc
        result = payload.get("result") if isinstance(payload, dict) else None
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if (not isinstance(payload, dict) or payload.get("ok") is not True
                or type(message_id) is not int or message_id <= 0):
            raise TelegramDeliveryError(f"Telegram {endpoint}: success response could not be verified", ambiguous=True)
        if ledger:
            ledger.finish(delivery_key, part_index, "delivered", message_id=message_id,
                          http_status=response.status_code)
            finished = True
        return payload
    except Exception as exc:
        if ledger and started and not finished:
            try:
                ledger.finish(delivery_key, part_index, "ambiguous",
                              http_status=getattr(exc, "status_code", None),
                              error_type=type(exc).__name__)
            except Exception:
                pass
        raise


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
    """URL/token içermeyen, HTTP durum kodunu koruyan güvenli hata."""
    try:
        aciklama = str((r.json() or {}).get("description") or "")
    except Exception:
        aciklama = ""
    return TelegramDeliveryError(
        f"Telegram {eylem} başarısız: HTTP {r.status_code} {aciklama[:200]}".strip(),
        status_code=r.status_code,
        ambiguous=int(r.status_code) >= 500 or int(r.status_code) in {408, 425},
    )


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


def _worker_stage(log, name, status, detail=""):
    callback = getattr(log, "stage", None)
    if callable(callback):
        diagnostic(callback, name, status, detail)


def _worker_finish_details(log):
    callback = getattr(log, "finish_details", None)
    if callable(callback):
        diagnostic(callback)


def _worker_detail_snapshot(log):
    callback = getattr(log, "detail_snapshot", None)
    return diagnostic(callback) if callable(callback) else {}


def _worker_timing(log):
    getter = diagnostic(getattr, log, "timing_snapshot", None)
    return diagnostic(getter) if callable(getter) else None


def _mark_production_end(log):
    marker = diagnostic(getattr, log, "mark_production_end", None)
    if callable(marker):
        diagnostic(marker)


def _pipeline_result_document(source, tone_key, result=None, warnings=None, errors=None,
                              run_status="success", video_note="", caption=None,
                              caption_telegram=None, threads=None,
                              telegram_delivery_status=None, telegram_update_id=None, timing=None, router=None):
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
        document["candidate_selection"] = {
            **{k: v for k, v in selection.items() if k != "candidates"},
            "counter_scope": "logical agent invocations; not network/API call counts or SDK-internal retries",
            "candidates": [
                {k: v for k, v in candidate.items() if k != "script"}
                for candidate in (selection.get("candidates") or []) if isinstance(candidate, dict)
            ],
        }
    contract = duo_script.get("contract") if isinstance(duo_script.get("contract"), dict) else {}
    plan = result.get("duo_plan") if isinstance(result.get("duo_plan"), dict) else {}
    duo_mode = str(contract.get("mode") or plan.get("mode") or "").upper() == "DUO"
    if duo_mode and (duo_script.get("candidate_diagnostics") or duo_script.get("critic") or duo_script.get("quality_failure")):
        document["duo_quality_diagnostics"] = {
            "counter_scope": "logical agent invocations; not network/API call counts or SDK-internal retries",
            "candidates": duo_script.get("candidate_diagnostics", []),
            "candidate_summary": _duo_aday_ozeti(result),
            "final_critic": duo_script.get("critic", {}),
            "quality_failure": duo_script.get("quality_failure", {}),
        }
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


def send_message(text, *, delivery_key=None, part_index=0, part_count=1, allow_retry=False):
    if len(text.encode("utf-16-le")) // 2 > TELEGRAM_TEXT_LIMIT:
        raise ValueError("Telegram mesajı çok uzun; parçalanmalı.")
    return _tracked_telegram_request(
        "sendMessage", data={"chat_id": _chat_id(), "text": text}, timeout=60,
        delivery_key=delivery_key, part_index=part_index, part_count=part_count,
        allow_retry=allow_retry,
    )


def edit_message(message_id, text):
    _require_current_lease()
    if len(text.encode("utf-16-le")) // 2 > TELEGRAM_TEXT_LIMIT:
        raise ValueError("Telegram mesajı çok uzun; parçalanmalı.")
    r = requests.post(f"{_base()}/editMessageText", data={"chat_id": _chat_id(), "message_id": message_id, "text": text}, timeout=60)
    if not r.ok:
        raise _telegram_api_hatasi(r, "editMessageText")
    payload = r.json()
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise TelegramDeliveryError("Telegram editMessageText response could not be verified", ambiguous=True)
    return payload


def delete_message(message_id):
    """Delete one known message id created by this pipeline in the configured chat."""
    _require_current_lease()
    if not message_id:
        return False
    response = requests.post(
        f"{_base()}/deleteMessage",
        data={"chat_id": _chat_id(), "message_id": int(message_id)},
        timeout=30,
    )
    if not response.ok:
        raise _telegram_api_hatasi(response, "deleteMessage")
    payload = response.json()
    if payload.get("ok") is not True:
        raise RuntimeError("Telegram deleteMessage başarısız.")
    return True


def send_video(path, caption, *, delivery_key=None, part_index=0, part_count=1, allow_retry=False):
    caption = str(caption or "")
    if len(caption) > TELEGRAM_VIDEO_CAPTION_LIMIT:
        raise ValueError("Video caption exceeds Telegram's limit; refusing to truncate QA-approved text.")
    with open(path, "rb") as fh:
        return _tracked_telegram_request(
            "sendVideo", data={"chat_id": _chat_id(), "caption": caption},
            files={"video": (Path(path).name, fh, "video/mp4")}, timeout=300,
            delivery_key=delivery_key, part_index=part_index, part_count=part_count,
            allow_retry=allow_retry,
        )


def send_document(path, caption="", *, delivery_key=None, part_index=0, part_count=1, allow_retry=False):
    """Upload an arbitrary file as a document (not as assumed audio media)."""
    path = Path(path)
    mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    with path.open("rb") as handle:
        return _tracked_telegram_request(
            "sendDocument",
            data={"chat_id": _chat_id(), "caption": str(caption or "")[:TELEGRAM_VIDEO_CAPTION_LIMIT]},
            files={"document": (path.name, handle, mime_type)}, timeout=300,
            delivery_key=delivery_key, part_index=part_index, part_count=part_count,
            allow_retry=allow_retry,
        )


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
    """Return concise media diagnostics without pretending a WAV has video FPS."""
    lines = []
    for warning in warnings:
        value = str(warning)
        if value.startswith("📐 TTS ") and ": ? | ? FPS |" in value:
            value = value.replace(": ? | ? FPS |", ": N/A (ses dosyası) |", 1)
        if value.startswith("📐 ") or value.startswith("🎚️ "):
            lines.append(value)
    return lines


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
    if not candidates:
        return None
    writer_only = sum(1 for c in candidates if c.get("writer_result") in {"api_error", "empty_response"})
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
    accepted = [c.get("candidate_number") for c in candidates if c.get("decision") == "accepted"]
    # BULGU D: Writer çağrısı, GERÇEK aday sayısı ve TTS denemesi ayrı alanlardır.
    # TTS yeniden denemesi yeni aday üretmez; dış döngü bütçeyi sıfırlamaz.
    metrik = script.get("production_metrics") if isinstance(script.get("production_metrics"), dict) else {}
    writer_calls = metrik.get("writer_calls")
    tts_attempts = metrik.get("tts_attempts")
    return {
        "total": len(candidates),
        "writer_calls": int(writer_calls) if isinstance(writer_calls, int) else len(candidates),
        "candidate_budget": metrik.get("candidate_budget"),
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
    parcalar = [f"{ozet['total']} aday (en fazla 3)", f"Writer çağrısı: {ozet['writer_calls']}",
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


def _qa_final_label(result):
    qa = result.get("qa_result") if isinstance(result.get("qa_result"), dict) else {}
    if qa.get("qa_unavailable"):
        if qa.get("core_qa_from_previous_round") and result.get("qa_pass"):
            quarantined = [asset for asset in ("caption", "threads") if _social_quarantined(result, asset)]
            return f"KISMİ (son QA doğrulanamadı; {', '.join(quarantined)} karantinada, gönderilmedi)"
        return f"FAIL (QA doğrulanamadı: {qa.get('qa_error_type') or 'unknown'})"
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
    return _compact_report_lines(lines[:limit], max_chars=220)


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
    if not candidates:
        return []
    lines = ["🎭 DUO ADAY TEŞHİSİ"]
    for candidate in candidates[:3]:
        if not isinstance(candidate, dict):
            continue
        number = candidate.get("candidate_number", "?")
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
        f"⏱️ Üretim: {seconds(production)} | toplam duvar: {seconds(measured_timing.get('wall_time_seconds'))} | "
        f"format: {shown(metrics.get('selected_format'))} | segment: {shown(metrics.get('segment_count'))} | konuşma bloğu: {shown(tts.get('tts_part_count'))}",
        f"🎙️ TTS: {shown(tts.get('status'))} | model: {shown(tts.get('model'))} | fallback: {shown(fallback.get('status'))} | "
        f"API: {seconds(tts.get('api_seconds'))} | WAV hazırlık: {seconds(tts.get('wav_preparation_seconds'))} | WAV: {seconds(tts.get('wav_duration_seconds'))}",
    ]
    stages = measured_timing.get("stages") if isinstance(measured_timing.get("stages"), list) else []
    if stages:
        stage_summary = " | ".join(
            f"{item.get('name', 'Aşama')}: {seconds(item.get('seconds'))}"
            for item in stages if isinstance(item, dict)
        )
        if stage_summary:
            lines.append("🧭 Aşama süreleri: " + stage_summary)
    records = usage.get("records") if isinstance(usage.get("records"), list) else []
    if records:
        profiles, models, total_tokens = {}, set(), 0
        for record in records:
            if not isinstance(record, dict):
                continue
            profile = str(record.get("profile") or "unknown")
            profiles[profile] = profiles.get(profile, 0) + 1
            if record.get("model"):
                models.add(str(record["model"]))
            token_data = record.get("usage") if isinstance(record.get("usage"), dict) else {}
            count = token_data.get("total_token_count")
            if isinstance(count, int) and not isinstance(count, bool):
                total_tokens += count
        lines.append(
            f"📡 Model çağrıları: {sum(profiles.values())} gözlenen ({shown(usage.get('status'))}) | "
            + ", ".join(f"{name}: {count}" for name, count in sorted(profiles.items()))
            + f" | token: {total_tokens if total_tokens else 'ölçülemedi'}"
        )
        if models:
            lines.append("🤖 Kullanılan modeller: " + ", ".join(sorted(models)))
        if usage.get("dropped"):
            lines.append(f"⚠️ Kullanım kaydı tamponundan düşen kayıt: {usage.get('dropped')}")
    lines.append(
        "ℹ️ SDK içi otomatik tekrarlar: "
        + ("bilinmiyor" if usage.get("sdk_internal_retries") is None else str(usage.get("sdk_internal_retries")))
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
        f"🧭 Seçim gerekçesi: {(_compact_report_lines([_scrub(trace.get('selection_rationale') or 'Bilinmiyor')], max_chars=180) or ['Bilinmiyor'])[0]}",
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
    reason = _compact_report_lines([_scrub(decision.get("reason", ""))], max_chars=300)
    lines = [
        "🎬 ADAY SEÇİMİ",
        f"• Durum: {selection.get('status', 'unknown')} | aday: {selection.get('winner_id') or 'yok'}",
        f"• Gerekçe: {reason[0] if reason else 'Belirtilmedi'}",
        f"• Seçici: {decision.get('source', 'unknown')} | Writer: {metrics.get('writer_calls', {})} | Critic: {metrics.get('critic_calls', {})}",
    ]
    if selection.get("status") == "fallback_selected":
        lines.append("⚠️ Normal Critic kalite eşiği geçilmedi; bağımsız güvenlik kontrolüyle fallback seçildi.")
    lines.append(f"• Kurtarma çağrısı: {metrics.get('recovery_calls', 0)} | retry: {metrics.get('recovery_retries', 0)}")
    grouped = {}
    for item in selection.get("candidates") or []:
        if not isinstance(item, dict):
            continue
        verdict = item.get("recovery_assessment") or item.get("round_one_assessment") or {}
        category = verdict.get("classification") or item.get("rejection_category")
        approved = bool(item.get("approved"))
        reason_text = "approved" if approved else str(item.get("rejection_reason") or "unverified")
        key = (approved, reason_text, str(category or ""))
        grouped.setdefault(key, []).append(str(item.get("id") or "?"))
    for (approved, reason_text, category), candidate_ids in grouped.items():
        if approved:
            lines.append("• Onaylanan aday: " + ", ".join(candidate_ids))
        else:
            suffix = f" | {_scrub(category)}" if category else ""
            lines.append(
                f"• Reddedilen adaylar ({len(candidate_ids)}): {', '.join(candidate_ids)} — "
                f"{_scrub(reason_text)}{suffix}"
            )
    return _compact_report_lines(lines, max_chars=520)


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
            # Full text is delivered in its own Telegram message; the report only
            # records availability to avoid duplicating long social copy.
            lines.append(f"📝 {label}: üretildi; ayrı Telegram mesajında yer alır")
    return lines


def _stage_report_lines(result):
    labels = {"candidates": "Aday üretimi ve seçimi", "writer": "Writer", "critic": "Critic", "caption": "Caption üretimi", "threads": "Threads metni üretimi", "qa": "QA", "tts": "TTS", "wav": "WAV süre kontrolü", "vertical": "Dikey kompozisyon",
              "cover": "Kapak", "subtitles": "Altyazı", "render": "FFmpeg render",
              "fallback": "Yedek render", "media": "Medya kontrolü",
              "compression": "Telegram boyut kontrolü"}
    states = {"pending": "⏳ Bekliyor", "running": "🔄 Çalışıyor", "done": "✅ Tamamlandı",
              "warning": "⚠️ Uyarıyla tamamlandı", "skipped": "⏭️ Atlandı", "failed": "❌ Başarısız"}
    stages = result.get("stage_results") if isinstance(result.get("stage_results"), dict) else {}
    lines = []
    for key, label in labels.items():
        data = stages.get(key)
        if isinstance(data, dict) and data.get("status") in states:
            note = f" — {_scrub(data['detail'])}" if data.get("detail") else ""
            lines.append(f"• {label}: {states[data['status']]}{note}")
    return lines


def _video_delivery_lines(delivery):
    if not isinstance(delivery, dict):
        return []
    labels = {"video": "Video", "caption": "Caption", "threads": "Threads metni (Telegram)"}
    states = {"pending": "📤 Raporun ardından gönderilecek", "delivered": "✅ Gönderildi",
              "failed": "❌ Kesin olarak gönderilemedi",
              "ambiguous": "⚠️ Sonuç belirsiz; otomatik tekrar yapılmadı",
              "not_available": "⏭️ Üretilmedi", "quarantined": "⛔ Karantinada; gönderilmedi"}
    lines = [f"• {label}: {states.get(delivery.get(key), 'Bilinmiyor')}" for key, label in labels.items()]
    failed = [label for key, label in labels.items() if delivery.get(key) == "failed"]
    ambiguous = [label for key, label in labels.items() if delivery.get(key) == "ambiguous"]
    if failed:
        lines.append("❌ Telegram teslimatında kesin ret: " + ", ".join(failed))
    if ambiguous:
        lines.append("⚠️ Telegram teslimat sonucu belirsiz: " + ", ".join(ambiguous))
    return lines


def _compact_report_lines(lines, max_chars=520):
    """Shorten verbose report lines at a word boundary without hiding the truncation."""
    compact = []
    for line in lines:
        value = str(line).strip()
        if not value:
            continue
        if len(value) > max_chars:
            cut = value.rfind(" ", 0, max_chars - 1)
            if cut < max_chars // 2:
                cut = max_chars - 1
            value = value[:cut].rstrip() + "…"
        compact.append(value)
    return compact


def _report_sections(lines):
    """Split only at actual section headings, never at emoji-prefixed detail rows."""
    headings = {
        "📊 PIPELINE RAPORU", "📌 ÜRETİM ÖZETİ", "📚 İÇERİK VE KALİTE",
        "🔍 QA BULGULARI", "🎬 ADAY SEÇİMİ", "🎬 MEDYA VE TESLİMAT",
        "📦 TELEGRAM TESLİMATI (RAPORDAN SONRA)", "🎥 MEDYA TEŞHİSİ",
        "⚠️ UYARILAR", "❌ HATALAR", "📦 TELEGRAM TESLİMAT DURUMU",
    }
    sections, current = [], []
    for line in lines:
        if line in headings and current:
            sections.append("\n".join(current).strip())
            current = []
        current.append(line)
    if current:
        sections.append("\n".join(current).strip())
    return [section for section in sections if section]


def _sync_pipeline_step_status(step_status, stage_results, text_mode=False, qa_pass=None):
    """Reflect actual detailed-stage outcomes in the numbered production checklist."""
    groups = [
        (3, ("candidates", "writer", "critic")),
        (4, ("caption",)),
        (5, ("threads",)),
        (6, ("qa",)),
        (7, ("tts", "wav")),
        (8, ("vertical", "cover", "subtitles", "render", "fallback", "media", "compression")),
    ]
    symbols = {"done": "🟢", "warning": "⚠️", "failed": "🔴", "skipped": "⏭️", "running": "🔄", "pending": "⚪"}
    for index, keys in groups:
        if text_mode and index == 8:
            continue
        states = [
            stage_results.get(key, {}).get("status")
            for key in keys if isinstance(stage_results.get(key), dict)
        ]
        states = [state for state in states if state in symbols]
        if not states:
            continue
        if "failed" in states:
            status = "failed"
        elif "warning" in states:
            status = "warning"
        elif "running" in states:
            status = "running"
        elif "pending" in states:
            status = "pending"
        elif all(state == "skipped" for state in states):
            status = "skipped"
        else:
            status = "done"
        step_status[index] = symbols[status]
    # QA can finish executing normally while its quality verdict is FAIL.
    if qa_pass is False:
        step_status[6] = "🔴"
    elif qa_pass is True and step_status.get(6) not in {"⚠️", "🔴"}:
        step_status[6] = "🟢"


def _deduplicate_report_lines(lines):
    """Collapse exact repeated diagnostics while preserving their occurrence count."""
    ordered, counts = [], {}
    for line in lines:
        value = str(line)
        if value not in counts:
            ordered.append(value)
            counts[value] = 1
        else:
            counts[value] += 1
    return [line if counts[line] == 1 else f"{line} (tekrar: {counts[line]})" for line in ordered]


def _final_report(step_status, warnings, errors, result, tone_key, kullanici_notu="", timing=None):
    warnings = [_scrub(x) for x in (warnings or [])]
    errors = [_scrub(x) for x in (errors or [])]
    lines = [
        "📊 PIPELINE RAPORU",
        f"🎯 Seçilen içerik modu: {TON_LABELS.get(tone_key, tone_key)}",
        "📌 ÜRETİM ÖZETİ",
        "",
    ]
    stage_results = result.get("stage_results") if isinstance(result.get("stage_results"), dict) else {}
    _sync_pipeline_step_status(step_status, stage_results, text_mode=False, qa_pass=result.get("qa_pass"))
    for i, name in enumerate(PIPELINE_STEPS):
        lines.append(f"{step_status.get(i, '⚪')} {i+1}/{len(PIPELINE_STEPS)} {name}")
    input_media = result.get("input_media") or {}
    output_media = result.get("output_media") or {}
    editorial = result.get("editorial_brief") if isinstance(result.get("editorial_brief"), dict) else {}
    reels = (result.get("pipeline_state") or {}).get("reels_state", {}) if isinstance(result.get("pipeline_state"), dict) else {}
    priority_audit = editorial.get("_runtime_priority_audit") if isinstance(editorial.get("_runtime_priority_audit"), dict) else {}
    lines += [
        "",
        "📝 Reels metadata başlığı: " + _compact_report_lines([str(result.get("reels_baslik") or "Üretilmedi")], 120)[0],
        _kullanici_notu_etiketi(kullanici_notu),
        _secilen_kapak_etiketi(result),
        _kapak_karesi_etiketi(result),
        f"🔥 Ana hikâye kategorisi: {editorial.get('selected_story_category') or 'Bilinmiyor'}",
        f"🧭 İlgi önceliği: {priority_audit.get('status') or 'Bilinmiyor'}",
        "🇹🇷 Türkiye ilgi kancası: " + _compact_report_lines([str(reels.get("turkiye_ilgi_kancasi") or "Bilinmiyor")], 180)[0],
        f"🗣️ Gerçek voice mode: {result.get('ses_modu') or 'Bilinmiyor'}",
        f"🎙️ Gerçek TTS sesi: {result.get('ses_modu_sesi') or result.get('kullanilan_ses_modeli') or result.get('secilen_ses_ingilizce') or 'Bilinmiyor'}",
        _tts_hiz_etiketi(),
        f"🔁 QA regeneration: {result.get('qa_regeneration_rounds', 0)} / {MAX_QA_REGEN}"
        + (f" (+{SOCIAL_QA_EXTRA_REGEN} sosyal, ayrı sayaç)" if SOCIAL_QA_EXTRA_REGEN else ""),
        f"✅ QA final: {_qa_final_label(result)}",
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
    lines += ["", "🎬 MEDYA VE TESLİMAT", *_stage_report_lines(result),
              "📦 TELEGRAM TESLİMATI (RAPORDAN SONRA)", *_video_delivery_lines(result.get("telegram_delivery_status"))]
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
    media_lines = _extract_media_lines(warnings)
    sync_note = str(result.get("sync_note") or "")
    media_lines = [line for line in media_lines if str(line) != sync_note]
    media_lines = _deduplicate_report_lines(media_lines)
    remaining_warnings = [
        x for x in warnings
        if not str(x).startswith(("📐 ", "🎚️ ", "⚠️ Telegram teslimat başarısız ("))
    ]
    remaining_warnings = _deduplicate_report_lines(remaining_warnings)
    report_errors = _compact_report_lines(_deduplicate_report_lines(errors), max_chars=100)
    lines += [f"⚠️ Uyarı: {len(remaining_warnings)}", f"❌ Hata: {len(report_errors)}"]
    if media_lines:
        lines += ["", "🎥 MEDYA TEŞHİSİ"] + media_lines
    metric_lines = _production_metric_lines(result, timing)
    if metric_lines:
        lines += ["", *metric_lines]
    if remaining_warnings:
        lines += ["", "⚠️ UYARILAR"] + [f"• {x}" for x in _compact_report_lines(remaining_warnings, max_chars=520)]
    if report_errors:
        lines += ["", "❌ HATALAR"] + [f"• {x}" for x in report_errors]
    return "\n".join(lines)


def _telegram_text_chunks(text, limit=TELEGRAM_TEXT_LIMIT):
    """Lossless chunks preferring line/word boundaries; count UTF-16 code units."""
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
                end = split_at
        chunks.append(remaining[:end])
        remaining = remaining[end:]
    return chunks


def _telegram_report_parts(text, limit=TELEGRAM_TEXT_LIMIT):
    """Pack complete semantic sections into pages; split only oversized sections."""
    reserve = 16
    while True:
        page_limit = limit - reserve
        sections = _report_sections(str(text or "").splitlines())
        bodies, current = [], ""
        for section in sections:
            candidate = (current + "\n\n" + section).strip() if current else section
            if len(candidate.encode("utf-16-le")) // 2 <= page_limit:
                current = candidate
                continue
            if current:
                bodies.append(current)
                current = ""
            if len(section.encode("utf-16-le")) // 2 <= page_limit:
                current = section
            else:
                pieces = _telegram_text_chunks(section, page_limit)
                bodies.extend(pieces[:-1])
                current = pieces[-1] if pieces else ""
        if current:
            bodies.append(current)
        total = len(bodies)
        headers = [f"{i}/{total}\n" for i in range(1, total + 1)]
        needed = max((len(header) for header in headers), default=0)
        if needed <= reserve:
            return list(zip(headers, bodies))
        reserve = needed


def _final_report_retry_allowed():
    """Retry a report only when Telegram definitively rejected its first page."""
    context = _delivery_context()
    if not context:
        return False
    asset = context[0].summary().get("assets", {}).get("final_report", {})
    part = asset.get("parts", {}).get("0", {})
    return part.get("status") == "failed_definitive"


def _send_video_final_report(message_id, text, on_page_sent=None):
    # Keep the legacy AUTO/test call signature unchanged when durable scheduling is off.
    if _delivery_context():
        return _send_final_report(message_id, text, on_page_sent=on_page_sent)
    return _send_final_report(message_id, text)


def _send_final_report(message_id, text, on_page_sent=None, delivery_key="final_report", allow_retry=False):
    """Edit the progress message into report page one, then send later pages.

    on_page_sent lets text-only delivery retain IDs if a later page fails.
    """
    # Reserve room for up to three concise Telegram delivery errors that are
    # only known after assets are sent. The final refresh then fits existing
    # report messages and cannot hide its trailing error section.
    pages = _telegram_report_parts(text, limit=TELEGRAM_TEXT_LIMIT - 420)
    if not pages:
        return []
    context = _delivery_context() if delivery_key else None
    if context:
        ledger, validator = context
        ledger.initialize_assets({delivery_key: "pending"})
        ledger.begin(delivery_key, 0, len(pages), lease_valid=validator, allow_retry=allow_retry)
    try:
        edit_message(message_id, pages[0][0] + pages[0][1])
    except Exception as exc:
        if context:
            try:
                status_code = getattr(exc, "status_code", None)
                outcome = "failed_definitive" if status_code in {400, 401, 403, 404, 413, 429} else "ambiguous"
                ledger.finish(delivery_key, 0, outcome, http_status=status_code,
                              error_type=type(exc).__name__)
            except Exception:
                pass
        raise
    if context:
        ledger.finish(delivery_key, 0, "delivered", message_id=int(message_id))
    sent_ids = [message_id]
    if callable(on_page_sent):
        on_page_sent(message_id)
    for index, (header, body) in enumerate(pages[1:], start=1):
        if context:
            response = send_message(
                header + body, delivery_key=delivery_key, part_index=index, part_count=len(pages),
                allow_retry=allow_retry,
            )
        else:
            response = send_message(header + body)
        message = (response or {}).get("result") or {}
        page_id = message.get("message_id")
        if page_id:
            sent_ids.append(page_id)
            if callable(on_page_sent):
                on_page_sent(page_id)
    return sent_ids


def _update_final_report(message_ids, text, log=None):
    """Refresh already-sent report pages in place; never move them behind assets."""
    ids = list(message_ids or [])
    pages = _telegram_report_parts(text)
    if len(pages) > len(ids) and callable(log):
        log("⚠️ Teslimat sonrası rapor sayfa sayısı arttı; mesaj sırası bozulmasın diye yeni sayfa gönderilmedi.")
    for index, (header, body) in enumerate(pages[:len(ids)]):
        edit_message(ids[index], header + body)
    for message_id in ids[len(pages):]:
        try:
            delete_message(message_id)
        except Exception as exc:
            if callable(log):
                log(f"⚠️ Fazla rapor sayfası silinemedi (id={message_id}): {type(exc).__name__}")
    return ids

def _send_telegram_text(text, delivery_key=None):
    """Send every part with an independent durable delivery record."""
    responses = []
    parts = _telegram_text_chunks(text)
    context = _delivery_context() if delivery_key else None
    for index, part in enumerate(parts):
        if context:
            responses.append(send_message(
                part, delivery_key=delivery_key, part_index=index, part_count=len(parts),
            ))
        else:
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
    lines = [
        "📊 TEXT-ONLY PIPELINE RAPORU",
        f"🎯 Seçilen içerik modu: {TON_LABELS.get(tone_key, tone_key)}",
        "📌 ÜRETİM ÖZETİ",
        "",
    ]
    for index, name in enumerate(TEXT_PIPELINE_STEPS):
        lines.append(f"{step_status.get(index, '⚪')} {index + 1}/8 {name}")
    lines += [
        "",
        "📝 Reels metadata başlığı: " + _compact_report_lines([str(result.get("reels_baslik") or "Üretilmedi")], 120)[0],
        f"🗣️ Gerçek voice mode: {result.get('ses_modu') or 'Bilinmiyor'}",
        f"🎙️ Gerçek TTS sesi: {result.get('ses_modu_sesi') or result.get('kullanilan_ses_modeli') or result.get('secilen_ses_ingilizce') or 'Bilinmiyor'}",
        f"✅ QA final: {_qa_final_label(result)}",
        *_social_provenance_lines(result),
        _secilen_kapak_etiketi(result),
        f"🎧 WAV hazır: {'Evet' if delivery_status.get('tts_wave') != 'not_available' and result.get('ses_basarili') else 'Hayır'}",
        "",
        "📚 İÇERİK VE KALİTE",
        *_content_report_lines(result),
    ]
    qa_lines = _qa_issue_lines(result.get("qa_result"))
    if qa_lines:
        lines += ["", "🔍 QA BULGULARI"] + qa_lines
    duo_lines = _duo_quality_lines(result)
    if duo_lines:
        lines += ["", *duo_lines]
    editorial_lines = _editorial_trace_lines(result)
    if editorial_lines:
        lines += ["", *editorial_lines]
    lines += ["", "🎬 MEDYA VE TESLİMAT", *_stage_report_lines(result), "📦 TELEGRAM TESLİMAT DURUMU"]
    delivery_labels = {
        "caption": "Caption + hashtag",
        "title_options": "Kapak başlığı alternatifleri",
        "threads": "Threads metni",
        "voiceover": "Seslendirme metni",
        "tts_wave": "TTS WAV dosyası",
        "final_report": "Final rapor",
    }
    display_status = {
        "delivered": "✅ Gönderildi",
        "failed": "❌ Kesin olarak gönderilemedi",
        "ambiguous": "⚠️ Sonuç belirsiz; otomatik tekrar yapılmadı",
        "not_available": "— Üretilmedi / yok",
        "quarantined": "⛔ Karantinada; gönderilmedi",
        "pending": "⏳ Bekliyor",
    }
    for key, label in delivery_labels.items():
        lines.append(f"• {label}: {display_status.get(delivery_status.get(key), 'Bilinmiyor')}")
    report_warnings = _deduplicate_report_lines([
        item for item in warnings
        if not str(item).startswith("⚠️ Telegram teslimat başarısız (")
    ])
    report_errors = _compact_report_lines(_deduplicate_report_lines(errors), max_chars=100)
    lines += [f"⚠️ Uyarı: {len(report_warnings)}", f"❌ Hata: {len(report_errors)}"]
    metric_lines = _production_metric_lines(result, timing)
    if metric_lines:
        lines += ["", *metric_lines]
    if report_warnings:
        lines += ["", "⚠️ UYARILAR"] + [f"• {item}" for item in _compact_report_lines(report_warnings, max_chars=520)]
    if report_errors:
        lines += ["", "❌ HATALAR"] + [f"• {item}" for item in report_errors]
    return "\n".join(lines)


def _deliver_text_asset(key, label, callback, delivery_status, delivery_errors, log):
    try:
        callback()
        delivery_status[key] = "delivered"
        log(f"📨 Telegram teslim edildi: {label}")
    except Exception as exc:
        ambiguous = bool(getattr(exc, "ambiguous", False) or isinstance(exc, requests.RequestException)
                         or type(exc).__name__ == "DeliveryConflict")
        delivery_status[key] = "ambiguous" if ambiguous else "failed"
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
    capture_diagnostics = steps is PIPELINE_STEPS  # video path medya teşhisi satırlarını warnings'e ekler
    process_started = time.perf_counter()
    active_stage = {"index": None, "started": None}
    stage_durations = {}
    production_end = {"value": None}
    detailed_steps = {
        "candidates": "Aday üretimi ve seçimi",
        "writer": "Writer çağrısı",
        "critic": "Critic değerlendirmesi",
        "caption": "Caption üretimi",
        "threads": "Threads metni üretimi",
        "qa": "Final QA",
        "tts": "TTS üretimi (WAV hazırlığı dahil)",
        "wav": "WAV süre kontrolü",
        "vertical": "Dikey kompozisyon hazırlığı",
        "cover": "Kapak seçimi ve sekansı",
        "subtitles": "Altyazı zamanlama ve ASS",
        "render": "FFmpeg video + ses render",
        "fallback": "Yedek render",
        "media": "Son medya kontrolü",
        "compression": "Telegram boyut kontrolü",
        "delivery": "Telegram teslimatı",
    }
    if steps is TEXT_PIPELINE_STEPS:
        detailed_steps = {k: v for k, v in detailed_steps.items() if k in {"candidates", "writer", "critic", "caption", "threads", "qa", "tts", "wav", "delivery"}}
    detail_status = {key: ("pending", "") for key in detailed_steps}
    detail_lock = threading.RLock()
    symbols = {"pending": "⏳ Bekliyor", "running": "🔄 Çalışıyor", "done": "✅ Tamamlandı",
               "warning": "⚠️ Uyarıyla tamamlandı", "skipped": "⏭️ Atlandı", "failed": "❌ Başarısız"}
    editor = _LoadingEditor(
        loading_id,
        on_error=lambda exc: log(f"⚠️ Loading mesajı güncellenemedi: {type(exc).__name__}: {str(exc)[:160]}"),
    )

    def log(msg):
        # Actions satırlarında UTC duvar saati + job başlangıcından itibaren süre.
        # Ham mesaj warning/error sınıflandırmasında korunur; API anahtar değeri,
        # prompt veya tam model çıktısı hiçbir zaman yazdırılmaz.
        text = _scrub(str(msg).strip())
        elapsed = time.perf_counter() - process_started
        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        print(f"[{stamp}] [+{elapsed:8.2f}s] {text}", flush=True)
        lower = text.lower()
        if "⚠️" in text or "uyarı" in lower or "warning" in lower:
            warnings.append(text)
        if "❌" in text or "hata" in lower or "error" in lower:
            errors.append(text)
        if capture_diagnostics and (text.startswith("📐 ") or text.startswith("🎚️ ")):
            warnings.append(text)

    def stage(name, status, detail=""):
        if name not in detail_status or status not in symbols:
            return
        with detail_lock:
            detail_status[name] = (status, str(detail or ""))
            lines = ["⏳ ÜRETİM AŞAMALARI", ""]
            lines.extend(f"{symbols[state]} · {label}" + (f" — {note}" if note else "")
                         for key, label in detailed_steps.items()
                         for state, note in [detail_status[key]])
            editor.submit("\n".join(lines))

    def finish_details():
        with detail_lock:
            for name, (status, detail) in list(detail_status.items()):
                if status in {"pending", "running"}:
                    stage(name, "skipped" if status == "pending" else "failed", detail)

    def detail_snapshot():
        with detail_lock:
            return {name: {"status": status, "detail": detail} for name, (status, detail) in detail_status.items()}

    def _close_active_stage(end=None):
        idx = active_stage["index"]
        started = active_stage["started"]
        if idx is None or started is None:
            return
        elapsed = (end if end is not None else time.perf_counter()) - started
        stage_durations[idx] = stage_durations.get(idx, 0.0) + elapsed
        log(f"📊 STAGE END   | {idx+1}/{len(steps)} {steps[idx]} | {elapsed:.2f}s ({elapsed/60:.2f} dk)")
        active_stage["index"] = None
        active_stage["started"] = None

    def progress(n, total, msg):
        done = max(0, min(n - 1, len(steps)))
        idx = n - 1 if 0 < n <= min(4, len(steps)) else None
        if idx != active_stage["index"]:
            _close_active_stage()
            if idx is not None:
                active_stage["index"] = idx
                active_stage["started"] = time.perf_counter()
                log(f"📊 STAGE START | {idx+1}/{len(steps)} {steps[idx]}")
        # The later legacy callbacks are emitted after the agentic/QA loop,
        # not at actual Caption, Threads, QA or TTS boundaries.
        if 0 < done <= 3:
            step_status[done - 1] = "🟢"
        if n <= 4:
            current = steps[idx] if idx is not None else str(msg)
            editor.submit(_loading_text(done, current, len(warnings), len(errors), steps=steps))

    def mark_production_end():
        if production_end["value"] is None:
            end = time.perf_counter()
            production_end["value"] = end
            _close_active_stage(end)

    def timing_snapshot():
        now = time.perf_counter()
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

    def finish_timing(status="SUCCESS"):
        mark_production_end()
        _close_active_stage()
        editor.flush()
        total_elapsed = time.perf_counter() - process_started
        log("=" * 72)
        log(f"📈 PIPELINE TIMING SUMMARY | status={status}")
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
                warnings.append(f"✅ Video sıkıştırılarak {yeni_mb:.1f} MB'e indirildi (limit {limit_mb:.0f} MB).")
            return yeni_yol
    return final_path


def _send_video_with_fallback(final_path: str, caption: str, log, warnings: list):
    context = _delivery_context()
    try:
        if context:
            return send_video(final_path, caption, delivery_key="video")
        return send_video(final_path, caption)
    except TelegramDeliveryError as exc:
        msg = str(exc)
        if exc.status_code == 413:
            log(f"⚠️ Telegram 413 (dosya çok büyük) alındı; ek sıkıştırma deneniyor: {msg[:180]}")
            warnings.append("⚠️ Telegram 413: gönderilen video limiti aştı; ek sıkıştırma deneniyor.")
            # Compression preparation failure preserves the original 413. Once the
            # fallback upload starts, its outcome must not be masked by that 413.
            try:
                fallback_path = telegram_limitine_sigdir(final_path, log, limit_mb=_telegram_video_limit_mb())
            except Exception as compression_exc:
                log(f"⚠️ Fallback sıkıştırma hazırlanamadı: {compression_exc}")
                raise exc
            if fallback_path and Path(fallback_path).exists() and fallback_path != final_path:
                log(f"🔁 Fallback sıkıştırma sonrası yeniden gönderiliyor: {dosya_boyutu_mb(fallback_path):.1f} MB")
                try:
                    if context:
                        return send_video(fallback_path, caption, delivery_key="video", allow_retry=True)
                    return send_video(fallback_path, caption)
                except Exception as fallback_exc:
                    log(f"⚠️ Fallback video gönderimi başarısız: {fallback_exc}")
                    raise
        raise


def _giris_videosu_uyarisi(path, log, warnings: list):
    try:
        size_mb = Path(path).stat().st_size / (1024 * 1024)
        if size_mb > float(TELEGRAM_INPUT_WARN_MB):
            warnings.append(f"⚠️ Giriş videosu {size_mb:.1f} MB > {TELEGRAM_INPUT_WARN_MB} MB uyarı eşiği; çıkış videosu da büyük olma riski yüksek (kaynak: yüksek çözünürlük/uzun süre). Sıkıştırma gerekebilir.")
            log(f"⚠️ Büyük giriş videosu: {size_mb:.1f} MB — çıkışın da büyük olması beklenebilir; gerekirse otomatik sıkıştırma uygulanacak.")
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


def process(path):
    initial = send_message(_loading_text(0, "Video alındı, pipeline başlatılıyor..."))
    loading_id = initial["result"]["message_id"]
    step_status, warnings, errors, tone_key, selected_tone, log, progress = _setup_env(PIPELINE_STEPS, loading_id)

    # --- Kaynak ayrımı -------------------------------------------------------
    # orijinal  : render + kapak + süre + medya raporu (asla yeniden kodlanmaz)
    # analiz    : yalnızca Gemini'ye giden baytlar (gerekirse küçültülür)
    orijinal = Path(path)
    analiz_yolu, analiz_bilgi = _gemini_analiz_girdisi(orijinal, log)
    gemini_kaynagi = Path(analiz_yolu) if analiz_yolu else orijinal
    dikey_kompozisyon = bool(analiz_bilgi.get("dikey"))
    raw = gemini_kaynagi.read_bytes()
    duration = video_duration(orijinal)
    mime = mimetypes.guess_type(gemini_kaynagi.name)[0] or "video/mp4"
    user_video_note = kullanici_notu_temizle(os.environ.get("VIDEO_ANALYSIS_NOTE", ""))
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
    try:
        result = pipeline_calistir(router=router, video_bytes=raw, mime_type=mime, temp_input_video=str(orijinal), video_analiz_notlari=user_video_note, metin_uretim_notlari=user_video_note, sure_saniye=duration, icerik_tonu=selected_tone, secilen_ses_ingilizce="Autonoe", log_ekle=log, ilerlemeyi_guncelle=progress, dikey_kompozisyon=dikey_kompozisyon, gemini_dosya_yolu=str(gemini_kaynagi))
    except Exception as exc:
        errors.append(str(exc))
        log(f"❌ Pipeline exception: {type(exc).__name__}: {str(exc)[:300]}")
        _worker_finish_details(log)
        log.flush_progress()
        _mark_production_end(log)
        _write_pipeline_result(
            _pipeline_result_document(
                orijinal.name, tone_key, warnings=warnings, errors=errors,
                run_status="pipeline_error", video_note=user_video_note,
                timing=_worker_timing(log), router=router,
            ),
            log,
        )
        log.finish_timing("FAIL")
        try:
            _send_final_report(loading_id, _final_report(step_status, warnings, errors, {"secilen_ses_ingilizce": "Autonoe", "stage_results": _worker_detail_snapshot(log)}, tone_key, kullanici_notu=user_video_note, timing=_worker_timing(log)))
        except Exception:
            pass
        raise

    # Pipeline çekirdek aşamalarını sosyal gönderim süresinden ayrı ölç.
    _mark_production_end(log)
    log.close_stage()
    log.flush_progress()
    final = result.get("final_video")
    if not final or not Path(final).exists():
        _worker_finish_details(log)
        log.flush_progress()
        result["stage_results"] = _worker_detail_snapshot(log)
        errors.append("Pipeline tamamlandı ancak final video üretilemedi.")
        log("❌ Pipeline tamamlandı ancak final video üretilemedi.")
        _write_pipeline_result(
            _pipeline_result_document(
                orijinal.name, tone_key, result=result, warnings=warnings, errors=errors,
                run_status="no_final_video", video_note=user_video_note,
                timing=_worker_timing(log), router=router,
            ),
            log,
        )
        log.finish_timing("FAIL_NO_VIDEO")
        try:
            _send_final_report(loading_id, _final_report(step_status, warnings, errors, result, tone_key, kullanici_notu=user_video_note, timing=_worker_timing(log)))
        except Exception as exc:
            log(f"⚠️ Final rapor gönderilemedi: {type(exc).__name__}: {str(exc)[:180]}")
        raise RuntimeError("Pipeline tamamlandı ancak final video üretilemedi.")

    # --- Telegram limiti için otomatik sıkıştırma (413'ün çözümü) ---
    _worker_stage(log, "compression", "running")
    try:
        original_final = final
        compressed = _telegram_video_boyutunu_dogrula_ve_sikistir(final, log, warnings)
        if compressed and compressed != final and Path(compressed).exists():
            final = compressed
            result["final_video"] = final
            try:
                from core.media import medya_raporu as _medya_raporu
                result["output_media"] = _medya_raporu(final, "OUTPUT (SIKIŞTIRILDI)", log)
            except Exception:
                pass
        _worker_stage(log, "compression", "done", "Sıkıştırılmış çıktı seçildi" if final != original_final else "Sıkıştırılmış çıktı seçilmedi")
    except Exception as exc:
        _worker_stage(log, "compression", "warning", "Boyut kontrolü tamamlanamadı")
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
    # P1-4: final video, Telegram'a gönderim DENENMEDEN önce kurtarılabilir
    # depoya alınır. Böylece teslimat sırasında bir hata/çökme olursa dosya
    # parent worker'ın geçici klasör temizliğinden etkilenmez.
    final_artifact = _preserve_final_video(final, log)
    # P1-4: parent worker'ın finally temizliği bu işareti okur. Koruma
    # kurulamadıysa klasör SİLİNMEZ; video görev kimliğiyle kurtarılır.
    _write_final_artifact_marker(final, final_artifact, log)
    caption, hashtags, threads = _ensure_social_outputs(result, warnings)
    caption_mesaji = _caption_mesaji(caption, hashtags)
    delivery_status = {"video": "pending", "caption": "pending", "threads": "pending", "final_report": "pending"}
    if not caption_mesaji:
        delivery_status["caption"] = "not_available"
    elif _social_quarantined(result, "caption"):
        delivery_status["caption"] = "quarantined"
    if not threads:
        delivery_status["threads"] = "not_available"
    elif _social_quarantined(result, "threads"):
        delivery_status["threads"] = "quarantined"
    _delivery_initialize_assets(delivery_status)
    delivery_errors = []

    # Final report is deliberately delivered first. At this point media delivery
    # has not started, so the report truthfully labels those assets as queued.
    _worker_finish_details(log)
    log.flush_progress()
    result["stage_results"] = _worker_detail_snapshot(log)
    result["telegram_delivery_status"] = dict(delivery_status)
    report_message_ids = []
    try:
        sent_report_ids = _timed_action(log, "Telegram final rapor mesajı", lambda: _send_video_final_report(
            loading_id,
            _final_report(step_status, warnings, errors, result, tone_key,
                          kullanici_notu=user_video_note, timing=_worker_timing(log)),
            on_page_sent=lambda message_id: report_message_ids.append(message_id) if message_id not in report_message_ids else None,
        ))
        if sent_report_ids:
            report_message_ids = list(dict.fromkeys([*report_message_ids, *sent_report_ids]))
        delivery_status["final_report"] = "delivered"
    except Exception as exc:
        delivery_status["final_report"] = "failed"
        log(f"⚠️ Final rapor tamamen gönderilemedi: {type(exc).__name__}: {str(exc)[:180]}")

    # Preserve the requested asset order after the report: video, caption, Threads.
    _worker_stage(log, "delivery", "running")
    _deliver_text_asset("video", "Telegram video",
                        lambda: _timed_action(log, "Telegram final video upload", lambda: _send_video_with_fallback(final, "", log, warnings)),
                        delivery_status, delivery_errors, log)
    if caption_mesaji and not _social_quarantined(result, "caption"):
        _deliver_text_asset("caption", "Telegram Caption",
                            lambda: _timed_action(log, "Telegram açıklama mesajı", lambda: _send_telegram_text(caption_mesaji, "caption")),
                            delivery_status, delivery_errors, log)
    else:
        delivery_status["caption"] = "quarantined" if _social_quarantined(result, "caption") else "not_available"
    if threads and not _social_quarantined(result, "threads"):
        _deliver_text_asset("threads", "Telegram Threads metni",
                            lambda: _timed_action(log, "Telegram Threads mesajı", lambda: _send_telegram_text(_threads_message(threads), "threads")),
                            delivery_status, delivery_errors, log)
    else:
        delivery_status["threads"] = "quarantined" if _social_quarantined(result, "threads") else "not_available"
    _worker_stage(log, "delivery", "warning" if delivery_errors else "done", "Varlık bazlı sonuçlar aşağıda")
    # Teslimat sonucu kesinleşti: başarılıysa korunan kopya bırakılır, aksi
    # hâlde kurtarılabilir final video saklanır (otomatik tekrar yok).
    _finalize_final_video_artifact(final_artifact, delivery_status, log)
    result["stage_results"] = _worker_detail_snapshot(log)
    result["telegram_delivery_status"] = dict(delivery_status)
    _sync_pipeline_step_status(step_status, result["stage_results"], text_mode=False, qa_pass=result.get("qa_pass"))
    result["telegram_report_update_status"] = "not_attempted"
    _delivery_set_report_update_status("not_attempted")
    if report_message_ids:
        result["telegram_report_update_status"] = "pending"
        _delivery_set_report_update_status("pending")
        try:
            _update_final_report(
                report_message_ids,
                _final_report(step_status, warnings, [*errors, *delivery_errors], result, tone_key,
                              kullanici_notu=user_video_note, timing=_worker_timing(log)),
                log=log,
            )
            result["telegram_report_update_status"] = "delivered"
            _delivery_set_report_update_status("delivered")
        except Exception as exc:
            result["telegram_report_update_status"] = "failed"
            _delivery_set_report_update_status("failed", type(exc).__name__)
            errors.append(f"Final rapor güncellemesi: {type(exc).__name__}: {str(exc)[:180]}")
            log(f"⚠️ Final rapor teslimat sonuçlarıyla güncellenemedi: {type(exc).__name__}: {str(exc)[:180]}")

    errors.extend(delivery_errors)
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
    log.finish_timing("SUCCESS_WITH_DELIVERY_ERRORS" if delivery_errors or delivery_status["final_report"] == "failed" or result.get("telegram_report_update_status") == "failed" else "SUCCESS")


def process_text(text):
    text = (text or "").strip()
    initial = send_message(_loading_text(0, "Metin alındı, text-only pipeline başlatılıyor...", steps=TEXT_PIPELINE_STEPS))
    loading_id = initial["result"]["message_id"]
    router = SmartRouter()
    step_status, warnings, errors, tone_key, selected_tone, log, progress = _setup_env(TEXT_PIPELINE_STEPS, loading_id)
    log(f"🚀 PIPELINE INPUT | mode=text | text_chars={len(text)} | tone={tone_key} | update_id={_telegram_update_id() or 'unavailable'}")

    try:
        result = metin_pipeline_calistir(router=router, metin=text, icerik_tonu=selected_tone, secilen_ses_ingilizce="Autonoe", log_ekle=log, ilerlemeyi_guncelle=progress)
    except Exception as exc:
        errors.append(str(exc))
        log(f"❌ Text pipeline exception: {type(exc).__name__}: {str(exc)[:300]}")
        _worker_finish_details(log)
        log.flush_progress()
        _mark_production_end(log)
        _write_pipeline_result(
            _pipeline_result_document(
                "text", tone_key, warnings=warnings, errors=errors,
                run_status="pipeline_error", timing=_worker_timing(log), router=router,
            ),
            log,
        )
        log.finish_timing("FAIL")
        try:
            _send_final_report(
                loading_id,
                _text_final_report(step_status, warnings, errors, {"secilen_ses_ingilizce": "Autonoe", "stage_results": _worker_detail_snapshot(log)}, tone_key, {}, timing=_worker_timing(log)),
            )
        except Exception:
            pass
        raise

    _mark_production_end(log)
    log.close_stage()
    log.flush_progress()
    caption, hashtags, threads = _ensure_social_outputs(result, warnings)
    if not result.get("qa_pass"):
        step_status[6] = "🔴"
        step_status[7] = "⏭️"
    elif not (result.get("ses_basarili") and result.get("ses_dosyasi") and os.path.isfile(result.get("ses_dosyasi"))):
        step_status[7] = "⚠️"

    caption_message = _text_caption_message(caption, hashtags)
    title_message = _format_title_options(result.get("kapak_basliklari") or [])
    if _kapak_dogrulanmadi(result):
        title_message += "\n\n⚠️ Kapak başlığı doğrulanmadı; bunlar yalnızca alternatiflerdir."
    thread_message = _threads_message(threads)
    voiceover_message = _text_voiceover_message(result)
    tts_path = result.get("ses_dosyasi")
    caption_quarantined = _social_quarantined(result, "caption")
    threads_quarantined = _social_quarantined(result, "threads")
    tts_available = bool(result.get("ses_basarili") and tts_path and os.path.isfile(tts_path))
    delivery_status = {
        "caption": "pending" if caption_message and not caption_quarantined else ("quarantined" if caption_quarantined else "not_available"),
        "title_options": "pending",
        "threads": "pending" if thread_message and not threads_quarantined else ("quarantined" if threads_quarantined else "not_available"),
        "voiceover": "pending" if voiceover_message else "not_available",
        "tts_wave": "pending" if tts_available else "not_available",
        "final_report": "pending",
    }
    _delivery_initialize_assets(delivery_status)
    delivery_errors = []

    # Text mode follows the same report-first contract as video mode. Publish
    # the report while every asset is still honestly marked as pending.
    _worker_finish_details(log)
    log.flush_progress()
    result["stage_results"] = _worker_detail_snapshot(log)
    _sync_pipeline_step_status(step_status, result["stage_results"], text_mode=True, qa_pass=result.get("qa_pass"))
    result["telegram_delivery_status"] = dict(delivery_status)
    report_message_ids = []
    try:
        report_message_ids = _timed_action(
            log,
            "Telegram text-only final rapor mesajı",
            lambda: _send_final_report(
                loading_id,
                _text_final_report(step_status, warnings, errors, result, tone_key, delivery_status, timing=_worker_timing(log)),
                on_page_sent=lambda message_id: report_message_ids.append(message_id) if message_id not in report_message_ids else None,
            ),
        )
        delivery_status["final_report"] = "delivered"
    except Exception as exc:
        delivery_status["final_report"] = "failed"
        log(f"⚠️ Text-mode final rapor ilk gönderimde başarısız: {type(exc).__name__}: {str(exc)[:180]}")

    _worker_stage(log, "delivery", "running")
    if caption_message and not caption_quarantined:
        _deliver_text_asset(
            "caption", "caption + hashtag",
            lambda: _timed_action(log, "Telegram caption + hashtag", lambda: _send_telegram_text(caption_message, "caption")),
            delivery_status, delivery_errors, log,
        )

    _deliver_text_asset(
        "title_options", "kapak başlığı alternatifleri",
        lambda: _timed_action(log, "Telegram kapak başlığı alternatifleri", lambda: _send_telegram_text(title_message, "title_options")),
        delivery_status, delivery_errors, log,
    )

    if thread_message and not threads_quarantined:
        _deliver_text_asset(
            "threads", "Threads metni",
            lambda: _timed_action(log, "Telegram Threads metni", lambda: _send_telegram_text(thread_message, "threads")),
            delivery_status, delivery_errors, log,
        )

    if voiceover_message:
        _deliver_text_asset(
            "voiceover", "seslendirme metni",
            lambda: _timed_action(log, "Telegram seslendirme metni", lambda: _send_telegram_text(voiceover_message, "voiceover")),
            delivery_status, delivery_errors, log,
        )

    if tts_available:
        _deliver_text_asset(
            "tts_wave", "TTS WAV dosyası",
            lambda: _timed_action(
                log,
                "Telegram TTS WAV belge yükleme",
                lambda: (
                    send_document(
                        tts_path,
                        "Text-mode TTS WAV; dosya belge olarak eklendi, audio formatına dönüştürülmedi.",
                        delivery_key="tts_wave",
                    ) if _delivery_context() else send_document(
                        tts_path,
                        "Text-mode TTS WAV; dosya belge olarak eklendi, audio formatına dönüştürülmedi.",
                    )
                ),
            ),
            delivery_status, delivery_errors, log,
        )

    _worker_stage(log, "delivery", "warning" if delivery_errors else "done")
    result["stage_results"] = _worker_detail_snapshot(log)
    result["telegram_delivery_status"] = dict(delivery_status)
    _sync_pipeline_step_status(step_status, result["stage_results"], text_mode=True, qa_pass=result.get("qa_pass"))
    result["telegram_report_update_status"] = "not_attempted"
    _delivery_set_report_update_status("not_attempted")
    if report_message_ids:
        result["telegram_report_update_status"] = "pending"
        _delivery_set_report_update_status("pending")
        try:
            final_report = _text_final_report(
                step_status, warnings, [*errors, *delivery_errors], result, tone_key,
                delivery_status, timing=_worker_timing(log),
            )
            _update_final_report(report_message_ids, final_report, log=log)
            result["telegram_report_update_status"] = "delivered"
            _delivery_set_report_update_status("delivered")
        except Exception as exc:
            result["telegram_report_update_status"] = "failed"
            _delivery_set_report_update_status("failed", type(exc).__name__)
            detail = f"Final rapor güncellemesi: {type(exc).__name__}: {str(exc)[:180]}"
            delivery_errors.append(detail)
            log(f"⚠️ Text-mode final rapor güncellenemedi: {type(exc).__name__}: {str(exc)[:180]}")
    else:
        # If the report could not be placed first, preserve delivery and send
        # one final report afterwards rather than blocking or dropping assets.
        delivery_status["final_report"] = "pending"
        try:
            final_report = _text_final_report(
                step_status, warnings, [*errors, *delivery_errors], result, tone_key,
                delivery_status, timing=_worker_timing(log),
            )
            fallback_ids = _timed_action(
                log,
                "Telegram text-only final raporu (yedek)",
                lambda: _send_final_report(
                    loading_id,
                    final_report,
                    on_page_sent=lambda message_id: report_message_ids.append(message_id) if message_id not in report_message_ids else None,
                    allow_retry=_final_report_retry_allowed(),
                ),
            )
            if fallback_ids:
                report_message_ids = list(dict.fromkeys([*report_message_ids, *fallback_ids]))
                delivery_status["final_report"] = "delivered"
        except Exception as exc:
            delivery_status["final_report"] = "failed"
            detail = f"Final rapor: {type(exc).__name__}: {str(exc)[:180]}"
            delivery_errors.append(detail)
            log(f"⚠️ Text-mode final rapor gönderilemedi: {type(exc).__name__}: {str(exc)[:180]}")

        # If page one was placed before a later page failed, refresh that
        # existing page with the truthful failed state instead of sending a duplicate.
        if report_message_ids:
            try:
                failed_report = _text_final_report(
                    step_status, warnings, [*errors, *delivery_errors], result, tone_key,
                    delivery_status, timing=_worker_timing(log),
                )
                result["telegram_report_update_status"] = "pending"
                _delivery_set_report_update_status("pending")
                _update_final_report(report_message_ids, failed_report, log=log)
                result["telegram_report_update_status"] = "delivered"
                _delivery_set_report_update_status("delivered")
            except Exception as refresh_exc:
                result["telegram_report_update_status"] = "failed"
                _delivery_set_report_update_status("failed", type(refresh_exc).__name__)
                detail = f"Yedek rapor güncellemesi: {type(refresh_exc).__name__}: {str(refresh_exc)[:180]}"
                delivery_errors.append(detail)
                log(f"⚠️ Yedek rapor güncellenemedi: {type(refresh_exc).__name__}: {str(refresh_exc)[:180]}")

    result["telegram_delivery_status"] = dict(delivery_status)
    errors.extend(delivery_errors)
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
    global _DELIVERY_CONTEXT
    from telegram.delivery_ledger import delivery_context_from_env, start_lease_watchdog

    _DELIVERY_CONTEXT = delivery_context_from_env() or False
    watchdog = start_lease_watchdog(None if _DELIVERY_CONTEXT is False else _DELIVERY_CONTEXT)
    if _DELIVERY_CONTEXT:
        _DELIVERY_CONTEXT[0].set_production_status("running")
    try:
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
        if _DELIVERY_CONTEXT:
            _DELIVERY_CONTEXT[0].set_production_status("succeeded")
    except Exception as exc:
        if _DELIVERY_CONTEXT:
            try:
                _DELIVERY_CONTEXT[0].set_production_status(
                    "failed", error_type=type(exc).__name__, error=_scrub(str(exc)),
                )
            except Exception:
                pass
        raise
    finally:
        if watchdog:
            watchdog[0].set()
            watchdog[1].join(timeout=2)


if __name__ == "__main__":
    main()

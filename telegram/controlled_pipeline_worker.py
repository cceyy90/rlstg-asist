"""Single-slot worker for Telegram's explicitly controlled MANUEL flow."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# The cover photo has its own ledger asset: a delivered stage-C *text*
# (Threads/QA/title messages share ``controlled_stage_C``) must never prove
# that the preview photo reached Telegram, and vice versa. The parent
# worker additionally requires the manifest delivery record before it
# completes a task whose photo was delivered.
COVER_PREVIEW_KEY = "controlled_cover_preview"


def _token():
    return os.environ["TELEGRAM_BOT_TOKEN"]


def _api(method: str, *, data=None, files=None, timeout=60):
    response = requests.post(
        f"https://api.telegram.org/bot{_token()}/{method}",
        data=data or {}, files=files, timeout=timeout,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram {method}: {str(payload.get('description') or '')[:180]}")
    return payload.get("result")


def _send(chat_id, text, keyboard=None):
    data = {"chat_id": chat_id, "text": str(text or "")[:4096]}
    if keyboard:
        data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
    return _api("sendMessage", data=data)


def _tracked_send(chat_id, text, keyboard, delivery_key, *, part_index=0, part_count=1):
    from telegram.telegram_pipeline_worker import _delivery_context, _delivery_initialize_assets, _tracked_telegram_request
    context = _delivery_context()
    if context:
        _delivery_initialize_assets({delivery_key: "pending"})
        return _tracked_telegram_request(
            "sendMessage",
            data={"chat_id": chat_id, "text": str(text or ""),
                  **({"reply_markup": json.dumps(keyboard, ensure_ascii=False)} if keyboard else {})},
            timeout=60, delivery_key=delivery_key, part_index=part_index, part_count=part_count,
        )
    return _send(chat_id, text, keyboard)


def _telegram_video_limit_mb() -> float:
    """Gönderim için yapılandırılmış güvenli limit (AUTO ile aynı tek kaynak)."""
    from telegram.telegram_pipeline_worker import _telegram_video_limit_mb as _limit_mb
    return float(_limit_mb())


_MANUEL_GECICI_ONEK = "telegram_sikistir_"


def _guvenli_gecici_kopyayi_sil(path, korunan, log):
    """Yalnızca bu teslimatın sıkıştırma kopyasını siler.

    Orijinal final video (korunan) asla silinmez; sıkıştırma kopyası olmayan
    yollar (ör. başka bir üretim işinin dosyası) dokunulmadan bırakılır.
    """
    try:
        candidate = Path(path)
        if candidate == Path(korunan):
            return
        if not candidate.name.startswith(_MANUEL_GECICI_ONEK) or not candidate.is_file():
            return
        candidate.unlink()
    except OSError as exc:
        log(f"⚠️ Geçici teslimat kopyası temizlenemedi: {type(exc).__name__}")


def _manuel_guvenli_teslim_kopyasi(final_video, log):
    """Onaylı final video için (teslimat_yolu, kademe_indeksi) döner.

    Güvenli gönderim limitinin altındaysa orijinal artifact olduğu gibi döner
    (kademe -1): kopya yok, FFmpeg yok, ek disk taraması yok. Üstündeyse mevcut
    sıkıştırma kademeleriyle işe özel geçici kopya üretilir ve doğrulanır.
    Orijinal dosya hiçbir koşulda yazılmaz.
    """
    from core.media import dosya_boyutu_mb, telegram_limitine_sigdir_kademeli

    final_video = Path(final_video)
    limit_mb = _telegram_video_limit_mb()
    size_mb = dosya_boyutu_mb(str(final_video))
    log(f"📦 MANUEL final video: {size_mb:.1f} MB (güvenli gönderim limiti: {limit_mb:.0f} MB)")
    if size_mb <= limit_mb:
        return final_video, -1
    log("⚠️ MANUEL final video güvenli gönderim limitini aşıyor; geçici sıkıştırma kopyası hazırlanacak.")
    compressed, idx = telegram_limitine_sigdir_kademeli(str(final_video), log, limit_mb=limit_mb)
    compressed_path = Path(compressed) if compressed else None
    if compressed_path is None or not compressed_path.is_file() or compressed_path == final_video:
        raise RuntimeError(
            "Final video Telegram gönderim limitine sığacak geçici kopya üretilemedi; "
            "teslimat güvenlik için durduruldu."
        )
    compressed_mb = dosya_boyutu_mb(str(compressed_path))
    if compressed_mb > limit_mb:
        _guvenli_gecici_kopyayi_sil(compressed_path, final_video, log)
        raise RuntimeError(
            f"Final video sıkıştırıldı ancak hâlâ {compressed_mb:.1f} MB > {limit_mb:.0f} MB; "
            "Telegram teslimatı güvenlik için engellendi."
        )
    log(f"✅ MANUEL teslimat kopyası hazır: {size_mb:.1f} MB → {compressed_mb:.1f} MB")
    return compressed_path, idx


# 413 fallback için en küçük kabul edilebilir kopya boyutu (bayt). Bundan küçük
# hedefler gerçek bir video üretmez; bu durumda hiç yükleme yapılmaz.
_FALLBACK_MIN_BAYT = 4096


def _manuel_413_fallback_kopyasi(final_video, ilk_boyut_bayt, log, *, ust_sinir_bayt=None):
    """413 sonrası, ilk gönderilen dosyadan KESİN daha küçük tek bir kopya üretir.

    Hedef tam bayt olarak ilk_boyut_bayt - 1'dir (MB yuvarlaması yok). Kademe
    merdiveni orijinalden çalıştırılır ve başarı eşiği bu hedeftir; böylece ilk
    dosya orijinal ve limit altında olsa bile daha küçük bir kopya üretilebilir.
    Hedefe ulaşan ilk kademe kullanılır; hiçbiri ulaşamazsa, ya da sonuç ilk
    dosyadan küçük değilse kopya silinir ve hata verilir. Orijinal dosya hiçbir
    koşulda değiştirilmez. Bu fonksiyon en fazla bir kez çağrılır (ikinci 413 sonrası
    üçüncü gönderim yoktur).

    ``ust_sinir_bayt`` (PR #55/P2-1) önceki denemede 413 alan en küçük boyutu
    verir: hedef o sınırın da altına iner, böylece bilinen reddedilmiş
    boyuttan büyük bir kopya boşa yeniden denenmez.
    """
    from core.media import telegram_limitine_sigdir_kademeli

    final_video = Path(final_video)
    limit_mb = _telegram_video_limit_mb()
    ilk = int(ilk_boyut_bayt)
    ust = ilk if ust_sinir_bayt is None else min(ilk, int(ust_sinir_bayt))
    hedef = ust - 1
    if ilk <= 0 or ust <= 0 or hedef < _FALLBACK_MIN_BAYT:
        raise RuntimeError(
            "Telegram 413 verdi ve ilk gönderim dosyası daha küçük bir kopya üretmek için çok küçük; "
            "aynı dosya yeniden gönderilmedi."
        )
    if not final_video.is_file():
        raise RuntimeError("Onaylı final video bulunamadı; teslimat yeniden denenmedi.")
    fallback, idx = telegram_limitine_sigdir_kademeli(
        str(final_video), log, limit_mb=limit_mb, hedef_bayt=hedef,
    )
    fallback_path = Path(fallback) if fallback else None
    if fallback_path is None or fallback_path == final_video or not fallback_path.is_file() or idx < 0:
        raise RuntimeError(
            "Telegram 413 sonrası ek sıkıştırma kopyası üretilemedi; aynı dosya yeniden gönderilmedi."
        )
    fallback_bayt = fallback_path.stat().st_size
    if fallback_bayt > hedef or fallback_bayt >= ilk:
        _guvenli_gecici_kopyayi_sil(fallback_path, final_video, log)
        raise RuntimeError(
            "Telegram 413 sonrası üretilen kopya ilk gönderim dosyasından küçük değil; "
            "aynı dosya yeniden gönderilmedi."
        )
    log(f"🔁 MANUEL 413 fallback kopyası: {fallback_bayt/1048576:.2f} MB (ilk gönderim {ilk/1048576:.2f} MB, kademe {idx + 1})")
    return fallback_path, idx


def _send_controlled_final_video(final_video, video_caption, allow_retry, log,
                                 *, known_rejected_bayt=None):
    """Onaylı final videoyu boyut güvenliği ve tek 413 fallback'iyle teslim eder.

    İlk gönderim öncesi video boyutu güvenli limite göre kontrol edilir; gerekirse
    yalnızca teslimat için geçici kopya kullanılır. Telegram 413 dönerse aynı
    teslimat kimliğiyle yalnız bir kez, ilk kopyadan daha agresif bir kademeyle
    yeni kopya denenir. Belirsiz/timeout sonucu 413 değildir ve otomatik
    yeniden denenmez.

    PR #55/P2-1: ``known_rejected_bayt`` önceki denemede 413 alan en küçük
    boyuttur. İlk dosya o boya eşit/büyükse aynı dosya yeniden yüklenmez;
    doğrudan o sınırın da altındaki kopya denenir. Her 413, deftere
    ``rejected_size_bytes`` olarak kalıcı yazılır.

    PR #55/P2-5: 413 sonrası yerel sıkıştırma kopyası üretilemezse yerel
    hata ayrıca loglanır ve ilk Telegram 413 hatası korunarak yükseltilir;
    yerel hata Telegram 413 gibi gösterilmez.
    """
    from telegram.telegram_pipeline_worker import (
        TelegramDeliveryError, _delivery_context, send_video,
    )

    final_video = Path(final_video)
    delivery_path, _ilk_kademe = _manuel_guvenli_teslim_kopyasi(final_video, log)
    if not Path(delivery_path).is_file():
        raise RuntimeError("Teslim edilecek final video bulunamadı; gönderim başlatılmadı.")

    def _record_rejected(boyut):
        try:
            context = _delivery_context()
            if context:
                context[0].record_rejected_size("controlled_final_video", 0, int(boyut))
        except Exception as record_exc:
            log(f"⚠️ 413 reddedilen boyutu teslimat defterine yazılamadı: {type(record_exc).__name__}")

    def _send_once(path, retry_flag):
        return send_video(
            str(path), video_caption,
            delivery_key="controlled_final_video", allow_retry=retry_flag,
        )

    try:
        ilk_boyut = Path(delivery_path).stat().st_size
        known = int(known_rejected_bayt) if known_rejected_bayt else None
        if known is not None and known > 0 and ilk_boyut >= known:
            log(f"♻️ Önceki denemede {known} bayt ve üstü Telegram 413 aldı; "
                "aynı dosya yeniden yüklenmeden daha küçük kopya hazırlanacak.")
            fallback_path, _ = _manuel_413_fallback_kopyasi(
                final_video, ilk_boyut, log, ust_sinir_bayt=known,
            )
            fallback_bayt = Path(fallback_path).stat().st_size
            try:
                _send_once(fallback_path, True)
            except TelegramDeliveryError as exc:
                if exc.status_code == 413:
                    _record_rejected(fallback_bayt)
                    log(f"⚠️ Küçültülmüş MANUEL kopya da Telegram 413 aldı; "
                        f"aynı dosya yeniden gönderilmedi: {str(exc)[:160]}")
                raise
            finally:
                _guvenli_gecici_kopyayi_sil(fallback_path, final_video, log)
            return
        try:
            _send_once(delivery_path, allow_retry)
        except TelegramDeliveryError as exc:
            if exc.status_code != 413:
                raise
            _record_rejected(ilk_boyut)
            log(f"⚠️ Telegram 413 (dosya çok büyük); daha agresif kademeyle tek kez yeniden denenecek: {str(exc)[:160]}")
            try:
                fallback_path, _ = _manuel_413_fallback_kopyasi(final_video, ilk_boyut, log)
            except Exception as fallback_exc:
                log(f"⚠️ Telegram 413 sonrası yerel sıkıştırma kopyası üretilemedi "
                    f"({type(fallback_exc).__name__}: {str(fallback_exc)[:160]}); "
                    "ilk 413 korunuyor, aynı dosya yeniden gönderilmedi.")
                raise exc
            fallback_bayt = Path(fallback_path).stat().st_size
            try:
                _send_once(fallback_path, True)
            except TelegramDeliveryError as exc2:
                if getattr(exc2, "status_code", None) == 413:
                    _record_rejected(fallback_bayt)
                    log(f"⚠️ Sıkıştırılmış MANUEL fallback kopyası da Telegram 413 aldı; "
                        f"üçüncü gönderim yapılmayacak: {str(exc2)[:160]}")
                raise
            finally:
                _guvenli_gecici_kopyayi_sil(fallback_path, final_video, log)
    finally:
        _guvenli_gecici_kopyayi_sil(delivery_path, final_video, log)


def _stage_output_already_delivered(context, key):
    if not context:
        return False
    summary = context[0].summary()
    status = ((summary.get("assets") or {}).get(key) or {}).get("status")
    if status == "delivered":
        return True
    if status in {"ambiguous", "sending"}:
        raise RuntimeError(f"{key} Telegram sonucu belirsiz; güvenlik için yeniden gönderilmeyecek.")
    return False


def _verify_existing_source(existing, source):
    from core.session_manifest import sha256_file

    expected_hash = str(existing.get("input_hash") or "")
    if not expected_hash or sha256_file(source) != expected_hash:
        raise RuntimeError(
            "Bu sohbette başka bir MANUEL videonun oturumu açık. "
            "Yeni video mevcut oturuma eklenmedi; önce açık oturumu tamamla, "
            "ardından yeni videoyu tekrar gönder."
        )


def _approval_token(manifest, artifact_name):
    record = (manifest.get("artifacts") or {}).get(artifact_name) or {}
    digest = str(record.get("sha256") or "")
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest.lower()):
        raise RuntimeError(f"Güncel {artifact_name} onay özeti bulunamadı.")
    return digest[:16]


def _button(text, action, session_id, approval_token=None):
    callback = f"ctl:{action}:{session_id}"
    if approval_token:
        callback += f":{approval_token}"
    return {"text": text, "callback_data": callback}


def _story_text(story):
    editorial = story.get("editorial_state") or {}
    lines = ["📚 HİKÂYE / EDİTORYAL SEÇİM", ""]
    for label, key in (("Ana hikâye", "core_story"), ("Neden önemli", "why_it_matters"),
                       ("Tartışma ekseni", "discussion_territory"),
                       ("Seçim gerekçesi", "selection_rationale")):
        value = str(editorial.get(key) or "").strip()
        if value:
            lines.extend([f"{label}: {value}", ""])
    facts = editorial.get("primary_facts") or []
    if facts:
        lines.append("Doğrulanmış temel noktalar:")
        for item in facts[:8]:
            lines.append(f"• {item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)}")
    return "\n".join(lines).strip()


def _script_text(result):
    plan = result.get("duo_plan") or {}
    mode = str(plan.get("mode") or "DUO").upper()
    duo = result.get("duo_script") or {}
    segments = duo.get("segments") or []
    if not segments:
        return str(result.get("text") or "")
    lines = ["🎙️ TAM SESLENDİRME METNİ", f"Ses modu: {mode}", ""]
    for item in segments:
        speaker = str(item.get("speaker") or "").lower()
        label = "KADIN" if speaker == "female" else "ERKEK" if speaker == "male" else "SOLO"
        tag = str(item.get("tts_tag") or "").strip()
        style = str(item.get("style") or "").strip()
        body = str(item.get("text") or "").strip()
        if body:
            lines.append(f"{label}{' [' + tag + ']' if tag else ''}: {body}")
            if style:
                lines.append(f"TTS_STYLE: {style}")
    question = str(duo.get("yorum_tetikleyici_soru") or "").strip()
    warning = result.get("manual_word_count_warning")
    if warning is None:
        warning = (result.get("checkpoint") or {}).get("manual_word_count_warning")
    if isinstance(warning, dict):
        lines.extend([
            "",
            "⚠️ MANUEL METİN UZUNLUK BİLGİSİ",
            f"Metin {warning.get('word_count')} kelime; hedef aralığı {warning.get('minimum')}-{warning.get('maximum')} kelime (hedef {warning.get('target')}).",
            "Bu bilgilendirme onayı engellemez. TTS sonrası ölçülen ses/video süre uyumu yine zorunlu teknik kontroldür.",
        ])
    if question:
        question_speaker = str(duo.get("yorum_tetikleyici_soru_speaker") or "").lower()
        if question_speaker not in {"female", "male"}:
            last_speaker = str((segments[-1] if segments else {}).get("speaker") or "female").lower()
            question_speaker = "male" if last_speaker == "female" else "female"
        if mode == "SOLO_FEMALE":
            question_speaker = "female"
        elif mode == "SOLO_MALE":
            question_speaker = "male"
        reader = "KADIN" if question_speaker == "female" else "ERKEK"
        lines.extend(["", f"SORU: {question}", f"SORU_OKUYUCU: {reader}"])
    return "\n".join(lines)


def _controlled_text_chunks(text, limit=3500):
    """Split Telegram text without exceeding its UTF-16 code-unit limit."""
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
        if end == 0:
            raise ValueError("Telegram metni güvenli biçimde parçalanamadı.")
        if end < len(remaining):
            split_at = remaining.rfind("\n", 0, end + 1)
            if split_at < end // 2:
                split_at = remaining.rfind(" ", 0, end + 1)
            if split_at > 0:
                end = split_at
        chunks.append(remaining[:end])
        remaining = remaining[end:]
    return chunks


def _send_long_text(chat_id, text, keyboard=None, *, delivery_key="controlled_stage_B"):
    text = str(text or "")
    chunks = _controlled_text_chunks(text) or ["Metin boş."]
    from telegram.telegram_pipeline_worker import _delivery_context, _delivery_initialize_assets
    context = _delivery_context()
    if context:
        _delivery_initialize_assets({delivery_key: "pending"})
    for index, chunk in enumerate(chunks):
        _tracked_send(
            chat_id, chunk, keyboard if index == len(chunks) - 1 else None,
            delivery_key, part_index=index, part_count=len(chunks),
        )


def _redact_error(value):
    text = str(value or "")
    patterns = (
        (r"(?i)(https?://api\.telegram\.org/bot)\d+:[A-Za-z0-9_-]+", r"\1[REDACTED]"),
        (r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+", r"\1[REDACTED]"),
        (r"(?i)([?&](?:key|api_key|token|access_token)=)[^&\s]+", r"\1[REDACTED]"),
        (r"(?i)(api[_-]?key|token|password|secret)(\s*[:=]\s*)[^\s,;]+", r"\1\2[REDACTED]"),
        (r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", "[REDACTED_BOT_TOKEN]"),
    )
    for pattern, replacement in patterns:
        text = re.sub(pattern, replacement, text)
    return text


def _existing_render_package(flow, session_id, manifest, log):
    """Return the already validated render on a delivery-only Stage E retry."""
    if manifest.get("status") != "E_CALISIYOR":
        return None
    try:
        # Reuse only while the original cover approval, QA binding and story context remain valid.
        flow._require_artifact_approval(manifest, "cover", "cover")
        legacy_continuation = flow._legacy_cover_continuation_ok(manifest)
        flow._verify_cover_binding(manifest, allow_legacy=legacy_continuation)
        story = flow._load_json(session_id, "story")
        flow._verify_story_context(manifest, story)
        qa_state = flow._load_json(session_id, "qa_state")
        if not flow._qa_state_passed(qa_state):
            raise RuntimeError("Önceki render paketi güncel QA PASS doğrulamasını geçemedi.")
        final_video = flow._artifact_path(manifest, "final_video")
        payload = flow._load_json(session_id, "payload")
        if final_video.is_file() and isinstance(payload, dict):
            if not legacy_continuation and not flow._render_used_approved_cover(manifest, payload):
                # The stored render was produced for a cover that is no longer
                # the approved one; delivering it would ship the old cover.
                log("♻️ Önceki final video güncel onaylı kapakla üretilmemiş; render yeniden çalıştırılacak.")
                return None
            flow.store.transition(session_id, manifest["revision"], "TESLIM_HAZIR")
            log("♻️ Önceki final video ve onay paketi doğrulandı; render tekrarlanmıyor.")
            return final_video, payload
    except Exception as exc:
        log(f"Önceki final paket doğrulanamadı; render yeniden çalıştırılacak: {type(exc).__name__}")
    return None


def _manual_social_qa_rejection_message(result):
    """Explain a rejected MANUEL social candidate without exposing raw payloads."""
    qa_state = result.get("qa_state") or {}
    if isinstance(qa_state, dict) and (
        qa_state.get("qa_unavailable") is True or qa_state.get("qa_error_type")
    ):
        return (
            "⚠️ QA servisine şu anda ulaşılamadı; bu bir içerik reddi değildir. "
            "Önceki onaylı sosyal paket korundu. QA yeniden erişilebilir olduğunda "
            "kontrolü tekrar deneyebilirsin."
        )
    failing = result.get("failing_checks")
    details = []
    if isinstance(failing, dict):
        for check, value in failing.items():
            if isinstance(value, str) and value.strip():
                details.append(f"{str(check).strip()}: {_redact_error(value.strip())}")
    elif isinstance(failing, list):
        for item in failing:
            if isinstance(item, str) and item.strip():
                details.append(_redact_error(item.strip()))
            elif isinstance(item, dict):
                check = str(item.get("check") or item.get("name") or "QA").strip()
                value = str(item.get("reason") or item.get("detail") or "").strip()
                if value:
                    details.append(f"{check}: {_redact_error(value)}")
    if not details:
        qa_state = result.get("qa_state") or {}
        if isinstance(qa_state, dict):
            for check in ("caption_check", "hashtag_check", "threads_check"):
                value = qa_state.get(check)
                if isinstance(value, str) and value.strip().upper().startswith(("FAIL", "BAŞARISIZ", "❌")):
                    details.append(f"{check}: {value.strip()}")
    reason = " ".join(details)
    reason = " ".join(reason.split())[:240]
    if not reason:
        reason = "QA kontrolü adını verdi ancak ayrıntılı red gerekçesi döndürmedi."
    return (
        "❌ Yeni sosyal metin QA kontrolünden geçmedi. "
        f"Gerekçe: {reason} "
        "Önceki onaylı metin ve QA paketi korundu; yeni aday kaydedilmedi."
    )


def _send_manual_social_qa_rejection_and_review(
    chat_id, result, previous, session_id, store=None, *,
    delivery_key="controlled_stage_C",
):
    """Send the QA explanation and the actionable prior package as distinct ledger assets."""
    _tracked_send(
        chat_id, _manual_social_qa_rejection_message(result), None,
        f"{delivery_key}_qa_rejection",
    )
    _send_threads_review(
        chat_id, previous, session_id, store=store,
        delivery_key=f"{delivery_key}_social_review",
    )


def _threads_text(result):
    caption_state = result.get("caption_state") or {}
    threads_state = result.get("threads_state") or {}
    caption = str(caption_state.get("reels_aciklamasi") or "").strip()
    hashtags = caption_state.get("reels_hashtagleri") or []
    threads = str(threads_state.get("threads_aciklamasi") or "").strip()
    qa_state = result.get("qa_state") or {}
    social_status = qa_state.get("social_asset_status") or {}
    caption_quarantined = (
        isinstance(social_status, dict)
        and (social_status.get("caption") or {}).get("status") == "QUARANTINE_ASSET"
    )
    threads_quarantined = bool(result.get("threads_quarantined")) or (
        isinstance(social_status, dict)
        and (social_status.get("threads") or {}).get("status") == "QUARANTINE_ASSET"
    )
    lines = ["📝 REELS CAPTION ÖNİZLEMESİ", ""]
    if caption:
        lines.append(caption)
        if hashtags:
            lines.append(" ".join(str(item) for item in hashtags))
    elif caption_quarantined:
        lines.append("Caption QA tarafından karantinaya alındı; teslim edilmeyecek.")
    else:
        lines.append("Caption metni boş.")
    lines.extend(["", "🧵 THREADS ÖNİZLEMESİ", ""])
    if threads:
        lines.append(threads)
    elif threads_quarantined:
        lines.append("Threads QA tarafından karantinaya alındı; teslim edilmeyecek.")
    else:
        lines.append("Threads metni boş.")
    lines.append("")
    alternatives = result.get("alternatives") or []
    if alternatives:
        lines.append("Threads alternatifleri:")
        for index, item in enumerate(alternatives[:5], 1):
            lines.append(f"{index}. {item}")
        lines.append("")
    if not result.get("qa_pass", True):
        lines.append("⚠️ Güncel sosyal paket QA onayından geçmedi; onay düğmesi kapalı.")
    return "\n".join(lines).strip()


def _send_threads_review(chat_id, result, session_id, store=None,
                         delivery_key="controlled_stage_C"):
    """Send the exact durable Threads artifact with its hash-bound buttons."""
    if store is None:
        from core.session_manifest import SessionManifestStore
        store = SessionManifestStore()
    approval_manifest = store.read(session_id)
    token = _approval_token(approval_manifest, "threads_state")
    rows = []
    threads_quarantined = bool(result.get("threads_quarantined"))
    social_status = (result.get("qa_state") or {}).get("social_asset_status") or {}
    caption_quarantined = (
        isinstance(social_status, dict)
        and (social_status.get("caption") or {}).get("status") == "QUARANTINE_ASSET"
    )
    if result.get("qa_pass", True) and not threads_quarantined:
        label = "✅ Threads'i onayla (Caption karantinada)" if caption_quarantined else "✅ Caption + Threads'i onayla"
        rows.append([_button(label, "threads_ok", session_id, token)])
    if threads_quarantined:
        rows.append([_button("⏭️ Threads'i karantinada bırak ve devam et", "threads_skip", session_id)])
    rows.append([
        _button("✍️ Caption'ı elle düzenle", "caption_manual", session_id),
        _button("✍️ Threads'i elle düzenle", "threads_manual", session_id),
    ])
    rows.append([_button("🤖 Threads'i notla yeniden üret", "threads_ai", session_id)])
    alternatives = result.get("alternatives") or []
    for index in range(min(len(alternatives), 5)):
        pick = f"ctl:thr_pick:{session_id}:{token}:{index}"
        if len(pick.encode("utf-8")) > 64:
            continue
        rows.append([{"text": f"{index + 1}. alternatifi seç", "callback_data": pick}])
    keyboard = {"inline_keyboard": rows}
    _send_long_text(chat_id, _threads_text(result), keyboard, delivery_key=delivery_key)


def _cover_caption(cover):
    selected = cover.get("selected") or {}
    lines = ["🖼️ KAPAK ONAYI", ""]
    for key, label in (("ust", "Üst başlık"), ("alt", "Alt başlık")):
        if selected.get(key):
            lines.append(f"{label}: {selected[key]}")
    alternatives = cover.get("alternatives") or []
    if alternatives:
        lines.extend(["", "Başlık alternatifleri (görseli onayladıktan sonra seçilecek):"])
        for index, item in enumerate(alternatives[:5], 1):
            if isinstance(item, dict):
                lines.append(f"{index}. {item.get('ust', '')} — {item.get('alt', '')}")
            else:
                lines.append(f"{index}. {item}")
    lines.extend(["", "Bu kapak görselini onaylarsan başlık seçenekleri ayrıca sunulacak."])
    return "\n".join(lines)


def _send_cover(chat_id, result, session_id, store=None):
    """Send the exact registered cover JPG as a Telegram photo preview.

    Fail-closed: without a real visual preview whose bytes hash-match the
    manifest artifacts, nothing is sent and no approval button is offered.
    Returns the sent preview hashes for the delivery record.
    """
    from telegram.telegram_pipeline_worker import _delivery_context, _delivery_initialize_assets, _tracked_telegram_request
    from core.session_manifest import sha256_file

    if store is None:
        from core.session_manifest import SessionManifestStore
        store = SessionManifestStore()
    approval_manifest = store.read(session_id)
    cover = result.get("cover") or {}
    preview = cover.get("visual_preview") or {}
    jpg_hash = str(preview.get("jpg_sha256") or "")
    png_hash = str(preview.get("png_sha256") or "")
    if not jpg_hash or not png_hash:
        raise RuntimeError(
            "Gerçek kapak görseli (önizleme) üretilemedi; metinle onay verilemez. "
            "Kapağı notla yeniden hazırlatmayı dene."
        )
    artifacts = approval_manifest.get("artifacts") or {}
    paths = {}
    for name, digest in (("cover_preview_jpg", jpg_hash), ("cover_preview_png", png_hash)):
        record = artifacts.get(name) or {}
        path = store._session_dir(session_id) / str(record.get("path") or "")
        if record.get("sha256") != digest or not path.is_file() or sha256_file(path) != digest:
            raise RuntimeError(
                "Kapak önizleme dosyası manifest artifact'iyle eşleşmiyor; "
                "güvenlik için gönderilmedi ve onay verilemez."
            )
        paths[name] = path
    text = _cover_caption(cover)
    keyboard = {"inline_keyboard": [[
        _button("✅ Görseli onayla", "cov_ok", session_id,
                _approval_token(approval_manifest, "cover")),
        _button("🤖 Notla yeniden hazırla", "cover_ai", session_id),
    ]]}
    image_path = paths["cover_preview_jpg"]
    context = _delivery_context()
    if context:
        _delivery_initialize_assets({COVER_PREVIEW_KEY: "pending"})
        with image_path.open("rb") as handle:
            _tracked_telegram_request(
                "sendPhoto",
                data={"chat_id": chat_id, "caption": text[:900],
                      "reply_markup": json.dumps(keyboard, ensure_ascii=False)},
                files={"photo": (image_path.name, handle, "image/jpeg")},
                delivery_key=COVER_PREVIEW_KEY,
            )
    else:
        with image_path.open("rb") as handle:
            _api("sendPhoto", data={"chat_id": chat_id, "caption": text[:900],
                                    "reply_markup": json.dumps(keyboard, ensure_ascii=False)},
                 files={"photo": (image_path.name, handle, "image/jpeg")})
    return {"jpg_sha256": jpg_hash, "png_sha256": png_hash}


def _record_cover_preview_with_retry(flow, session_id, jpg_sha256, png_sha256):
    """Persist the delivery record for an already-sent photo, bounded retries.

    Photo delivery and the manifest record are separate success conditions:
    a transient write failure (revision conflict from a concurrent
    callback, a brief local I/O error) is retried against a fresh manifest
    read without ever resending the photo. Persistent failure raises so
    the stage task stays incomplete and the parent offers the explicit
    ``cov_review`` recovery path.
    """
    import time

    from core.session_manifest import RevisionConflict

    last_exc = None
    for attempt in range(3):
        try:
            return flow.record_cover_preview_delivery(
                session_id, jpg_sha256, png_sha256,
            )
        except (RevisionConflict, OSError) as exc:
            last_exc = exc
            if attempt == 2:
                raise
            time.sleep(0.1 * (attempt + 1))
    raise last_exc  # pragma: no cover - loop always returns or raises


def _send_cover_and_record(flow, chat_id, result, session_id, store=None):
    """Send the preview photo, then persist the delivery record.

    If sending fails, nothing is recorded and no approval is possible. If
    the ledger already proves this task delivered the photo (scheduler
    retry of the same task), the photo is not resent; only the missing
    manifest record is completed with the exact sent hashes. If sending
    succeeds but the manifest write still fails after bounded retries, the
    exception surfaces so the task does not complete on the photo alone.
    """
    from telegram.telegram_pipeline_worker import _delivery_context

    cover = result.get("cover") or {}
    preview = cover.get("visual_preview") or {}
    if not preview and cover.get("qa_status") == "UNVERIFIED":
        _tracked_send(
            chat_id,
            "⚠️ Kapak QA tarafından doğrulanamadı ve karantinaya alındı. Kapaksız video üretimine devam edebilirsin.",
            {"inline_keyboard": [[_button("▶️ Kapağı atla ve videoyu üret", "cov_skip", session_id)]]},
            "controlled_stage_C",
        )
        return {}
    expected = {
        "jpg_sha256": str(preview.get("jpg_sha256") or ""),
        "png_sha256": str(preview.get("png_sha256") or ""),
    }
    if _stage_output_already_delivered(_delivery_context(), COVER_PREVIEW_KEY):
        if not expected["jpg_sha256"] or not expected["png_sha256"]:
            raise RuntimeError(
                "Kapak fotoğrafı teslim edilmiş ancak gönderilen görselin "
                "özetleri doğrulanamadı; kayıt tamamlanamadı."
            )
        _record_cover_preview_with_retry(
            flow, session_id, expected["jpg_sha256"], expected["png_sha256"],
        )
        return expected
    sent = _send_cover(chat_id, result, session_id, store=store)
    _record_cover_preview_with_retry(
        flow, session_id, sent["jpg_sha256"], sent["png_sha256"],
    )
    return sent


def _record_delivered_cover_preview(flow, session_id):
    """Recovery: this task's ledger delivered the photo; complete the record.

    Hashes come from the current durable cover package and are verified
    against the registered preview artifacts by core before anything is
    written. Failures propagate: without the manifest record the task must
    not be reported as delivered.
    """
    package = flow.cover_review_package(session_id)
    _record_cover_preview_with_retry(
        flow, session_id,
        package["preview_jpg_sha256"], package["preview_png_sha256"],
    )


def _cover_titles_text(package):
    selected_index = package.get("selected_index")
    lines = ["🏷️ BAŞLIK SEÇİMİ", ""]
    for index, item in enumerate(package.get("alternatives") or []):
        marker = " (mevcut kapaktaki başlık)" if index == selected_index else ""
        lines.append(f"{index + 1}. {item.get('ust', '')} — {item.get('alt', '')}{marker}")
    lines.extend(["", "Onaylamak veya değiştirmek istediğin başlığı seç."])
    return "\n".join(lines).strip()


def _send_cover_titles(chat_id, package, session_id, store=None,
                       delivery_key="controlled_stage_C"):
    """Send hash-bound title choices for the visually approved cover."""
    if store is None:
        from core.session_manifest import SessionManifestStore
        store = SessionManifestStore()
    manifest = package.get("manifest") or store.read(session_id)
    token = _approval_token(manifest, "cover")
    rows = []
    for index in range(min(len(package.get("alternatives") or []), 5)):
        pick = f"ctl:cov_pick:{session_id}:{token}:{index}"
        if len(pick.encode("utf-8")) > 64:
            continue
        rows.append([{"text": f"{index + 1}. başlığı seç", "callback_data": pick}])
    rows.append([_button("✍️ Başlığı kendim yazacağım", "cov_title_manual", session_id)])
    rows.append([_button("🤖 Notla yeniden hazırla", "cover_ai", session_id)])
    _tracked_send(
        chat_id, _cover_titles_text(package),
        {"inline_keyboard": rows}, delivery_key,
    )


def _main():
    from core.controlled_pipeline import ControlledPipeline
    from core.media import video_suresini_al
    from core.router import SmartRouter
    from core.session_manifest import SessionManifestStore
    from telegram.telegram_pipeline_worker import _delivery_context
    from telegram.delivery_ledger import start_lease_watchdog

    delivery_context = _delivery_context()
    if delivery_context:
        start_lease_watchdog(delivery_context)
        delivery_context[0].recover()
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    stage = os.environ["CONTROLLED_STAGE"].upper()
    action = os.environ.get("CONTROLLED_ACTION", "run").strip().lower()
    session_id = os.environ.get("CONTROLLED_SESSION_ID", "").strip()
    store = SessionManifestStore()
    flow = ControlledPipeline(store)
    router = SmartRouter()
    log = lambda message, *_args, **_kwargs: print(str(message), flush=True)

    if not session_id and stage == "A":
        source = Path(os.environ["CONTROLLED_SOURCE_PATH"])
        owner_user_id = str(os.environ.get("TELEGRAM_USER_ID") or "").strip()
        if not owner_user_id:
            raise RuntimeError("MANUEL oturum sahibi Telegram kullanıcı kimliği bulunamadı.")
        existing = store.active_session(chat_id)
        if existing and (existing.get("metadata") or {}).get("controlled_pipeline") is True:
            existing_owner = str((existing.get("metadata") or {}).get("owner_user_id") or "").strip()
            if existing_owner and existing_owner != owner_user_id:
                raise RuntimeError("Bu MANUEL oturum başka bir kullanıcı tarafından başlatılmış.")
            if not existing_owner and str(chat_id) != owner_user_id:
                raise RuntimeError("Eski grup oturumunun sahibi kayıtlı değil; güvenlik için yeni oturum başlat.")
            session_id = existing["session_id"]
            status = existing.get("status")
            _verify_existing_source(existing, source)
            if status == "HATA_KURTARILABILIR":
                if existing.get("resume_state") not in {"A_KUYRUKTA", "A_CALISIYOR"}:
                    raise RuntimeError("Bu sohbette başka aşamada bekleyen MANUEL oturum var; önce onu tamamla.")
                flow.resume(session_id, existing["revision"])
            elif status not in {"A_KUYRUKTA", "A_CALISIYOR"}:
                raise RuntimeError("Bu sohbette zaten etkin bir MANUEL oturum var; önce onu tamamla.")
        else:
            duration = video_suresini_al(str(source))
            if not duration or duration <= 0:
                raise RuntimeError("Video süresi güvenli biçimde okunamadı.")
            session = flow.create_session(
                chat_id, source, mime_type="video/mp4", sure_saniye=duration,
                content_tone=os.environ.get("CONTENT_TONE", "dengeli"),
                production_notes=os.environ.get("VIDEO_ANALYSIS_NOTE", ""),
                legacy_voice="Autonoe", owner_user_id=owner_user_id, reserve_bytes=0,
            )
            session_id = session["session_id"]
    if not session_id:
        raise RuntimeError("Kontrollü oturum kimliği bulunamadı.")

    manifest = store.read(session_id)
    if manifest.get("chat_id") != str(chat_id):
        raise RuntimeError("Kontrollü oturum bu Telegram sohbetine ait değil.")
    stage_key = f"controlled_stage_{stage}"
    if stage == "C" and _stage_output_already_delivered(delivery_context, COVER_PREVIEW_KEY):
        # This task's tracked photo already reached Telegram; if a previous
        # attempt crashed before the manifest delivery record was written,
        # complete that record now (bounded retry, explicit hashes) without
        # resending. A delivered stage-C *text* proves nothing about the
        # photo, so the two ledger assets are checked separately.
        _record_delivered_cover_preview(flow, session_id)
        return
    # ``cover_prepare`` has exactly one output -- the preview photo tracked
    # under COVER_PREVIEW_KEY -- so a delivered stage-C *text* must never
    # short-circuit it into exiting without sending the photo. Every other
    # action keeps the existing text idempotency return.
    if action != "cover_prepare" and stage in {"A", "B", "C"} and _stage_output_already_delivered(delivery_context, stage_key):
        return

    if stage == "A":
        if action == "story_ai":
            result = flow.reevaluate_story(session_id, router, os.environ.get("CONTROLLED_NOTE", ""), log)
        elif action == "story_manual":
            result = flow.set_manual_story(session_id, os.environ.get("CONTROLLED_NOTE", ""))
        elif action == "run" and manifest.get("status") == "HIKAYE_BEKLIYOR":
            result = {"story": flow._load_json(session_id, "story")}
        else:
            result = flow.run_story(session_id, router, log=log)
        text = _story_text(result.get("story") or {})
        approval_manifest = store.read(session_id)
        keyboard = {"inline_keyboard": [
            [_button("✅ Hikâyeyi onayla", "story_ok", session_id,
                     _approval_token(approval_manifest, "story"))],
            [_button("🤖 Notla yeniden değerlendir", "story_ai", session_id),
             _button("✍️ Konuyu kendim yazacağım", "story_manual", session_id)],
        ]}
        _send_long_text(chat_id, text, keyboard, delivery_key=stage_key)
        return

    if stage == "B":
        # A finishing correction may only clear the pending-revision record it
        # created itself (see ControlledPipeline.run_script/set_manual_script).
        task_id = os.environ.get("CONTROLLED_TASK_ID", "").strip()
        if action == "script_ai":
            result = flow.reevaluate_script(
                session_id, router, os.environ.get("CONTROLLED_NOTE", ""), log, task_id=task_id,
            )
        elif action == "script_manual":
            result = flow.set_manual_script(
                session_id, os.environ.get("CONTROLLED_NOTE", ""), task_id=task_id,
            )
        elif action == "script_generate" and manifest.get("status") == "METIN_ONAYI_BEKLIYOR":
            current = store.read(session_id)
            result = {
                "manifest": current, "text": flow._load_text(session_id, "text"),
                "reels_state": flow._load_json(session_id, "reels_state"),
                "duo_plan": flow._load_json(session_id, "duo_plan"),
                "duo_script": flow._load_json(session_id, "duo_script"),
                "checkpoint": flow._load_json(session_id, "script_checkpoint"),
            }
        else:
            result = flow.run_script(session_id, router, log)
        approval_manifest = store.read(session_id)
        keyboard = {"inline_keyboard": [
            [_button("✅ Seslendirme metnini onayla", "script_ok", session_id,
                     _approval_token(approval_manifest, "script_checkpoint"))],
            [_button("🤖 Notla yeniden hazırla", "script_ai", session_id),
             _button("✍️ Metni kendim düzenleyeceğim", "script_manual", session_id)],
        ]}
        _send_long_text(chat_id, _script_text(result), keyboard, delivery_key=stage_key)
        return

    if stage == "C":
        if action == "threads_review":
            result = flow.threads_review_package(session_id)
            if result.get("threads_quarantined"):
                _send_threads_review(chat_id, result, session_id, store=store, delivery_key=stage_key)
            elif not result.get("qa_pass", True):
                _tracked_send(chat_id, "❌ Threads metni için güncel QA PASS bulunamadı. Onay kapalı; notla yeniden üretebilirsin.",
                              {"inline_keyboard": [[_button("🤖 Threads'i notla yeniden üret", "threads_ai", session_id)]]}, stage_key)
            else:
                _send_threads_review(chat_id, result, session_id, store=store, delivery_key=stage_key)
            return
        if action == "threads_skip":
            result = flow.skip_quarantined_threads(session_id, router, log)
            _send_cover_and_record(flow, chat_id, result, session_id, store=store)
            return
        if action in {"caption_manual", "threads_manual"}:
            task_id = os.environ.get("CONTROLLED_TASK_ID", "").strip()
            if action == "caption_manual":
                result = flow.set_manual_caption(
                    session_id, router, os.environ.get("CONTROLLED_NOTE", ""), log,
                    task_id=task_id,
                )
            else:
                result = flow.set_manual_threads(
                    session_id, router, os.environ.get("CONTROLLED_NOTE", ""), log,
                    task_id=task_id,
                )
            if result.get("qa_pass", False):
                _send_threads_review(chat_id, result, session_id, store=store, delivery_key=stage_key)
            else:
                previous = flow.threads_review_package(session_id)
                _send_manual_social_qa_rejection_and_review(
                    chat_id, result, previous, session_id, store=store,
                    delivery_key=stage_key,
                )
            return
        if action in {"threads_ai", "threads_pick"}:
            if action == "threads_ai":
                result = flow.reevaluate_threads(
                    session_id, router, os.environ.get("CONTROLLED_NOTE", ""), log,
                    task_id=os.environ.get("CONTROLLED_TASK_ID", "").strip(),
                )
            else:
                result = flow.select_threads_alternative(
                    session_id, router, int(os.environ.get("CONTROLLED_NOTE", "")), log,
                )
            if not result.get("qa_pass", True):
                # Keep-old-on-QA-fail: the message below re-offers approval
                # only for the unchanged previous text (its QA still
                # passes); the rejected candidate was never registered.
                current = store.read(session_id)
                keyboard_rows = [[_button("🤖 Threads'i yeni notla yeniden üret", "threads_ai", session_id)]]
                try:
                    previous = flow.threads_review_package(session_id)
                    if previous.get("qa_pass", True):
                        keyboard_rows.insert(0, [_button(
                            "✅ Önceki Threads metnini onayla", "threads_ok", session_id,
                            _approval_token(current, "threads_state"),
                        )])
                except Exception:
                    pass
                _tracked_send(chat_id, "❌ Yeni Threads QA kontrolünden geçmedi; önceki metin ve QA sonucu korundu. Önceki metni onaylayabilir veya başka bir notla yeniden üretebilirsin; render kapalı.",
                              {"inline_keyboard": keyboard_rows}, stage_key)
            else:
                _send_threads_review(chat_id, result, session_id, store=store, delivery_key=stage_key)
            return
        if action == "cover_review":
            # Delivery-only resend of the durable cover package: no cover,
            # TTS, Threads or QA work is repeated here.
            try:
                package = flow.cover_review_package(session_id)
            except Exception:
                _tracked_send(chat_id, "❌ Onaylanabilir güncel kapak görseli bulunamadı. Kapağı notla yeniden hazırlatabilirsin; render kapalı.",
                              {"inline_keyboard": [[_button("🤖 Kapak için yeni not gönder", "cover_ai", session_id)]]}, stage_key)
                return
            _send_cover_and_record(
                flow, chat_id,
                {"cover": package["cover"], "manifest": package["manifest"]},
                session_id, store=store,
            )
            return
        if action == "cover_titles":
            package = None
            try:
                package = flow.cover_review_package(session_id)
            except Exception:
                package = None
            if not package or not package.get("preview_delivered") or not package.get("visual_approved"):
                _tracked_send(chat_id, "❌ Başlık seçenekleri için önce güncel kapak görselinin gönderilmiş ve onaylanmış olması gerekir.",
                              {"inline_keyboard": [[
                                  _button("🖼️ Kapak önizlemesini yeniden gönder", "cov_review", session_id),
                                  _button("🤖 Notla yeniden hazırla", "cover_ai", session_id),
                              ]]}, stage_key)
                return
            _send_cover_titles(chat_id, package, session_id, store=store, delivery_key=stage_key)
            return
        if action == "cover_pick":
            result = flow.select_cover_title(
                session_id, router, int(os.environ.get("CONTROLLED_NOTE", "")),
                os.environ.get("CONTROLLED_COVER_HASH", ""), log,
            )
            if result.get("title_approved"):
                _tracked_send(chat_id, "✅ Kapak görseli ve başlık onaylandı. Render ve teslimat kuyruğa alındı.", None, stage_key)
                return
            if not result.get("qa_pass", True):
                rows = []
                try:
                    package = flow.cover_review_package(session_id)
                    if package.get("preview_delivered"):
                        rows.append([_button(
                            "✅ Önceki kapak görselini onayla", "cov_ok", session_id,
                            _approval_token(store.read(session_id), "cover"),
                        )])
                except Exception:
                    pass
                rows.append([_button("🤖 Kapak için yeni not gönder", "cover_ai", session_id)])
                _tracked_send(chat_id, "❌ Seçtiğin başlık QA kontrolünden geçmedi; önceki kapak korundu. Önceki görseli yeniden onaylayabilir veya yeni not gönderebilirsin; render kapalı.",
                              {"inline_keyboard": rows}, stage_key)
                return
            _send_cover_and_record(flow, chat_id, result, session_id, store=store)
            return
        if action == "cover_prepare":
            result = flow.prepare_cover_after_threads_approval(session_id, router, log)
            _send_cover_and_record(flow, chat_id, result, session_id, store=store)
            return
        if action == "cover_title_manual":
            result = flow.set_manual_cover_title(
                session_id, router, os.environ.get("CONTROLLED_NOTE", ""), log,
                task_id=os.environ.get("CONTROLLED_TASK_ID", "").strip(),
            )
            if not result.get("qa_pass", False):
                _tracked_send(
                    chat_id,
                    "❌ Manuel kapak başlığı QA kontrolünden geçmedi; önceki kapak korundu. Önceki görseli yeniden onaylayabilir veya yeni başlık gönderebilirsin.",
                    None, stage_key,
                )
                _send_cover_and_record(flow, chat_id, result, session_id, store=store)
            else:
                _send_cover_and_record(flow, chat_id, result, session_id, store=store)
            return
        if action == "cover_ai":
            result = flow.reevaluate_cover(
                session_id, router, os.environ.get("CONTROLLED_NOTE", ""), log,
                task_id=os.environ.get("CONTROLLED_TASK_ID", "").strip(),
            )
        elif action == "audio_qa_cover" and manifest.get("status") == "THREADS_BEKLIYOR":
            current = store.read(session_id)
            if flow._has_valid_threads_approval(current):
                result = flow.prepare_cover_after_threads_approval(session_id, router, log)
                _send_cover_and_record(flow, chat_id, result, session_id, store=store)
            else:
                result = flow.threads_review_package(session_id)
                if result.get("threads_quarantined"):
                    _send_threads_review(chat_id, result, session_id, store=store, delivery_key=stage_key)
                elif not result.get("qa_pass", True):
                    _tracked_send(chat_id, "❌ Threads metni için güncel QA PASS bulunamadı. Onay kapalı; notla yeniden üretebilirsin.",
                                  {"inline_keyboard": [[_button("🤖 Threads'i notla yeniden üret", "threads_ai", session_id)]]}, stage_key)
                else:
                    _send_threads_review(chat_id, result, session_id, store=store, delivery_key=stage_key)
            return
        elif action == "audio_qa_cover" and manifest.get("status") in {"KAPAK_BEKLIYOR", "QA_KALDI"}:
            qa_state = flow._load_json(session_id, "qa_state")
            if flow._qa_state_passed(qa_state):
                result = {"manifest": manifest, "qa_pass": True, "cover": flow._load_json(session_id, "cover")}
            else:
                result = {"manifest": manifest, "qa_pass": False, "qa_state": qa_state}
        else:
            result = flow.run_audio_qa_cover(session_id, router, reserve_bytes=0, log=log)
        if not result.get("qa_pass", True):
            if action == "cover_ai":
                rows = []
                try:
                    package = flow.cover_review_package(session_id)
                    if package.get("preview_delivered"):
                        rows.append([_button(
                            "✅ Önceki kapak görselini onayla", "cov_ok", session_id,
                            _approval_token(store.read(session_id), "cover"),
                        )])
                except Exception:
                    pass
                rows.append([_button("🤖 Kapak için yeni not gönder", "cover_ai", session_id)])
                _tracked_send(chat_id, "❌ Yeni kapak QA kontrolünden geçmedi; önceki kapak korundu. Önceki görseli yeniden onaylayabilir veya başka bir notla yeniden değerlendirebilirsin; render kapalı.",
                              {"inline_keyboard": rows}, stage_key)
            else:
                _tracked_send(chat_id, "❌ QA geçişi onay vermedi. Render durduruldu. Senaryoyu notla yeniden hazırlatabilir veya elle düzeltebilirsin.",
                              {"inline_keyboard": [[
                                  _button("🤖 Senaryoyu notla düzelt", "script_ai", session_id),
                                  _button("✍️ Senaryoyu elle düzenle", "script_manual", session_id),
                              ]]}, stage_key)
            return
        if result.get("threads_review"):
            _send_threads_review(chat_id, result, session_id, store=store, delivery_key=stage_key)
            return
        _send_cover_and_record(flow, chat_id, result, session_id, store=store)
        return

    if stage == "E":
        manifest = store.read(session_id)
        if manifest.get("status") in {"E_KUYRUKTA", "E_CALISIYOR"}:
            reused = _existing_render_package(flow, session_id, manifest, log)
            if reused is not None:
                final_video, payload = reused
            else:
                result = flow.run_render(session_id, router, reserve_bytes=0, log=log)
                final_video = Path(result["final_video"])
                payload = result.get("payload") or {}
        elif manifest.get("status") == "TESLIM_HAZIR":
            final_video = flow._artifact_path(manifest, "final_video")
            payload = flow._load_json(session_id, "payload")
        elif manifest.get("status") == "GONDERILIYOR":
            delivery_state = delivery_context[0].summary() if delivery_context else {"overall": "not_started"}
            if delivery_state.get("overall") == "delivered":
                current = store.read(session_id)
                store.transition(session_id, current["revision"], "TESLIM_EDILDI")
                return
            delivery_assets = delivery_state.get("assets") or {}
            uncertain = delivery_state.get("overall") == "ambiguous" or any(
                (asset or {}).get("status") in {"ambiguous", "sending"}
                for asset in delivery_assets.values()
            )
            if uncertain:
                current = store.read(session_id)
                store.transition(
                    session_id, current["revision"], "TESLIM_BELIRSIZ",
                    error="Önceki Telegram teslimatının sonucu belirsiz; tekrar gönderim engellendi.",
                )
                raise RuntimeError("Önceki Telegram teslimatı belirsiz; çift gönderimi önlemek için durduruldu.")
            if delivery_state.get("overall") in {"partial", "failed"}:
                current = store.read(session_id)
                store.transition(
                    session_id, current["revision"], "HATA_KURTARILABILIR",
                    error="Telegram teslimatı: önceki kesin ret; yalnız eksik parçalar yeniden denenebilir.",
                )
                raise RuntimeError("Telegram bazı parçaları kesin olarak reddetti; güvenli yeniden deneme gerekli.")
            final_video = flow._artifact_path(manifest, "final_video")
            payload = flow._load_json(session_id, "payload")
        elif manifest.get("status") == "TESLIM_EDILDI":
            return
        else:
            raise RuntimeError(f"Teslimat aşaması beklenmeyen durumda: {manifest.get('status')}")

        caption_state = payload.get("caption_state") or {}
        caption = str(caption_state.get("reels_aciklamasi") or "").strip()
        hashtags = caption_state.get("reels_hashtagleri") or []
        if isinstance(hashtags, str):
            hashtags = [hashtags]
        if isinstance(hashtags, list) and hashtags:
            caption = (caption + "\n\n" + " ".join(str(tag) for tag in hashtags)).strip()
        from telegram.telegram_pipeline_worker import (
            _delivery_initialize_assets, send_message,
        )
        caption_fits_video = len(caption.encode("utf-16-le")) // 2 <= 1024
        video_caption = caption if caption_fits_video else ""
        caption_parts = [] if caption_fits_video else _controlled_text_chunks(caption)
        if delivery_context:
            _delivery_initialize_assets({
                "controlled_final_video": "pending",
                "controlled_caption": "pending" if caption_parts else "not_available",
            })
        current = store.read(session_id)
        if current.get("status") != "GONDERILIYOR":
            current = store.transition(session_id, current["revision"], "GONDERILIYOR")
        try:
            delivery_assets = (delivery_context[0].summary().get("assets") or {}) if delivery_context else {}
            video_asset = delivery_assets.get("controlled_final_video") or {}
            video_status = video_asset.get("status")
            if video_status in {"ambiguous", "sending"}:
                raise RuntimeError("Final video Telegram teslimatının sonucu belirsiz; tekrar gönderilmeyecek.")
            if video_status != "delivered":
                # P2-1 (PR #55): önceki denemede 413 alan boyut defterde
                # kalıcıdır; aynı ilk dosya boşa yeniden yüklenmez.
                rejected_part = ((video_asset.get("parts") or {}).get("0") or {})
                known_rejected = rejected_part.get("rejected_size_bytes")
                _send_controlled_final_video(
                    str(final_video), video_caption,
                    allow_retry=video_status == "failed_definitive",
                    log=log,
                    known_rejected_bayt=(
                        known_rejected if type(known_rejected) is int else None
                    ),
                )
            caption_asset = delivery_assets.get("controlled_caption") or {}
            caption_status = caption_asset.get("status")
            caption_parts_state = caption_asset.get("parts") or {}
            if caption_parts and caption_status in {"ambiguous", "sending"}:
                raise RuntimeError("Açıklama parçalarının Telegram teslimat sonucu belirsiz; tekrar gönderilmeyecek.")
            for index, part in enumerate(caption_parts):
                part_status = (caption_parts_state.get(str(index)) or {}).get("status")
                if part_status == "delivered":
                    continue
                if part_status in {"ambiguous", "sending"}:
                    raise RuntimeError(f"Açıklamanın {index + 1}. parçasının teslim sonucu belirsiz.")
                send_message(
                    part, delivery_key="controlled_caption", part_index=index,
                    part_count=len(caption_parts),
                    allow_retry=part_status == "failed_definitive",
                )
        except Exception as exc:
            current = store.read(session_id)
            if current.get("status") == "GONDERILIYOR":
                summary = delivery_context[0].summary() if delivery_context else {"overall": "not_started"}
                assets = summary.get("assets") or {}
                ambiguous = bool(getattr(exc, "ambiguous", False)) or summary.get("overall") == "ambiguous" or any(
                    (asset or {}).get("status") in {"ambiguous", "sending"}
                    for asset in assets.values()
                )
                definite_rejection = any(
                    (asset or {}).get("status") == "failed_definitive"
                    for asset in assets.values()
                )
                if ambiguous:
                    new_status = "TESLIM_BELIRSIZ"
                    error = f"Telegram teslimatı belirsiz: {type(exc).__name__}"
                elif definite_rejection:
                    new_status = "HATA_KURTARILABILIR"
                    error = f"Telegram teslimatı: {type(exc).__name__}"
                else:
                    new_status = "HATA_KURTARILABILIR"
                    error = f"Kontrollü Stage E: {type(exc).__name__}"
                store.transition(session_id, current["revision"], new_status, error=error)
            raise
        current = store.read(session_id)
        store.transition(session_id, current["revision"], "TESLIM_EDILDI")
        _send(chat_id, "✅ Reels üretildi ve Telegram'a teslim edildi.")
        return

    raise ValueError(f"Bilinmeyen kontrollü aşama: {stage}")


def main():
    try:
        _main()
    except Exception as exc:
        # Child failures must leave a concise, redacted reason for the durable
        # parent worker to show with the stage-specific recovery controls.
        try:
            from core.session_manifest import SessionManifestStore
            store = SessionManifestStore()
            session_id = os.environ.get("CONTROLLED_SESSION_ID", "").strip()
            manifest = store.read(session_id) if session_id else store.active_session(os.environ.get("TELEGRAM_CHAT_ID", ""))
            if manifest:
                message = _redact_error(exc).replace("\n", " ").replace("\r", " ")
                summary = f"{type(exc).__name__}: {message}"[:280]
                store._write_update(
                    manifest["session_id"], manifest["revision"],
                    lambda current: current.update(last_error=summary),
                )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()

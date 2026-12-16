"""pipeline.py — Üretim orkestratörü.

Katmanlar:
  1. pipeline_calistir      : video girdili tam üretim (forensic → research →
     editorial → agentic döngü → QA → FFmpeg render → payload).
  2. metin_pipeline_calistir: video analizi olmadan metin girdili üretim.
  3. _qa_regeneration_loop  : agentic üretim + caption/threads + final QA;
     bir olağan yenileme ve yalnız sosyal hedeflerde bir ek yenileme hakkı vardır.
     Yenileme sonrası yalnız sosyal hedefler nonblocking olabilir; DUO_SCRIPT_FAIL
     ve VOICEOVER_FAIL her durumda fail-closed kalır.

Sosyal korumalar (artifact/boş çıktı doğrulaması + Fact Lock tabanlı fallback)
bu modülde NİTELEMSİZ (native) uygulanır; ayrı monkey-patch katmanı yoktur.
Agentic 4 ajanlı üretim döngüsü core.agentic'tedir.
"""
import json
import os
import re
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from core.agentic import (
    _asiri_yukte_atla_mi, _istek_profili, _beklenen_gercek_mod, _coerce_positive_float,
    _critic_kayitli_onay_gecerli_mi, _istege_bagli_router_baglami, _kelime_sayisi, _reels_kelime_ayarlarini_hazirla,
    _run_timed, _ses_sure_uyumlu_mu, _stage,
    _object_state_or_empty,
    agentic_icerik_uretimi, kapaklari_yeniden_uret,
)
from core.anlati_ekseni import (
    GORSEL_OLAY, anlati_ekseni_talimati, bilgi_yogunlugunu_olc, gozlem_ayrim_bloku,
)
from core.fiyat_kilidi import fiyat_talimati, metindeki_tl_tutarlar, turkiye_fiyati_metni
from core.web_search import (
    kimlik_notla_celisiyor_mu, kullanici_notu_arastirmasi,
    otv_ek_arastirma, web_arastirma_yap,
)
from core.otv_kilidi import (
    kapaklari_otv_kilidine_cek,
    otv_kilidi_hesapla,
    otv_tutarlilik_sorunlari,
    sosyal_metni_otv_kilidine_cek,
    vergi_kilidi_talimati,
    vergi_kilidini_uygula,
)
from core.config import ALTYAZI_AKTIF, KAPAK_AKTIF, KELIME_HIZI_ORANI, PIPELINE_ADIMLARI
from core.schemas import (
    VIDEO_ANALYSIS_SCHEMA, FACT_LOCK_SCHEMA, EDITORIAL_SCHEMA,
    CAPTION_SCHEMA, THREADS_SCHEMA, QA_SCHEMA,
)
from core.schema_validation import StructuredOutputValidationError, validate_structured_output
from core.prompts import (
    forensic_analiz_promptunu_olustur, research_promptunu_olustur, editorial_promptunu_olustur,
    caption_promptunu_olustur, threads_promptunu_olustur,
    qa_promptunu_olustur, durumu_metne_donustur, girdi_birlestir,
    kullanici_notu_icerik, kullanici_notu_kurallari, kullanici_notu_temizle,
)
from core.media import (
    gecici_dosya_yolu, kapak_yazi_bitis_saniyesi, video_ve_sesi_birlestir,
    medya_raporu, video_suresini_al,
)
from core.kapak import kapak_hazirla
from core.dikey import HEDEF_H, HEDEF_W, dikey_filtresi, gorunen_boyut
from core.altyazi import altyazi_filtresi, altyazi_hazirla
from core.kapak_baslik import basliklari_sirala, kapak_basligini_sec
from core.narration_mode import anlatim_modu_karar_ver
from core.gemini_observation import observe_stage_attempt, observe_stage_result, observe_stage_wait
from core.production_metrics import (
    attach_tts_history, diagnostic, editorial_trace, legacy_editorial_audit, production_metrics, usage_snapshot,
)
from core.social_fallbacks import (
    caption_fallback, limit_social_text as _limit_social_text,
    looks_like_artifact, sanitize_hashtags,
    text as _text, threads_fallback,
)

TOPLAM_ADIM = len(PIPELINE_ADIMLARI)
MAX_QA_REGEN = 1
# Telegram video caption sınırı 1024 karakter; açıklama + 5 hashtag güvenli
# biçimde sığmalı ki worker sonradan metni kesmek ZORUNDA KALMASIN
# (caption_prompt.txt'taki 700-850 hedefinin kod tarafındaki sert tavanı).
CAPTION_AZAM_KARAKTER = 900
HASHTAG_AZAM_SAYI = 5
# Seslendirme/video yenilemesinden sonra kalan hatalar YALNIZ sosyal katmandaysa
# (caption / threads / kapak metni — videoyu değiştirmeyen, ucuz çağrılar) QA
# geri bildirimiyle bir ek yenileme turu daha yapılır; kalite teslim edilmeden
# önce düzeltilmeye çalışılır.
SOCIAL_QA_EXTRA_REGEN = 1
SOCIAL_REGEN_MAX = 1

QA_REGEN_TARGETS = {
    "VOICEOVER_FAIL",
    "COVER_FAIL",
    "DUO_SCRIPT_FAIL",
    "CAPTION_FAIL",
    "THREADS_FAIL",
}


# --- Küçük yardımcılar ---------------------------------------------------------

def _resolve_video_duration_strict(sure_saniye, temp_input_video):
    direct = _coerce_positive_float(sure_saniye)
    if direct is not None:
        return direct
    if temp_input_video and os.path.exists(temp_input_video):
        measured = _coerce_positive_float(video_suresini_al(temp_input_video))
        if measured is not None:
            return measured
    return None


def _json_object_or_none(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value.strip())
            return parsed if isinstance(parsed, dict) else None
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
    return None


def _caption_kurallari_uygula(deger, hashtags):
    """Deterministik sosyal kurallar — model sözünü tutmazsa KOD tutar:
      * açıklama: CAPTION_AZAM_KARAKTER tavanı; cümle sınırında kes, yoksa
        kelime sınırında kesip yarım kesimi belirgin üç noktayla işaretle;
      * hashtag: tekrarsız, HASHTAG_AZAM_SAYI tavanı (sıra korunur).
    Prompt'taki '700-850 karakter, TAM 5 hashtag' kuralının kod tarafındaki
    güvencesidir; kısa metin burada UZATILMAZ (QA caption_check + kontrollü
    yenileme mekanizmasıyla işlenir)."""
    deger = _limit_social_text(str(deger or "").strip(), CAPTION_AZAM_KARAKTER)[0]
    etiketler, gorulen = [], set()
    for t in (hashtags or []):
        t = str(t or "").strip()
        if not t:
            continue
        anahtar = t.lstrip("#").casefold()
        if not anahtar or anahtar in gorulen:
            continue
        gorulen.add(anahtar)
        etiketler.append(t)
        if len(etiketler) >= HASHTAG_AZAM_SAYI:
            break
    return deger, etiketler


def _social_text_diagnostics(previous, truncated, incomplete):
    previous = previous if isinstance(previous, dict) else {}
    return {
        "truncated": bool(previous.get("truncated") or truncated),
        "incomplete": bool(previous.get("incomplete") or incomplete),
    }


def _caption_state_normalize(value, log=None, *, preserve_diagnostics=True):
    """Metadata ajanı (`reels_aciklama`/`reels_hashtag`) ve Caption ajanı
    (`reels_aciklamasi`/`reels_hashtagleri`) çıktıları aynı forma indirgenir;
    title ve kesim teşhisi korunur, hashtagler deterministik biçimde sınırlandırılır."""
    parsed = _json_object_or_none(value)
    if parsed is not None:
        aciklama = parsed.get("reels_aciklamasi") or parsed.get("reels_aciklama") or ""
        hashtags = parsed.get("reels_hashtagleri")
        if not isinstance(hashtags, list) or not hashtags:
            hashtags = parsed.get("reels_hashtag")
        ham = hashtags if isinstance(hashtags, list) else []
        ham_deger = str(aciklama or "").strip()
        deger, truncated, incomplete = _limit_social_text(ham_deger, CAPTION_AZAM_KARAKTER)
        deger, etiketler = _caption_kurallari_uygula(deger, ham)
        ham_adet = len([x for x in ham if str(x or "").strip()])
        if callable(log) and (deger != ham_deger or len(etiketler) < ham_adet):
            log(f"✂️ Caption kuralları uygulandı: açıklama {len(ham_deger)}→{len(deger)} karakter | hashtag {ham_adet}→{len(etiketler)} (tavan {CAPTION_AZAM_KARAKTER} karakter / {HASHTAG_AZAM_SAYI} etiket).")
        normalized = {"reels_aciklamasi": deger, "reels_hashtagleri": etiketler}
        title = str(parsed.get("reels_baslik") or "").strip()
        if title:
            normalized["reels_baslik"] = title
        prior_map = parsed.get("_social_text_diagnostics") if preserve_diagnostics else None
        previous = prior_map.get("reels_aciklamasi") if isinstance(prior_map, dict) else None
        diagnostics = _social_text_diagnostics(previous, truncated, incomplete)
        if diagnostics["truncated"] or diagnostics["incomplete"]:
            normalized["_social_text_diagnostics"] = {"reels_aciklamasi": diagnostics}
        return normalized
    if isinstance(value, str) and value.strip():
        ham_deger = value.strip()
        deger, truncated, incomplete = _limit_social_text(ham_deger, CAPTION_AZAM_KARAKTER)
        deger, _ = _caption_kurallari_uygula(deger, [])
        normalized = {"reels_aciklamasi": deger, "reels_hashtagleri": []}
        diagnostics = _social_text_diagnostics({}, truncated, incomplete)
        if diagnostics["truncated"] or diagnostics["incomplete"]:
            normalized["_social_text_diagnostics"] = {"reels_aciklamasi": diagnostics}
        return normalized
    return {"reels_aciklamasi": "", "reels_hashtagleri": []}


def _threads_state_normalize(value, *, preserve_diagnostics=True):
    parsed = _json_object_or_none(value)
    if parsed is not None:
        text_value = parsed.get("threads_aciklamasi", "")
        prior_map = parsed.get("_social_text_diagnostics") if preserve_diagnostics else None
        previous = prior_map.get("threads_aciklamasi") if isinstance(prior_map, dict) else None
    elif isinstance(value, str):
        text_value = value
        previous = None
    else:
        text_value = ""
        previous = None
    normalized, truncated, incomplete = _limit_social_text(text_value, 500)
    diagnostics = _social_text_diagnostics(previous, truncated, incomplete)
    return {
        "threads_aciklamasi": normalized,
        "_social_text_diagnostics": {"threads_aciklamasi": diagnostics},
    }


def _ilerleme(cb, n, msg=None, total=None):
    if cb:
        cb(n, total or TOPLAM_ADIM, msg or PIPELINE_ADIMLARI[n-1])


def _payload(reels_state, caption_state, threads_state, ses_basarili, ses_dosyasi, legacy_voice, model_reels, kullanilan_ses_modeli, model_threads, ses_modu, qa_rounds, final_video, temp_input_video, fact_state, editorial_state, duo_plan, duo_script, qa_state, qa_pass, state, input_media=None, output_media=None, mode='video', pipeline_started=None, router=None):
    reels = _object_state_or_empty(reels_state)
    qa = _object_state_or_empty(qa_state)
    if qa_pass is True:
        # Approved social text is immutable beyond the QA boundary. The loop
        # already canonicalizes these dicts before QA; do not run a truncating
        # normalizer again while building the payload.
        cap = dict(caption_state) if isinstance(caption_state, dict) else {}
        thr = dict(threads_state) if isinstance(threads_state, dict) else {}
    else:
        cap = _caption_state_normalize(caption_state)
        thr = _threads_state_normalize(threads_state)
    metadata = _object_state_or_empty(reels.get("metadata"))
    reels_title = str(cap.get("reels_baslik") or metadata.get("reels_baslik") or "").strip()
    payload = {
        'mode': mode,
        'seslendirme_metni': reels.get('seslendirme_metni', ''),
        'reels_baslik': reels_title,
        'reels_aciklamasi': cap.get('reels_aciklamasi', ''),
        'reels_hashtagleri': cap.get('reels_hashtagleri', []),
        'kapak_basliklari': reels.get('kapak_basliklari', []),
        'threads_aciklamasi': thr.get('threads_aciklamasi', ''),
        'social_asset_provenance': qa.get('social_asset_provenance', {}),
        'social_output_diagnostics': qa.get('social_output_diagnostics', {
            'caption': (cap.get('_social_text_diagnostics') or {}).get('reels_aciklamasi', {}),
            'threads': (thr.get('_social_text_diagnostics') or {}).get('threads_aciklamasi', {}),
        }),
        'ses_basarili': ses_basarili,
        'ses_dosyasi': ses_dosyasi,
        # Yalnız gerçek WAV süresi ölçüldüyse dolu gelir; rapor katmanı
        # "doğrulandı" iddiasını bu kayda bağlar (uydurma varsayılan yok).
        'sync_note': reels.get('sync_note', ''),
        'secilen_ses_ingilizce': legacy_voice,
        'kullanilan_metin_modeli': model_reels,
        'kullanilan_ses_modeli': kullanilan_ses_modeli,
        'kullanilan_threads_modeli': model_threads,
        'ses_modu': ses_modu,
        'ses_modu_sesi': _ses_modu_sesi(ses_modu),
        'qa_regeneration_rounds': qa_rounds,
        'final_video': final_video,
        'temp_input_video': temp_input_video,
        'fact_lock': fact_state,
        'editorial_brief': editorial_state,
        'duo_plan': duo_plan,
        'duo_script': duo_script,
        'qa_result': qa_state,
        'qa_pass': qa_pass,
        'content_tone': (state or {}).get('content_tone', 'dengeli'),
        'pipeline_state': state,
        'production_metrics': diagnostic(
            production_metrics, duo_script, duo_plan, ses_modu, ses_dosyasi or (state or {}).get('ses_dosyasi_son'),
            timing={"pipeline_seconds": diagnostic(lambda: round(time.perf_counter() - pipeline_started, 6)) if pipeline_started is not None else None,
                    "production_seconds": None, "wall_time_seconds": None, "stages": []},
            usage=diagnostic(usage_snapshot, router), tts_model=kullanilan_ses_modeli, tts_success=ses_basarili,
        ) or {},
    }
    if input_media is not None:
        payload['input_media'] = input_media
    if output_media is not None:
        payload['output_media'] = output_media
    return payload


def _ses_modu_sesi(mode):
    return {'SOLO_FEMALE': 'Autonoe', 'SOLO_MALE': 'Charon', 'DUO': 'Autonoe + Charon'}.get(mode, mode or 'Bilinmiyor')


# --- Üretim adımları ------------------------------------------------------------

def _ortam_sayisi(ad, varsayilan):
    try:
        return int(os.environ.get(ad, varsayilan))
    except (TypeError, ValueError):
        return varsayilan


# --- Forensic aşaması geçici-hata kurtarması (2026-09-28 503 dalgası) --------
# Forensic video analizi ZORUNLU ilk aşamadır; router'ın tüm model+key
# kombinasyonları geçici hatayla (503 yoğunluğu / zaman aşımı) düşerse istisna
# 9 aşamalık pipeline'ı ve Actions job'unu tamamen öldürüyordu. Router isteği
# kendi bütçesi (420 sn) içinde tükendiğinde, aşama düzeyinde kısa bir bekleme
# sonrası BİR ek deneme hakkı tanınır; model tarafındaki dakikalarca süren
# yoğunluk dalgalarının açılması beklenir. Kalıcı hatalar (400/403/404) ve
# şema/config reddi beklenmeden yukarı taşınır. Süreler 30 dk'lık Actions
# job'unda render + Telegram upload'a pay bırakacak şekilde sınırlandırılır.
FORENSIC_STAGE_EK_DENEME = max(0, _ortam_sayisi("FORENSIC_STAGE_RETRIES", 1))
FORENSIC_STAGE_BEKLEME_SANIYE = max(5, _ortam_sayisi("FORENSIC_STAGE_RETRY_WAIT_SECONDS", 60))
FORENSIC_STAGE_TOPLAM_SINIR_SANIYE = max(60, _ortam_sayisi("FORENSIC_STAGE_MAX_SECONDS", 780))
# Geçici sayılan HTTP durumları (router._parse_hata ile aynı aile).
GECICI_HTTP_KODLARI = (408, 429, 500, 502, 503, 504)
_sleep = time.sleep


def _gecici_hata_mi(exc) -> bool:
    """5xx / 429 / zaman aşımı / transport / code'suz (boş yanıt) hatalar geçicidir.

    code alanı olmayan istisnalar (ValueError 'boş yanıt', httpx transport hataları
    vb.) geçici kabul edilir; 400/403/404 gibi kalıcı hatalar asla tekrar denenmez.
    """
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    code = getattr(exc, "code", None)
    if code is None:
        return True
    try:
        code = int(code)
    except (TypeError, ValueError):
        return True
    return code in GECICI_HTTP_KODLARI


def _asama_gozlemi(fn, *args, **kwargs):
    """Stage-retry observation must not change the retry decision or the exception."""
    try:
        fn(*args, **kwargs)
    except Exception:
        return


def _gecici_hatada_tekrar_dene(
    islev,
    log,
    etiket,
    ek_deneme=FORENSIC_STAGE_EK_DENEME,
    bekleme_saniye=FORENSIC_STAGE_BEKLEME_SANIYE,
    toplam_sinir_saniye=FORENSIC_STAGE_TOPLAM_SINIR_SANIYE,
    *,
    router=None,
):
    """Zorunlu aşamalar için geçici-hata kurtarması.

    `islev` geçici bir hatayla düşerse `bekleme_saniye` beklenip en fazla
    `ek_deneme` kez daha denenir. Kalıcı hatalar beklemeden yukarı taşınır.
    Toplam aşama süresi `toplam_sinir_saniye`'yi aşacak bir yeniden deneme
    başlatılmaz (job'da render + Telegram upload'a pay bırakılır).
    """
    baslangic = time.perf_counter()
    for deneme in range(ek_deneme + 1):
        try:
            sonuc = islev()
        except Exception as exc:
            gecen = time.perf_counter() - baslangic
            _asama_gozlemi(
                observe_stage_attempt, router, log, label=etiket, attempt=deneme + 1,
                outcome="exception", exc=exc,
            )
            if deneme >= ek_deneme or not _gecici_hata_mi(exc):
                _asama_gozlemi(
                    observe_stage_result, router, log, label=etiket, attempt=deneme + 1,
                    outcome="generation_failed",
                    failure_kind="permanent" if not _gecici_hata_mi(exc) else "exhausted",
                )
                raise
            if gecen + bekleme_saniye >= toplam_sinir_saniye:
                log(
                    f"⏳ {etiket}: aşama süre sınırı ({toplam_sinir_saniye}s); "
                    f"yeniden deneme yapılmıyor. | {gecen:.2f}s"
                )
                _asama_gozlemi(
                    observe_stage_result, router, log, label=etiket, attempt=deneme + 1,
                    outcome="generation_failed", failure_kind="stage_budget",
                )
                raise
            log(
                f"🔁 {etiket}: tüm model+key kombinasyonları geçici hata verdi; "
                f"{bekleme_saniye}s beklenip aşama tekrar deneniyor "
                f"({deneme + 1}/{ek_deneme}) | {gecen:.2f}s | {type(exc).__name__}"
            )
            _asama_gozlemi(
                observe_stage_wait, router, log, label=etiket, attempt=deneme + 1,
                wait_seconds=bekleme_saniye,
            )
            _sleep(bekleme_saniye)
        else:
            _asama_gozlemi(
                observe_stage_attempt, router, log, label=etiket, attempt=deneme + 1,
                outcome="response",
            )
            _asama_gozlemi(
                observe_stage_result, router, log, label=etiket, attempt=deneme + 1,
                outcome="fallback_succeeded" if deneme else "succeeded",
            )
            return sonuc


def _forensic_analiz_calistir(router, video_bytes, mime_type, analiz_notlari, sure_saniye, log, dosya_yolu=None):
    # Kullanıcı notu tek kanonik biçimde enjekte edilir: öncelik kuralları +
    # not metni BİR blokta (not prompt'ta bir kez görünür, bkz. test_prompts).
    not_metni = kullanici_notu_temizle(analiz_notlari)
    ek = ""
    if not_metni:
        ek = f"\n{kullanici_notu_icerik(not_metni)}\n\n{kullanici_notu_kurallari(not_metni).strip()}\n"

    def _tek_deneme():
        return router.video_analiz_et(
            video_bytes, mime_type,
            forensic_analiz_promptunu_olustur(ek, sure_saniye),
            VIDEO_ANALYSIS_SCHEMA, log, dosya_yolu=dosya_yolu,
        )

    return _run_timed(
        log, "Forensic video analizi (Gemini)",
        lambda: _gecici_hatada_tekrar_dene(_tek_deneme, log, "Forensic video analizi", router=router),
    )


_KANONIK_FACT_DURUMLARI = {"OBSERVED", "VERIFIED", "INFERENCE", "UNKNOWN", "CONTRADICTED"}
_BOS_KAYNAK_DEGERLERI = {"", "unknown", "unkown", "bilinmiyor", "bilinmeyen", "belirsiz", "n/a", "na", "none", "null", "-", "yok"}


def _kaynak_metni_var_mi(value) -> bool:
    return _text(value).casefold() not in _BOS_KAYNAK_DEGERLERI


def _izlenebilir_url_mi(value) -> bool:
    url = _text(value)
    if not url or url.casefold() in _BOS_KAYNAK_DEGERLERI:
        return False
    if any(ch.isspace() for ch in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    hostname = parsed.hostname
    if not parsed.netloc or not hostname:
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    return True


def _fact_evidence_listesi(raw):
    items = raw if isinstance(raw, list) else [raw] if isinstance(raw, dict) else []
    evidence = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kaynak = _text(item.get("source")) or _text(item.get("source_name")) or _text(item.get("title"))
        url = _text(item.get("url")) or _text(item.get("source_url")) or _text(item.get("href"))
        if not (kaynak or url):
            continue
        temiz = {
            "source": kaynak or url,
            "url": url,
            "source_type": _text(item.get("source_type")),
            "note": _text(item.get("note")) or _text(item.get("excerpt")) or _text(item.get("summary")),
            "supports": _text(item.get("supports")) or _text(item.get("stance")),
        }
        evidence.append({k: v for k, v in temiz.items() if v})
    return evidence


def _fact_provenance_var_mi(fact: dict) -> bool:
    if _kaynak_metni_var_mi(fact.get("source")) or _kaynak_metni_var_mi(fact.get("source_url")):
        return True
    return bool(_fact_evidence_listesi(fact.get("evidence") or fact.get("sources")))


def _fact_izlenebilir_url_var_mi(fact: dict) -> bool:
    if _izlenebilir_url_mi(fact.get("source_url")) or _izlenebilir_url_mi(fact.get("source")):
        return True
    for item in _fact_evidence_listesi(fact.get("evidence") or fact.get("sources")):
        if _izlenebilir_url_mi(item.get("url")) or _izlenebilir_url_mi(item.get("source")):
            return True
    return False


def _contradicted_kanit_yeterli_mi(fact: dict) -> bool:
    """CONTRADICTED için izlenebilir kaynak kanıtı gerekir.

    Çelişki iki kaynağa dayanıyorsa iki tarafın URL ve destek/çürütme ilişkisi
    ayrı ayrı korunmalı; bu durumda iki tarafın da izlenebilir URL'si olmalı.
    """
    evidence = _fact_evidence_listesi(fact.get("evidence") or fact.get("sources"))
    taraflar = [
        item for item in evidence
        if str(item.get("supports") or "").strip().lower() in {"supports", "contradicts"}
    ]
    if taraflar:
        yanlar = {str(item.get("supports") or "").strip().lower() for item in taraflar}
        if "supports" in yanlar and "contradicts" in yanlar:
            return all(
                _izlenebilir_url_mi(item.get("url")) or _izlenebilir_url_mi(item.get("source"))
                for item in taraflar
            )
        # Tek taraf etiketli ama karşı taraf etiketsiz olabilir; yine de URL şart.
        return any(_izlenebilir_url_mi(item.get("url")) or _izlenebilir_url_mi(item.get("source")) for item in taraflar)

    if evidence:
        return any(_izlenebilir_url_mi(item.get("url")) or _izlenebilir_url_mi(item.get("source")) for item in evidence)

    return _izlenebilir_url_mi(fact.get("source_url")) or _izlenebilir_url_mi(fact.get("source"))


def _kaynak_ozetini_yaz(fact: dict, evidence: list) -> None:
    if not evidence:
        return
    ilk = evidence[0]
    if not _kaynak_metni_var_mi(fact.get("source")):
        fact["source"] = ilk.get("source") or ilk.get("url") or ""
    if not _izlenebilir_url_mi(fact.get("source_url")) and _izlenebilir_url_mi(ilk.get("url")):
        fact["source_url"] = _text(ilk.get("url"))
    if not _text(fact.get("source_type")) and ilk.get("source_type"):
        fact["source_type"] = ilk["source_type"]
    if len(evidence) > 1:
        ozet = []
        for item in evidence[:4]:
            parca = item.get("source") or item.get("url") or "kaynak"
            destek = item.get("supports")
            if destek:
                parca = f"{parca} ({destek})"
            ozet.append(parca)
        fact["source_summary"] = "; ".join(ozet)


def _normalize_fact_lock(fact_state, log=None) -> dict:
    """Fact Lock'ta kaynak izini korur; kaynağı olmayan iddiayı VERIFIED bırakmaz.

    Amaç sıfır belirsizlik değil: belirsizliğin yalnızca etkilenen iddiayı
    etkilemesi ve sonraki aşamalarda kaybolmamasıdır.
    """
    state = dict(_object_state_or_empty(fact_state))
    raw_facts = state.get("facts")
    if isinstance(raw_facts, dict):
        raw_facts = [raw_facts]
    elif not isinstance(raw_facts, list):
        raw_facts = []

    downgraded = []
    unverified_price_downgraded = []
    normalized = []
    for item in raw_facts:
        if not isinstance(item, dict):
            continue
        fact = dict(item)
        text = _text(fact.get("fact"))
        if not text:
            continue
        fact["fact"] = text

        status = _text(fact.get("status")).upper() or "UNKNOWN"
        if status not in _KANONIK_FACT_DURUMLARI:
            status = "UNKNOWN"
        fact["status"] = status

        evidence = _fact_evidence_listesi(fact.get("evidence") or fact.get("sources"))
        if evidence:
            fact["evidence"] = evidence
            _kaynak_ozetini_yaz(fact, evidence)

        source_val = _text(fact.get("source")) if _kaynak_metni_var_mi(fact.get("source")) else ""
        source_url = _text(fact.get("source_url")) if _izlenebilir_url_mi(fact.get("source_url")) else ""
        if not source_url and _izlenebilir_url_mi(source_val):
            source_url = source_val
        if source_val:
            fact["source"] = source_val
        elif source_url:
            fact["source"] = source_url
        else:
            fact.pop("source", None)
        if source_url:
            fact["source_url"] = source_url
        else:
            fact.pop("source_url", None)

        if fact["status"] == "OBSERVED" and metindeki_tl_tutarlar(text):
            # Video observation alone cannot establish a current price;
            # Research requires a matching, URL-backed VERIFIED fact.
            fact["status"] = "INFERENCE"
            fact["confidence"] = "low"
            fact["provenance_status"] = "price_requires_verified_source"
            unverified_price_downgraded.append(text[:80])
        elif fact["status"] == "OBSERVED" and not _fact_provenance_var_mi(fact):
            fact["source"] = "Forensic video analysis"
            fact["source_type"] = _text(fact.get("source_type")) or "video"
            fact["confidence"] = _text(fact.get("confidence")) or "high"

        if fact["status"] == "VERIFIED" and not _fact_izlenebilir_url_var_mi(fact):
            fact["status"] = "INFERENCE"
            fact["confidence"] = "low"
            fact["provenance_status"] = "missing_source" if not _fact_provenance_var_mi(fact) else "missing_traceable_url"
            downgraded.append(text[:80])

        if fact["status"] == "CONTRADICTED" and not _contradicted_kanit_yeterli_mi(fact):
            # Çelişki statüsünü gizleme; sadece izlenebilir kaynak eksikliğini işaretle.
            fact["confidence"] = _text(fact.get("confidence")) or "low"
            fact["provenance_status"] = "missing_source" if not _fact_provenance_var_mi(fact) else "missing_traceable_url"

        normalized.append(fact)

    state["facts"] = normalized

    # `turkiye_fiyati` üst alanı bir model özeti; facts[] içindeki izlenebilir
    # dayanakların yerine geçemez. Yalnız satış VAR ve özetin bütün TL tutarları
    # kaynak URL'li VERIFIED bir fact ile eşleşiyorsa o kanıt metniyle değiştir.
    # Böylece desteklenmeyen/çelişkili üst alan sonraki
    # promptlara, fiyat kilidine veya sosyal fallback'lere taşınmaz.
    satis_durumu = _text(state.get("turkiye_satis_durumu")).upper()
    if satis_durumu not in {"VAR", "YOK", "BILINMIYOR"}:
        satis_durumu = "BILINMIYOR"
    state["turkiye_satis_durumu"] = satis_durumu
    fiyat_ozeti = _text(state.get("turkiye_fiyati"))
    if metindeki_tl_tutarlar(fiyat_ozeti):
        kanitli_fiyat = turkiye_fiyati_metni(state)
        if kanitli_fiyat:
            state["turkiye_fiyati"] = kanitli_fiyat
        else:
            state["turkiye_fiyati"] = ""
            if callable(log):
                log(
                    "⚠️ Türkiye fiyatı üst alanı satış durumu ve kaynak URL'li VERIFIED "
                    "Fact Lock dayanağıyla doğrulanmadı; özet kaldırıldı."
                )
    elif "turkiye_fiyati" in state:
        state["turkiye_fiyati"] = fiyat_ozeti

    if unverified_price_downgraded and callable(log):
        log(
            "⚠️ Kaynak URL'li VERIFIED dayanağı olmayan OBSERVED TL fiyat iddia(lar)ı "
            "INFERENCE'a indirildi "
            f"({len(unverified_price_downgraded)}): {' | '.join(unverified_price_downgraded[:3])}"
        )
    if downgraded and callable(log):
        log(
            "⚠️ Kaynak izi eksik VERIFIED iddia(lar) INFERENCE'a indirildi "
            f"({len(downgraded)}): {' | '.join(downgraded[:3])}"
        )

    # Sinyaller fact'leri taşır; fact metni yoksa boş bırakmayalım ama
    # var olan yapıyı da bozmayalım.
    sinyaller = state.get("turkiye_ilgi_sinyalleri")
    if isinstance(sinyaller, list):
        temiz_sinyaller = []
        for item in sinyaller:
            if not isinstance(item, dict):
                continue
            kopya = dict(item)
            bulgu = _text(kopya.get("bulgu"))
            if bulgu:
                kopya["bulgu"] = bulgu
            temiz_sinyaller.append(kopya)
        state["turkiye_ilgi_sinyalleri"] = temiz_sinyaller
    return state


def _research_observed_fallback(video_state, exc, log):
    """Dış doğrulama tamamen başarısızsa yeni iddia üretmeden, yalnızca videoda
    gözlenen gerçeklerle güvenli Fact Lock."""
    observed = video_state.get("observed_facts") if isinstance(video_state, dict) else []
    identity = video_state.get("video_identity") if isinstance(video_state, dict) else {}
    facts = []
    if isinstance(identity, dict):
        brand = _text(identity.get("brand"))
        model = _text(identity.get("exact_model"))
        if brand and model:
            facts.append({"fact": f"Videoda tanımlanan araç: {brand} {model}.", "status": "OBSERVED", "source": "Forensic video analysis", "source_type": "video", "confidence": "high"})
        elif model:
            facts.append({"fact": f"Videoda tanımlanan model: {model}.", "status": "OBSERVED", "source": "Forensic video analysis", "source_type": "video", "confidence": "high"})
    for item in observed if isinstance(observed, list) else []:
        t = _text(item)
        if t:
            facts.append({"fact": t, "status": "OBSERVED", "source": "Forensic video analysis", "source_type": "video", "confidence": "high"})
    log(f"⚠️ Research/Search geçici olarak kullanılamadı; yalnızca videoda gözlenen gerçeklerle Fact Lock devam ediyor: {str(exc)[:160]}")
    return {
        "facts": facts,
        "turkiye_satis_durumu": "BILINMIYOR",
        "turkiye_fiyati": "",
        "global_fiyat_bilgisi": "",
        "turkiye_ilgi_sinyalleri": [],
        "arastirma_notu": "Search fallback: dış doğrulama yapılamadı; yeni iddia eklenmedi.",
    }


def _research_calistir(router, video_state, log, kullanici_notu=""):
    video_state = _object_state_or_empty(video_state)
    kullanici_notu = kullanici_notu_temizle(kullanici_notu)
    web_sonuclari = web_arastirma_yap(video_state, log)
    if kullanici_notu and kimlik_notla_celisiyor_mu(video_state, kullanici_notu):
        # Kullanıcının yazdığı marka/model forensic çıktısında hiç geçmiyor:
        # araştırma yanlış araca kilitlenmiş demektir. Kullanıcının notu
        # yok sayılmaz, kendi konusu için ek bir araştırma turu eklenir.
        log(
            "⚠️ Kullanıcı notundaki marka/model forensic kimlikle uyuşmuyor; "
            "notun kendi konusu için ek araştırma yapılıyor (kullanıcı notu önceliklidir)."
        )
        ek_arama = kullanici_notu_arastirmasi(kullanici_notu, log)
        if ek_arama:
            web_sonuclari = f"{web_sonuclari}\n\n{ek_arama}".strip()
    content = girdi_birlestir(
        durumu_metne_donustur('VIDEO IDENTITY', video_state.get('video_identity', {})),
        durumu_metne_donustur('OBSERVED FACTS', video_state.get('observed_facts', [])),
        durumu_metne_donustur('UNKNOWNS', video_state.get('unknowns', [])),
        durumu_metne_donustur('POSSIBLE INFERENCE', video_state.get('possible_inference', [])),
        durumu_metne_donustur('ARAŞTIRMA İHTİYAÇLARI', video_state.get('viral_arastirma_ihtiyaclari', [])),
        kullanici_notu_icerik(kullanici_notu),
        durumu_metne_donustur('WEB ARAŞTIRMA SONUÇLARI', web_sonuclari or "Web araştırması yapılamadı.")
    )
    try:
        with _istek_profili(router, "uzun_metin"):
            result, model = _run_timed(
                log, "Research / Fact Lock (Agentic Web + Gemini Analiz)",
                lambda: router.metin_uret(
                    content,
                    research_promptunu_olustur() + kullanici_notu_kurallari(kullanici_notu),
                    FACT_LOCK_SCHEMA, log, arama_kullan=False,
                ),
            )
    except Exception as exc:
        result, model = _research_observed_fallback(video_state, exc, log), "forensic-fallback"
        result = _normalize_fact_lock(result, log)
        return vergi_kilidini_uygula(result, otv_kilidi_hesapla(result, web_sonuclari, video_state), log), model

    result = _object_state_or_empty(result)
    if not result:
        # Model erişilebilir ama boş/parse edilemez state döndürdüyse sessizce
        # kabul etme: gözlemlenen gerçeklerle güvenli fallback (QA katmanındaki
        # boş-state korumasının üretim başındaki eşleniği).
        result = _research_observed_fallback(video_state, ValueError("Fact Lock modeli boş state döndürdü"), log)
        model = "forensic-fallback"
    result = _normalize_fact_lock(result, log)
    kilit = otv_kilidi_hesapla(result, web_sonuclari, video_state)
    if kilit.get("durum") != "KESIN":
        ek = otv_ek_arastirma(video_state, log)
        if ek:
            web_sonuclari = f"{web_sonuclari}\n\n{ek}".strip()
            kilit = otv_kilidi_hesapla(result, web_sonuclari, video_state)
    return vergi_kilidini_uygula(result, kilit, log), model


def _editorial_oncelik_denetimi(editorial_state, log):
    state = _object_state_or_empty(editorial_state)
    baseline = diagnostic(legacy_editorial_audit, state)
    if not isinstance(baseline, dict) or not baseline.get("status"):
        baseline = {"status": "no_scored_options"}
    audit = diagnostic(editorial_trace, state)
    state["_runtime_priority_audit"] = audit if isinstance(audit, dict) and audit else baseline
    if baseline["status"] == "no_scored_options":
        log("⚠️ Editorial öncelik denetimi: puanlanmış hikâye adayı bulunamadı.")
    elif baseline["status"] == "review":
        gap = f"{baseline['score_gap']:.2f}" if isinstance(baseline.get("score_gap"), (int, float)) else "bilinmiyor"
        log(
            f"⚠️ Editorial öncelik sapması: seçilen index={baseline.get('selected_index')}, en yüksek index={baseline.get('top_index')} "
            f"({baseline.get('top_category') or 'kategori yok'}, fark={gap}). Reels ve QA ikinci denetimi uygulayacak."
        )
    else:
        score = f"{baseline['top_score']:.1f}" if isinstance(baseline.get("top_score"), (int, float)) else "?"
        log(f"✅ Editorial Türkiye ilgi önceliği doğrulandı: {baseline.get('top_category') or 'kategori yok'} | {score}/10")
    if isinstance(audit, dict) and isinstance(audit.get("diagnostics"), (list, tuple)):
        for code in audit["diagnostics"]:
            if isinstance(code, str) and code != "no_scored_options":
                diagnostic(log, f"ℹ️ Editorial seçim tanısı: {code} (seçim değiştirilmedi).")
    return state


def _editorial_eksen_denetimi(editorial_state, video_state, fact_state, log):
    """Kanıtsız videoda Editorial'ın "güçlü gerçek" uydurup uydurmadığını izler.

    Kök neden (Aralık 2026): kanıtsız videoda Editorial, `fact_strength` ve
    `turkish_audience_relevance` en ağır kriter olduğu için uydurulmuş teknik
    adayı en yüksek puanla seçip Writer'a yanlış eksen veriyordu. Eksen artık
    deterministik olarak kilitleniyor; bu denetim Ek olarak sapmayı loglar ve
    `_anlati_ekseni_audit` alanına yazar (ret kararı üretmez, QA denetler).
    """
    state = _object_state_or_empty(editorial_state)
    olcum = bilgi_yogunlugunu_olc(video_state, fact_state)
    options = state.get("story_options") if isinstance(state.get("story_options"), list) else []
    supheli = []
    if olcum["eksen"] == GORSEL_OLAY:
        for index, option in enumerate(options):
            if not isinstance(option, dict):
                continue
            try:
                fact_strength = float(option.get("fact_strength"))
            except (TypeError, ValueError):
                continue
            # Dış kanıt yokken yüksek kanıt gücü puanı verilmiş aday: kanıtsız iddia.
            if fact_strength >= 7:
                supheli.append({
                    "index": index,
                    "isim": str(option.get("isim") or ""),
                    "kategori": str(option.get("kategori") or ""),
                    "fact_strength": fact_strength,
                })
    state["_anlati_ekseni_audit"] = {
        "eksen": olcum["eksen"],
        "kanit_ozeti": {
            "verified": olcum["kanit_sayimi"]["VERIFIED"],
            "contradicted": olcum["kanit_sayimi"]["CONTRADICTED"],
            "guclu_turkiye_sinyali": olcum["guclu_turkiye_sinyali"],
            "dogrulanmis_fiyat": olcum["dogrulanmis_fiyat"],
        },
        "status": "review" if supheli else "aligned",
        "dusuk_kanitli_guclu_adaylar": supheli,
    }
    if supheli:
        log(
            "⚠️ Editorial eksen uyarısı: dış kanıt yokken "
            f"{len(supheli)} adaya yüksek fact_strength verilmiş "
            f"({', '.join(item['isim'] or item['kategori'] for item in supheli[:3])}); "
            "Writer görsel olay ekseniyle kilitli, iddialar Fact Lock dışına taşınamaz."
        )
    else:
        log(f"✅ Editorial eksen denetimi: {olcum['eksen']} ekseniyle uyumlu.")
    return state


def _editorial_calistir(router, video_state, fact_state, notes, log, ton=None):
    kullanici_notu = kullanici_notu_temizle(notes)
    content = girdi_birlestir(durumu_metne_donustur('VIDEO STATE', video_state), durumu_metne_donustur('FACT LOCK', fact_state), kullanici_notu_icerik(kullanici_notu), vergi_kilidi_talimati(fact_state))
    with _istek_profili(router, "uzun_metin"):
        result, model = _run_timed(
            log, "Editorial Brain (Gemini)",
            lambda: router.metin_uret(
                content,
                editorial_promptunu_olustur(ton) + kullanici_notu_kurallari(kullanici_notu),
                EDITORIAL_SCHEMA, log, arama_kullan=False,
            ),
        )
    result = _editorial_eksen_denetimi(result, video_state, fact_state, log)
    return _editorial_oncelik_denetimi(result, log), model


def _qa_duzeltme_talimati(katman, qa_geri_bildirimi):
    if not qa_geri_bildirimi:
        return ""
    return (
        f"\n\n🚨 FINAL QA BU {katman} METNİNİN ÖNCEKİ SÜRÜMÜNÜ REDDETTİ. Aşağıdaki sorunların HEPSİNİ düzelt; "
        "Fact Lock'ta OBSERVED/VERIFIED olmayan hiçbir iddia, rakam veya özellik kullanma:\n"
        f"{qa_geri_bildirimi}"
    )


def _caption_model(router, reels_state, fact_state, editorial_state, video_state, log, ton=None, qa_geri_bildirimi="", kullanici_notu=""):
    kullanici_notu = kullanici_notu_temizle(kullanici_notu)
    content = girdi_birlestir(durumu_metne_donustur('REELS', reels_state), durumu_metne_donustur('FACT LOCK', fact_state), durumu_metne_donustur('EDITORIAL', editorial_state), durumu_metne_donustur('VIDEO', video_state), kullanici_notu_icerik(kullanici_notu))
    prompt = (
        caption_promptunu_olustur(ton)
        + vergi_kilidi_talimati(fact_state)
        + fiyat_talimati(fact_state)
        + kullanici_notu_kurallari(kullanici_notu)
        + _qa_duzeltme_talimati("CAPTION", qa_geri_bildirimi)
    )
    result, model = _run_timed(
        log, "Caption + Hashtag (Gemini)",
        lambda: router.metin_uret(content, prompt, CAPTION_SCHEMA, log, arama_kullan=False),
    )
    return _caption_state_normalize(result, log, preserve_diagnostics=False), model


def _caption_calistir(router, reels_state, fact_state, editorial_state, video_state, log, ton=None, qa_geri_bildirimi="", kullanici_notu=""):
    """Sosyal korumalı caption: boş/artifact çıktı kabul edilmez; tek kontrollü
    yeniden üretim + Fact Lock tabanlı güvenli fallback."""
    _stage(log, "caption", "running", "Caption üretimi")
    for attempt in range(SOCIAL_REGEN_MAX + 1):
        try:
            state, model = _caption_model(router, reels_state, fact_state, editorial_state, video_state, log, ton, qa_geri_bildirimi, kullanici_notu)
        except Exception as exc:
            log(f"⚠️ Caption üretimi hata verdi: {str(exc)[:160]}")
            state, model = {"reels_aciklamasi": "", "reels_hashtagleri": []}, "hata"
        description = _text((state or {}).get("reels_aciklamasi"))
        hashtags = sanitize_hashtags((state or {}).get("reels_hashtagleri"))
        if description and not looks_like_artifact(description) and hashtags:
            normalized = dict(state or {})
            normalized.update({"reels_aciklamasi": description, "reels_hashtagleri": hashtags})
            _stage(log, "caption", "done", "Caption üretildi")
            return normalized, model
        if attempt < SOCIAL_REGEN_MAX:
            reason = "artifact/boş" if looks_like_artifact(description) else "eksik"
            log(f"⚠️ Caption {reason} döndü; tek kontrollü yeniden üretim ({attempt + 1}/{SOCIAL_REGEN_MAX}).")
    description, hashtags, diagnostics = caption_fallback(
        fact_state, editorial_state, video_state, with_diagnostics=True,
    )
    log("⚠️ Caption modeli geçerli sosyal metin vermedi; Fact Lock tabanlı güvenli fallback kullanıldı.")
    fallback = _caption_state_normalize(
        {
            "reels_aciklamasi": description,
            "reels_hashtagleri": hashtags,
            "_social_text_diagnostics": {"reels_aciklamasi": diagnostics},
        },
        log,
    )
    _stage(log, "caption", "warning", "Yerel fallback")
    return fallback, "local-fallback"


def _threads_model(router, video_state, fact_state, editorial_state, log, ton=None, qa_geri_bildirimi="", kullanici_notu=""):
    kullanici_notu = kullanici_notu_temizle(kullanici_notu)
    # vergi_kilidi_talimati zaten content içinde taşınıyor; prompta tekrar
    # eklenmez (çift talimat). Fiyat kilidi yalnızca doğrulanmış fiyat varsa
    # prompta eklenir.
    content = girdi_birlestir(durumu_metne_donustur('VIDEO', video_state), durumu_metne_donustur('FACT LOCK', fact_state), durumu_metne_donustur('EDITORIAL', editorial_state), kullanici_notu_icerik(kullanici_notu), vergi_kilidi_talimati(fact_state))
    prompt = (
        threads_promptunu_olustur(ton)
        + fiyat_talimati(fact_state)
        + kullanici_notu_kurallari(kullanici_notu)
        + _qa_duzeltme_talimati("THREADS", qa_geri_bildirimi)
    )
    result, model = _run_timed(
        log, "Threads (Gemini)",
        lambda: router.metin_uret(content, prompt, THREADS_SCHEMA, log, arama_kullan=False),
    )
    return _threads_state_normalize(result, preserve_diagnostics=False), model


def _threads_calistir(router, video_state, fact_state, editorial_state, log, ton=None, qa_geri_bildirimi="", kullanici_notu=""):
    """Sosyal korumalı threads: boş/artifact çıktı kabul edilmez; tek kontrollü
    yeniden üretim + Fact Lock tabanlı güvenli fallback."""
    _stage(log, "threads", "running", "Threads metni üretiliyor")
    for attempt in range(SOCIAL_REGEN_MAX + 1):
        try:
            state, model = _threads_model(router, video_state, fact_state, editorial_state, log, ton, qa_geri_bildirimi, kullanici_notu)
        except Exception as exc:
            log(f"⚠️ Threads üretimi hata verdi: {str(exc)[:160]}")
            state, model = {"threads_aciklamasi": ""}, "hata"
        text_value = _text((state or {}).get("threads_aciklamasi"))
        if text_value and not looks_like_artifact(text_value):
            normalized = dict(_threads_state_normalize(state))
            normalized["threads_aciklamasi"] = text_value
            _stage(log, "threads", "done", "Threads metni üretildi")
            return normalized, model
        if attempt < SOCIAL_REGEN_MAX:
            reason = "artifact/boş" if looks_like_artifact(text_value) else "geçersiz"
            log(f"⚠️ Threads {reason} döndü; tek kontrollü yeniden üretim ({attempt + 1}/{SOCIAL_REGEN_MAX}).")
    text_value, diagnostics = threads_fallback(
        fact_state, editorial_state, video_state, with_diagnostics=True,
    )
    log("⚠️ Threads modeli geçerli sosyal metin vermedi; Fact Lock tabanlı güvenli fallback kullanıldı.")
    _stage(log, "threads", "warning", "Yerel fallback")
    return _threads_state_normalize(
        {
            "threads_aciklamasi": text_value,
            "_social_text_diagnostics": {"threads_aciklamasi": diagnostics},
        },
    ), "local-fallback"


def _kapak_aday_anahtari(aday):
    return tuple(str(aday.get(k) or "").strip() for k in ("ust", "alt", "vurgu"))


def _kapak_adaylari(reels_state):
    reels = _object_state_or_empty(reels_state)
    ham = reels.get("kapak_basliklari")
    return [dict(x) for x in ham if isinstance(x, dict) and str(x.get("ust") or "").strip()] if isinstance(ham, list) else []


def _kapak_secim_uygula(reels_state, basliklar, rapor, index=0):
    reels = dict(_object_state_or_empty(reels_state))
    rapor = dict(rapor)
    guvenilir = (rapor.get("kaynak") in {"model", "skor", "tek_aday"}
                 and isinstance(index, int) and 0 <= index < len(basliklar))
    if guvenilir:
        basliklar = basliklari_sirala(basliklar, index)
        secili = basliklar[0]
        reels["secilen_kapak"] = {k: secili.get(k, "") for k in ("ust", "alt", "vurgu")}
    else:
        basliklar = [dict(x) for x in basliklar]
        for item in basliklar:
            item.pop("secilen", None)
        secili = None
        reels["secilen_kapak"] = None
        rapor["secilen_index"] = None
        rapor["reason"] = ("expert_unavailable" if rapor.get("model") == "hata" else
                            "accuracy_below_threshold" if rapor.get("degerlendirmeler") else "selection_unverified")
    rapor["status"] = "PENDING" if guvenilir else "UNVERIFIED"
    reels["kapak_basliklari"] = basliklar
    reels["kapak_secim"] = rapor
    families = reels.get("hook_families")
    ilk = (families[0] or {}).get("ilk_uc_saniye", "") if isinstance(families, list) and families and isinstance(families[0], dict) else ""
    reels["hook_families"] = [{"kapak_ana": secili.get("ust", "") if secili else "",
                               "kapak_alt": secili.get("alt", "") if secili else "", "ilk_uc_saniye": ilk}]
    return reels


def _kapak_basligini_sec_ve_uygula(router, reels_state, video_state, fact_state, editorial_state, ton, kullanici_notu, log):
    """Uzmanın doğruluk eşiğini geçen adayı QA'ya sunar; varsayılanı seçilmiş saymaz."""
    reels = _object_state_or_empty(reels_state)
    basliklar = _kapak_adaylari(reels)
    if not basliklar:
        return reels_state
    if len(basliklar) == 1:
        return _kapak_secim_uygula(reels, basliklar, {"kaynak": "tek_aday", "secilen_index": 0,
                                                       "degerlendirmeler": []})
    index, rapor = kapak_basligini_sec(
        router, basliklar, video_state, fact_state, editorial_state,
        reels.get("seslendirme_metni", ""), log, ton=ton, kullanici_notu=kullanici_notu,
        turkiye_kancasi=reels.get("turkiye_ilgi_kancasi", ""),
    )
    reels = _kapak_secim_uygula(reels, basliklar, rapor, index)
    if reels.get("secilen_kapak"):
        secili = reels["secilen_kapak"]
        secili_skor = next((d.get("skor") for d in rapor.get("degerlendirmeler", []) if d.get("index") == index), None)
        log(f"🏆 Seçilen kapak ({rapor.get('kaynak')}; QA bekliyor): {secili.get('ust', '')} | {secili.get('alt', '')} | skor={secili_skor}")
    else:
        log("⚠️ Kapak uzmanı doğruluk eşiğini geçen aday seçemedi; kapak doğrulanmadı, video devam edebilir.")
    return reels


def _kapak_qa_icin_sec(router, reels_state, video_state, fact_state, editorial_state, ton, kullanici_notu, log, baglam):
    """Aynı aday setinde uzmanı tekrarlama; yeni seti her QA turundan önce seç."""
    basliklar = _kapak_adaylari(reels_state)
    if not basliklar:
        baglam.pop("kapak_qa_secimi", None)
        reels = dict(_object_state_or_empty(reels_state))
        reels.pop("secilen_kapak", None)
        return reels if reels else reels_state
    anahtar = tuple(sorted(_kapak_aday_anahtari(x) for x in basliklar))
    cache = baglam.get("kapak_qa_secimi")
    if isinstance(cache, dict) and cache.get("anahtar") == anahtar:
        kalan, sirali = list(basliklar), []
        for key in cache["sira"]:
            for i, aday in enumerate(kalan):
                if _kapak_aday_anahtari(aday) == key:
                    sirali.append(kalan.pop(i))
                    break
        sirali.extend(kalan)
        return _kapak_secim_uygula(reels_state, sirali, cache["rapor"])
    try:
        reels = _kapak_basligini_sec_ve_uygula(
            router, reels_state, video_state, fact_state, editorial_state, ton, kullanici_notu, log,
        )
    except Exception as exc:
        log(f"⚠️ Kapak başlığı seçimi atlandı; kapak doğrulanmadı: {type(exc).__name__}: {str(exc)[:160]}")
        reels = _kapak_secim_uygula(reels_state, basliklar, {"kaynak": "varsayilan", "model": "hata", "degerlendirmeler": []})
    rapor = reels.get("kapak_secim") or {}
    baglam["kapak_qa_secimi"] = {"anahtar": anahtar, "sira": [_kapak_aday_anahtari(x) for x in reels["kapak_basliklari"]],
                                   "rapor": dict(rapor)}
    return reels


def _kapak_qa_adayi(reels_state):
    reels = _object_state_or_empty(reels_state)
    rapor = reels.get("kapak_secim")
    if isinstance(rapor, dict) and rapor.get("status") == "UNVERIFIED":
        return None
    adaylar = _kapak_adaylari(reels)
    if not adaylar:
        return None
    aday = reels.get("secilen_kapak")
    if (isinstance(aday, dict) and str(aday.get("ust") or "").strip()
            and any(_kapak_aday_anahtari(aday) == _kapak_aday_anahtari(x) for x in adaylar)):
        return {k: aday.get(k, "") for k in ("ust", "alt", "vurgu")}
    for item in adaylar:
        if item.get("secilen"):
            return {k: item.get(k, "") for k in ("ust", "alt", "vurgu")}
    if not isinstance(rapor, dict) and len(adaylar) == 1:
        return {k: adaylar[0].get(k, "") for k in ("ust", "alt", "vurgu")}
    return None


def _kapak_qa_durumunu_uygula(reels_state, qa_state, reels_guncelle=True):
    """Kapak başlığı QA kanıtını çekirdekten ayrı tut; kare/render bu kararı doğrulamaz."""
    reels = _object_state_or_empty(reels_state)
    qa = dict(_object_state_or_empty(qa_state))
    rapor = reels.get("kapak_secim")
    if not _kapak_adaylari(reels):
        reason, checks = "missing_title", []
    elif not _kapak_qa_adayi(reels):
        reason = rapor.get("reason", "selection_unverified") if isinstance(rapor, dict) else "selection_unverified"
        checks = []
    elif qa.get("qa_unavailable"):
        reason, checks = "qa_unavailable", []
    else:
        failed = [c for c in sorted(QA_WARN_ONLY_CHECKS) if _kapak_kontrol_durumu(qa.get(c)) == "FAIL"]
        missing = [c for c in sorted(QA_WARN_ONLY_CHECKS) if _kapak_kontrol_durumu(qa.get(c)) in QA_DOGRULANAMAYAN_DURUMLAR]
        fact_cover = [c for c in QA_FACT_CHECKS if _qa_check_fail_mi(qa.get(c))
                      and "COVER_FAIL" in _fact_kapsami([qa[c]], qa.get("regeneration_targets") or [])]
        targets = qa.get("regeneration_targets") or []
        targets = targets if isinstance(targets, list) else re.split(r"[,;\s]+", str(targets))
        nonblocking = qa.get("nonblocking_targets") or []
        nonblocking = nonblocking if isinstance(nonblocking, list) else re.split(r"[,;\s]+", str(nonblocking))
        targets = list(targets) + nonblocking
        cover_target = any(str(t).strip().upper().replace(" ", "_") in
                           {"COVER_FAIL", "COVER_CHECK", "VISUAL_MATCH_FAIL", "VISUAL_MATCH_CHECK"} for t in targets)
        if failed or fact_cover:
            reason, checks = "qa_failed", sorted(set(failed + fact_cover))
        elif missing:
            reason, checks = "qa_unverified", missing
        elif cover_target:
            reason, checks = "qa_target", []
        else:
            reason, checks = "", []
    status = "UNVERIFIED" if reason else "VERIFIED"
    qa["cover_asset_status"] = {"scope": "title", "status": status, "reason": reason, "checks": checks}
    if reels_guncelle:
        if isinstance(rapor, dict):
            rapor = dict(rapor)
            rapor["status"] = status
            if reason:
                rapor["reason"] = reason
            else:
                rapor.pop("reason", None)
            reels = dict(reels)
            reels["kapak_secim"] = rapor
        if status == "UNVERIFIED" and reels:
            reels = dict(reels)
            reels["secilen_kapak"] = None
            if "kapak_basliklari" in reels:
                reels["kapak_basliklari"] = [dict(x) for x in _kapak_adaylari(reels)]
                for item in reels["kapak_basliklari"]:
                    item.pop("secilen", None)
            families = reels.get("hook_families")
            if isinstance(families, list) and families and isinstance(families[0], dict):
                reels["hook_families"] = [{**families[0], "kapak_ana": "", "kapak_alt": ""}]
    return reels, qa


# --- Ses modu katmanı ------------------------------------------------------------

_VOICE_NOTE_TRANSLATION = str.maketrans("çğıöşüâîû", "cgiosuaiu")


def _explicit_voice_mode_from_notes(notes):
    """Açık kullanıcı ses tercihini canonical moda indirger; yoksa '' döner.

    Türkçe diakritiksiz yazımlar da eşleşir. Genel "solo" isteği, narration
    mode sözleşmesindeki güvenli varsayılan olan SOLO_FEMALE'a çözülür.
    """
    text = str(notes or "").casefold().translate(_VOICE_NOTE_TRANSLATION).replace("_", " ")
    if re.search(r"\b(sen\s+sec|ai.{0,20}karar\s+ver|icerige\s+gore\s+sec|videoya\s+gore\s+sec)\b", text):
        return ""

    duo_pattern = r"\b(duo|iki\s+ses(?:li)?|cift\s+ses(?:li)?)\b"
    solo_pattern = r"\b(solo|tek\s+ses(?:li)?)\b"
    negation = r"(olmasin|istemiyorum|isteme)"
    duo_negated = bool(re.search(duo_pattern + r".{0,18}\b" + negation + r"\b", text))
    solo_negated = bool(re.search(solo_pattern + r".{0,18}\b" + negation + r"\b", text))

    # Fiil bağlantılı açık komut: "erkek sesiyle anlat", "kadın sesi okusun".
    # Yalnız emir/bağlantı fiiliyle geldiğinde solo sayılır; sıradan bir cümlede
    # geçen "kadın sesi" ifadesi ("videoda kadın sesi var" gibi) modu DEĞİŞTİRMEZ
    # (yanlış pozitif koruması).
    fiil_desenleri = (
        (r"\berkek\s+ses(?:i|in|ini|ine)?\s*(?:yle|ile|le)?\s+(?:anlat|soyle|söyle|oku|yaz|yap|anlatsin|anlatsın|okusun|kullan)\b", "SOLO_MALE"),
        (r"\bkadin\s+ses(?:i|in|ini|ine)?\s*(?:yle|ile|le)?\s+(?:anlat|soyle|söyle|oku|yaz|yap|anlatsin|anlatsın|okusun|kullan)\b", "SOLO_FEMALE"),
    )

    def _fiil_modu():
        for desen, mod in fiil_desenleri:
            m = re.search(desen, text)
            if m:
                return (m.start(), mod)
        return None

    fiil_eslesme = _fiil_modu()

    gender_patterns = (
        (r"\b(solo\s+female|sadece\s+kadin(?:\s+sesi)?|yalnizca\s+kadin(?:\s+sesi)?|tek\s+kadin\s+sesi)\b", "SOLO_FEMALE"),
        (r"\b(solo\s+male|sadece\s+erkek(?:\s+sesi)?|yalnizca\s+erkek(?:\s+sesi)?|tek\s+erkek\s+sesi)\b", "SOLO_MALE"),
    )
    if duo_negated and not solo_negated:
        # Kullanıcı yalnızca Duo'yu yasakladıysa da bu tercih tek ses demektir.
        if not re.search(solo_pattern, text):
            gender_candidates = []
            for pattern, mode in gender_patterns:
                match = re.search(pattern, text)
                if match:
                    gender_candidates.append((match.start(), mode))
            if fiil_eslesme:
                gender_candidates.append(fiil_eslesme)
            return max(gender_candidates, default=(-1, "SOLO_FEMALE"))[1]
    elif solo_negated and not duo_negated:
        return "DUO"
    elif duo_negated and solo_negated:
        return ""

    candidates = []
    for pattern, mode in gender_patterns:
        match = re.search(pattern, text)
        if match and not solo_negated:
            candidates.append((match.start(), mode))
    if not solo_negated:
        match = re.search(solo_pattern, text)
        if match:
            candidates.append((match.start(), "SOLO_FEMALE"))
    if not duo_negated:
        match = re.search(duo_pattern, text)
        if match:
            candidates.append((match.start(), "DUO"))
    if fiil_eslesme and not duo_negated:
        candidates.append(fiil_eslesme)
    return max(candidates, default=(-1, ""))[1]


def _mod_karari_al(editorial_state):
    karar = _object_state_or_empty(editorial_state).get('anlatim_modu_karari')
    return karar if isinstance(karar, dict) else {}


def _anlatim_modu_karari_ekle(router, video_state, fact_state, editorial_state, sure_saniye, ton, notes, log):
    editorial = dict(_object_state_or_empty(editorial_state))
    explicit_mode = _explicit_voice_mode_from_notes(notes)
    if not editorial and not explicit_mode:
        log('⚠️ Editorial state okunamadı; anlatım modu kararı atlandı.')
        return editorial_state
    if explicit_mode:
        # Açık kullanıcı tercihi yalnızca AI kararını atlamaz; Script Writer ve
        # QA'nın okuyacağı Editorial state'e de canonical biçimde kaydedilir.
        editorial['anlatim_modu_karari'] = {
            "mode": explicit_mode,
            "reason": "Kullanıcı notunda açık ses modu tercihi.",
            "confidence": 1.0,
            "duo_value": "",
            "solo_value": "",
            "source": "user",
        }
        log(f'🎚️ Kullanıcının açık ses modu tercihi kaydedildi: {explicit_mode}; AI mod kararı atlandı.')
        return editorial
    if _asiri_yukte_atla_mi(router):
        # Yalnız ISTEGE_BAGLI_ASIRI_YUK_ATLA=1 iken (hız-öncelikli operasyon modu).
        log('⏭️ Anlatım modu kararı atlandı: API yakın zamanda tam tur aşırı yük verdi; varsayılan mod kullanılacak.')
        return editorial
    # Karar arka planda (Detective/Hook ile paralel) çalıştığı için aşırı-yük
    # tekrar denemesi kritik yolu uzatmaz; kalite için açık tutulur.
    with _istege_bagli_router_baglami(router):
        karar = _run_timed(
            log, "Anlatım modu kararı (Gemini)",
            lambda: anlatim_modu_karar_ver(router, video_state, fact_state, editorial, sure_saniye, ton, log),
        )
    if karar:
        editorial['anlatim_modu_karari'] = karar
    return editorial


def _anlatim_modu_karari_guvenli(router, video_state, fact_state, editorial_state, sure_saniye, ton, notes, log):
    """Arka plan kolu için: hata olursa editorial değişmeden döner (varsayılan DUO)."""
    try:
        return _anlatim_modu_karari_ekle(router, video_state, fact_state, editorial_state, sure_saniye, ton, notes, log)
    except Exception as exc:
        log(f"⚠️ Anlatım modu kararı alınamadı; varsayılan mod (DUO) kullanılacak: {type(exc).__name__}: {str(exc)[:160]}")
        return editorial_state


def _anlatim_modu_arka_planda(router, video_state, fact_state, editorial_state, sure_saniye, ton, notes, log):
    """Anlatım modu kararı yalnız Script Writer'ı etkiler: Detective + Hook ile
    EŞZAMANLI hesaplanır (Eylül 2026 logunda seri akışta 27 sn bekletti)."""
    log('🎚️ Anlatım modu belirleniyor (tek ses / çift ses) — Detective/Hook ile paralel...')
    return _arka_planda(_anlatim_modu_karari_guvenli, router, video_state, fact_state, editorial_state, sure_saniye, ton, notes, log)


# --- QA katmanı --------------------------------------------------------------------

# QA modelinin döndürebildiği hedef adları → desteklenen yenileme hedefleri.
# Eylül 2026 üretim durması: QA promptu FACT_FAIL hedefini açıkça tanımlıyor
# ama loop bunu desteklenmeyen hedef sayıp HİÇ yenileme yapmadan ve NEDENİNİ
# loglamadan render'ı durduruyordu (9 dk üretim → video yok).
QA_TARGET_ALIASES = {
    "FACT_FAIL": "FACT",  # kapsamı gerekçeden çözülür (bkz. _fact_kapsami)
    "MODEL_FAIL": "FACT",
    "VIDEO_FAIL": "FACT",
    "CURRENT_DATA_FAIL": "FACT",
    "HOOK_FAIL": "VOICEOVER_FAIL",
    "LENGTH_FAIL": "VOICEOVER_FAIL",
    "TTS_FAIL": "VOICEOVER_FAIL",
    "REPETITION_FAIL": "VOICEOVER_FAIL",
    "TONE_FAIL": "VOICEOVER_FAIL",
    "VIRAL_PRIORITY_FAIL": "VOICEOVER_FAIL",
    "BRAND_FAIL": "VOICEOVER_FAIL",
    "SCRIPT_FAIL": "VOICEOVER_FAIL",
    "HASHTAG_FAIL": "CAPTION_FAIL",
    "VISUAL_MATCH_FAIL": "COVER_FAIL",
    "DUO_FAIL": "DUO_SCRIPT_FAIL",
    "CURIOSITY_ARC_FAIL": "DUO_SCRIPT_FAIL",
    "PAYOFF_FAIL": "DUO_SCRIPT_FAIL",
    # Anlatı ekseni ihlali bir MODÜL hedefidir: DUO'da senaryo, SOLO/LEGACY'de
    # seslendirme yenilenir (bkz. _esle). Sabit tek hedefe bağlanmaz.
    "NARRATIVE_AXIS_FAIL": "NARRATIVE_AXIS",
    "NARRATIVE_AXIS_CHECK_FAIL": "NARRATIVE_AXIS",
}
# Tekil kontrol alanı → hedef (hedef listesi boş/eksik geldiğinde kullanılır).
QA_CHECK_TARGETS = {
    "fact_check": "FACT", "model_check": "FACT", "video_check": "FACT", "current_data_check": "FACT",
    "hook_check": "VOICEOVER_FAIL", "length_check": "VOICEOVER_FAIL", "tts_check": "VOICEOVER_FAIL",
    "curiosity_arc_check": "DUO_SCRIPT_FAIL", "payoff_check": "DUO_SCRIPT_FAIL",
    "repetition_check": "VOICEOVER_FAIL", "brand_check": "VOICEOVER_FAIL", "tone_check": "VOICEOVER_FAIL",
    "viral_priority_check": "VOICEOVER_FAIL",
    "cover_check": "COVER_FAIL", "visual_match_check": "COVER_FAIL",
    "caption_check": "CAPTION_FAIL", "hashtag_check": "CAPTION_FAIL",
    "threads_check": "THREADS_FAIL",
    "duo_check": "DUO_SCRIPT_FAIL",
    # KÖK NEDEN (Ocak 2026, bağımsız denetim): bu alan promptta ve şemada vardı
    # ama karar haritasında YOKTU. Model overall=PASS + boş hedef listesi verip
    # narrative_axis_check=FAIL yazdığında üretim render'a gidiyordu (fail-open);
    # tersinde ise hedef çözülemediği için hedefli yenileme yerine tam duruş
    # oluyordu. Artık eksen ihlali karar zincirine dahildir.
    "narrative_axis_check": "NARRATIVE_AXIS",
}
QA_DUO_ONLY_CHECKS = frozenset({"curiosity_arc_check", "payoff_check"})
QA_DUO_ONLY_TARGETS = frozenset({
    "CURIOSITY_ARC_CHECK", "PAYOFF_CHECK", "CURIOSITY_ARC_FAIL", "PAYOFF_FAIL",
})
QA_FACT_CHECKS = ("fact_check", "model_check", "video_check", "current_data_check")
QA_EMPTY_TARGETS = {"", "NONE", "YOK", "-", "N/A", "NA", "NULL", "PASS", "[]"}
# Videonun kendisini (ses + görüntü) değiştirmeyen hedefler: yenilemeden sonra
# hâlâ işaretliyse render durdurulmaz, raporda uyarı olarak kalır.
QA_SOCIAL_NONBLOCKING_TARGETS = {"CAPTION_FAIL", "THREADS_FAIL", "COVER_FAIL"}

# --- PR-B (Issue #21/B2): zorunlu kontrol sözleşmesi ---------------------------
# QA promptu her turda aşağıdaki kontrolleri ayrı ayrı ister; `QA_SCHEMA` ise
# yalnız tone/viral/axis/overall/targets alanlarını required yapar. Eksik ya da
# yorumlanamayan bir kontrol FAIL sayılmadığı için tek başına `overall=PASS`
# yeterli olabiliyordu (B2 bulgusu). Sözleşme, kontrolün FAIL durumunda zaten
# uyguladığı karar seviyesine göre kurulur — yeni seviye icat edilmez:
#   * çekirdek hedefi (VOICEOVER/DUO/FACT)  → eksik/UNKNOWN: BLOCK_CORE,
#   * sosyal varlık hedefi (CAPTION/THREADS) → eksik/UNKNOWN: QUARANTINE_ASSET,
#   * nonblocking kapak hedefi (COVER)       → eksik/UNKNOWN: WARN_CONTINUE.
# Mod dışı kontroller zorunlu değildir ve bulunmamaları hata sayılmaz:
#   * SOLO'da duo/tts/repetition üçlüsü + curiosity_arc/payoff (DUO-özgü
#     ölçütler; SOLO'da uygulanmaz — mevcut PR kazanımı korunur),
#   * SOLO'da duo_check FAIL'i yalnız gerçek tek-speaker ihlali sayılır.
QA_CORE_REQUIRED_CHECKS = frozenset({
    "fact_check", "model_check", "video_check", "current_data_check",
    "narrative_axis_check", "tone_check", "viral_priority_check",
    "length_check", "brand_check", "hook_check",
})
# DUO modunda çekirdeğe ek zorunlu script kontrolleri (mevcut DUO fail-closed
# sözleşmesi): SOLO'da bunlar zorunlu değildir.
QA_DUO_SCRIPT_REQUIRED_CHECKS = frozenset({"duo_check", "tts_check", "repetition_check"})
# Sosyal varlık başına zorunlu kontroller: eksik/belirsiz sonucu yalnız o
# varlığın teslimatını durdurur (çekirdek ve diğer varlık devam eder).
QA_ASSET_REQUIRED_CHECKS = {
    "caption": ("caption_check", "hashtag_check"),
    "threads": ("threads_check",),
}
# Kapak kontrolünün FAIL'i zaten COVER_FAIL = nonblocking olduğundan eksikliği
# de yalnız uyarı üretir; çekirdeği durdurmaz.
QA_WARN_ONLY_CHECKS = frozenset({"cover_check", "visual_match_check"})
QA_DOGRULANAMAYAN_DURUMLAR = frozenset({"MISSING", "UNKNOWN"})


def _zorunlu_cekirdek_kontrolleri(expected_mode):
    """Mod için gerçekten gerekli çekirdek kontrolleri döndürür."""
    kontroller = set(QA_CORE_REQUIRED_CHECKS)
    if str(expected_mode or "").strip().upper() == "DUO":
        kontroller |= QA_DUO_SCRIPT_REQUIRED_CHECKS | QA_DUO_ONLY_CHECKS
    return kontroller


def _qa_kontrol_durumu(value):
    """Kontrol sonucunu PASS / FAIL / UNKNOWN / MISSING olarak ayırır.

    * FAIL: kontrol çalıştı ve başarısız oldu (açık başarısızlık sinyali).
    * PASS: kontrol çalıştı ve gerekçeli tek açık PASS hükmüyle başarılı oldu.
    * UNKNOWN: alan var ama hükmü yorumlanamıyor (çıplak "PASS", "ok",
      "belirsiz", ikinci hüküm taşıyan metin ...).
    * MISSING: alan hiç yok/boş — kontrol çalıştırılmamış sayılır.
    UNKNOWN ve MISSING hiçbir koşulda PASS kabul edilmez.
    """
    if value is None:
        return "MISSING"
    if not isinstance(value, str):
        return "UNKNOWN"
    if not value.strip():
        return "MISSING"
    if _qa_check_fail_mi(value):
        return "FAIL"
    if _qa_check_pass_mi(value) and _qa_acik_karar_mi(value):
        return "PASS"
    return "UNKNOWN"


def _qa_kontrol_durumu_eksik_mi(value):
    return _qa_kontrol_durumu(value) in QA_DOGRULANAMAYAN_DURUMLAR


def _kapak_kontrol_durumu(value):
    durum = _qa_kontrol_durumu(value)
    if durum == "PASS":
        text = str(value).casefold()
        if re.search(
            r"(?:kapak|başlık|baslik|timeline|zaman çizelgesi|zaman cizelgesi|görsel akış|gorsel akis)"
            r"(?:\s+\w+){0,2}\s+(?:yok|eksik|belirsiz|bulunmuyor|mevcut değil|mevcut degil|sağlanmadı|saglanmadi)\b|"
            r"(?:değerlendirilemedi|degerlendirilemedi|uygulanamaz|cannot (?:verify|assess)|not available|missing|unknown)",
            text,
        ) and not re.search(r"(?:uyumsuzluk|sorun|hata|çelişki|celiski|eksiklik)\s+yok", text):
            return "UNKNOWN"
    return durum


def _qa_check_fail_mi(value):
    return bool(re.match(r"\s*(FAIL|BAŞARISIZ|❌)", str(value or ""), re.IGNORECASE))


def _qa_check_pass_mi(value):
    """Kontrol alanı açık bir PASS hükmü mü? (boş/None/belirsiz → değil)"""
    return bool(re.match(r"\s*(PASS|GEÇTİ|✅)", str(value or ""), re.IGNORECASE))


def _qa_overall_coz(qa_state):
    ham = str(qa_state.get('overall') or qa_state.get('status') or '').strip().upper()
    m = re.match(r"\W*(PASS|FAIL)", ham)
    return m.group(1) if m else ham


def _fact_kapsami(gerekceler, hedef_ipuclari=()):
    """Açık kapsamı gerekçeden, belirsiz sosyal kapsamı QA hedeflerinden çöz.

    Hiç kapsam ipucu yoksa mevcut çekirdek fail-closed davranışı korunur.
    'caption metni' gibi genel metin sözcükleri seslendirme kanıtı değildir.
    """
    metin = " ".join(str(x or "") for x in gerekceler).casefold()
    if isinstance(hedef_ipuclari, str):
        hedef_ipuclari = re.split(r"[,;\s]+", hedef_ipuclari)
    hedefler = set()
    if re.search(r"caption|açıklama|aciklama|hashtag", metin):
        hedefler.add("CAPTION_FAIL")
    if "threads" in metin:
        hedefler.add("THREADS_FAIL")
    if re.search(r"kapak|\bcover\b|visual\s+match|görsel\s+eşleş|gorsel\s+esles", metin):
        hedefler.add("COVER_FAIL")
    if re.search(r"seslendirme|senaryo|script|replik|diyalog|duo|hook|kanca|voiceover|(?:anlatım|anlatim)\s+metn|ana metin|ana içerik|ana icerik|\bses\b", metin):
        hedefler.add("VOICEOVER_FAIL")
    if not hedefler:
        ipuclari = set(hedef_ipuclari) & {"CAPTION_FAIL", "THREADS_FAIL", "VOICEOVER_FAIL", "DUO_SCRIPT_FAIL"}
        hedefler.update(ipuclari or {"VOICEOVER_FAIL"})
    return hedefler


def _kapak_tek_ret_mi(failing, targets):
    """Kapak kontrolü/kapak-only Fact Lock retini, yanlış VOICEOVER ipucundan ayır."""
    cover_checks = set(failing) & QA_WARN_ONLY_CHECKS
    facts = [key for key in QA_FACT_CHECKS if key in failing]
    if not cover_checks and not facts:
        return False
    if facts:
        scopes = [_fact_kapsami([failing[k]], targets) for k in facts]
        if not any(re.search(r"kapak|\bcover\b|visual\s+match|görsel\s+eşleş|gorsel\s+esles", str(failing[k]).casefold()) for k in facts):
            return False
        if any("VOICEOVER_FAIL" in scope or "DUO_SCRIPT_FAIL" in scope for scope in scopes):
            return False
    if any(key not in QA_WARN_ONLY_CHECKS | set(QA_FACT_CHECKS) | {"caption_check", "hashtag_check", "threads_check"} for key in failing):
        return False
    # Bir kapak kontrolü açıkça seslendirmedeki ayrı bir hatayı da söylüyorsa
    # çekirdek kanıtını bastırma; yalnız karşılaştırma/ilk cümle ifadesi yeterli değil.
    if cover_checks and any(re.search(
        r"(?:seslendirme|senaryo|script|voiceover|anlatım|anlatim)\s*(?:de|da|ki|nin|nın|nin|deki|daki)?\s+"
        r"(?:yanlış|yanlis|hatalı|hatali|uydur|doğrulanmamış|dogrulanmamis|kanıtsız|kanitsiz)",
        str(failing[k]).casefold(),
    ) for k in cover_checks):
        return False
    return bool(cover_checks or facts)


# Sosyal kontrolün kendisi de (fact_check yerine) olgusal bir hata bildirebilir.
# Açık kalite kusurları uyarıyla devam eder; sınıflandırılamayan retler yalnızca
# ilgili varlık için doğrulanmamış sayılır. Bu, genel QA şemasını değiştirmez.
_SOSYAL_OLGUSAL = re.compile(
    r"uydur|(?:yanlış|yanlis|hatalı|hatali|başka|baska|farklı|farkli) (?:bilgi|fiyat|model|variant|kimlik|rakam|iddia)|"
    r"(?:fiyat|model|variant|kimlik|rakam|iddia).{0,40}(?:yanlış|yanlis|hatalı|hatali|uyumsuz)|"
    r"kaynak.{0,30}(?:eksik|yok|belirsiz|bulunamadı|bulunamadi)|"
    r"doğrulanma|dogrulanma|doğrulanam|dogrulanam|kanıtsız|kanitsiz|desteksiz|gerçek dışı|gercek disi|çeliş|celis|"
    r"(?:kaynak|kanıt|kanit|delil).{0,45}(?:desteklenmi?yor|desteklenmemiş|desteklenmemis|gösterilmemiş|gosterilmemis|bulunamadı|bulunamadi|bulunmuyor)|"
    r"tutarsız|tutarsiz|olgusal|doğruluk|dogruluk|fact\s*lock.{0,30}(?:ihlal|dışı|disi|aykırı|aykiri|uyumsuz)|gerçeklik|gerceklik|"
    r"yanıltıcı|yaniltici|teyitsiz|asılsız|asilsiz", re.I,
)
_SOSYAL_KALITE = re.compile(
    r"karakter|cümle|cumle|uzunluk|kısa|kisa|uzun|biçim|bicim|format|"
    r"üslup|uslup|ton|robotik|doğal|dogal|hashtag|etiket|"
    r"tekrar|kopya|şablon|sablon|editoryal|tartışma|tartisma|"
    r"katman|seo", re.I,
)


def _qa_sosyal_pass_kapsiyor_mu(check, value, asset):
    """Önceki sosyal ret, ilgisiz veya kapsamı belirsiz PASS ile silinmez."""
    if not (_qa_acik_karar_mi(value) and _qa_check_pass_mi(value)):
        return False
    text = str(value).casefold()
    other = r"threads" if asset == "caption" else r"caption|açıklama|aciklama"
    name = r"caption|açıklama|aciklama" if asset == "caption" else r"threads"
    if re.search(rf"(?:{name})\s*(?:hariç|haric|dışında|disinda)", text):
        return False
    if check == f"{asset}_check" and not re.search(other, text):
        return True
    return bool(re.search(name, text) or re.search(
        r"\b(?:tüm|tum|bütün|butun)\s+(?:çıktı|cikti|kanal|metin|içerik|icerik)", text,
    ))


def _qa_sosyal_retleri_guncelle(bekleyen, qa_state, targets_raw):
    """Olgusal/belirsiz/eksik metin retlerini açık varlık PASS'ine dek tut."""
    for asset, checks in bekleyen.items():
        checks.difference_update(
            (check, kind) for check, kind in tuple(checks)
            if _qa_sosyal_pass_kapsiyor_mu(check, qa_state.get(check), asset)
        )
    diagnostics = qa_state.get("social_output_diagnostics")
    if isinstance(diagnostics, dict):
        for asset, check in (("caption", "caption_check"), ("threads", "threads_check")):
            detail = diagnostics.get(asset)
            if isinstance(detail, dict) and detail.get("incomplete"):
                bekleyen[asset].add((check, "incomplete"))
    # PR-B: Zorunlu sosyal kontrolü eksik/belirsiz (MISSING/UNKNOWN) gelen varlık
    # otomatik PASS sayılmaz; aynı kontrolün gerekçeli PASS'i gelene dek gerçek
    # durumuyla (missing/unknown) ret olarak karantinada kalır. Çekirdek ve
    # diğer varlık etkilenmez.
    for asset, kontroller in (qa_state.get("missing_required_checks") or {}).items():
        mevcut = bekleyen.get(asset)
        if mevcut is None:
            continue
        for check in kontroller:
            if not any(k == check for k, _ in mevcut):
                mevcut.add((check, _qa_kontrol_durumu(qa_state.get(check)).lower()))
    hints = set(targets_raw)
    fact_checks = [check for check in QA_FACT_CHECKS if _qa_check_fail_mi(qa_state.get(check))]
    for check in fact_checks:
        scope = _fact_kapsami([qa_state[check]], hints)
        for asset, target in (("caption", "CAPTION_FAIL"), ("threads", "THREADS_FAIL")):
            if target in scope:
                bekleyen[asset].add((check, "factual"))
        # Doğruluk reddinin kapsamı tamamen belirsizse mevcut core kilidine ek
        # olarak sosyal çıktılar da doğrulanmamış sayılır.
        if not (scope & {"CAPTION_FAIL", "THREADS_FAIL"}) and not re.search(
            r"seslendirme|senaryo|script|replik|diyalog|duo|hook|kanca|kapak|voiceover|(?:anlatım|anlatim)\s+metn|ana metin|ana içerik|ana icerik|\bses\b",
            str(qa_state[check]).casefold(),
        ):
            for checks in bekleyen.values():
                checks.add((check, "factual"))

    fact_aliases = {"FACT_FAIL": "fact_check", "MODEL_FAIL": "model_check",
                    "VIDEO_FAIL": "video_check", "CURRENT_DATA_FAIL": "current_data_check"}
    # Model yalnız kodu döndürüp gerekçe vermemiş olabilir; sosyal hedef varsa
    # o varlık(lar) ilgili açık PASS gelene kadar karantinada kalır.
    for alias, check in fact_aliases.items():
        if alias not in hints or _qa_check_fail_mi(qa_state.get(check)):
            continue
        social_hints = hints & {"CAPTION_FAIL", "THREADS_FAIL"}
        scope = set(social_hints)
        if alias == "FACT_FAIL":
            # Genel FACT hedefi somut sosyal olgusal kontrolün yeniden
            # adlandırılması olabilir; kaynak kontrolle aynı kapsamı iki kez
            # kaydetme. Başka varlık hedefleri ve özel MODEL/VIDEO kodları korunur.
            concrete_scope = set()
            for other in QA_CHECK_TARGETS:
                value = str(qa_state.get(other) or "")
                if other not in QA_FACT_CHECKS and _qa_check_fail_mi(value) and _SOSYAL_OLGUSAL.search(value):
                    own_hint = {"CAPTION_FAIL"} if other == "caption_check" else {"THREADS_FAIL"} if other == "threads_check" else set()
                    concrete_scope |= _fact_kapsami([value], own_hint | social_hints)
            if concrete_scope & {"CAPTION_FAIL", "THREADS_FAIL"}:
                scope -= concrete_scope
                if not social_hints:
                    continue
        if not social_hints:
            scope = {"CAPTION_FAIL", "THREADS_FAIL"}
        for asset, target in (("caption", "CAPTION_FAIL"), ("threads", "THREADS_FAIL")):
            if target in scope:
                bekleyen[asset].add((check, "factual"))

    for check in QA_CHECK_TARGETS:
        if check in QA_FACT_CHECKS:
            continue
        value = str(qa_state.get(check) or "")
        if not _qa_check_fail_mi(value):
            continue
        if _SOSYAL_OLGUSAL.search(value):
            # QA olgusal kusuru bazen caption_check veya tone_check gibi bir
            # alanın gerekçesinde anlatır. Alan adını tek güvenlik kanıtı sayma.
            check_hints = set(hints)
            if check == "caption_check":
                check_hints.add("CAPTION_FAIL")
            elif check == "threads_check":
                check_hints.add("THREADS_FAIL")
            scope = _fact_kapsami([value], check_hints)
            if check == "caption_check":
                scope.add("CAPTION_FAIL")
            elif check == "threads_check":
                scope.add("THREADS_FAIL")
            for asset, target in (("caption", "CAPTION_FAIL"), ("threads", "THREADS_FAIL")):
                if target in scope:
                    bekleyen[asset].add((check, "factual"))
        elif not _SOSYAL_KALITE.search(value):
            if check in {"caption_check", "threads_check"}:
                bekleyen[check.removesuffix("_check")].add((check, "unverified"))
            elif check in {"tone_check", "viral_priority_check", "repetition_check"}:
                scope = _fact_kapsami([value], hints if check == "tone_check" else ())
                for asset, target in (("caption", "CAPTION_FAIL"), ("threads", "THREADS_FAIL")):
                    if target in scope:
                        bekleyen[asset].add((check, "unverified"))

    # Yalnız hedef adı, reddin kalite mi doğruluk mu olduğunu kanıtlamaz.
    # İlgili varlık için hiçbir FAIL gerekçesi yoksa onu doğrulanmamış tut.
    for asset, target, check in (("caption", "CAPTION_FAIL", "caption_check"),
                                 ("threads", "THREADS_FAIL", "threads_check")):
        if target not in hints:
            continue
        has_reason = _qa_check_fail_mi(qa_state.get(check))
        if asset == "caption":
            has_reason |= _qa_check_fail_mi(qa_state.get("hashtag_check")) or "HASHTAG_FAIL" in hints
        for fact_check in fact_checks:
            has_reason |= target in _fact_kapsami([qa_state[fact_check]], hints)
        for other in ("tone_check", "viral_priority_check", "repetition_check"):
            value = str(qa_state.get(other) or "")
            if _qa_check_fail_mi(value):
                explicit_scope = _fact_kapsami([value], hints if other == "tone_check" else ())
                has_reason |= target in explicit_scope
        if not has_reason and not bekleyen[asset]:
            bekleyen[asset].add((check, "unverified"))


def _qa_sosyal_karantinayi_uygula(qa_state, bekleyen, caption_state, threads_state):
    """Reddedilmiş metin payload/fallback yoluna boş ve açık durumla geçer."""
    quarantined = {asset: sorted(checks) for asset, checks in bekleyen.items() if checks}
    if not quarantined:
        return qa_state, caption_state, threads_state
    qa_state = dict(qa_state)
    qa_state.setdefault("overall_model", qa_state.get("overall"))
    qa_state["overall"] = "FAIL"
    qa_state["social_asset_status"] = {
        asset: {"status": "QUARANTINE_ASSET", "checks": sorted({check for check, _ in checks}),
                "rejections": [{"check": check, "asset": asset, "type": kind} for check, kind in checks]}
        for asset, checks in quarantined.items()
    }
    if "caption" in quarantined:
        caption_state = {"reels_aciklamasi": "", "reels_hashtagleri": []}
    if "threads" in quarantined:
        threads_state = {"threads_aciklamasi": ""}
    return qa_state, caption_state, threads_state


def _uzunluk_uygun_mu(reels_state, sure_saniye, ses_dosyasi=None):
    """QA'nın length_check FAIL'i yalnız deterministik ölçümler KESİN uygunluk
    gösteriyorsa yok sayılır: kelime sayısı Script Writer'a verilen SIKI aralıkta
    (hedef ±%10) VE — ses dosyası varsa — gerçek TTS/video süre oranı 0.85-1.15
    içinde. Gevşek tolerans (±%20) burada kullanılmaz; aksi hâlde QA'nın haklı
    uzunluk itirazı bastırılabilirdi."""
    try:
        _hedef, minimum, maksimum, _, _ = _reels_kelime_ayarlarini_hazirla(sure_saniye, KELIME_HIZI_ORANI)
    except Exception:
        return False
    adet = _kelime_sayisi(_object_state_or_empty(reels_state).get("seslendirme_metni", ""))
    if adet <= 0 or not (minimum <= adet <= maksimum):
        return False
    if ses_dosyasi and os.path.exists(ses_dosyasi):
        try:
            uyumlu, ses_suresi, _oran = _ses_sure_uyumlu_mu(ses_dosyasi, sure_saniye)
        except Exception:
            return False
        if ses_suresi > 0 and not uyumlu:
            return False
    return True


def _solo_qa_duo_eksiklik_kontrolu_mu(reason):
    """True only when a duo_check fails for a missing duo-only feature.

    A real solo violation (another speaker or dialogue-shaped writing) stays
    blocking; absence of banter, a second voice, reactions, or friction does not.
    """
    folded = str(reason or "").casefold().translate(str.maketrans("çğıöşü", "cgiosu"))
    duo_only_topic = re.search(
        r"\b(?:second speaker|second voice|second character|another speaker|two speakers|two voices|"
        r"friction|banter|reactions?|back[- ]and[- ]forth|asymmetric|interlocutor|duo|"
        r"ikinci (?:konusmaci|ses|karakter)|iki (?:konusmaci|ses)|karsilikli (?:tepki|atisma)|"
        r"surtusme|asimetrik)\b",
        folded,
    )
    missing = re.search(
        r"\b(?:missing|no|lack(?:s|ing)?|without|absent|not enough|does not|doesn.t|has no|hasn.t|insufficient|"
        r"eksik|yok|bulunmuyor|bulunmamasi|olmuyor|olmamasi|yetersiz)\b",
        folded,
    )
    dialogue_shaped = re.search(
        r"(?:dialogue[- ]shaped|written as (?:a )?(?:dialogue|q.?a)|q.?a format|"
        r"question[- ]and[- ]answer|question[- ]answer|diyalog kalib|soru[- ]?cevap kalib)",
        folded,
    )
    explicit_not_dialogue = re.search(
        r"(?:not|isn't|is not) (?:written as (?:a )?)?(?:dialogue|q.?a)|"
        r"not dialogue[- ]shaped|diyalog kalibinda degil|soru[- ]?cevap kalibinda degil",
        folded,
    )
    another_speaker_present = re.search(
        r"(?:another speaker (?:appears|speaks|is present|is used)|"
        r"second speaker (?:appears|speaks|is present)|"
        r"another voice (?:appears|speaks|is present)|second voice (?:appears|speaks|is present)|"
        r"baska (?:bir )?(?:konusmaci|ses) (?:konusuyor|var|bulunuyor)|"
        r"ikinci (?:konusmaci|ses) (?:konusuyor|var|bulunuyor))",
        folded,
    )
    if another_speaker_present:
        prefix = folded[:another_speaker_present.start()]
        if re.search(r"\b(?:no|not|without|missing|absent|does not|doesn.t|yok|eksik)\b(?:\s+\w+){0,3}\s*$", prefix):
            another_speaker_present = None
    concrete_solo_violation = another_speaker_present or (dialogue_shaped and not explicit_not_dialogue)
    return bool(duo_only_topic and missing and not concrete_solo_violation)


def _solo_duo_qa_korumasini_uygula(qa_state, expected_mode, log):
    """SOLO modda DUO'ya özgü hedefleri yok sayıp gerçek kontrolleri korur."""
    if expected_mode not in {"SOLO_FEMALE", "SOLO_MALE"} or not isinstance(qa_state, dict):
        return qa_state

    raw_targets = qa_state.get("regeneration_targets") or []
    if isinstance(raw_targets, str):
        raw_targets = re.split(r"[,\s]+", raw_targets)
    if not isinstance(raw_targets, list):
        raw_targets = []

    def _normalize(target):
        return str(target or "").strip().upper().replace(" ", "_")

    duo_targets = {"DUO_SCRIPT_FAIL", "DUO_FAIL"}
    has_duo_target = any(_normalize(target) in duo_targets for target in raw_targets)
    solo_duo_only_targets = set(QA_DUO_ONLY_TARGETS)
    ignored_arc_targets = {
        _normalize(target) for target in raw_targets
        if _normalize(target) in solo_duo_only_targets
    }
    ignored_arc_checks = {
        check for check in QA_DUO_ONLY_CHECKS
        if _qa_check_fail_mi(qa_state.get(check))
    }
    has_solo_duo_only_issue = bool(ignored_arc_targets or ignored_arc_checks)

    duo_check = qa_state.get("duo_check")
    explicit_duo_fail = _qa_check_fail_mi(duo_check)
    ignored_duo_check = explicit_duo_fail and _solo_qa_duo_eksiklik_kontrolu_mu(duo_check)
    if ignored_duo_check:
        qa_state["duo_check"] = "PASS: SOLO modda yalnızca duo-özgü özelliklerin yokluğu hata değildir."
        ignored_checks = qa_state.get("ignored_qa_checks") or []
        if isinstance(ignored_checks, str):
            ignored_checks = [ignored_checks]
        qa_state["ignored_qa_checks"] = sorted(set(ignored_checks) | {"duo_check"})
        explicit_duo_fail = False

    if not has_duo_target and not explicit_duo_fail and not ignored_duo_check and not has_solo_duo_only_issue:
        return qa_state

    qa_state = dict(qa_state)
    for check in ignored_arc_checks:
        qa_state[check] = "PASS: SOLO modda bu DUO-özgü kontrol uygulanamaz."
    if ignored_arc_checks:
        ignored_checks = qa_state.get("ignored_qa_checks") or []
        if isinstance(ignored_checks, str):
            ignored_checks = [ignored_checks]
        qa_state["ignored_qa_checks"] = sorted(set(ignored_checks) | ignored_arc_checks)

    excluded_targets = duo_targets | solo_duo_only_targets
    cleaned = [target for target in raw_targets if _normalize(target) not in excluded_targets]
    if explicit_duo_fail:
        # Somut/ambiguous SOLO script eleştirisini kapatma: yenilemeye yönlendir.
        if not any(_normalize(target) == "VOICEOVER_FAIL" for target in cleaned):
            cleaned.append("VOICEOVER_FAIL")
        qa_state["regeneration_targets"] = cleaned
        if callable(log):
            log(f"⚠️ QA duo_check SOLO modda gerçek/ambiguous FAIL verdi; {expected_mode} için VOICEOVER_FAIL olarak yenilemeye yönlendiriliyor.")
        return qa_state

    qa_state["regeneration_targets"] = cleaned
    ignored_targets = qa_state.get("ignored_qa_targets") or []
    if isinstance(ignored_targets, str):
        ignored_targets = [ignored_targets]
    ignored_targets = set(ignored_targets)
    if has_duo_target:
        ignored_targets.add("DUO_SCRIPT_FAIL")
    ignored_targets.update(ignored_arc_targets)
    qa_state["ignored_qa_targets"] = sorted(ignored_targets)
    concrete_fail = any(
        check not in QA_DUO_ONLY_CHECKS and _qa_check_fail_mi(qa_state.get(check))
        for check in QA_CHECK_TARGETS
    )
    if not cleaned and not concrete_fail and _qa_overall_coz(qa_state) == "FAIL":
        qa_state["overall_model"] = qa_state.get("overall")
        qa_state["overall"] = "PASS"
    if callable(log):
        log(f"⚠️ QA SOLO modda DUO-özgü kontrol/hedefleri yok saydı; gerçek voiceover, fact ve sosyal FAIL kontrolleri korunuyor ({expected_mode}).")
    return qa_state


def _qa_sonucunu_coz(qa_state, reels_state, sure_saniye, log, ses_dosyasi=None, expected_mode=None):
    """QA çıktısını (overall, desteklenen hedefler, FAIL kontrolleri) üçlüsüne indirger.

    * overall 'PASS: ...' / 'FAIL - ...' gibi serbest yazımlarda da doğru okunur.
    * FACT_FAIL, HASHTAG_FAIL, TONE_FAIL... gibi hedefler desteklenen yenileme
      hedeflerine eşlenir (FACT kapsamı gerekçeden çözülür).
    * Açık FAIL kontrollerinin hedefleri model hedef listesiyle her zaman
      birleştirilir; eksik/çelişkili bir liste açık kalite hatasını düşürmez.
    * length_check FAIL, deterministik ölçüm (sıkı kelime aralığı + gerçek TTS
      süresi) uzunluğun kesin uygun olduğunu gösteriyorsa yok sayılır.
    """
    overall = _qa_overall_coz(qa_state)
    solo_mode = expected_mode in {"SOLO_FEMALE", "SOLO_MALE"}
    failing = {
        key: str(value) for key, value in qa_state.items()
        if key in QA_CHECK_TARGETS
        and not (solo_mode and key in QA_DUO_ONLY_CHECKS)
        and _qa_check_fail_mi(value)
    }
    if "length_check" in failing and _uzunluk_uygun_mu(reels_state, sure_saniye, ses_dosyasi):
        log("📏 QA length_check FAIL dedi ama kelime sayısı hedef aralıkta ve gerçek TTS süresi videoya uygun; bu kontrol yok sayıldı.")
        failing.pop("length_check")
        qa_state["length_check_override"] = True

    targets_raw = qa_state.get('regeneration_targets') or []
    if isinstance(targets_raw, str):
        targets_raw = re.split(r"[,\s]+", targets_raw)
    if not isinstance(targets_raw, list):
        targets_raw = []
    fact_gerekceleri = [failing[k] for k in QA_FACT_CHECKS if k in failing]
    hedef_ipuclari = {str(t).strip().upper().replace(" ", "_") for t in targets_raw}

    def _esle(hedef):
        hedef = str(hedef or "").strip().upper().replace(" ", "_")
        if hedef in QA_EMPTY_TARGETS or (solo_mode and hedef in QA_DUO_ONLY_TARGETS):
            return set()
        social_checks = {"TONE_FAIL": "tone_check", "TONE_CHECK": "tone_check",
                         "VIRAL_PRIORITY_FAIL": "viral_priority_check", "VIRAL_PRIORITY_CHECK": "viral_priority_check",
                         "REPETITION_FAIL": "repetition_check", "REPETITION_CHECK": "repetition_check"}
        social_check = social_checks.get(hedef)
        if social_check in failing:
            # Açık sosyal kapsam varsa yalnız ilgili çıktılar yenilenir;
            # kapsam belirsiz veya çekirdeği de içeriyorsa çekirdek korunur.
            use_hints = social_check == "tone_check" or _SOSYAL_OLGUSAL.search(failing[social_check])
            return _fact_kapsami([failing[social_check]], hedef_ipuclari if use_hints else ())
        if hedef in QA_REGEN_TARGETS:
            return {hedef}
        if hedef.lower() in QA_CHECK_TARGETS:
            hedef = QA_CHECK_TARGETS[hedef.lower()]
        else:
            hedef = QA_TARGET_ALIASES.get(hedef, hedef)
        if hedef == "FACT":
            scopes = [_fact_kapsami([reason], hedef_ipuclari) for reason in fact_gerekceleri]
            if not scopes:
                for check, value in failing.items():
                    if check not in QA_FACT_CHECKS and _SOSYAL_OLGUSAL.search(value):
                        own_hint = {"CAPTION_FAIL"} if check == "caption_check" else {"THREADS_FAIL"} if check == "threads_check" else set()
                        scopes.append(_fact_kapsami([value], hedef_ipuclari | own_hint))
            return set().union(*scopes) if scopes else _fact_kapsami([], hedef_ipuclari)
        if hedef == "NARRATIVE_AXIS":
            # Eksen ihlali senaryonun kendisinde: DUO'da DUO_SCRIPT_FAIL,
            # SOLO/LEGACY'de seslendirme yenilenir. Yeni bir yenileme türü
            # (yeni mekanizma) icat edilmez; mevcut fail-closed yollar kullanılır.
            return {"VOICEOVER_FAIL"} if solo_mode else {"DUO_SCRIPT_FAIL"}
        return {hedef} if hedef in QA_REGEN_TARGETS else set()

    hedefler = set()
    taninmayan = []
    for ham in targets_raw:
        normalized = str(ham or "").strip().upper().replace(" ", "_")
        if solo_mode and normalized in QA_DUO_ONLY_TARGETS:
            continue
        eslesen = _esle(ham)
        if not eslesen and normalized not in QA_EMPTY_TARGETS:
            taninmayan.append(str(ham))
        hedefler |= eslesen

    # Model listesi eksik/çelişkili olsa bile açık FAIL kontrolleri kaybolmaz.
    # Özellikle yalnız sosyal hedef verilen bir yanıt, aynı yanıttaki DUO/TTS/
    # tekrar hatasını sosyal nonblocking yoluna taşıyamaz.
    for check in failing:
        eslesen = _esle(check)
        if check == "duo_check" and expected_mode in {"SOLO_FEMALE", "SOLO_MALE"}:
            # SOLO koruması gerçek diyalog ihlalini zaten VOICEOVER_FAIL'e çevirir;
            # kontrol-hedef birleştirmesi DUO hedefini geri eklememeli.
            eslesen = {"VOICEOVER_FAIL"}
        if check not in QA_FACT_CHECKS and _SOSYAL_OLGUSAL.search(failing[check]):
            ipuclari = hedef_ipuclari | (eslesen & {"CAPTION_FAIL", "THREADS_FAIL", "COVER_FAIL"})
            eslesen |= _fact_kapsami([failing[check]], ipuclari)
        hedefler |= eslesen

    if "COVER_FAIL" in hedefler and _kapak_tek_ret_mi(failing, hedef_ipuclari):
        # Eski prompt cover_check için VOICEOVER_FAIL de öneriyordu. Yalnız
        # kapak ret kanıtı varsa yanlış hedef Script/TTS'yi yeniden üretmesin.
        hedefler.discard("VOICEOVER_FAIL")

    # Yalnız length_check yüzünden işaretlenmiş VOICEOVER_FAIL (ve length yok
    # sayıldıysa) düşürülür.
    if qa_state.get("length_check_override"):
        ses_kontrolleri = [k for k in failing if QA_CHECK_TARGETS.get(k) in ("VOICEOVER_FAIL", "FACT")]
        if not ses_kontrolleri:
            hedefler.discard("VOICEOVER_FAIL")
        if not hedefler and not failing and overall == "FAIL":
            # Tek FAIL sebebi yanlış length_check idi.
            overall = "PASS"

    sirali = [h for h in ("VOICEOVER_FAIL", "DUO_SCRIPT_FAIL", "COVER_FAIL", "CAPTION_FAIL", "THREADS_FAIL") if h in hedefler]
    cover_unknown = [c for c in QA_WARN_ONLY_CHECKS if _kapak_kontrol_durumu(qa_state.get(c)) in QA_DOGRULANAMAYAN_DURUMLAR]
    unverified = qa_state.get("unverified_checks") or []
    unverified = unverified if isinstance(unverified, (list, set, tuple)) else [unverified]
    cover_evidence = bool(set(unverified) & QA_WARN_ONLY_CHECKS) or any(
        qa_state.get(c) not in (None, "") and c in cover_unknown for c in QA_WARN_ONLY_CHECKS
    )
    explicit_cover_fail = any(c in failing for c in QA_WARN_ONLY_CHECKS) or any(
        c in failing and "COVER_FAIL" in _fact_kapsami([failing[c]], hedef_ipuclari) for c in QA_FACT_CHECKS
    )
    if cover_evidence and not explicit_cover_fail and "COVER_FAIL" in sirali:
        sirali.remove("COVER_FAIL")
        nonblocking = qa_state.get("nonblocking_targets") or []
        nonblocking = nonblocking if isinstance(nonblocking, list) else re.split(r"[,;\s]+", str(nonblocking))
        qa_state["nonblocking_targets"] = sorted(set(nonblocking) | {"COVER_FAIL"})
    if cover_evidence and overall == "FAIL" and not sirali and not failing and not qa_state.get("qa_unavailable"):
        qa_state["overall_model"] = qa_state.get("overall")
        qa_state["overall"] = overall = "PASS"
    if overall != "PASS" or sirali:
        # Gizlilik kuralı (§10): Actions loguna model METNİ yazılmaz; yalnız FAIL
        # veren kontrol adları. Gerekçeler Telegram raporunda (özel sohbet) ve
        # Script Writer'a verilen QA geri bildiriminde kullanılır.
        log(
            f"🔍 QA sonucu: overall={overall or '?'} | model hedefleri={[str(x)[:40] for x in targets_raw]}"
            f" → yenileme hedefleri={sirali}" + (f" | tanınmayan={[x[:40] for x in taninmayan]}" if taninmayan else "")
        )
        log(f"🔍 QA FAIL kontrolleri: {', '.join(failing) or 'kontrol alanı yok'}")
    if targets_raw and [str(x) for x in targets_raw] != sirali:
        qa_state["regeneration_targets_raw"] = [str(x) for x in targets_raw]
    return overall, sirali, failing


def _qa_geri_bildirimi_olustur(failing_checks, targets, limit=1500):
    satirlar = [f"- {k}: {v.strip()[:300]}" for k, v in (failing_checks or {}).items()]
    if not satirlar:
        satirlar = [f"- QA hedefleri: {', '.join(targets or [])} (ayrıntı verilmedi; fact lock dışı iddia, tekrar ve doğallık sorunlarını gider)"]
    return "\n".join(satirlar)[:limit]


def _nonblocking_qa_mi(kalan, ses_basarili, ses_modu, ses_dosyasi, duo_plan, duo_script, log):
    """Yalnız sosyal QA hedefleri nonblocking olur; DUO ve seslendirme fail-closed kalır."""
    if not kalan or not ses_basarili or not ses_dosyasi or not os.path.exists(ses_dosyasi):
        return False
    if not kalan <= QA_SOCIAL_NONBLOCKING_TARGETS:
        return False
    if _beklenen_gercek_mod(duo_plan, duo_script) == "DUO" and ses_modu != "DUO":
        return False
    if callable(log):
        log(f"⚠️ QA yenileme sonrası yalnız videoyu değiştirmeyen katmanları işaretledi ({', '.join(sorted(kalan))}); geçerli TTS bulunduğu için render uyarıyla devam ediyor.")
    return True


def _otv_sosyal_kilitle(reels_state, caption_state, threads_state, fact_state, log):
    """Açıklama, Threads ve kapak metnini ÖTV kilidine çeker. Ses dosyası çoktan
    üretildiyse seslendirme metnine burada dokunulmaz; uyuşmazlık QA yenilemesine kalır."""
    if isinstance(reels_state, dict):
        reels_state["kapak_basliklari"] = kapaklari_otv_kilidine_cek(
            reels_state.get("kapak_basliklari") or [], fact_state, log,
        )
    caption_state = sosyal_metni_otv_kilidine_cek(
        caption_state, ("reels_aciklamasi", "reels_aciklama"), fact_state, log, "aciklama",
    )
    threads_state = sosyal_metni_otv_kilidine_cek(
        threads_state, ("threads_aciklamasi",), fact_state, log, "threads",
    )
    return caption_state, threads_state


def _otv_qa_zorla(qa_state, reels_state, caption_state, threads_state, fact_state, log):
    sorunlar = otv_tutarlilik_sorunlari(reels_state, caption_state, threads_state, fact_state)
    if not sorunlar:
        return qa_state
    if callable(log):
        log("⚠️ ÖTV tutarlılık kilidi: " + "; ".join(sorunlar)[:280])
    qa_state = dict(qa_state or {})
    qa_state["overall"] = "FAIL"
    ham = qa_state.get("regeneration_targets") or []
    if isinstance(ham, str):
        ham = re.split(r"[,\s]+", ham)
    hedefler = [str(x) for x in ham if str(x).strip()]
    kanal_hedef = {"seslendirme": "VOICEOVER_FAIL", "aciklama": "CAPTION_FAIL",
                   "threads": "THREADS_FAIL", "kapak": "COVER_FAIL"}
    # Kilit dışı kanallar açıkça verildiyse çapraz-kanal özeti doğru kanalları
    # da hedeflememeli (ör. doğru ses + yanlış kapak yalnız COVER_FAIL).
    acik = [s for s in sorunlar if not s.startswith("kanallar")]
    kanallar = {ad for ad in kanal_hedef if any(s.startswith(ad + " ") for s in acik)}
    if not kanallar:
        for sorun in sorunlar:
            if sorun.startswith("kanallar"):
                kanallar.update(re.findall(r"\b(seslendirme|aciklama|threads|kapak)=", sorun))
    gerekceler = list(acik or sorunlar)
    eski_fact = str(qa_state.get("fact_check") or "")
    if _qa_check_fail_mi(eski_fact):
        eski_fact = re.sub(r"^\s*(?:FAIL|BAŞARISIZ|❌)\s*[:\-–—]?\s*", "", eski_fact, flags=re.I).strip()
        if eski_fact and eski_fact not in gerekceler:
            gerekceler.insert(0, eski_fact)
    qa_state["fact_check"] = ("FAIL: " + "; ".join(gerekceler))[:500]
    for ad, hedef in kanal_hedef.items():
        if ad in kanallar:
            hedefler.append(hedef)
    if not kanallar:
        hedefler.extend(["VOICEOVER_FAIL", "CAPTION_FAIL", "THREADS_FAIL"])
    qa_state["regeneration_targets"] = list(dict.fromkeys(hedefler))
    return qa_state


def _qa_dogrulanamadi(error_type, reason, log):
    """Final QA çalışmadıysa/yanıtı doğrulanamadıysa fail-closed tanı üretir."""
    labels = {
        "api_error": "API isteği başarısız oldu",
        "empty_response": "boş yanıt döndü",
        "parse_error": "JSON yanıtı parse edilemedi",
        "schema_error": "yanıt QA şemasına uymuyor",
        "missing_check": "zorunlu kontrol eksik/belirsiz",
    }
    models = {
        "api_error": "qa-unavailable",
        "empty_response": "qa-empty-response",
        "parse_error": "qa-parse-error",
        "schema_error": "qa-schema-error",
        "missing_check": "qa-missing-check",
    }
    log(f"❌ Final QA {labels[error_type]} ({reason}); QA PASS verilmedi, kalite kontrolü doğrulanamadı.")
    return {
        "overall": "FAIL",
        "regeneration_targets": [],
        "qa_unavailable": True,
        "qa_status": "unverified",
        "qa_error_type": error_type,
        "reason": str(reason)[:200],
    }, models[error_type]


def _qa_hata_turu(exc):
    if isinstance(exc, StructuredOutputValidationError):
        return "schema_error"
    if isinstance(exc, json.JSONDecodeError):
        return "parse_error"
    if isinstance(exc, ValueError):
        message = str(exc).casefold()
        if "boş yanıt" in message or "empty response" in message:
            return "empty_response"
        if "parse" in message:
            return "parse_error"
    return "api_error"


def _qa_ikinci_hukum_var_mi(value):
    # Kelime parçaları (DUO_SCRIPT_FAIL) veya düz metindeki "FAIL bulgusu"
    # yeni hüküm değildir; etiketli ya da bağımsız ikinci PASS/FAIL reddedilir.
    return re.search(
        r"(?<!\w)(?:PASS|FAIL)(?=\s*:|\s*(?:$|[;/.!?|]))",
        value,
        re.IGNORECASE | re.MULTILINE,
    ) is not None


def _qa_acik_karar_mi(value):
    """Tek açık PASS/FAIL hükmü ve metne bağlı kısa gerekçe bulunmalı.

    Bare verdicts (or a one-word placeholder such as "ok") are not evidence
    that a required independent QA check was actually evaluated.
    """
    if not isinstance(value, str):
        return False
    ilk_hukum = re.match(r"^\s*(PASS|FAIL)\s*:\s*(.+?)\s*$", value, re.IGNORECASE | re.DOTALL)
    if not ilk_hukum:
        return False
    gerekce = ilk_hukum.group(2).strip()
    if _qa_ikinci_hukum_var_mi(gerekce):
        return False
    kelimeler = re.findall(r"[\wÇĞİÖŞÜçğıöşüÀ-ÿ]+", gerekce, re.UNICODE)
    return len(kelimeler) >= 2 and sum(char.isalnum() for char in gerekce) >= 8


def _qa_overall_acik_karar_mi(value):
    """Genel karar da PASS/FAIL, 'PASS: ...' veya 'FAIL - ...' olarak tek hüküm taşır."""
    if not isinstance(value, str):
        return False
    ilk_hukum = re.match(r"^\W*(PASS|FAIL)(?:\s*:|\s+[-–—]\s+|\s*$)", value, re.IGNORECASE)
    return bool(ilk_hukum and not _qa_ikinci_hukum_var_mi(value[ilk_hukum.end():]))


def _social_producer_info(asset, model, metadata_state=None):
    """Kaynağı QA ve teslimat tanısına taşır; model ismini doğruluk kanıtı saymaz."""
    raw = str(model or "").strip()
    if raw == "local-fallback":
        return {"source": "local-fallback"}
    if raw == "agentic":
        return {"source": "metadata-agent"}
    if not raw or raw in {"hata", "atlandi", "unknown"}:
        return {"source": "unavailable"}
    return {
        "source": "caption-model" if asset == "caption" else "threads-model",
        "model": raw,
    }


def _qa_calistir(
    router, video_state, fact_state, editorial_state, reels_state, caption_state,
    threads_state, sure_saniye, log, duo_plan=None, duo_script=None, ton=None,
    kullanici_notu="", social_provenance=None,
):
    kullanici_notu = kullanici_notu_temizle(kullanici_notu)
    caption_state = _caption_state_normalize(caption_state)
    # QA'nın denetlediği Threads metni, kullanıcıya teslim edilecek canonical
    # 500-char sürümle aynı olmalı; kesim durumu ayrıca QA'ya görünür.
    threads_state = _threads_state_normalize(threads_state)
    social_provenance = social_provenance if isinstance(social_provenance, dict) else {}
    caption_diagnostics = (caption_state.get("_social_text_diagnostics") or {}).get("reels_aciklamasi", {})
    threads_diagnostics = (threads_state.get("_social_text_diagnostics") or {}).get("threads_aciklamasi", {})
    social_diagnostics = {
        "caption": {
            **(social_provenance.get("caption") if isinstance(social_provenance.get("caption"), dict) else {"source": "unknown"}),
            **(caption_diagnostics if isinstance(caption_diagnostics, dict) else {}),
        },
        "threads": {
            **(social_provenance.get("threads") if isinstance(social_provenance.get("threads"), dict) else {"source": "unknown"}),
            **(threads_diagnostics if isinstance(threads_diagnostics, dict) else {}),
        },
    }
    qa_script = duo_script or {}
    if isinstance(qa_script, dict) and isinstance(qa_script.get("selection"), dict):
        selection = qa_script["selection"]
        # Candidate diagnostics and decisions may contain rejected scripts. QA
        # receives only the actual spoken turns and minimal selection metadata.
        qa_script = {k: qa_script[k] for k in ("status", "segments", "contract") if k in qa_script}
        qa_script["selection"] = {k: selection[k] for k in ("status", "winner_id") if k in selection}
        if selection.get("status") == "fallback_selected":
            qa_script["selection"]["quality_warning"] = "Kalite eşiği geçilmedi; bağımsız kurtarma seçildi."
    qa_reels = dict(_object_state_or_empty(reels_state))
    secili = _kapak_qa_adayi(qa_reels)
    # QA yalnız gerçekten seçilen başlığı denetler; liste sırası/ilk aday
    # kanıt değildir. Hook açılışı aynı kalır; kapak alanı yalnız seçiliye bağlanır.
    qa_reels["kapak_basliklari"] = [secili] if secili else []
    qa_reels.pop("kapak_secim", None)
    qa_reels.pop("secilen_kapak", None)
    if not secili and isinstance(qa_reels.get("hook_families"), list):
        qa_reels["hook_families"] = [
            {**h, "kapak_ana": "", "kapak_alt": ""} if isinstance(h, dict) else h
            for h in qa_reels["hook_families"]
        ]
    secili_blok = (f"ÜST: {secili.get('ust', '')}\nALT: {secili.get('alt', '')}\nVURGU: {secili.get('vurgu', '')}"
                   if secili else "YOK — doğrulanmış bir kapak başlığı seçilemedi; ilk adayı seçilmiş sayma.")
    reels_metadata = _object_state_or_empty(qa_reels.get("metadata"))
    reels_title = caption_state.get("reels_baslik") or reels_metadata.get("reels_baslik") or ""
    # Metadata title and final social text each have one canonical QA block.
    # The nested raw metadata is stale once Caption completion/regeneration runs.
    qa_reels.pop("metadata", None)
    qa_caption = dict(caption_state) if isinstance(caption_state, dict) else {}
    qa_caption.pop("reels_baslik", None)
    content = girdi_birlestir(
        durumu_metne_donustur('VIDEO', video_state),
        durumu_metne_donustur('FACT LOCK', fact_state),
        durumu_metne_donustur('EDITORIAL', editorial_state),
        durumu_metne_donustur('REELS', qa_reels),
        durumu_metne_donustur('REELS METADATA BAŞLIĞI', {"reels_baslik": reels_title}),
        durumu_metne_donustur('SEÇİLEN KAPAK', secili_blok),
        durumu_metne_donustur('DUO PLAN', duo_plan or {}),
        durumu_metne_donustur('DUO SCRIPT', qa_script),
        durumu_metne_donustur('CAPTION', qa_caption),
        durumu_metne_donustur('THREADS', threads_state),
        durumu_metne_donustur('SOCIAL OUTPUT PROVENANCE / TRUNCATION', social_diagnostics),
        kullanici_notu_icerik(kullanici_notu),
        f'VIDEO SÜRESİ: {sure_saniye}',
        f'SEÇİLEN İÇERİK TÜRÜ: {ton or "dengeli"}',
        vergi_kilidi_talimati(fact_state),
        gozlem_ayrim_bloku(video_state, fact_state),
        anlati_ekseni_talimati(video_state, fact_state, mod=_beklenen_gercek_mod(duo_plan, duo_script)),
    )
    try:
        with _istek_profili(router, "uzun_metin"):
            result, model = _run_timed(
                log, "Final QA (Gemini)",
                lambda: router.metin_uret(content, qa_promptunu_olustur(ton) + kullanici_notu_kurallari(kullanici_notu), QA_SCHEMA, log, arama_kullan=False),
            )
    except Exception as exc:
        # Router kendi model+key ve aşırı-yük denemelerini zaten sınırlı yürütür.
        # Burada ek/belirsiz bir PASS üretmek yerine hata türünü açıkça taşı.
        reason = _qa_hata_turu(exc)
        detail = f"{type(exc).__name__}: {str(exc)[:160]}"
        return _qa_dogrulanamadi(reason, detail, log)

    if result is None or (isinstance(result, str) and not result.strip()):
        return _qa_dogrulanamadi("empty_response", "Final QA boş state döndürdü", log)
    if isinstance(result, str):
        try:
            result = json.loads(result.strip())
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return _qa_dogrulanamadi("parse_error", type(exc).__name__, log)
    if result is None or result == {}:
        return _qa_dogrulanamadi("empty_response", "Final QA boş JSON state döndürdü", log)
    if not isinstance(result, dict):
        return _qa_dogrulanamadi("schema_error", "QA JSON kökü object değil", log)
    # ANLATI EKSENİ DENETİMİ ZORUNLU (Ocak 2026, ikinci denetim): alan şemada
    # tanımlıydı ama `required` değildi ve alan tamamen yoksa `overall=PASS`
    # kabul ediliyordu; yani A düzeltmesi eksik kalıyordu. Kontrol şema
    # doğrulamasından ÖNCE yapılır ki doğrulanamama gerekçesi alanı adıyla
    # raporlanabilsin. Eksik/boş/belirsiz cevap QA'yı doğrulanamaz yapar
    # (fail-closed): açık PASS hükmü olmadan render'a izin verilmez.
    if "narrative_axis_check" not in result or not _qa_acik_karar_mi(result.get("narrative_axis_check")):
        return _qa_dogrulanamadi(
            "schema_error",
            "narrative_axis_check tek bir PASS/FAIL hükmü ve metne bağlı kısa gerekçe içermiyor",
            log,
        )
    # PR-B (Issue #21/B2): ZORUNLU ÇEKİRDEK KONTROLLERİ eksik/çalıştırılmamış/
    # yorumlanamamışken üretim PASS alamaz. Şema doğrulamasından ÖNCE yapılır
    # (eksen deseni) ki eksik alan adıyla raporlansın. DUO'nun altı script
    # kontrolü (hook/duo/tts/repetition/arc/payoff) kendi fail-closed döngüsüyle
    # korunduğu için bu blokta atlanır; SOLO'da o altı kontrol zorunlu değildir.
    # Bu bir "yenileme hedefi" değildir: içerik yenilenerek kapatılamaz,
    # fail-closed duruş gerekir (BLOCK_CORE).
    expected_mode = _beklenen_gercek_mod(duo_plan, duo_script) if (duo_plan or duo_script) else "DUO"
    # DUO'nun altı script kontrolü yalnız aşağıdaki fail-closed döngü gerçekten
    # çalışacaksa (duo argümanları varken) buradan atlanır; aksi hâlde bu blok
    # onları da kapatır ki hiçbir zorunlu kontrol doğrulanmadan PASS kalmasın.
    duo_kendi_kontrolleri = (
        {"hook_check", "curiosity_arc_check", "payoff_check",
         "duo_check", "tts_check", "repetition_check"}
        if expected_mode == "DUO" and (duo_plan or duo_script) else set()
    )
    eksik_cekirdek = [
        check for check in sorted(_zorunlu_cekirdek_kontrolleri(expected_mode))
        if check not in duo_kendi_kontrolleri
        and _qa_kontrol_durumu_eksik_mi(result.get(check))
    ]
    if eksik_cekirdek:
        ilk = eksik_cekirdek[0]
        ek = f"; ayrıca eksik/belirsiz: {', '.join(eksik_cekirdek[1:])}" if len(eksik_cekirdek) > 1 else ""
        return _qa_dogrulanamadi(
            "missing_check",
            f"zorunlu çekirdek kontrolü {ilk} ({_qa_kontrol_durumu(result.get(ilk))}) "
            "tek açık PASS/FAIL hükmü taşımıyor" + ek,
            log,
        )
    try:
        validate_structured_output(result, QA_SCHEMA, "Final QA")
    except StructuredOutputValidationError as exc:
        return _qa_dogrulanamadi("schema_error", str(exc), log)

    # Normalizer yarım cümle bıraktıysa, bu deterministik kanıtı model PASS'iyle
    # geçersiz kılma. İlgili sosyal hedefi yenile; ısrar eden/yeniden doğrulanmayan
    # metin loop'ta yalnız kendi varlığı için karantinaya alınır.
    result = dict(result)
    result["social_asset_provenance"] = social_diagnostics
    result["social_output_diagnostics"] = {
        asset: {key: value for key, value in details.items() if key in {"truncated", "incomplete"}}
        for asset, details in social_diagnostics.items()
    }
    overrides = {}
    for asset, check, target in (
        ("caption", "caption_check", "CAPTION_FAIL"),
        ("threads", "threads_check", "THREADS_FAIL"),
    ):
        details = social_diagnostics.get(asset) if isinstance(social_diagnostics.get(asset), dict) else {}
        if not details.get("incomplete"):
            continue
        result[check] = f"FAIL: {asset} metni cümle tamamlanmadan kesildi; eksik metin teslim edilemez."
        targets = result.get("regeneration_targets")
        targets = list(targets) if isinstance(targets, list) else []
        if target not in targets:
            targets.append(target)
        result["regeneration_targets"] = targets
        overrides[asset] = {"check": check, "decision": "QUARANTINE_ASSET", "reason": "incomplete_truncation"}
    if overrides:
        result["social_output_diagnostics"]["decision_overrides"] = overrides

    # QA_SCHEMA zorunlu `overall` alanını tanımlar; boş overall yerine şema dışı
    # bir `status` alanını karar saymak fail-open kapısı oluşturur.
    overall_raw = result.get("overall")
    if not _qa_overall_acik_karar_mi(overall_raw):
        return _qa_dogrulanamadi("schema_error", "overall alanı tek açık PASS/FAIL kararı değil", log)
    overall = _qa_overall_coz(result)
    if expected_mode == "DUO" and (duo_plan or duo_script):
        for check in (
            "hook_check", "curiosity_arc_check", "payoff_check",
            "duo_check", "tts_check", "repetition_check",
        ):
            if not _qa_acik_karar_mi(result.get(check)):
                return _qa_dogrulanamadi(
                    "schema_error",
                    f"DUO için {check} tek bir PASS/FAIL hükmü ve metne bağlı kısa gerekçe içermiyor",
                    log,
                )
    solo_mode = expected_mode in {"SOLO_FEMALE", "SOLO_MALE"}
    failing_checks = [
        check for check in QA_CHECK_TARGETS
        if not (solo_mode and check in QA_DUO_ONLY_CHECKS)
        and _qa_check_fail_mi(result.get(check))
    ]
    active_targets = [
        target for target in result["regeneration_targets"]
        if str(target).strip().upper() not in QA_EMPTY_TARGETS
    ]
    if overall == "PASS" and (failing_checks or active_targets):
        # Açık FAIL kanıtını overall=PASS sözüyle silme; mevcut hedef çözme ve
        # sınırlı yenileme akışı somut kontrol/hedef üzerinden devam eder.
        result = dict(result)
        result["overall_model"] = result["overall"]
        result["overall"] = "FAIL"
    elif overall == "PASS":
        # FAIL kontrolleri ve hedef listesi boş olsa da yalnız "overall=PASS"
        # sözüne güvenilmez: eksen denetimi karar haritasında tanımlıysa ve
        # PASS hükmü taşımıyorsa (FAIL, boş, belirsiz) o kontrol değerlendirilmemiş
        # sayılır. `_qa_sonucunu_coz` bu durumda hedefi doğru moda eşler
        # (DUO → DUO_SCRIPT_FAIL, SOLO/LEGACY → VOICEOVER_FAIL) ve üretim
        # fail-closed kalır.
        axis_karari = result.get("narrative_axis_check")
        if not _qa_check_pass_mi(axis_karari):
            result = dict(result)
            result["overall_model"] = result["overall"]
            result["overall"] = "FAIL"
            result["narrative_axis_unverified"] = True
            if callable(log):
                log(
                    "⚠️ QA overall PASS dedi ama narrative_axis_check açık PASS hükmü taşımıyor "
                    f"({str(axis_karari)[:80]}); eksen denetimi değerlendirilmemiş sayılıyor, üretim geçmiyor."
                )
    # PR-B: ZORUNLU SOSYAL KONTROLLERİ eksik/belirsizse yalnız o varlık
    # doğrulanmamış sayılır (`missing_required_checks`); `_qa_sosyal_retleri_
    # guncelle` bunu karantina olarak kaydeder. Çekirdek ve diğer varlık bu
    # durumda durmaz. Kapak kontrolleri nonblocking olduğundan yalnız uyarılır.
    eksik_sosyal = {}
    for asset, kontroller in QA_ASSET_REQUIRED_CHECKS.items():
        eksik = [c for c in kontroller if _qa_kontrol_durumu_eksik_mi(result.get(c))]
        if eksik:
            eksik_sosyal[asset] = eksik
    eksik_kapak = [
        c for c in sorted(QA_WARN_ONLY_CHECKS) if _kapak_kontrol_durumu(result.get(c)) in QA_DOGRULANAMAYAN_DURUMLAR
    ]
    if eksik_sosyal or eksik_kapak:
        result = dict(result)
        if eksik_sosyal:
            result["missing_required_checks"] = eksik_sosyal
            if callable(log):
                log(
                    "⚠️ Zorunlu sosyal kontrol sonucu eksik/belirsiz: "
                    + "; ".join(f"{asset}: {', '.join(kontroller)}" for asset, kontroller in sorted(eksik_sosyal.items()))
                    + " — ilgili çıktı doğrulanmamış sayılacak (karantina)."
                )
        if eksik_kapak:
            result["unverified_checks"] = sorted(set(result.get("unverified_checks") or []) | set(eksik_kapak))
            if callable(log):
                log(
                    f"⚠️ Kapak kontrolü eksik/belirsiz ({', '.join(eksik_kapak)}); "
                    "kapak katmanı nonblocking olduğu için üretim uyarıyla devam ediyor."
                )
    return result, model


def _caption_eksikse_tamamla(router, caption_state, model_caption, reels_state, fact_state, editorial_state, video_state, log, ton, kullanici_notu=""):
    """Metadata ajanı açıklama/hashtag vermediyse Caption ajanı ile tamamlar."""
    caption_state = _caption_state_normalize(caption_state, log)
    if caption_state.get("reels_aciklamasi") and caption_state.get("reels_hashtagleri"):
        return caption_state, model_caption
    log("⚠️ Metadata ajanı eksik caption/hashtag döndü; Caption ajanı ile tamamlanıyor.")
    try:
        yeni, model = _caption_calistir(router, reels_state, fact_state, editorial_state, video_state, log, ton, kullanici_notu=kullanici_notu)
    except Exception as exc:
        log(f"⚠️ Caption tamamlama başarısız; worker sosyal fallback'i devreye girecek: {str(exc)[:160]}")
        return caption_state, model_caption
    yeni = _caption_state_normalize(yeni, log)
    use_existing_description = bool(caption_state.get("reels_aciklamasi"))
    merged = {
        "reels_aciklamasi": caption_state.get("reels_aciklamasi") or yeni.get("reels_aciklamasi", ""),
        "reels_hashtagleri": caption_state.get("reels_hashtagleri") or yeni.get("reels_hashtagleri", []),
    }
    title = caption_state.get("reels_baslik") or yeni.get("reels_baslik")
    if title:
        merged["reels_baslik"] = title
    diagnostics_source = caption_state if use_existing_description else yeni
    diagnostics = diagnostics_source.get("_social_text_diagnostics")
    if isinstance(diagnostics, dict):
        merged["_social_text_diagnostics"] = diagnostics
    return merged, model


def _arka_planda(fn, *args, **kwargs):
    """fn'i tek iş parçacıklı bir havuzda başlatır ve Future döndürür.
    Havuz hemen kapatılır (shutdown(wait=False)); iş bitince thread sonlanır."""
    havuz = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pipeline-bg")
    try:
        return havuz.submit(fn, *args, **kwargs)
    finally:
        havuz.shutdown(wait=False)


def _threads_future_sonucu(future, router, video_state, fact_state, editorial_state, log, ton, timeout_s=300.0, kullanici_notu=""):
    try:
        return future.result(timeout=timeout_s)
    except TimeoutError:
        # concurrent.futures.TimeoutError: future sonsuza kadar beklenmez;
        # takılan kol iptal edilip senkron yol taze bir çağrıyla denenir.
        future.cancel()
        log(f"⚠️ Paralel Threads kolu {timeout_s:.0f} sn içinde bitmedi; senkron yeniden deneniyor.")
        return _threads_calistir(router, video_state, fact_state, editorial_state, log, ton, kullanici_notu=kullanici_notu)
    except Exception as exc:
        log(f"⚠️ Paralel Threads kolu hata verdi; senkron yeniden deneniyor: {type(exc).__name__}: {str(exc)[:160]}")
        return _threads_calistir(router, video_state, fact_state, editorial_state, log, ton, kullanici_notu=kullanici_notu)


def _emit_social_stage(log, kind, state, model, from_metadata=False, preserved=False):
    field, label = ("reels_aciklamasi", "Caption") if kind == "caption" else ("threads_aciklamasi", "Threads metni")
    has_text = bool((state or {}).get(field))
    if preserved and has_text:
        status, detail, call_status, outcome = "done", "Önceki model çıktısı korundu", "completed", "previous_preserved"
    elif model == "local-fallback":
        status, detail, call_status, outcome = "warning", "Yerel fallback", "completed", "local_fallback"
    elif has_text and from_metadata:
        status, detail, call_status, outcome = "done", "Metadata'dan alındı", "completed", "metadata"
    elif has_text:
        status, detail, call_status, outcome = "done", f"{label} üretildi", "completed", "generated"
    else:
        status, detail, call_status, outcome = "failed", f"{label} üretilemedi", "failed", "empty"
    _stage(log, kind, status, detail, meta={"call_status": call_status, "outcome": outcome})


def _emit_qa_stage(log, qa_round, qa_state, qa_pass):
    qa = qa_state if isinstance(qa_state, dict) else {}
    if qa.get("qa_skipped"):
        return
    if qa.get("qa_unavailable"):
        if qa.get("core_qa_from_previous_round") and qa_pass:
            _stage(log, "qa", "warning", f"QA turu {qa_round + 1}: sosyal QA doğrulanamadı; çekirdek korundu",
                   meta={"call_status": "completed", "outcome": "partial_quarantine", "qa_round": qa_round + 1})
        else:
            err = qa.get("qa_error_type") or "unknown"
            _stage(log, "qa", "unverified", f"QA turu {qa_round + 1} doğrulanamadı ({err})",
                   meta={"call_status": "failed" if err == "api_error" else "completed",
                         "outcome": "unverified", "reason": err, "qa_round": qa_round + 1})
        return
    if qa_pass:
        quarantined = [
            asset for asset, info in (qa.get("social_asset_status") or {}).items()
            if isinstance(info, dict) and info.get("status") == "QUARANTINE_ASSET"
        ]
        if quarantined:
            _stage(log, "qa", "warning", f"KISMİ ({', '.join(sorted(quarantined))} karantinada)",
                   meta={"call_status": "completed", "outcome": "partial_quarantine", "qa_round": qa_round + 1})
        elif qa.get("nonblocking_targets") or qa.get("narration_quality_status") == "fallback_selected":
            _stage(log, "qa", "warning", f"QA turu {qa_round + 1}: PASS (uyarılı)",
                   meta={"call_status": "completed", "outcome": "pass_with_warnings", "qa_round": qa_round + 1})
        else:
            _stage(log, "qa", "done", f"QA turu {qa_round + 1}: PASS",
                   meta={"call_status": "completed", "outcome": "pass", "qa_round": qa_round + 1})
    else:
        reason = str(qa.get("reason") or "")
        _stage(log, "qa", "failed", f"QA turu {qa_round + 1}: FAIL" + (f" ({reason[:80]})" if reason else ""),
               meta={"call_status": "completed", "outcome": "fail", "reason": reason, "qa_round": qa_round + 1})


def _qa_regeneration_loop(router, video_state, fact_state, editorial_state, reels_state, caption_state, threads_state, duo_plan, duo_script, sure_saniye, ton, legacy_voice, log, voice_initial_instruction='', production_notes='', ses_modu_notlari=None, editorial_hazirlayici=None, dual_format_selection=False):
    """Agentic üretim + caption/threads + final QA.

    En fazla bir olağan yenileme ve yalnız sosyal hata kaldıysa bir ek sosyal
    yenileme yapılır; bu sınırlı ek tur video/TTS üretimini başlatmaz.

    editorial_hazirlayici: (isteğe bağlı) anlatım modu kararını içeren nihai
      editorial_state'i döndüren callable. Verilirse mod kararı arka planda
      hesaplanırken Detective/Hook çalışır; sonuç yalnız Script Writer'dan önce
      beklenir.

    Dönüş (15'liuplü, SÜREKLİ KULLANILAN SIRALAMA):
      (reels_state, model_reels, duo_plan, duo_script, ses_basarili,
       kullanilan_ses_modeli, ses_modu, ses_dosyasi, caption_state, threads_state,
       qa_state, qa_rounds, model_caption, model_threads, qa_pass)
    """
    qa_state = {}
    qa_rounds = 0
    # Önceki turda reddedilen varlık, yalnız ilgili açık QA PASS ile temizlenir.
    sosyal_retler = {"caption": set(), "threads": set()}
    son_sosyal_yenileme = set()
    ses_basarili = False
    kullanilan_ses_modeli = None
    ses_modu = 'LEGACY'
    ses_dosyasi = ''
    # KÖK NEDEN DÜZELTMESİ (18.10.2026): production_notes bu fonksiyona
    # parametre olarak geliyordu ama hiçbir ajana taşınmıyordu; kullanıcının
    # videoyla gönderdiği açıklama Forensic + Editorial'dan sonra kayboluyordu.
    # Artık 4 ajanın hepsine, Metadata/Caption/Threads ve Final QA'ya gider.
    kullanici_notu = kullanici_notu_temizle(production_notes)
    if kullanici_notu:
        log(f"📝 Kullanıcı notu üretim katmanlarına taşındı ({len(kullanici_notu)} karakter): Detective/Hook/Script/Metadata/Caption/Threads/QA.")

    editorial_ilk = editorial_state
    editorial_cache = {}

    def _editorial_son():
        if "v" not in editorial_cache:
            deger = editorial_ilk
            if callable(editorial_hazirlayici):
                try:
                    deger = editorial_hazirlayici() or editorial_ilk
                except Exception as exc:
                    log(f"⚠️ Anlatım modu kararı alınamadı; varsayılan mod kullanılacak: {type(exc).__name__}: {str(exc)[:160]}")
            editorial_cache["v"] = deger
        return editorial_cache["v"]

    def _mod_karari_saglayici():
        return _mod_karari_al(_editorial_son())

    # Threads yalnız video/fact/editorial'a bağlıdır: agentic döngüyle EŞZAMANLI
    # başlar (seri akışta Metadata'dan sonra ~15 sn bekliyordu).
    threads_future = _arka_planda(_threads_calistir, router, video_state, fact_state, editorial_ilk, log, ton, kullanici_notu=kullanici_notu)

    # QA yenilemesinde Detective/Hook çıktıları yeniden kullanılır.
    baglam = {"dual_format_selection": True} if dual_format_selection else {}

    # Agentic Üretim Başlatılıyor
    reels_state, model_reels, duo_plan, duo_script, ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi, metadata_state = agentic_icerik_uretimi(
        router, video_state, fact_state, editorial_ilk, sure_saniye, ton, legacy_voice, log,
        mod_karari=_mod_karari_saglayici if callable(editorial_hazirlayici) else _mod_karari_al(editorial_ilk),
        baglam=baglam, production_notes=kullanici_notu,
    )
    editorial_state = _editorial_son()
    mod_karari = _mod_karari_al(editorial_state)

    # Metadata'dan Caption'ı al
    caption_state = _caption_state_normalize(metadata_state, log, preserve_diagnostics=False)
    model_caption = "agentic"
    caption_state, model_caption = _caption_eksikse_tamamla(router, caption_state, model_caption, reels_state, fact_state, editorial_state, video_state, log, ton, kullanici_notu=kullanici_notu)
    _emit_social_stage(log, "caption", caption_state, model_caption, from_metadata=(model_caption == "agentic"))

    # Threads (paralel koldan)
    threads_state, model_threads = _threads_future_sonucu(threads_future, router, video_state, fact_state, editorial_state, log, ton, kullanici_notu=kullanici_notu)
    _emit_social_stage(log, "threads", threads_state, model_threads)

    for qa_round in range(MAX_QA_REGEN + SOCIAL_QA_EXTRA_REGEN + 1):
        qa_rounds = qa_round
        expected_mode = _beklenen_gercek_mod(duo_plan, duo_script)
        quality_failure = duo_script.get("quality_failure") if isinstance(duo_script, dict) else None
        if isinstance(quality_failure, dict):
            reason = str(quality_failure.get("reason") or "quality_gate_failed")
            target = str(quality_failure.get("target") or ("DUO_SCRIPT_FAIL" if expected_mode == "DUO" else "VOICEOVER_FAIL"))
            qa_state = {
                "overall": "FAIL",
                "qa_skipped": True,
                "regeneration_targets": [target],
                "quality_failure": dict(quality_failure),
                "reason": f"agentic_{reason}"[:200],
            }
            if reason == "word_count_outside_tolerance":
                qa_state["length_check"] = (
                    "FAIL: metin, iki Script Writer yeniden yazımından sonra da kelime toleransının dışında; "
                    f"{quality_failure.get('word_count')} / hedef {quality_failure.get('target_words')} kelime."
                )
            elif reason == "duo_rhythm_revision_failed":
                qa_state["duo_check"] = "FAIL: hedefli Writer revizyonundan sonra da mekanik tek-cümleli dönüşümlü ritim sürüyor."
            _stage(log, "qa", "skipped", f"Çalıştırılmadı (agentic_{reason})",
                   meta={"call_status": "skipped", "outcome": "not_run", "reason": f"agentic_{reason}"})
            log(f"❌ Agentic kalite kapısı başarısız ({reason}); Final QA PASS/TTS üretimi atlanıyor.")
            break

        critic_state = duo_script.get("critic") if isinstance(duo_script, dict) else None
        from core.candidate_selection import fallback_authorized
        fallback_valid = fallback_authorized(duo_script)
        selection_state = (duo_script.get("selection") or {}) if isinstance(duo_script, dict) else {}
        if isinstance(selection_state, dict) and selection_state.get("status") == "fallback_selected":
            gate_valid = fallback_valid
        else:
            gate_valid = _critic_kayitli_onay_gecerli_mi(critic_state, mod=expected_mode)
        if not gate_valid:
            critic_status = str(critic_state.get("status") or "missing") if isinstance(critic_state, dict) else "missing"
            critic_reason = str(critic_state.get("reason") or critic_status) if isinstance(critic_state, dict) else "missing"
            if critic_status == "approved":
                critic_status, critic_reason = "unverified", "invalid_stored_decision"
            target = "DUO_SCRIPT_FAIL" if expected_mode == "DUO" else "VOICEOVER_FAIL"
            qa_state = {
                "overall": "FAIL",
                "qa_skipped": True,
                "regeneration_targets": [target],
                "critic_check": f"FAIL: Critic kalite onayı yok ({critic_status}:{critic_reason}).",
                "critic_status": critic_status,
                "critic_evaluations": critic_state.get("evaluations", 0) if isinstance(critic_state, dict) else 0,
                "reason": f"critic_{critic_reason}"[:200],
            }
            if expected_mode == "DUO":
                qa_state["critic_detail"] = dict(critic_state) if isinstance(critic_state, dict) else {}
                qa_state["candidate_diagnostics"] = duo_script.get("candidate_diagnostics", []) if isinstance(duo_script, dict) else []
            _stage(log, "qa", "skipped", f"Çalıştırılmadı (critic_{critic_reason})",
                   meta={"call_status": "skipped", "outcome": "not_run", "reason": f"critic_{critic_reason}"})
            log(
                f"❌ Critic kalite kontrolü tamamlanmadı/onay vermedi ({critic_status}:{critic_reason}); "
                "geçerli TTS bulunsa bile üretim PASS sayılmıyor."
            )
            break

        caption_state, threads_state = _otv_sosyal_kilitle(reels_state, caption_state, threads_state, fact_state, log)
        reels_state = _kapak_qa_icin_sec(router, reels_state, video_state, fact_state, editorial_state, ton, kullanici_notu, log, baglam)
        social_provenance = {
            "caption": _social_producer_info("caption", model_caption, metadata_state),
            "threads": _social_producer_info("threads", model_threads),
        }
        _stage(log, "qa", "running", f"QA turu {qa_round + 1}", meta={"call_status": "running", "qa_round": qa_round + 1})
        qa_state, _ = _qa_calistir(
            router, video_state, fact_state, editorial_state, reels_state,
            caption_state, threads_state, sure_saniye, log, duo_plan, duo_script,
            ton, kullanici_notu=kullanici_notu, social_provenance=social_provenance,
        )
        qa_state = _otv_qa_zorla(qa_state, reels_state, caption_state, threads_state, fact_state, log)
        if not isinstance(qa_state, dict):
            qa_state = _object_state_or_empty(qa_state)
        qa_state = dict(qa_state)
        qa_state.setdefault("social_asset_provenance", social_provenance)
        if fallback_valid:
            qa_state["narration_quality_status"] = "fallback_selected"
            qa_state["quality_warning"] = "Normal Critic kalite eşiği geçilmedi; bağımsız kurtarma ile güvenli fallback seçildi."
        if qa_state.get("qa_unavailable"):
            qa_state["overall"] = "FAIL"
            reels_state, qa_state = _kapak_qa_durumunu_uygula(reels_state, qa_state)
            # Önceki QA sadece sosyal varlığı reddetti ve yalnız o varlıklar
            # yenilendiyse, değişmeyen çekirdeği yeniden bloke etme. Yeni sosyal
            # metinlerin hiçbirini QA görmediğinden karantinada tut.
            if (son_sosyal_yenileme and not _qa_check_fail_mi(qa_state.get("fact_check"))
                    and _nonblocking_qa_mi({"CAPTION_FAIL"}, ses_basarili, ses_modu,
                                          ses_dosyasi, duo_plan, duo_script, log)):
                for asset in son_sosyal_yenileme:
                    sosyal_retler[asset].add(("qa_unavailable", "unverified"))
                qa_state["core_qa_from_previous_round"] = True
                qa_state, caption_state, threads_state = _qa_sosyal_karantinayi_uygula(
                    qa_state, sosyal_retler, caption_state, threads_state,
                )
                _emit_qa_stage(log, qa_round, qa_state, True)
                log("⚠️ Son sosyal QA doğrulanamadı; değişmeyen çekirdek önceki QA ile devam ediyor, yenilenen sosyal varlıklar karantinada.")
                duo_script = diagnostic(attach_tts_history, duo_script, baglam.get("tts_measurements")) or duo_script
                return reels_state, model_reels, duo_plan, duo_script, ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi, caption_state, threads_state, qa_state, qa_rounds, model_caption, model_threads, True
            _emit_qa_stage(log, qa_round, qa_state, False)
            log(
                f"❌ Final QA doğrulanamadı ({qa_state.get('qa_error_type') or 'unknown'}); "
                "geçerli TTS bulunsa bile QA PASS verilmedi."
            )
            break
        qa_state = _solo_duo_qa_korumasini_uygula(qa_state, expected_mode, log)

        targets_ham = qa_state.get('regeneration_targets') or []
        if isinstance(targets_ham, str):
            targets_ham = re.split(r"[,\s]+", targets_ham)
        targets_ham = {str(x).strip().upper().replace(" ", "_") for x in targets_ham if str(x).strip()} if isinstance(targets_ham, list) else set()
        _qa_sosyal_retleri_guncelle(sosyal_retler, qa_state, targets_ham)
        overall, supported_targets, failing_checks = _qa_sonucunu_coz(
            qa_state, reels_state, sure_saniye, log, ses_dosyasi, expected_mode=expected_mode,
        )
        qa_state["regeneration_targets"] = list(supported_targets)
        if "COVER_FAIL" in supported_targets and not _kapak_qa_adayi(reels_state):
            # Uzman/QA aday seçemediyse aynı kapak için Hook/Script/TTS çağırma.
            supported_targets.remove("COVER_FAIL")
            qa_state["regeneration_targets"] = list(supported_targets)
            nonblocking = qa_state.get("nonblocking_targets") or []
            nonblocking = nonblocking if isinstance(nonblocking, list) else re.split(r"[,;\s]+", str(nonblocking))
            qa_state["nonblocking_targets"] = sorted(set(nonblocking) | {"COVER_FAIL"})
            if not supported_targets and overall == "FAIL":
                qa_state["overall_model"] = qa_state.get("overall")
                qa_state["overall"] = overall = "PASS"
        reels_state, qa_state = _kapak_qa_durumunu_uygula(reels_state, qa_state, reels_guncelle=False)

        if overall == 'PASS' and not supported_targets:
            if expected_mode == "DUO" and ses_modu != "DUO":
                overall = "FAIL"
                supported_targets = ["DUO_SCRIPT_FAIL"]
                qa_state["overall"] = "FAIL"
                qa_state["regeneration_targets"] = supported_targets
            elif expected_mode == "DUO" and (not ses_basarili or not ses_dosyasi or not os.path.exists(ses_dosyasi)):
                overall = "FAIL"
                supported_targets = ["DUO_SCRIPT_FAIL"]
                qa_state["overall"] = "FAIL"
                qa_state["regeneration_targets"] = supported_targets
            elif not ses_basarili or not ses_dosyasi or not os.path.exists(ses_dosyasi):
                # Fail-closed TÜM modlar için (SOLO/LEGACY dahil): eski kod bu
                # korumayı yalnız DUO'ya bağlıyordu; SOLO modda QA PASS dese bile
                # doğrulanmış TTS yoksa qa_pass=True ile geçiliyor, sonra render
                # "FFmpeg final video üretemedi" diye yanıltıcı şekilde loglanıyordu.
                overall = "FAIL"
                supported_targets = ["VOICEOVER_FAIL"]
                qa_state["overall"] = "FAIL"
                qa_state["regeneration_targets"] = supported_targets
            else:
                if qa_state.get("overall") != "PASS" and not qa_state.get("qa_unavailable"):
                    qa_state["overall_model"] = qa_state.get("overall")
                    qa_state["overall"] = "PASS"
                qa_state, caption_state, threads_state = _qa_sosyal_karantinayi_uygula(
                    qa_state, sosyal_retler, caption_state, threads_state,
                )
                reels_state, qa_state = _kapak_qa_durumunu_uygula(reels_state, qa_state)
                _emit_qa_stage(log, qa_round, qa_state, True)
                duo_script = diagnostic(attach_tts_history, duo_script, baglam.get("tts_measurements")) or duo_script
                return reels_state, model_reels, duo_plan, duo_script, ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi, caption_state, threads_state, qa_state, qa_rounds, model_caption, model_threads, True
        _emit_qa_stage(log, qa_round, qa_state, overall == "PASS")

        if not supported_targets:
            log("❌ QA FAIL döndü ama yenilenebilir hedef çıkarılamadı; render güvenli biçimde durduruluyor.")
            break
        target_set = set(supported_targets)
        if qa_round >= MAX_QA_REGEN:
            sosyal_ek_tur = qa_round < MAX_QA_REGEN + SOCIAL_QA_EXTRA_REGEN and target_set <= QA_SOCIAL_NONBLOCKING_TARGETS
            if not sosyal_ek_tur:
                break
            log(f"♻️ Kalan QA hataları yalnız sosyal katmanda ({', '.join(supported_targets)}); video yeniden üretilmeden ek bir düzeltme turu yapılıyor.")

        voice_needed = bool(target_set & {'VOICEOVER_FAIL', 'DUO_SCRIPT_FAIL'})
        cover_needed = 'COVER_FAIL' in target_set
        downstream_threads = 'THREADS_FAIL' in target_set
        caption_needed = 'CAPTION_FAIL' in target_set
        geri_bildirim = _qa_geri_bildirimi_olustur(failing_checks, supported_targets)
        # Kanca (ilk 3 sn) Hook ajanından gelir ve Script Writer'a girdi olur:
        # QA kancayı ya da gerçekliği (Hook'taki doğrulanmamış iddia senaryoya
        # geri taşınmasın) işaretlediyse Hook da QA geri bildirimiyle yenilenir.
        hook_sorunu = (
            "hook_check" in failing_checks
            or "HOOK_FAIL" in targets_ham
            or any(k in failing_checks for k in QA_FACT_CHECKS)
            or any(QA_TARGET_ALIASES.get(t) == "FACT" for t in targets_ham)
        )

        log(f"⚠️ QA başarısız bulundu ({', '.join(supported_targets)}). İlgili agentic katmanlar QA geri bildirimiyle yeniden üretiliyor...")

        if voice_needed:
            fact_rejected = (any(k in failing_checks for k in QA_FACT_CHECKS)
                             or any(QA_TARGET_ALIASES.get(t) == "FACT" for t in targets_ham)
                             or any(_SOSYAL_OLGUSAL.search(value) for value in failing_checks.values()))
            if fact_rejected:
                rejected_text = " ".join(str(reels_state.get("seslendirme_metni") or "").casefold().split())
                if rejected_text:
                    baglam.setdefault("qa_fact_rejected_texts", set()).add(rejected_text)
            onceki = (reels_state, model_reels, duo_plan, duo_script, ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi, caption_state, model_caption)
            baglam["hook_yenile"] = cover_needed or hook_sorunu
            try:
                reels_state, model_reels, duo_plan, duo_script, ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi, metadata_state = agentic_icerik_uretimi(
                    router, video_state, fact_state, editorial_state, sure_saniye, ton, legacy_voice, log,
                    mod_karari=mod_karari, baglam=baglam, qa_geri_bildirimi=geri_bildirim,
                    production_notes=kullanici_notu,
                )
                yeni_critic = duo_script.get("critic") if isinstance(duo_script, dict) else None
                yeni_mod = _beklenen_gercek_mod(duo_plan, duo_script)
                yeni_critic_onayli = (_critic_kayitli_onay_gecerli_mi(yeni_critic, mod=yeni_mod)
                                      or fallback_authorized(duo_script))
                new_text = " ".join(str(reels_state.get("seslendirme_metni") or "").casefold().split())
                if fact_rejected and (not ses_basarili or new_text in baglam.get("qa_fact_rejected_texts", set())):
                    log("❌ Olgusal QA reddi sonrası güvenli yeni ses üretilemedi; eski aday geri yüklenmiyor.")
                    reels_state, model_reels, duo_plan, duo_script = {}, "hata", {}, {}
                    ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi = False, None, "", ""
                    break
                if not ses_basarili and onceki[4] and yeni_critic_onayli:
                    # Critic'i geçen aday yalnız TTS aşamasında düştüyse önceki üretim korunur.
                    log("⚠️ QA yenilemesi geçerli TTS üretemedi; önceki agentic çıktı korunuyor.")
                    reels_state, model_reels, duo_plan, duo_script, ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi, caption_state, model_caption = onceki
                elif not ses_basarili and onceki[4]:
                    # Yeni adayın Critic hatasını/reddini eski TTS ve eski onayla gizleme.
                    log("❌ QA yenilemesinin Critic kontrolü başarısız; önceki TTS/onay bu kalite hatasını geçersiz kılmak için kullanılmıyor.")
                elif not caption_needed:
                    caption_state = _caption_state_normalize(metadata_state, preserve_diagnostics=False)
                    model_caption = "agentic"
                    caption_state, model_caption = _caption_eksikse_tamamla(router, caption_state, model_caption, reels_state, fact_state, editorial_state, video_state, log, ton, kullanici_notu=kullanici_notu)
                    _emit_social_stage(log, "caption", caption_state, model_caption, from_metadata=(model_caption == "agentic"))
            except Exception as exc:
                if fact_rejected:
                    log(f"❌ Olgusal QA reddi sonrası yenileme başarısız ({type(exc).__name__}); eski aday kullanılmıyor.")
                    reels_state, model_reels, duo_plan, duo_script = {}, "hata", {}, {}
                    ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi = False, None, "", ""
                    break
                # QA yenilemesi API yoğunluğunda düşerse elde kalan geçerli
                # üretim çöpe atılmaz; önceki sürüm korunur.
                log(f"⚠️ QA yenilemesi üretilemedi; önceki agentic çıktı korunuyor: {type(exc).__name__}: {str(exc)[:160]}")
                reels_state, model_reels, duo_plan, duo_script, ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi, caption_state, model_caption = onceki
        elif cover_needed:
            # Kapak başlıkları sese gömülü değil: yalnız kapak alanı değişir;
            # Script/TTS ve mevcut seslendirme metni yeniden üretilmez/ezilmez.
            try:
                yeni = kapaklari_yeniden_uret(router, reels_state, baglam, fact_state, editorial_state, log, qa_geri_bildirimi=geri_bildirim)
                if isinstance(yeni, dict) and "kapak_basliklari" in yeni:
                    reels_state = dict(_object_state_or_empty(reels_state))
                    reels_state["kapak_basliklari"] = yeni["kapak_basliklari"]
                    reels_state.pop("kapak_secim", None)
                    reels_state.pop("secilen_kapak", None)
                    eski_hook = reels_state.get("hook_families")
                    if not eski_hook and yeni.get("hook_families"):
                        reels_state["hook_families"] = yeni["hook_families"]
                else:
                    log("⚠️ Kapak yenilemesi geçerli başlık seti döndürmedi; önceki kapak seti korunuyor.")
            except Exception as exc:
                log(f"⚠️ Kapak yenilemesi üretilemedi; önceki kapak seti korunuyor: {type(exc).__name__}: {str(exc)[:160]}")

        # Caption QA tarafından işaretlendiyse (seslendirme yenilense de) Caption
        # ajanı QA gerekçeleriyle ve GÜNCEL seslendirmeyle yeniden yazar; Metadata
        # ajanının geri bildirimsiz caption'ı kullanılmaz. Ayrı metadata başlığı
        # bu caption yenilemesinde kaybolmamalı; ses yenilendiyse güncel Metadata
        # başlığı kullanılır.
        if voice_needed:
            latest_metadata = _object_state_or_empty(metadata_state)
            latest_title = str(latest_metadata.get("reels_baslik") or "").strip()
            if latest_title:
                caption_state = dict(caption_state or {})
                caption_state["reels_baslik"] = latest_title
        if caption_needed:
            onceki_caption = (caption_state, model_caption)
            title_before_caption_regen = (caption_state or {}).get("reels_baslik")
            try:
                caption_state, model_caption = _caption_calistir(router, reels_state, fact_state, editorial_state, video_state, log, ton, qa_geri_bildirimi=geri_bildirim, kullanici_notu=kullanici_notu)
                if title_before_caption_regen:
                    caption_state = dict(caption_state or {})
                    caption_state["reels_baslik"] = title_before_caption_regen
            except Exception as exc:
                log(f"⚠️ Caption yenilemesi üretilemedi; önceki caption korunuyor: {type(exc).__name__}: {str(exc)[:160]}")
                caption_state, model_caption = onceki_caption
                _emit_social_stage(log, "caption", caption_state, model_caption, preserved=True)
            if model_caption == "local-fallback" and onceki_caption[1] not in ("local-fallback", "hata"):
                # Yenileme modeli yanıt vermedi: modelin önceki caption'ı güvenli
                # şablondan iyidir.
                log("⚠️ Caption yenilemesi yanıt vermedi; önceki model caption'ı korunuyor.")
                caption_state, model_caption = onceki_caption
                _emit_social_stage(log, "caption", caption_state, model_caption, preserved=True)
            caption_state = _caption_state_normalize(caption_state, log)

        if downstream_threads:
            onceki_threads = (threads_state, model_threads)
            try:
                threads_state, model_threads = _threads_calistir(router, video_state, fact_state, editorial_state, log, ton, qa_geri_bildirimi=geri_bildirim, kullanici_notu=kullanici_notu)
            except Exception as exc:
                log(f"⚠️ Threads yenilemesi üretilemedi; önceki Threads metni korunuyor: {type(exc).__name__}: {str(exc)[:160]}")
                threads_state, model_threads = onceki_threads
                _emit_social_stage(log, "threads", threads_state, model_threads, preserved=True)
            if model_threads == "local-fallback" and onceki_threads[1] not in ("local-fallback", "hata"):
                log("⚠️ Threads yenilemesi yanıt vermedi; önceki model Threads metni korunuyor.")
                threads_state, model_threads = onceki_threads
                _emit_social_stage(log, "threads", threads_state, model_threads, preserved=True)
            threads_state = _threads_state_normalize(threads_state)

        son_sosyal_yenileme = set()
        if target_set <= {"CAPTION_FAIL", "THREADS_FAIL"}:
            if caption_needed:
                son_sosyal_yenileme.add("caption")
            if downstream_threads:
                son_sosyal_yenileme.add("threads")

    # Her metin üretiminden sonra döngünün yeni turu, OTV kilidi → QA sırasını
    # yeniden çalıştırır. Final QA'dan sonra sosyal metne tekrar dokunma.

    # Sosyal kalite uyarısı çekirdeği durdurmaz. Olgusal/belirsiz sosyal ret
    # ise PASS'e çevrilmez: yalnız ilgili varlık karantinaya alınır.
    kalan = {str(x).strip().upper() for x in (qa_state.get('regeneration_targets') or []) if str(x).strip()}
    if kalan and not qa_state.get("qa_unavailable") and _nonblocking_qa_mi(kalan, ses_basarili, ses_modu, ses_dosyasi, duo_plan, duo_script, log):
        qa_state = dict(qa_state)
        qa_state["overall_model"] = qa_state.get("overall")
        qa_state["overall"] = "PASS"
        qa_state["regeneration_targets"] = []
        qa_state["nonblocking_targets"] = sorted(kalan)
        qa_state["social_nonblocking_fallback"] = True
        qa_state, caption_state, threads_state = _qa_sosyal_karantinayi_uygula(
            qa_state, sosyal_retler, caption_state, threads_state,
        )
        karantina_hedefleri = {
            target for asset, target in (("caption", "CAPTION_FAIL"), ("threads", "THREADS_FAIL"))
            if sosyal_retler[asset]
        }
        if karantina_hedefleri:
            qa_state["quarantined_targets"] = sorted(karantina_hedefleri)
            qa_state["regeneration_targets"] = sorted(karantina_hedefleri)
            uyari_hedefleri = kalan - karantina_hedefleri
            if uyari_hedefleri:
                qa_state["nonblocking_targets"] = sorted(uyari_hedefleri)
            else:
                qa_state.pop("nonblocking_targets", None)
                qa_state.pop("social_nonblocking_fallback", None)
        reels_state, qa_state = _kapak_qa_durumunu_uygula(reels_state, qa_state)
        _emit_qa_stage(log, qa_rounds, qa_state, True)
        duo_script = diagnostic(attach_tts_history, duo_script, baglam.get("tts_measurements")) or duo_script
        return reels_state, model_reels, duo_plan, duo_script, ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi, caption_state, threads_state, qa_state, qa_rounds, model_caption, model_threads, True

    qa_state, caption_state, threads_state = _qa_sosyal_karantinayi_uygula(
        qa_state, sosyal_retler, caption_state, threads_state,
    )
    reels_state, qa_state = _kapak_qa_durumunu_uygula(reels_state, qa_state)
    _emit_qa_stage(log, qa_rounds, qa_state, False)
    duo_script = diagnostic(attach_tts_history, duo_script, baglam.get("tts_measurements")) or duo_script
    return reels_state, model_reels, duo_plan, duo_script, ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi, caption_state, threads_state, qa_state, qa_rounds, model_caption, model_threads, False


# --- Halka açık girişler ------------------------------------------------------------

def pipeline_calistir(router, video_bytes, mime_type, temp_input_video, video_analiz_notlari, metin_uretim_notlari, sure_saniye, icerik_tonu, secilen_ses_ingilizce, log_ekle, ilerlemeyi_guncelle=None, dikey_kompozisyon=False, gemini_dosya_yolu=None):
    """Video üretim hattı.

    `temp_input_video` HER ZAMAN orijinal yüksek kaliteli dosyadır: render ve
    kapak karesi ondan üretilir. `video_bytes` yalnızca Gemini (Forensic)
    analizine giden baytlardır; ayrı bir analiz kopyasından gelebilir.
    `dikey_kompozisyon=True` ise 9:16 kompozisyon render sırasında orijinal
    kareye filtre olarak uygulanır (bkz. core.dikey) — ara dosya üretilmez.
    `gemini_dosya_yolu`, `video_bytes`'ın diskteki karşılığıdır: baytlar satır
    içi tavana sığmazsa Gemini Files API'ye bu dosya yüklenir (gönderim yine
    aynı GenerateContent analiz akışıdır).
    """
    pipeline_started = diagnostic(time.perf_counter)
    sure_saniye = _resolve_video_duration_strict(sure_saniye, temp_input_video)
    if sure_saniye is None:
        state = {"duration_error": "video_duration_unavailable"}
        _stage(log_ekle, "forensic", "failed", "Video süresi okunamadı",
               meta={"outcome": "video_duration_unavailable"})
        _stage(log_ekle, "qa", "skipped", "Video süresi okunamadığı için atlandı",
               meta={"call_status": "skipped", "outcome": "not_run", "reason": "video_duration_unavailable"})
        log_ekle("❌ Video süresi güvenilir biçimde okunamadı; pipeline güvenli şekilde durduruldu.")
        return _payload(
            {}, {}, {}, False, "", secilen_ses_ingilizce if isinstance(secilen_ses_ingilizce, str) else "Autonoe",
            "hata", None, "hata", "Bilinmiyor", 0, "", temp_input_video, {}, {}, {}, {},
            {"overall": "FAIL", "qa_skipped": True, "regeneration_targets": ["DURATION_FAIL"], "reason": "video_duration_unavailable"},
            False, state, pipeline_started=pipeline_started, router=router,
        )

    state = {'content_tone': str(icerik_tonu or 'dengeli').strip().lower()}
    log_ekle(f"🎯 İçerik türü runtime kilidi aktif: {state['content_tone']}")
    # Kullanıcının notu TEK kanonik metne indirgenir ve her aşamaya aynı değer
    # gider (eski worker öneki temizlenir); Forensic'ten Final QA'ya kadar.
    kullanici_notu = kullanici_notu_temizle(video_analiz_notlari) or kullanici_notu_temizle(metin_uretim_notlari)
    state['kullanici_notu'] = kullanici_notu
    _ilerleme(ilerlemeyi_guncelle, 1); log_ekle('🎥 Video analiz ediliyor (Forensic)...')
    _stage(log_ekle, "forensic", "running")
    video_state, _ = _forensic_analiz_calistir(router, video_bytes, mime_type, kullanici_notu, sure_saniye, log_ekle, dosya_yolu=gemini_dosya_yolu); state['video_state'] = video_state
    _stage(log_ekle, "forensic", "done")
    _ilerleme(ilerlemeyi_guncelle, 2); log_ekle('🔎 Gerçekler doğrulanıyor (Research / Fact Lock)...')
    _stage(log_ekle, "research", "running")
    fact_state, model_research = _research_calistir(router, video_state, log_ekle, kullanici_notu=kullanici_notu); state['fact_state'] = fact_state
    _stage(log_ekle, "research", "warning" if model_research == "forensic-fallback" else "done",
           "Fallback: yalnız gözlenen gerçekler" if model_research == "forensic-fallback" else "",
           meta={"outcome": "forensic_fallback" if model_research == "forensic-fallback" else "completed"})
    # Anlatı ekseni deterministik ölçülür (modele sorulmaz): doğrulanmış dış
    # kanıt yoksa hikâye videoda görülen olaydan kurulur, teknik açıklama
    # uydurulmaz. Editorial/Detective/Hook/Writer/Critic/QA aynı kilidi görür.
    _eksen = bilgi_yogunlugunu_olc(video_state, fact_state)
    state['anlati_ekseni'] = _eksen
    log_ekle(f"🧭 Anlatı ekseni: {_eksen['eksen']} ({_eksen['eksen_etiketi']}) — {_eksen['gerekce']}")
    _ilerleme(ilerlemeyi_guncelle, 3); log_ekle('🧠 Hikâye seçiliyor (Editorial Brain)...')
    _stage(log_ekle, "editorial", "running")
    editorial_state, _ = _editorial_calistir(router, video_state, fact_state, kullanici_notu, log_ekle, icerik_tonu)
    _stage(log_ekle, "editorial", "done")
    # Video için mod tahmini yapılmaz; Writer adayları iki formatta üretilir.
    _ilerleme(ilerlemeyi_guncelle, 4); log_ekle('🎙️ DUO ve SOLO adayları hazırlanıyor...')
    legacy_voice = secilen_ses_ingilizce if isinstance(secilen_ses_ingilizce, str) and secilen_ses_ingilizce.strip() else 'Autonoe'
    reels_state, model_reels, duo_plan, duo_script, ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi, caption_state, threads_state, qa_state, qa_rounds, model_caption, model_threads, qa_pass = _qa_regeneration_loop(
        router, video_state, fact_state, editorial_state, {}, {}, {}, {}, {}, sure_saniye, icerik_tonu, legacy_voice, log_ekle, production_notes=kullanici_notu,
        dual_format_selection=True,
    )
    if isinstance(duo_script, dict) and isinstance(duo_script.get("selection"), dict):
        secim = duo_script["selection"]
        editorial_state = dict(_object_state_or_empty(editorial_state))
        editorial_state["anlatim_modu_karari"] = {
            "mode": (duo_plan or {}).get("mode"), "source": "candidate_selection",
            "reason": (secim.get("decision") or {}).get("reason", ""),
            "status": secim.get("status"),
        }
    state['editorial_state'] = editorial_state; state['anlatim_modu_karari'] = _mod_karari_al(editorial_state)
    state['reels_state'] = reels_state; state['duo_plan'] = duo_plan; state['duo_script'] = duo_script; state['ses_modu'] = ses_modu; state['qa_regeneration_rounds'] = qa_rounds; state['qa_pass'] = qa_pass
    if ses_basarili and ses_dosyasi and os.path.exists(ses_dosyasi):
        stable_tts = gecici_dosya_yolu('pipeline_tts_stable', 'wav')
        try:
            shutil.copy2(ses_dosyasi, stable_tts)
            ses_dosyasi = stable_tts
            state['ses_dosyasi_son'] = ses_dosyasi
            log_ekle('🔒 TTS dosyası pipeline sonuna kadar korunmak üzere sabitlendi.')
        except Exception as exc:
            log_ekle(f'⚠️ TTS sabitleme başarısız; mevcut dosya kullanılmaya devam edilecek: {str(exc)[:150]}')

    _ilerleme(ilerlemeyi_guncelle, 5); state['caption_state'] = caption_state
    _ilerleme(ilerlemeyi_guncelle, 6); state['threads_state'] = threads_state
    _ilerleme(ilerlemeyi_guncelle, 7); state['qa_state_final'] = qa_state
    if not qa_pass:
        _ilerleme(ilerlemeyi_guncelle, 8); log_ekle('❌ QA PASS alınamadı; TTS/render aşaması güvenli biçimde durduruldu.')
        return _payload(reels_state, caption_state, threads_state, False, '', legacy_voice,
                        model_reels, kullanilan_ses_modeli, model_threads, ses_modu, qa_rounds,
                        '', temp_input_video, fact_state, editorial_state, duo_plan, duo_script,
                        qa_state, False, state, pipeline_started=pipeline_started, router=router)

    if not ses_basarili or not ses_dosyasi or not os.path.exists(ses_dosyasi):
        # qa_pass=True kalmış olsa bile (ör. sosyal-kalan non-blocking yolu)
        # TTS olmadan render başlatılmaz; hata FFmpeg'e değil TTS aşamasına
        # bağlanarak raporlanır.
        log_ekle('❌ Pipeline tamamlanamadı: TTS aşaması doğrulanmış bir ses dosyası üretmedi (FFmpeg hatası değil).')
        return _payload(reels_state, caption_state, threads_state, False, '', legacy_voice,
                        model_reels, kullanilan_ses_modeli, model_threads, ses_modu, qa_rounds,
                        '', temp_input_video, fact_state, editorial_state, duo_plan, duo_script,
                        qa_state, qa_pass, state, input_media={}, output_media={}, pipeline_started=pipeline_started, router=router)

    _ilerleme(ilerlemeyi_guncelle, 8); log_ekle(f'🎧 Hazır ses kullanılıyor ({ses_modu} → {_ses_modu_sesi(ses_modu)}).')
    _ilerleme(ilerlemeyi_guncelle, 9); log_ekle('🎬 Videoya AI sesi ekleniyor (FFmpeg)...')
    output = gecici_dosya_yolu('output', 'mp4')
    # Dikey kompozisyon bir FİLTRE olarak orijinal kareye uygulanır (ara video yok).
    _stage(log_ekle, "vertical", "running" if dikey_kompozisyon else "skipped")
    dikey_filtre = dikey_filtresi() if dikey_kompozisyon else None
    if dikey_kompozisyon:
        _stage(log_ekle, "vertical", "done" if dikey_filtre else "warning")
    if dikey_filtre:
        log_ekle(f"📐 Dikey kompozisyon ({HEDEF_W}x{HEDEF_H}, blurlu arka plan) orijinal videodan render sırasında uygulanacak.")
    kapak, kapak_klasoru = None, None
    kapak_durumu = qa_state.get("cover_asset_status") if isinstance(qa_state, dict) else None
    kapak_durumu = kapak_durumu if isinstance(kapak_durumu, dict) else {}
    kapak_secimi = _object_state_or_empty(reels_state).get("kapak_secim")
    kapak_dogrulanmadi = kapak_durumu.get("status") == "UNVERIFIED" or (isinstance(kapak_secimi, dict) and kapak_secimi.get("status") == "UNVERIFIED")
    if KAPAK_AKTIF and kapak_dogrulanmadi:
        log_ekle("⚠️ Kapak başlığı doğrulanmadı; kare çıkarımı ve kapak sekansı atlandı, video kapaksız devam ediyor.")
    if KAPAK_AKTIF and not kapak_dogrulanmadi:
        _stage(log_ekle, "cover", "running")
        kapak_klasoru = tempfile.mkdtemp(prefix='kapak_')
        try:
            kapak = _run_timed(
                log_ekle, "Kapak sekansı (başlık + kare + görsel)",
                lambda: kapak_hazirla(router, temp_input_video, sure_saniye, reels_state, video_state, fact_state, editorial_state, kullanici_notu, log_ekle, kapak_klasoru, kare_filtre=dikey_filtre),
            )
        except Exception as exc:
            log_ekle(f"⚠️ Kapak sekansı hazırlanamadı; kapaksız devam ediliyor: {type(exc).__name__}: {str(exc)[:160]}")
    if kapak and dikey_filtre and (int(kapak.get("genislik") or 0), int(kapak.get("yukseklik") or 0)) != (HEDEF_W, HEDEF_H):
        # Kapak karesi kompozisyonsuz çıkmışsa kapaklı render videoyu 9:16'ya
        # sıkıştırırdı; kapaksız render kompozisyonu bozmaz.
        log_ekle(f"⚠️ Kapak karesi {kapak.get('genislik')}x{kapak.get('yukseklik')}; dikey kompozisyonla uyuşmuyor, kapaksız render edilecek.")
        kapak = None
    cover_skip_detail = "Kapak başlığı doğrulanmadı; atlandı" if kapak_dogrulanmadi else "Devre dışı"
    _stage(log_ekle, "cover", ("done" if kapak else "warning") if KAPAK_AKTIF and not kapak_dogrulanmadi else "skipped",
           "" if kapak else ("Kapaksız devam" if KAPAK_AKTIF and not kapak_dogrulanmadi else cover_skip_detail))
    # Altyazı: nihai WAV'dan ölçülen zamanlarla; hazırlanamazsa (libass yok, zamanlama
    # güvenilmez, hata) altyazısız devam edilir. Geçici .ass klasörü render hatasında
    # veya beklenmeyen istisnada da olsa finally ile temizlenir.
    altyazi, altyazi_klasoru = None, None
    try:
        if ALTYAZI_AKTIF:
            _stage(log_ekle, "subtitles", "running")
            altyazi_klasoru = tempfile.mkdtemp(prefix='altyazi_')
            try:
                if dikey_filtre:
                    boyut = (HEDEF_W, HEDEF_H)
                elif kapak:
                    boyut = (int(kapak['genislik']), int(kapak['yukseklik']))
                else:
                    boyut = gorunen_boyut(temp_input_video)
                if boyut:
                    altyazi = _run_timed(
                        log_ekle, "Altyazı zamanlama + ASS",
                        lambda: altyazi_hazirla((duo_script or {}).get('segments') or [], ses_dosyasi, boyut[0], boyut[1], log_ekle, altyazi_klasoru, duo=(ses_modu == 'DUO'), baslangic=(kapak_yazi_bitis_saniyesi() if kapak else 0.0)),
                    )
                else:
                    log_ekle('⚠️ Altyazı atlandı: görüntü boyutu okunamadı.')
            except Exception as exc:
                log_ekle(f"⚠️ Altyazı hazırlanamadı; altyazısız devam ediliyor: {type(exc).__name__}: {str(exc)[:160]}")
        altyazi_filtre = altyazi_filtresi(altyazi) if altyazi else None
        _stage(log_ekle, "subtitles", ("done" if altyazi_filtre else "warning") if ALTYAZI_AKTIF else "skipped",
               "Altyazısız devam" if not altyazi_filtre else "")
        _stage(log_ekle, "render", "running")
        fallback_attempted = False
        render_ok = ses_basarili and _run_timed(
            log_ekle, "FFmpeg video + TTS render" + (" (kapaklı)" if kapak else "") + (" (altyazılı)" if altyazi_filtre else ""),
            lambda: video_ve_sesi_birlestir(temp_input_video, ses_dosyasi, output, log_ekle, kapak=kapak, dikey_filtre=dikey_filtre, altyazi_filtre=altyazi_filtre),
        )
        _stage(log_ekle, "render", "done" if render_ok else "failed")
        if not render_ok and altyazi_filtre:
            _stage(log_ekle, "subtitles", "warning", "Yedek render altyazısız")
            fallback_attempted = True
            _stage(log_ekle, "fallback", "running", "Altyazısız", meta={"fallback_kind": "no_subtitles"})
            log_ekle("⚠️ Altyazılı render başarısız; altyazısız render deneniyor.")
            altyazi_filtre = None
            render_ok = _run_timed(
                log_ekle, "FFmpeg video + TTS render (altyazısız yedek)",
                lambda: video_ve_sesi_birlestir(temp_input_video, ses_dosyasi, output, log_ekle, kapak=kapak, dikey_filtre=dikey_filtre),
            )
            _stage(log_ekle, "fallback", "done" if render_ok else "failed", "Altyazısız", meta={"fallback_kind": "no_subtitles"})
        if not render_ok and kapak:
            _stage(log_ekle, "cover", "warning", "Yedek render kapaksız")
            fallback_attempted = True
            _stage(log_ekle, "fallback", "running", "Kapaksız", meta={"fallback_kind": "no_cover"})
            log_ekle("⚠️ Kapaklı render başarısız; kapaksız render deneniyor.")
            kapak = None
            render_ok = _run_timed(
                log_ekle, "FFmpeg video + TTS render (kapaksız yedek)",
                lambda: video_ve_sesi_birlestir(temp_input_video, ses_dosyasi, output, log_ekle, dikey_filtre=dikey_filtre),
            )
            _stage(log_ekle, "fallback", "done" if render_ok else "failed", "Kapaksız", meta={"fallback_kind": "no_cover"})
    finally:
        if altyazi_klasoru:
            shutil.rmtree(altyazi_klasoru, ignore_errors=True)
    if kapak_klasoru:
        shutil.rmtree(kapak_klasoru, ignore_errors=True)
    final = output if render_ok and os.path.exists(output) else ''
    if render_ok and not final:
        _stage(log_ekle, "fallback" if fallback_attempted else "render", "failed", "Çıktı dosyası bulunamadı")
    _stage(log_ekle, "media", "running" if final else "skipped")
    input_media = medya_raporu(temp_input_video, 'INPUT FINAL', log_ekle) if os.path.exists(temp_input_video) else {}
    output_media = medya_raporu(final, 'OUTPUT FINAL', log_ekle) if final else {}
    if final:
        _stage(log_ekle, "media", "done" if output_media else "warning", "" if output_media else "Medya bilgisi okunamadı")
        log_ekle('🏁 Pipeline tamamlandı.')
    else:
        log_ekle('❌ Pipeline tamamlanamadı: FFmpeg final video üretemedi.')
    sonuc = _payload(reels_state, caption_state, threads_state, ses_basarili, ses_dosyasi,
                     legacy_voice, model_reels, kullanilan_ses_modeli, model_threads, ses_modu,
                     qa_rounds, final, temp_input_video, fact_state, editorial_state, duo_plan,
                     duo_script, qa_state, qa_pass, state, input_media=input_media,
                     output_media=output_media, pipeline_started=pipeline_started, router=router)
    sonuc['kapak'] = {k: v for k, v in (kapak or {}).items() if k not in ('kapak_jpg', 'katman_png')}
    return sonuc


def metin_pipeline_calistir(router, metin, icerik_tonu, secilen_ses_ingilizce, log_ekle, ilerlemeyi_guncelle=None, sure_saniye=30):
    pipeline_started = diagnostic(time.perf_counter)
    metin = (metin or '').strip()
    if not metin:
        raise ValueError('Metin girdisi boş.')

    sure_saniye = _coerce_positive_float(sure_saniye)
    if sure_saniye is None:
        raise ValueError("Metin modu için geçerli bir sure_saniye gerekli (pozitif sayı).")

    state = {'content_tone': str(icerik_tonu or 'dengeli').strip().lower()}
    log_ekle(f"🎯 İçerik türü runtime kilidi aktif: {state['content_tone']}")
    video_state = {'video_identity': {'brand': 'UNKNOWN', 'exact_model': 'UNKNOWN', 'confidence': 'unknown', 'source': 'telegram_text'}, 'observed_facts': [metin], 'unknowns': [], 'possible_inference': [], 'viral_arastirma_ihtiyaclari': ['Metindeki araç/konu kimliğini ve güncel iddiaları doğrula.'], 'visual_opportunities': ['Metin tabanlı üretim; video görsel zaman çizelgesi yok.'], 'timeline': []}
    state['video_state'] = video_state
    _ilerleme(ilerlemeyi_guncelle, 1, '📝 Metin girdisi', total=8); log_ekle('📝 Metin girdisi işleniyor (video analizi atlanıyor)...')
    _stage(log_ekle, "text_input", "running")
    state['kullanici_notu'] = metin
    _stage(log_ekle, "text_input", "done")
    _ilerleme(ilerlemeyi_guncelle, 2, '🔎 Research / Fact Lock', total=8)
    _stage(log_ekle, "research", "running")
    fact_state, model_research = _research_calistir(router, video_state, log_ekle, kullanici_notu=metin); state['fact_state'] = fact_state
    _stage(log_ekle, "research", "warning" if model_research == "forensic-fallback" else "done",
           "Fallback: yalnız gözlenen gerçekler" if model_research == "forensic-fallback" else "",
           meta={"outcome": "forensic_fallback" if model_research == "forensic-fallback" else "completed"})
    _eksen = bilgi_yogunlugunu_olc(video_state, fact_state)
    state['anlati_ekseni'] = _eksen
    log_ekle(f"🧭 Anlatı ekseni: {_eksen['eksen']} ({_eksen['eksen_etiketi']}) — {_eksen['gerekce']}")
    _ilerleme(ilerlemeyi_guncelle, 3, '🧠 Editorial Brain', total=8)
    _stage(log_ekle, "editorial", "running")
    editorial_state, _ = _editorial_calistir(router, video_state, fact_state, metin, log_ekle, icerik_tonu)
    _stage(log_ekle, "editorial", "done")
    # Metin modda kullanıcı metni = üretim notu; açık ses modu talebi burada aranır.
    mod_future = _anlatim_modu_arka_planda(router, video_state, fact_state, editorial_state, sure_saniye, icerik_tonu, metin, log_ekle)
    _ilerleme(ilerlemeyi_guncelle, 4, '🎙️ Agentic Viral Üretim Döngüsü Başlatılıyor (4 Ajan)...', total=8); legacy_voice = secilen_ses_ingilizce if isinstance(secilen_ses_ingilizce, str) and secilen_ses_ingilizce.strip() else 'Autonoe'
    reels_state, model_reels, duo_plan, duo_script, ses_basarili, kullanilan_ses_modeli, ses_modu, ses_dosyasi, caption_state, threads_state, qa_state, qa_rounds, model_caption, model_threads, qa_pass = _qa_regeneration_loop(
        router, video_state, fact_state, editorial_state, {}, {}, {}, {}, {}, sure_saniye, icerik_tonu, legacy_voice, log_ekle, production_notes=metin, ses_modu_notlari='',
        editorial_hazirlayici=mod_future.result,
    )
    editorial_state = mod_future.result()
    state['editorial_state'] = editorial_state; state['anlatim_modu_karari'] = _mod_karari_al(editorial_state)
    state['reels_state'] = reels_state; state['duo_plan'] = duo_plan; state['duo_script'] = duo_script; state['ses_modu'] = ses_modu; state['qa_regeneration_rounds'] = qa_rounds; state['qa_pass'] = qa_pass
    # These are the canonical states already shown to Final QA; do not rerun a
    # truncating normalizer after approval just to populate diagnostic state.
    state['caption_state'] = caption_state
    state['threads_state'] = threads_state
    state['qa_state_final'] = qa_state
    _ilerleme(ilerlemeyi_guncelle, 5, '📝 Caption + hashtag', total=8); _ilerleme(ilerlemeyi_guncelle, 6, '🧵 Threads', total=8); _ilerleme(ilerlemeyi_guncelle, 7, '🔍 QA', total=8)
    _ilerleme(ilerlemeyi_guncelle, 8, '🎧 Ses üretiliyor...', total=8)
    if not qa_pass:
        log_ekle('❌ QA PASS alınamadı; text-only ses gönderimi durduruldu.')
        ses_basarili = False; ses_dosyasi = ''
    elif ses_basarili:
        log_ekle(f'🎧 Hazır ses kullanılıyor ({ses_modu} → {_ses_modu_sesi(ses_modu)}); tekrar TTS üretilmiyor.')
    else:
        log_ekle('❌ Güvenli TTS üretilemedi.')
    log_ekle('🏁 Metin üretimi tamamlandı; video render atlandı.')
    return _payload(reels_state, caption_state, threads_state, ses_basarili, ses_dosyasi,
                    legacy_voice, model_reels, kullanilan_ses_modeli, model_threads, ses_modu,
                    qa_rounds, '', '', fact_state, editorial_state, duo_plan, duo_script,
                    qa_state, qa_pass, state, mode='text', pipeline_started=pipeline_started, router=router)

"""Agentic 4 Ajanlı Viral Üretim Döngüsü.

Sıra: Detective → Hook Generator → Script Writer (zorunlu) → Critic → TTS → Metadata.
Detective / Hook / Metadata isteğe bağlıdır: API'si geçici olarak tamamen düşerse
güvenli varsayılanla devam edilir. Script Writer zorunludur; Critic ise kalite
kapısıdır ve geçerli onay vermeden senaryo TTS/render aşamasına geçmez.

Bu modül `core.pipeline`'ı İTHAL ETMEZ (pipeline bu modülden agentic_icerik_uretimi
ve ortak yardımcılarını alır); import döngüsü oluşmaz.
"""
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from contextlib import contextmanager

import core.config as _cfg
from core.config import KELIME_HIZI_ORANI, SES_HIZ_CARPANI
from core.sozlesme import SES_SURE_MAX_ORAN, SES_SURE_MIN_ORAN
from core.schemas import (
    DETECTIVE_SCHEMA, HOOK_GEN_SCHEMA, SCRIPT_WRITER_SCHEMA,
    CRITIC_SCHEMA, CRITIC_SCALAR_SCHEMA, METADATA_GEN_SCHEMA,
)
from core.schema_validation import StructuredOutputValidationError, validate_structured_output
from core.prompts import (
    durumu_metne_donustur, girdi_birlestir, metadata_promptunu_olustur,
    kullanici_notu_icerik, kullanici_notu_kurallari, kullanici_notu_temizle,
)
from core.media import (
    _ses_suresini_al, gecici_ses_yolu, temp_dosya_temizle,
)
from core.cover_titles import (
    ALTERNATIF_SAYISI as KAPAK_ALTERNATIF_SAYISI,
    kapak_basliklarini_normalize_et,
    kapak_basliklarini_metne_dok,
)
from core.config import KAPAK_MODELLERI
from core.anlati_ekseni import anlati_ekseni_talimati, gozlem_ayrim_bloku
from core.fiyat_kilidi import fiyat_talimati
from core.duo_audio import duo_ses_uret
from core.gemini_observation import observe_agent
from core.production_metrics import diagnostic, diagnostic_context, tts_invocation, tts_measurement, tts_result, wav_duration
from core.tts_delivery import (
    dusunce_bloklarini_birlestir, replik_tts_hazirla,
    script_metnini_konusmaya_cek, segment_konusma, teslimat_blogu,
)
from core.otv_kilidi import (
    kapaklari_otv_kilidine_cek,
    metni_otv_kilidine_cek,
    senaryoyu_otv_kilidine_cek,
    sosyal_metni_otv_kilidine_cek,
    vergi_kilidi_talimati,
)


def _ajan_gozlemi(router, log, agent, call_kind, outcome, **extra):
    """Agent outcome observation. Does not call a model or change a decision."""
    try:
        observe_agent(router, log, agent, call_kind, outcome, **extra)
    except Exception:
        return


def _stage(log, name, status, detail="", meta=None):
    """Optional best-effort UI observation, never part of production decisions."""
    callback = diagnostic(getattr, log, "stage", None)
    if callable(callback):
        if meta is not None and diagnostic(getattr, callback, "accepts_meta", False):
            diagnostic(callback, name, status, detail, meta=meta)
        else:
            diagnostic(callback, name, status, detail)


def _selection_duo_candidate_diagnostics(selection):
    """Build script-free DUO candidate diagnostics from dual-format selection."""
    if not isinstance(selection, dict):
        return []
    raw_candidates = selection.get("candidates")
    if not isinstance(raw_candidates, list):
        return []
    selected = selection.get("selected") if isinstance(selection.get("selected"), dict) else {}
    winner_id = selection.get("winner_id") or selected.get("id")
    selection_status = str(selection.get("status") or "")
    diagnostics = []
    for item in raw_candidates:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "")
        fmt = str(item.get("format") or item.get("mode") or "").strip().upper()
        if fmt != "DUO" and not cid.upper().startswith("DUO-"):
            continue
        rejection = str(item.get("rejection_reason") or "")
        writer_result = item.get("writer_result")
        if not writer_result:
            if rejection == "writer_unverified":
                err = str(item.get("error_type") or "")
                writer_result = "schema_error" if ("Schema" in err or "Validation" in err) else "api_error"
            else:
                writer_result = "received"
        critic = item.get("critic") if isinstance(item.get("critic"), dict) else None
        critic_status = str((critic or {}).get("status") or "").strip().lower()
        critic_attempts = item.get("critic_attempts")
        if not isinstance(critic_attempts, int):
            critic_attempts = 1 if (critic is not None or rejection == "critic_unverified") else 0
        critic_called = bool(critic is not None or critic_attempts > 0 or rejection == "critic_unverified")
        critic_evaluated = critic_called and critic_status in {"approved", "rejected"}
        critic_not_called_reason = "" if critic_called else (rejection or "not_called")
        if cid and cid == winner_id and selection_status in {"approved", "fallback_selected"}:
            decision = "accepted"
        elif item.get("approved"):
            decision = "approved_not_selected"
        else:
            decision = "rejected"
        entry = {
            "candidate_number": len(diagnostics) + 1,
            "candidate_id": cid or f"DUO-{len(diagnostics) + 1}",
            "round": item.get("round"),
            "mode": item.get("mode") or "DUO",
            "writer_model": item.get("writer_model"),
            "writer_result": writer_result,
            "writer_error_type": item.get("error_type") if writer_result != "received" else None,
            "word_count": item.get("word_count"),
            "rhythm_check": dict(item["rhythm_check"]) if isinstance(item.get("rhythm_check"), dict) else None,
            "critic_called": critic_called,
            "critic_attempted": critic_attempts,
            "critic_api_calls": critic_attempts,
            "critic_evaluated": critic_evaluated,
            "critic_unverified": critic_called and not critic_evaluated,
            "critic_retry_called": bool(item.get("critic_retry_called") or critic_attempts > 1),
            "critic_skipped_attempts": int(item.get("critic_skipped_attempts") or 0),
            "critic_not_called_reason": critic_not_called_reason,
            "decision": decision,
            "rejection_reason": rejection,
            "rejection_category": item.get("rejection_category"),
        }
        if selection_status == "fallback_selected" and decision == "accepted":
            entry["selected_via"] = "fallback_recovery"
        if critic is not None:
            entry["critic"] = {k: v for k, v in critic.items() if k != "script"}
        elif critic_called:
            entry["critic"] = {
                "status": "unverified",
                "reason": item.get("critic_error_reason") or "critic_unverified",
            }
        if item.get("critic_first_error"):
            entry["critic_first_error"] = item.get("critic_first_error")
        if isinstance(item.get("round_one_assessment"), dict):
            entry["round_one_assessment"] = dict(item["round_one_assessment"])
        if isinstance(item.get("recovery_assessment"), dict):
            entry["recovery_assessment"] = dict(item["recovery_assessment"])
        diagnostics.append(entry)
    return diagnostics


def _selection_duo_bundle(selection_summary, secim, tts_attempts):
    diag = _selection_duo_candidate_diagnostics(selection_summary)
    secim_metrics = secim.get("metrics") if isinstance(secim.get("metrics"), dict) else {}
    duo_wc = (secim_metrics.get("writer_calls") or {}).get("DUO")
    wc = int(duo_wc) if isinstance(duo_wc, int) and duo_wc > 0 else (len(diag) if diag else None)
    return diag, {
        "writer_calls": wc,
        "candidate_budget": 6 if diag else None,
        "candidate_count": len(diag) if diag else None,
        "tts_attempts": tts_attempts,
    }


def _metni_kilide_cek(metin, fact_state):
    kilit = (fact_state or {}).get("vergi_kilidi") if isinstance(fact_state, dict) else None
    if not isinstance(kilit, dict):
        return str(metin or "")
    return metni_otv_kilidine_cek(metin, kilit, "")

# --- TTS / kelime güvenli limitleri -----------------------------------------
VOICE_REGEN_MAX = 2
# DUO Writer aday bütçesi: TEK üretim işinde yazılan senaryo adayı sayısı.
# Dış TTS/kelime döngüsü bu bütçeyi SIFIRLAMAZ (Ocak 2026 bulgusu).
DUO_MAKS_ADAY = 3
CRITIC_ONAY_ESIGI = 7
CRITIC_BOYUT_ONAY_ESIGI = 6
CRITIC_BOYUT_ETIKETLERI = {
    "hook": "Hook",
    "curiosity_arc": "Curiosity arc",
    "dialogue_reciprocity": "Dialogue reciprocity",
    "rhythm": "Rhythm",
    "payoff": "Payoff",
}
# Sözleşme bandı (tek doğruluk kaynağı: core/sozlesme.py).
VOICE_DURATION_MIN_RATIO = SES_SURE_MIN_ORAN
VOICE_DURATION_MAX_RATIO = SES_SURE_MAX_ORAN
# Kelime aralığı dışındaki senaryo yalnızca sapma bu oranın ÜZERİNDEYSE yeniden
# yazdırılır (hedefe göre). Küçük sapmayı FFmpeg senkron katmanı (0.5x-1.5x video
# hızı) zaten kapatıyor; tam Script+Critic turu API yoğunluğunda pahalıdır.
VOICE_WORD_TOLERANCE_RATIO = 0.20

# --- Cümle-tabanlı uzunluk bütçesi (Eylül 2026, 2. tur) ----------------------
# Flash serisi TOPLAM kelime sayısını tutturamaz (355 hedef → 155/150/160
# üretti) ama liste elemanı / cümle SAYABİLİR. Hedef kelime, ortalama Türkçe
# cümle uzunluğuna bölünüp "TAM N cümle yaz" olarak verilir; kod tarafındaki
# deterministik kelime kontrolü nihai ölçü olmaya devam eder.
CUMLE_KELIME_ORTALAMA = 11
CUMLE_KELIME_MIN = 9
CUMLE_KELIME_MAX = 13


def _duo_cumle_hedefi(hedef_kelime):
    """Kelime hedefi → "TAM N cümle" hedefi (TEK kaynak: segment bütçesi ve
    ritim geri bildirimi aynı sayıyı kullanmalı; iki ayrı formül iki ayrı
    talimat üretiyordu)."""
    try:
        hedef = int(hedef_kelime or 0)
    except (TypeError, ValueError):
        hedef = 0
    if hedef <= 0:
        hedef = 60
    return max(4, round(hedef / CUMLE_KELIME_ORTALAMA))


def _duo_tek_cumle_blok_siniri(blok_sayisi):
    """Kaç blok tek cümlelik OLABİLİR (blok sayısının yarısı).

    Ritim kapısının aritmetiğiyle aynı dili konuşur: kapı, anlamlı blokların
    %80'i tek cümleyse mekanik sayar. Writer'a "tek cümlelik bloklar blok
    sayısının yarısını geçmesin" denildiğinde en kötü durumda tek-cümle oranı
    %50'de kalır; yani hedef, kapıyı zorlamak için değil, doğal konuşmanın
    gerçek dağılımını (bir düşünce çoğu zaman 2-3 cümle sürer) garanti etmek
    için konur. Aynı konuşmacının sırası SERBEST bırakılır.
    """
    try:
        blok = int(blok_sayisi or 0)
    except (TypeError, ValueError):
        blok = 0
    return max(0, blok // 2)


def _safe_result_summary(value):
    """Log model çıktısının içeriğini değil yalnızca güvenli yapısal özetini."""
    state = value[0] if isinstance(value, tuple) and value else value
    if isinstance(state, dict):
        keys = sorted(str(k) for k in state.keys())
        try:
            json_chars = len(json.dumps(state, ensure_ascii=False, default=str))
        except Exception:
            json_chars = 0
        list_items = sum(len(v) for v in state.values() if isinstance(v, list))
        text_chars = sum(len(v) for v in state.values() if isinstance(v, str))
        detail = (
            f"dict keys={keys[:16]}" + (f" (+{len(keys)-16})" if len(keys) > 16 else "")
            + f" | json_chars={json_chars} text_chars={text_chars} list_items={list_items}"
        )
    elif isinstance(state, list):
        detail = f"list items={len(state)}"
    elif isinstance(state, str):
        detail = f"text chars={len(state)}"
    else:
        detail = type(state).__name__
    model = value[1] if isinstance(value, tuple) and len(value) > 1 else None
    return detail + (f" | model={model}" if model else "")


def _run_timed(log, label, callback):
    """Actions loguna başlangıç/bitiş/hata süresi yazan ortak ölçüm katmanı."""
    observed = (
        "writer" if "Script Writer Ajan" in label else
        "critic" if "Critic Ajan" in label else None
    )
    if observed:
        _stage(log, observed, "running", "Model çağrısı", meta={"call_status": "running"})
    started = time.perf_counter()
    log(f"⏱️ START | {label}")
    try:
        result = callback()
    except Exception as exc:
        if observed:
            _stage(log, observed, "failed", "Model çağrısı başarısız",
                   meta={"call_status": "failed", "error_type": type(exc).__name__})
        elapsed = time.perf_counter() - started
        log(f"⏱️ FAIL  | {label} | {elapsed:.2f}s ({elapsed/60:.2f} dk) | {type(exc).__name__}: {str(exc)[:180]}")
        raise
    elapsed = time.perf_counter() - started
    if observed:
        _stage(log, observed, "done", "Çağrı tamamlandı; kalite kararı ayrı",
               meta={"call_status": "completed"})
    log(f"⏱️ END   | {label} | {elapsed:.2f}s ({elapsed/60:.2f} dk) | {_safe_result_summary(result)}")
    return result


def _coerce_positive_float(value):
    try:
        v = float(value)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


# --- Router bağlam yardımcıları (pipeline tarafından da paylaşılır) ----------

@contextmanager
def _hizli_basarislik(router):
    """Güvenli varsayılanı olan adımlarda router'ın aşırı-yük beklemesini kapatır;
    bekleme bütçesi zorunlu adımlara (Script Writer, TTS, Forensic...) kalır."""
    ctx = getattr(router, "hizli_basarislik", None) or getattr(router, "hizli_basarisizlik", None)
    if callable(ctx):
        with ctx():
            yield
    else:
        yield


@contextmanager
def _istek_profili(router, profil):
    """Router destekliyorsa bloktaki isteklere zaman aşımı/bütçe profili uygular."""
    ctx = getattr(router, "istek_profili", None)
    if callable(ctx):
        with ctx(profil):
            yield
    else:
        yield


def _yakin_zamanda_asiri_yuk(router):
    fn = getattr(router, "yakin_zamanda_asiri_yuk_var_mi", None)
    try:
        return bool(fn()) if callable(fn) else False
    except Exception:
        return False


@contextmanager
def _istege_bagli_router_baglami(router):
    """İsteğe bağlı ajan istekleri için router bağlamı.

    KALİTE ÖNCELİKLİ (varsayılan): `istege_bagli` profili (kısa zaman aşımı +
    süre bütçesi) uygulanır ama aşırı-yük tekrar denemesi KAPATILMAZ; ajan
    yoğunlukta 15/30 sn bekleyip yeniden dener. Beklemeler router'da zorunlu
    adımlardan AYRI bir havuzdan düşer. `ISTEGE_BAGLI_HIZLI_BASARISIZLIK=1`
    ile eski hız-öncelikli davranış (tek tam tur, beklemesiz) açılabilir."""
    if getattr(_cfg, "ISTEGE_BAGLI_HIZLI_BASARISIZLIK", False):
        with _hizli_basarislik(router), _istek_profili(router, "istege_bagli"):
            yield
    else:
        with _istek_profili(router, "istege_bagli"):
            yield


def _asiri_yukte_atla_mi(router, atlanabilir=True):
    """Yakın zamandaki tam-tur aşırı yükte isteğe bağlı çağrı hiç yapılmasın mı?
    Varsayılan HAYIR (kalite): ajan her zaman denenir. Yalnız
    `ISTEGE_BAGLI_ASIRI_YUK_ATLA=1` operasyon anahtarıyla eski atlama açılır."""
    return bool(atlanabilir and getattr(_cfg, "ISTEGE_BAGLI_ASIRI_YUK_ATLA", False) and _yakin_zamanda_asiri_yuk(router))


def _istege_bagli_ajan(log, etiket, callback, varsayilan, router=None, atlanabilir=False):
    """Zenginleştirici ajan (Detective/Hook/Metadata) API'si geçici olarak
    tamamen düşerse tüm pipeline'ı öldürmek yerine güvenli varsayılanla devam eder.

    Varsayılan politika kalite önceliklidir: ajan her zaman denenir ve router'ın
    aşırı-yük tekrarlarından (ayrı bekleme havuzuyla) yararlanır. Asılı kalan
    istekler `istege_bagli` profilinin zaman aşımı/bütçesiyle sınırlıdır.
    atlanabilir=True: yalnız `ISTEGE_BAGLI_ASIRI_YUK_ATLA=1` iken, yakın zamanda
    tam-tur aşırı yük görüldüyse ajan denenmeden varsayılana düşer."""
    if _asiri_yukte_atla_mi(router, atlanabilir):
        log(f"⏭️ {etiket} atlandı: API yakın zamanda tam tur aşırı yük verdi; güvenli varsayılanla devam ediliyor.")
        return varsayilan, "atlandi"
    try:
        with _istege_bagli_router_baglami(router):
            state, model = callback()
    except Exception as exc:
        log(f"⚠️ {etiket} kullanılamadı; güvenli varsayılanla devam ediliyor: {type(exc).__name__}: {str(exc)[:160]}")
        return varsayilan, "hata"
    return _object_state_or_empty(state), model


def _object_state_or_empty(value):
    """dict / JSON-string state'leri güvenli dict'e indirger (pipeline da kullanır)."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value.strip())
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _kelime_sayisi(metin):
    return len(re.findall(r"\b[\wÇĞİÖŞÜçğıöşüÀ-ÿ]+(?:[-'][\wÇĞİÖŞÜçğıöşüÀ-ÿ]+)*\b", str(metin or ""), re.UNICODE))


def _senaryo_metni(script_state):
    """Senaryonun seslendirilecek tamamı: tüm segment metinleri + kapanış sorusu.

    ÖTV kilidi bir segmenti tamamen boşaltabilir (doğrulanmamış vergi cümlesi
    silinir); boş segmentler birleştirmeye alınmaz ki metin ve kelime ölçüsü
    çift boşluk taşımasın.
    """
    segments = [
        str(seg.get("text", "") or "").strip()
        for seg in ((script_state or {}).get("segments") or [])
        if isinstance(seg, dict)
    ]
    metin = " ".join(s for s in segments if s)
    soru = str((script_state or {}).get("yorum_tetikleyici_soru") or "").strip()
    return f"{metin} {soru}".strip()


_DUO_RHYTHM_TEXT_FOLD = str.maketrans("çğıöşüâîû", "cgiosuaiu")
_DUO_SHORT_REACTIONS = frozenset({
    "oha", "hah", "haha", "hmm", "hımm", "yok artık", "yok canım", "vay", "vay be",
    "hadi ya", "aynen", "evet", "hayır", "tamam", "cidden", "bir saniye", "dur",
    "şaka mı", "öyle mi", "of", "peki", "hı hı",
})
_DUO_REACTION_TAGS = ("tepki", "şaş", "sası", "onay", "gül", "alay", "merak", "heyecan")


# Cümle sonu. Düz bitiş `[.!?…]+(?=\s|$)` her zaman sayılır. Bitişik kapanış
# tırnağı/parantezi ise YALNIZ cümleyi gerçekten kapatıyorsa sayılır
# (`... "Bu bir kanıt değil."` → cümle sonu; `... "gerçekten mi?" diye sordu`
# içerideki alıntıdır, ayrı cümle değildir). Önceden kapanış tırnağı hiç
# tanınmıyordu: alıntıyla biten çok cümleli blok 1 cümle ölçülüyor, doğal metin
# "tek cümlelik salınım" gibi görünüyordu. Kapı EŞİKLERİ değişmedi; yalnız ölçüm
# yanlış pozitifi kapatıldı.
_DUO_CUMLE_SONU = re.compile(r"[.!?…]+(?=\s|$)")
_DUO_CUMLE_SONU_KAPANISLI = re.compile(r"[.!?…]+[\"'”’»)\]]+(?=\s+[A-ZÇĞİÖŞÜ]|\s*$)")


def _duo_cumle_sayisi(metin):
    """Basit deterministik cümle sayısı; TTS yönergeleri konuşma metni sayılmaz."""
    konusma, _ = replik_tts_hazirla(metin, "")
    if not konusma:
        return 0
    return max(
        1,
        len(_DUO_CUMLE_SONU.findall(konusma)) + len(_DUO_CUMLE_SONU_KAPANISLI.findall(konusma)),
    )


def _duo_etiket_tepki_mi(segment, word_count):
    """Seslendirme ETİKETİ kısa tepki diyorsa true.

    KÖK NEDEN (Ocak 2026): etiket eşleşmesi ALT-DİZGİ ile yapılıyordu ve
    `"gül"` → `"gul"` dönüşümü `"[vurgulu]"` etiketinin içinde geçiyordu. Bu
    yüzden `[vurgulu]` taşıyan her kısa replik "doğal kısa tepki" sayılıp ritim
    ölçümünden düşülüyordu: 10 bloklu, kusursuz kadın-erkek salınımlı mekanik
    bir metin `turn_count=0` ile ölçüsüz kalıyordu. Artık etiket TAM KELİME
    olarak eşlenir ("gul" ≠ "vurgulu").
    """
    if word_count > 4:
        return False
    tag = str(segment.get("tts_tag") or "").casefold().translate(_DUO_RHYTHM_TEXT_FOLD)
    return any(
        re.search(rf"(?<![0-9a-z]){re.escape(token.translate(_DUO_RHYTHM_TEXT_FOLD))}(?![0-9a-z])", tag)
        for token in _DUO_REACTION_TAGS
    )


def _duo_kisa_dogal_tepki_mi(segment):
    """Kısa, işlevsel backchannel'ları ritim kusuru sayacından çıkarır.

    Ölçüm GERÇEK konuşma metni üzerinden yapılır: `tts_tag` yalnız "bu kısa
    replik tepki mi" kararına yardım eder, replik metninin yerine geçmez.
    """
    text, _ = replik_tts_hazirla(segment.get("text"), "")
    word_count = _kelime_sayisi(text)
    if not text or word_count > 5:
        return False
    folded = re.sub(r"[^0-9a-zçğıöşü\s]", " ", text.casefold())
    folded = re.sub(r"\s+", " ", folded).strip().translate(_DUO_RHYTHM_TEXT_FOLD)
    if folded in {phrase.translate(_DUO_RHYTHM_TEXT_FOLD) for phrase in _DUO_SHORT_REACTIONS}:
        return True
    return _duo_etiket_tepki_mi(segment, word_count)


def _duo_ritim_kontrolu(script_state):
    """Mekanik, 1 cümlelik dönüşümlü replik dizisini yapısal olarak yakala.

    Tek bir kısa cevap veya birkaç doğal kısa tepkide FAIL üretmez. Aynı
    konuşmacının bitişik segmentleri önce tek düşünce bloğu sayılır; yalnızca
    yeterli sayıda anlamlı söz almanın neredeyse tamamı tek cümleliyse ve
    konuşmacılar sürekli kusursuz biçimde değişiyorsa kapıyı kapatır.
    """
    raw_segments = (script_state or {}).get("segments") if isinstance(script_state, dict) else []
    segments = [
        seg for seg in dusunce_bloklarini_birlestir(raw_segments)
        if str(seg.get("speaker") or "").strip().lower() in {"female", "male"}
    ]
    total_words = sum(_kelime_sayisi(seg.get("text")) for seg in segments)
    substantive = [seg for seg in segments if not _duo_kisa_dogal_tepki_mi(seg)]
    sentence_counts = [_duo_cumle_sayisi(seg.get("text")) for seg in substantive]
    turn_count = len(substantive)
    single_sentence_ratio = (
        sum(count == 1 for count in sentence_counts) / turn_count if turn_count else 0.0
    )
    alternations = sum(
        str(left.get("speaker") or "").casefold() != str(right.get("speaker") or "").casefold()
        for left, right in pairwise(substantive)
    )
    alternation_ratio = alternations / (turn_count - 1) if turn_count > 1 else 0.0

    # KISA METİN İSTİSNASI — "kısa konuşma" ile "mekanik 1 cümlelik paslaşma"
    # ayrımı. (Kök neden, Ocak 2026 Tesla üretimi: 4 bloklu aday, oranlar
    # %100/%100 olduğu halde yalnız `turn_count < 6` sağlandığı için geçti;
    # 6 ve 8 bloklu adaylar aynı oranlarla reddedildi. Yani eşik blok sayısının
    # altında kalan metinleri denetlemiyordu — kısa videoda mekaniklik ölçüsüz
    # kalıyordu.)
    #
    # İstisna KALDIRILMIYOR, daraltılıyor: kısa metin ancak cümleleri gerçekten
    # doğal kısa tepkilerden (backchannel) oluşuyorsa muaf tutulur. Anlamlı söz
    # almaların neredeyse hepsi tek cümle ise 4 bloklu metin de mekaniktir.
    short_video = total_words < 50
    tepki_kelime = sum(
        _kelime_sayisi(seg.get("text")) for seg in segments if seg not in substantive
    )
    reaction_word_share = (tepki_kelime / total_words) if total_words else 0.0
    # Muafiyet yalnız İKİ durumda: (a) çok az anlamlı söz alma var (<4 blok),
    # (b) metnin çoğu sözlük anlamlı kısa tepki. Bunun dışında kısa metin de
    # tek cümlelik %100 salınım gösteriyorsa mekaniktir. (Önceden `total_words
    # < 50` tek başına muafiyet veriyordu; Tesla'daki 4 bloklu aday bu yüzden
    # hiç denetlenmeden geçti.)
    #
    # ÖLÇÜLEMEDİ: anlamlı söz alma yoksa hiçbir oran hesaplanamaz. Bu durumu
    # `passed=True` diye sunmak (Ocak 2026: "tek-cümle oranı 0%" satırıyla
    # Critic'e geçiyordu) ölçülmemiş metni onaylanmış gibi gösterir. Ayrı
    # `not_measured` durumu ve nötr reason kullanılır; kapı onay vermez.
    not_measured = turn_count == 0
    short_exception = not not_measured and (turn_count < 4 or reaction_word_share >= 0.5)
    mechanical = (
        not not_measured
        and not short_exception
        and single_sentence_ratio >= 0.80
        and alternation_ratio >= 0.80
    )
    if not_measured:
        reason = "not_measured_no_substantive_turn"
    elif mechanical:
        reason = "mechanical_single_sentence_alternation"
    else:
        reason = ""
    return {
        # Kapı yalnız GERÇEKTEN ölçülmüş ve mekanik olmayan metne geçer verir.
        "passed": not mechanical and not not_measured,
        "reason": reason,
        "not_measured": not_measured,
        "turn_count": turn_count,
        "total_words": total_words,
        "single_sentence_ratio": round(single_sentence_ratio, 3),
        "alternation_ratio": round(alternation_ratio, 3),
        "sentence_counts": sentence_counts,
        "short_video_or_reaction_exception": short_exception,
        # Kısa metin istisnası sayesinde geçtiyse Critic'e "bu metin ritim
        # kapısından muaf, karşılıklılığı sen denetle" bilgisi verilir.
        "exception_reason": (
            "not_measured" if not_measured
            else "reaction_dominant" if reaction_word_share >= 0.5
            else "too_few_turns" if turn_count < 4
            else ""
        ),
        "short_video": short_video,
    }


def _duo_ritim_geri_bildirimi(result, hedef_kelime=0, tekrar_sayisi=0):
    """Ritim reddini YAPISAL, sayılabilir ve kesilse bile etkili bir talimata çevirir.

    KÖK NEDEN (Aralık 2026, son DUO üretimi): talimat yalnız "aynı düşünceyi tek
    konuşmacının tek segmentte tamamlamasını sağla" diyordu. Writer'ın elindeki
    TEK sayılabilir kısıt toplam cümle bütçesiydi (TAM N CÜMLE); kaç blok, kaç
    tek cümlelik blok, kaç cümle çok-cümleli blokta olacak bilgisi verilmiyordu.
    Bu yüzden üç aday da aynı yapıyı (N cümle → N tek cümlelik replik) üretti.

    İkinci kök neden: birikimli geri bildirim metni her maddeye eşit bütçe
    paylaştırıp karakterden kırpıyor; uzun tanı cümlesi talimatın KENDİSİNİ
    kesiyordu ("... Aynı düşünceyi tek konuşmacının tek se…"). Bu yüzden talimat
    ARTIK EN BAŞTA ve kısa; ölçüm/tanı sonra gelir. Ölçüm kesilse bile Writer
    ne yapacağını bilir.
    """
    turn_count = int(result.get("turn_count") or 0)
    ratios = result.get("sentence_counts") or []
    tek_cumle = sum(1 for sayi in ratios if int(sayi or 0) <= 1)
    oran = float(result.get("single_sentence_ratio") or 0)
    gecis = float(result.get("alternation_ratio") or 0)
    cumle_hedefi = _duo_cumle_hedefi(hedef_kelime)
    talimat = (
        "Deterministik DUO ritim kapısı bu metni mekanik buldu. RİTİM REVİZYONU — metni AYNI "
        "toplam cümle/kelime bütçesiyle yeniden yaz: tek cümlelik bloklar blok sayısının "
        "yarısını GEÇMESİN. Bir konuşmacı düşüncesini 2-3 cümleyle kesintisiz söylesin, diğeri "
        "ancak ondan sonra girsin; her cümleye yeni replik açma. Söz değiştiğinde gelen kişi "
        "önceki iddiaya gerekçeli karşılık versin. "
    )
    olcum = (
        f"Ölçüm: {turn_count} anlamlı blok, bunların {tek_cumle} tanesi tek cümle "
        f"(tek-cümle oranı {oran:.0%}), konuşma sırası değişim oranı {gecis:.0%}. "
    )
    hedef = ""
    if cumle_hedefi:
        # Sayılabilir hedef: toplam cümle bütçesi N ise tek cümlelik blokların
        # sayısı, blok sayısının yarısını aşmamalı. Blok sayısı/kim sırada
        # konuşacağı SERBEST; burada sabit bir diyalog sırası dayatılmaz.
        hedef = (
            f"Bu metin için cümle bütçesi yaklaşık {cumle_hedefi} cümle; bu bütçeyi "
            "cümle cümle paslaşmaya bölme, düşünce bloklarına dağıt. "
        )
    tekrar = ""
    if tekrar_sayisi:
        tekrar = (
            f"Bu yapı {tekrar_sayisi + 1}. adayda da aynı çıktı: önceki talimat "
            "uygulanmamış. Aynı N-cümle/N-replik dağılımını tekrar üretme. "
        )
    kapanis = (
        "Sabit tur/cümle şablonu kurma; doğal kısa tepkileri, kısa videoyu ve Fact Lock "
        "sınırını koru."
    )
    return talimat + olcum + hedef + tekrar + kapanis


def _scripti_tts_icin_hazirla(script_state, fact_state, log, mod):
    """Critic/ritim kapısı ile TTS'in gördüğü konuşma metnini aynılaştır."""
    prepared = script_metnini_konusmaya_cek(script_state)
    prepared = senaryoyu_otv_kilidine_cek(prepared, fact_state, log)
    if mod == "DUO" and isinstance(prepared, dict):
        prepared = dict(prepared)
        prepared["segments"] = dusunce_bloklarini_birlestir(prepared.get("segments") or [])
    return prepared


def _geri_bildirim_kirp(metin, sinir):
    """Tek gerekçeyi, sonu '…' ile işaretlenecek biçimde keser.

    Kesim KELİME sınırında yapılır: karakter sınırında kesmek talimatı
    "... tek konuşmacının tek se…" gibi anlamsız bir yerde bırakıyordu.
    """
    if sinir <= 0:
        return ""
    if len(metin) <= sinir:
        return metin
    if sinir == 1:
        return "…"
    kesik = metin[:sinir - 1].rstrip()
    if kesik and not metin[len(kesik)] == " " and " " in kesik:
        kesik = kesik.rsplit(" ", 1)[0].rstrip(" ,;:-–—")
    return (kesik or metin[:sinir - 1].rstrip()) + "…"


def _birikimli_geri_bildirim_metni(birikim, limit=1200):
    """Önceki adayların reddedilme gerekçelerini TEK ve çelişkisiz talimata çevirir.

    KÖK NEDEN (Ocak 2026 Tesla üretimi): yalnız son reddin gerekçesi Writer'a
    taşınıyordu. Aday 1 Critic tarafından curiosity_arc/dialogue_reciprocity/
    payoff eksikleriyle reddediliyor, aday 2 bu düzeltmeleri yaparken ritim
    kapısından kalıyor; aday 3'e YALNIZ ritim geri bildirimi gidiyordu. Aday 1'in
    eksen/karşılıklılık/payoff talebi sessizce kayboluyordu.

    BÜTÇE (Ocak 2026, ikinci dar denetim): metin daha önce toplamı doğrudan
    `[:limit]` ile kesiyordu. Uzun bir ilk Critic geri bildirimi bütçeyi
    tükettiğinde sonraki adayın ritim maddesi ve kapanıştaki "maddeler
    birbirine karşıt değil" talimatı sessizce düşüyordu — yani kaybolmasın diye
    eklenen birikim, kesme yüzünden yine kayboluyordu. Artık her gerekçe
    kalan bütçeden EŞİT pay alır, uzun olan kendi içinde kısalır (… ile
    işaretlenir), hiçbir adayın maddesi tamamen düşmez ve kapanış talimatı
    her zaman korunur.
    """
    if not birikim:
        return ""
    kayitlar = []
    gorulen = set()
    for kayit in birikim:
        metin = " ".join(str((kayit or {}).get("text") or "").split())
        if not metin:
            continue
        aday = (kayit or {}).get("candidate") or "?"
        kaynak = (kayit or {}).get("source") or "critic"
        # Tekrar ayıklaması AYNI kaynağın aynı metni içindir; farklı adayın
        # benzer metni kendi maddesi olarak korunur (sessiz kayıp yok).
        imza = (aday, kaynak, metin.casefold()[:200])
        if imza in gorulen:
            continue
        gorulen.add(imza)
        kayitlar.append((f"[Aday {aday} · {kaynak}] ", metin))
    if not kayitlar:
        return ""

    baslik = (
        "ÖNCEKİ ADAYLARDAN TAŞINAN ZORUNLU DÜZELTMELER — hiçbiri düşürülemez, "
        "yeni metinde HEPSİ birden karşılanmalı:\n"
    )
    kapanis = (
        "\nBu maddeler birbirine karşıt değil: ritim maddesi yalnız söz alma "
        "biçimini (tek cümlelik mekanik paslaşma yerine tamamlanan düşünce "
        "blokları) düzeltir; içerik maddeleri merak/karşılıklılık/payoff "
        "eksenini korur. Birini düzeltirken diğerini bozma. Açılıştaki somut "
        "ayrıntıyı ve finalde onu karşılayan sonucu KORU."
    )
    # Gerekçelere kalan alan: başlık + kapanış + madde başına satır sonu.
    kalan = limit - len(baslik) - len(kapanis) - len(kayitlar)
    pay = max(24, kalan // len(kayitlar))
    while True:
        maddeler = [
            f"{no + 1}. {on_ek}{_geri_bildirim_kirp(metin, pay)}"
            for no, (on_ek, metin) in enumerate(kayitlar)
        ]
        metin_halinde = baslik + "\n".join(maddeler) + kapanis
        if len(metin_halinde) <= limit or pay <= 8:
            break
        pay -= 8
    # Son savunma: aşırı küçük limitlerde bile kapanış talimatı korunur.
    if len(metin_halinde) > limit:
        kirpilmis_baslik = _geri_bildirim_kirp(baslik, max(limit // 3, 0))
        metin_halinde = kirpilmis_baslik + _geri_bildirim_kirp(kapanis, max(limit - len(kirpilmis_baslik), 0))
    return metin_halinde[:limit]


def _duo_ritim_kapisi(router, script_state, hook_state, detective_state, fact_state, editorial_state, video_state, sure_saniye, log, *, mod, hedef_kelime, hedef_kelime_bilgisi, segment_butcesi, qa_geri_bildirimi="", production_notes=""):
    """TTS'e gidecek metni normalize eder ve (DUO dışı modlarda) ritim kapısını açar.

    BULGU F (Ocak 2026): bu fonksiyonun DUO "bir hedefli rewrite yaptır ve yeniden
    ölç" gövdesi ULAŞILAMAZ durumdaydı — iki çağrı yeri de yalnız mod != "DUO"
    dalından (`agentic_icerik_uretimi` içindeki `else`) çalışıyor; DUO adayları
    kendi döngüsünde ritim ölçümünden ve Writer revizyonundan geçiyor. Ölü gövde
    kaldırıldı; ÇALIŞAN yol (normalize + geçiş) birebir korundu.

    DUO ile çağrılırsa "geçti" demek fail-open olurdu; onun yerine adayın
    onaylanmaması yönünde döner (fail-closed).
    """
    prepared = _scripti_tts_icin_hazirla(script_state, fact_state, log, mod)
    if mod == "DUO":
        log(
            "⚠️ Ritim kapısı DUO için yanlış yerden çağrıldı; ölçüm aday döngüsünde "
            "yapılmalı. Bu yol fail-closed dönüyor."
        )
        return prepared, None, {"passed": False, "reason": "duo_rhythm_gate_misrouted"}, False, None
    return prepared, None, {"passed": True, "reason": "not_duo"}, False, None


def _segment_butcesi_olustur(hedef, minimum, maksimum, mod):
    """Modelin 'kısaca özetle' refleksini kıran somut yapısal bütçe — CÜMLE TABANLI.
    Kelime hedefini tek tek saymak flash serisinin yapamadığı iştir; cümle
    sayabildiği için hedef kelime → cümle hedefine çevrilir (TAM N cümle +
    cümle başına kelime aralığı). DUO tur sayısı bu bütçeden türetilmez;
    konuşmacı düşüncesini tamamladığında söz değişir.
    Nihai ölçü kod tarafındaki deterministik kelime kontrolüdür (değişmez)."""
    try:
        hedef = int(hedef or 0)
        minimum = int(minimum or 0)
        maksimum = int(maksimum or 0)
    except (TypeError, ValueError):
        hedef, minimum, maksimum = 0, 0, 0
    if hedef <= 0:
        hedef, minimum, maksimum = 60, 54, 66
    hedef_cumle = _duo_cumle_hedefi(hedef)
    # Kabul aralığı kelime aralığının cümle karşılığı: en uzun cümle varsayımı
    # alt sınırı, en kısa cümle varsayımı üst sınırı verir.
    cumle_min = max(3, round(minimum / (CUMLE_KELIME_MAX + 1)))
    cumle_max = max(hedef_cumle, round(maksimum / CUMLE_KELIME_MIN))
    replik_min = max(4, -(-hedef_cumle // 2))
    replik_max = max(replik_min + 1, hedef_cumle)
    if mod == "DUO":
        # KÖK NEDEN (Aralık 2026, son DUO üretimi): bütçenin TEK sayılabilir
        # kısıtı toplam cümle sayısıydı ("TAM N CÜMLE", "Cümleleri TEK TEK
        # SAY"). Blok yapısı yalnız niteliksel anlatılıyordu ("3-5 cümlelik
        # düşünce bloğu"), oysa kısa videoda N = 4-8 cümledir: 3-5 cümlelik
        # tek bir blok bütün bütçeyi yutar, yani MODEL İÇİN TUTARSIZDIR.
        # Model sayılabilir kısıtı uygulayıp N cümleyi N tek cümlelik repliğe
        # böldü; ritim kapısı da tam bu yapıyı mekanik saydı. Üç aday da aynı
        # yapıyı üretti. Artık blok yapısı da SAYILABİLİR: tek cümlelik blok
        # sayısı blok sayısının yarısını geçmez. Konuşmacı sırası SERBEST.
        tek_cumle_siniri = _duo_tek_cumle_blok_siniri(hedef_cumle)
        tur_butcesi = (
            "DUO SÖZ ALMA: Tur sayısı için alt/üst kota YOK; bir segment, aynı konuşmacının kesintisiz söz aldığı düşünce bloğudur. "
            "Bir tur 3-5 cümle veya düşünce gerektiriyorsa daha uzun olabilir; tek cümlelik cevap da doğaldır. "
            "Sırf cümle bitti diye konuşmacıyı değiştirme veya aynı kişinin sözünü ayrı segmentlere parçalama. "
            "Örneğin biri 3 cümlede derdini açar, diğeri o derdi 5 cümlede ele alır; bu bir örnek, tekrar edilecek 3/5 şablonu DEĞİL. "
            "Söz, düşünce tamamlandığında ya da anlamlı bir itiraz/katkı geldiğinde değişsin; 1/1 veya 1/2/1 mekanik salınımına DİZME. "
            "Kısa tepki yalnız gerçekten gerekiyorsa gelsin; tepki kotası YOK, tepkiyi mümkünse aynı kişinin devam eden cevabına kat. "
            "İki konuşmacının cümleleri BİRLİKTE toplam süre/kelime bütçesini oluşturur; uzun tur toplam bütçeye ek süre değildir. "
            f"🧮 BLOK ARİTMETİĞİ: {hedef_cumle} cümle, {hedef_cumle} ayrı replik demek DEĞİLDİR; cümle bütçesi bir söz alma kotası değildir. "
            f"Tek cümlelik blokların sayısı blok sayısının yarısını geçmesin (yaklaşık en fazla {tek_cumle_siniri}); "
            "yani cümlelerin belirgin bir kısmı aynı konuşmacının 2-3 cümlelik kesintisiz düşünce bloğunda yer alsın. "
            "Kısa videoda bile bir düşünce çoğu zaman iki cümle sürer: gözlem + gerekçe, iddia + sonuç aynı blokta kalabilir. "
            "Hangi konuşmacının hangi sırada gireceğini biz belirlemiyoruz; kural yalnız düşüncenin tamamlanmasıyla ilgilidir. "
        )
    else:
        tur_butcesi = (
            f"Segmentleri {replik_min}-{replik_max} anlatım parçasına böl; her parça 1-3 cümle — kısa anlatıcı tepkisi tek başına bir parça olabilir. "
            "Tek anlatıcı aynı sesle kesintisiz devam eder; ikinci karakter, söz değişimi veya soru-cevap boşluğu YASAK. "
        )
    return (
        f"🔢 SÜRE BÜTÇESİ (CÜMLE TABANLI): Seslendirme metnini TAM {hedef_cumle} CÜMLE yaz; kabul aralığı {cumle_min}-{cumle_max} cümle. "
        f"Cümleler ORTALAMA {CUMLE_KELIME_MIN}-{CUMLE_KELIME_MAX} kelimelik sohbet cümleleri olsun; 18+ kelimelik cümle YASAK. "
        "RİTİM ÇEŞİTLİLİĞİ: Gerektiğinde 1-5 kelimelik KISA TEPKİ cümleleri kullan ('Oha!', 'Yok artık!', 'Hah, iyiymiş!', 'Bir saniye ya!') — "
        f"bunlar ritmi kıran gerçek konuşma tepkileridir, boşluk değildir; her cümleyi {CUMLE_KELIME_MIN}-{CUMLE_KELIME_MAX} kelimeye doldurma. "
        "Yalnız kelime doldurmak için yazılmış, anlam taşımayan 'Evet.', 'Doğru.', 'Yani.' doldurmaları YASAK; "
        + ("'Evet ama...' gibi tepki + karşı argüman taşıyan turlar SERBEST. " if mod == "DUO" else "'Evet ama...' gibi anlatıcının kendi düşüncesini ilerleten tepki SERBEST. ")
        + "Cümleleri TEK TEK SAY (1, 2, 3, ...): hedefe ulaşmadan bitirmek YASAK. "
        f"{tur_butcesi}"
        "Kelime hedefi bu bütçeden doğar: cümle sayısını yakalarsan kelime aralığına zaten yaklaşırsın."
    )


def _metni_normalizle(metin):
    """Segment/soru karşılaştırma normalizasyonu: TTS etiketlerini atar,
    boşlukları sıkıştırır, casefold eder ve uçlardaki noktalamayı temizler."""
    m = re.sub(r"\[[^\]]*\]", " ", str(metin or ""))
    m = re.sub(r"\s+", " ", m).strip().casefold()
    return m.strip(" .,!?;:…-")


def _uzatma_gecerli_mi(eski_metin, yeni_metin, eski_adet, yeni_adet, eski_parcalar=None):
    """Uzatma çıktısını kabul etme koşulları:
    1) Yeni metin eskisinden UZUN olmalı (uzatmanın tek işlevi kelime kazandırmak).
    2) Açılış korunmalı: eski senaryonun (TTS etiketsiz, normalizasyonlu) ilk
       60 karakteri yeni metinde aynen geçmeli. Model yalnızca ekteleri değil
       TAM senaryoyu döndürmek zorunda; yoksa kapağa gömülü hook açılışı kaybolur.
    3) eski_parcalar verildiyse: eski repliklerin HER BİRİ (normalizasyonlu metniyle)
       yeni metinde AYNI SIRADA yer almalı. Model açılışı korusa bile ortadaki
       replikleri yeniden yazarak "kopuk ikinci senaryo" üretemez."""
    if yeni_adet <= eski_adet:
        return False
    eski, yeni = _metni_normalizle(eski_metin), _metni_normalizle(yeni_metin)
    if not eski:
        return True
    onecik = eski[:60].rstrip()
    if not onecik or onecik not in yeni:
        return False
    if eski_parcalar:
        poz = 0
        for parca in eski_parcalar:
            p = _metni_normalizle(parca)
            if not p:
                continue
            idx = yeni.find(p, poz)
            if idx < 0:
                return False
            poz = idx + len(p)
    return True


# Dolgu edat/edek/kısaltmalar: token örtüşme hesabında anlam taşımaz; filtre
# edilmezse kısa repliklerde sahte yüksek Jaccard verir.
_TEKRAR_DURAK = frozenset({
    "ve", "ile", "de", "da", "ki", "mi", "mı", "mu", "mü", "bir", "bu", "şu",
    "o", "ise", "ama", "veya", "her", "ne", "çok", "daha", "en", "için",
    "gibi", "şimdi", "aslında", "bence", "sana", "ben", "evet", "hayır",
    "hala", "hâlâ", "diye", "yani", "böyle",
})


def _anlami_tokenlar(metin):
    m = re.sub(r"\[[^\]]*\]", " ", str(metin or ""))
    return {
        t for t in re.findall(r"[0-9a-zçğıöşü]+", m.casefold())
        if (len(t) > 2 or t.isdigit()) and t not in _TEKRAR_DURAK
    }


def _tekrarli_replik_var_mi(eski_segments, yeni_segments, esik=0.6):
    """Yeni repliklerden biri eski repliklerden (veya diğer yeni repliklerden)
    biriyle eşik kadar token paylaşıyorsa MÜKERRER ANLATICILIK (aynı fikrin
    kelimeler değiştirilip tekrar anlatılması) sayılır. Flash modeller 'uzat'
    derken mevcut replikleri cümle çevirerek tekrar ettirir; prompt uyarısı
    bunu tam durduramaz → deterministik koruma. Token Jaccard kullanılır:
    gerçek tekrar ~0.7+, 'aynı rakamı referans alma' (callback) ~0.2."""
    yeniler = [
        _anlami_tokenlar(seg.get("text"))
        for seg in (yeni_segments or [])
        if isinstance(seg, dict) and str(seg.get("text") or "").strip()
    ]
    eskiler = [
        _anlami_tokenlar(seg.get("text"))
        for seg in (eski_segments or [])
        if isinstance(seg, dict) and str(seg.get("text") or "").strip()
    ]
    for i, t in enumerate(yeniler):
        if not t:
            continue
        for esk in eskiler:
            if esk and len(t & esk) / max(1, len(t | esk)) >= esik:
                return True
        for j in range(i + 1, len(yeniler)):
            if yeniler[j] and len(t & yeniler[j]) / max(1, len(t | yeniler[j])) >= esik:
                return True
    return False


def _ek_replikler_bul(eski_segments, yeni_segments):
    """Tam senaryo çıktısındaki EKLENTİ replikler: eski repliklerin birebir
    (normalizasyonlu) kopyaları düşüldükten sonra kalanlar. Mükerrerlik
    kontrolü yalnız eklentilere uygulanır — korunan eski replikler 'kendisiyle
    aynı' sayılır; bu hata değil, uzatma sözleşmesinin ta kendisidir."""
    kalan = [seg for seg in (yeni_segments or []) if isinstance(seg, dict)]
    for eski_seg in (eski_segments or []):
        if not isinstance(eski_seg, dict):
            continue
        hedef = _metni_normalizle(eski_seg.get("text"))
        if not hedef:
            continue
        for idx, seg in enumerate(kalan):
            if _metni_normalizle(seg.get("text")) == hedef:
                del kalan[idx]
                break
    return kalan


def _kapanis_sorusunu_ayristir(script_state, log=None):
    """Kapanış sorusu REPLİK olarak segments'te duruyorsa çıkarır.

    Soru `yorum_tetikleyici_soru` alanındadır ve sistem seslendirme metninin
    EN SONUNA ekler. Replik listesinde de duruyorsa (a) uzatmada yeni replikler
    ondan sonra geldiği için soru metnin ORTASINA gömülür, (b) seslendirme soruyu
    iki kez okur. Model bu alanı AYNEN korumaya zorlandığı için replik kopyası
    güvenle atılabilir; akışta kapanış her zaman (tek sefer) soruyla biter."""
    if not isinstance(script_state, dict) or not script_state:
        return script_state or {}
    soru = _metni_normalizle(script_state.get("yorum_tetikleyici_soru"))
    if not soru:
        return script_state
    segments = [seg for seg in (script_state.get("segments") or []) if isinstance(seg, dict)]
    if not segments:
        return script_state
    # Kopya yalnız sonda değil ORTADA da olabilir: uzatma yeni replikleri sona
    # ekler, soru replik kopyası ortada kalır. Yalnız segments[-1] kontrolü o
    # kopyayı kaçırdığı için seslendirme soruyu İKİ KEZ okuyordu (kelime bütçesi
    # de çift sayılıyordu). Tüm kopyalar güvenle atılır; sistem soruyu en sona
    # kendisi ekler.
    kopyalar = [i for i, seg in enumerate(segments) if _metni_normalizle(seg.get("text")) == soru]
    if not kopyalar:
        return script_state
    yeni = dict(script_state)
    atlanan = set(kopyalar)
    yeni["segments"] = [seg for i, seg in enumerate(segments) if i not in atlanan]
    if log:
        konum = "sonunda" if kopyalar == [len(segments) - 1] else f"metnin ortasında ({len(kopyalar)} replik)"
        log(f"🧹 Kapanış sorusu replik listesinden çıkarıldı ({konum}); sistem soruyu seslendirmenin en sonuna ekleyecek.")
    return yeni


def _reels_kelime_ayarlarini_hazirla(sure_saniye, kelime_hizi_orani=None):
    """Hedef/minimum/maksimum kelime + oran + yuvarlama birimlerini hesaplar."""
    oran = float(kelime_hizi_orani or KELIME_HIZI_ORANI)
    yuvarlama = 5
    hedef = max(5, int(round((float(sure_saniye or 30) * oran) / yuvarlama) * yuvarlama))
    minimum = max(5, int(round(hedef * 0.90)))
    maksimum = max(minimum, int(round(hedef * 1.10)))
    return hedef, minimum, maksimum, oran, yuvarlama


# --- Ses modu yardımcıları ----------------------------------------------------

def _mod_icin_legacy_ses(mode, default_voice='Autonoe'):
    if mode == 'SOLO_FEMALE':
        return 'Autonoe'
    if mode == 'SOLO_MALE':
        return 'Charon'
    return default_voice or 'Autonoe'


def _beklenen_gercek_mod(duo_plan, duo_script):
    """Script sözleşmesinin taşıdığı (varsa) modu, plan üzerinden doğrular."""
    mode = str(((duo_script or {}).get("contract", {}) or {}).get("mode") or (duo_plan or {}).get("mode") or "DUO").strip().upper()
    return mode if mode in {"DUO", "SOLO_FEMALE", "SOLO_MALE"} else "DUO"


def _duo_ses_veya_legacy_uret(router, duo_script, legacy_text, legacy_voice, log, output_path):
    """DUO modda fail-closed multi-speaker TTS; SOLO modda tek prebuilt voice TTS."""
    mode = _beklenen_gercek_mod({}, duo_script)
    effective_legacy_voice = _mod_icin_legacy_ses(mode, legacy_voice)

    if mode == "DUO":
        if not (duo_script and duo_script.get('status') == 'ready' and duo_script.get('segments')):
            log("❌ DUO mode aktif ama doğrulanmış duo_script yok; legacy fallback engellendi.")
            return False, None, "DUO"
        ok, info = _run_timed(
            log, "DUO multi-speaker TTS + WAV hazırlama",
            lambda: duo_ses_uret(router, duo_script['segments'], output_path, log, hiz_carpani=SES_HIZ_CARPANI),
        )
        if ok and os.path.exists(output_path):
            return True, info, "DUO"
        log("❌ DUO TTS üretilemedi; DUO modunda legacy fallback kapalı.")
        return False, None, "DUO"

    parcalar = []
    for seg in (duo_script or {}).get("segments") or []:
        konusma, _stil = segment_konusma(seg)
        if konusma:
            parcalar.append(konusma)
    metin = " ".join(parcalar) or legacy_text
    teslimat = teslimat_blogu((duo_script or {}).get("segments") or [])
    ok, info = _run_timed(
        log, "Legacy tek ses TTS + WAV hazırlama",
        lambda: router.ses_uret(
            metin, effective_legacy_voice, output_path, log,
            hiz_carpani=SES_HIZ_CARPANI, teslimat=teslimat,
            segments=(duo_script or {}).get("segments") or [],
            # SOLO: aynı konuşmacıya ait segmentler tek, kesintisiz bir Part'ta birleşir.
            # DUO yolu yukarıda duo_ses_uret ile ayrıldığı için buraya ulaşmaz.
            single_part=True,
        ),
    )
    return ok, info, mode


def _ses_sure_uyumlu_mu(ses_dosyasi, video_suresi):
    """TTS/video süre oranı tanısı (diagnostik; oran dışı WAV silinmez, FFmpeg'e bırakılır)."""
    ses_suresi = _ses_suresini_al(ses_dosyasi) if ses_dosyasi and os.path.exists(ses_dosyasi) else 0.0
    video_suresi = _coerce_positive_float(video_suresi)
    if video_suresi is None or ses_suresi <= 0:
        return False, ses_suresi, 0.0
    oran = ses_suresi / video_suresi
    return VOICE_DURATION_MIN_RATIO <= oran <= VOICE_DURATION_MAX_RATIO, ses_suresi, oran


# --- 4 ajan çalıştırıcıları ----------------------------------------------------

def _detective_calistir(router, video_state, fact_state, editorial_state, log, production_notes=""):
    kullanici_notu = kullanici_notu_temizle(production_notes)
    prompt = (
        "Sen otoXtra'nın Dedektif Ajanısın. Görevin: İzleyicinin sinir uçlarına dokunacak kronik şikayetleri, "
        "Türkiye'ye özel vergi/maliyet mağduriyetlerini ve en kışkırtıcı ham bilgiyi bulmak.\n"
        "Aşağıdaki video, fact lock ve editorial brief'e dayanarak sadece JSON şemasına uygun çıktı ver."
        + vergi_kilidi_talimati(fact_state)
        + fiyat_talimati(fact_state)
        + kullanici_notu_kurallari(kullanici_notu)
        + anlati_ekseni_talimati(video_state, fact_state)
    )
    content = girdi_birlestir(
        durumu_metne_donustur('VIDEO', video_state),
        durumu_metne_donustur('FACT LOCK', fact_state),
        durumu_metne_donustur('EDITORIAL', editorial_state),
        gozlem_ayrim_bloku(video_state, fact_state),
        kullanici_notu_icerik(kullanici_notu)
    )
    return _run_timed(
        log, "🕵️ Detective Ajan (Derin Analiz)",
        lambda: router.metin_uret(content, prompt, DETECTIVE_SCHEMA, log, arama_kullan=False),
    )


KAPAK_FORMAT_KURALI = (
    "🚨 [Kural: Reels Kapak Yazısı Formatı] — İSTİSNASIZ:\n"
    f"kapak_basliklari alanına TAM {KAPAK_ALTERNATIF_SAYISI} FARKLI kapak alternatifi yaz; tek başlık ASLA kabul edilmez.\n"
    "Her alternatif iki katmandan oluşur:\n"
    "  • ust (ÜST BAŞLIK): Dikkat çekici kanca. TAMAMI BÜYÜK HARF. 2-4 kelime. Amaç: kaydırmayı durdurmak, merak yaratmak.\n"
    "  • alt (Alt başlık): Tamamlayıcı detay. Cümle düzeni (yalnızca ilk harf büyük, gerisi küçük). 4-7 kelime. "
    "Amaç: merakı açıklamak, izlemek için sebep vermek; cevabı vermez.\n"
    "Her alternatif farklı açı/duygu/formül kullansın (şok rakam, efsane çürütme, negatif uyarı, Türkiye mağduriyeti, ters köşe). "
    "Üst ve alt aynı cümleyi tekrar etmesin; marka adını tek başına başlık yapma; 'YENİ VİDEO' gibi boş kalıplar yasak.\n"
    "Her alternatifte vurgu alanına alt başlıktan BİREBİR 1-3 kelimelik en önemli ifadeyi yaz (rakam, isim veya sonuç); kapakta altın sarısı vurgulanır.\n"
    "TÜRKÇE KARAKTER ZORUNLU: ç, ğ, ı, İ, ö, ş, ü harflerini eksiksiz kullan; 'diger', 'aracin', 'ozellik' gibi ASCII yazım YASAK "
    "(doğrusu: 'diğer', 'aracın', 'özellik'). Bu kural üst, alt ve vurgu alanlarının hepsi için geçerli.\n"
    "kapak_metni alanına en güçlü alternatifin ust değerini aynen yaz.\n"
    "Örnek: ust='BU SUV NORMAL DEĞİL' / alt='Aile arabası gibi duruyor ama değil'."
)

# Kalite çubuğu (Eylül 2026: şablon odaklı prompt genel geçer, somutsuz başlık
# üretiyordu: 'ARTIK HİÇBİR ŞEY AYNI' / 'Tüm dengeler değişiyor'). Somut dayanak
# zorunlu; genel geçer formüller yasak.
KAPAK_KALITE_KURALI = (
    "🚨 [Kural: Kapak Başlığı Kalite Çubuğu] — İSTİSNASIZ:\n"
    "- SOMUT DAYANAK ZORUNLU: En az 3 alternatiften biri (tercihen 1. sıra) Fact Lock / Detective verisindeki "
    "SOMUT bir unsuru içersin: rakam, fiyat, model adı, ÖTV/vergi, pazar, nesil, ölçülebilir fark. "
    "Somut isimsiz 'şok/devrim/krallık/denge değişti' dili YASAK.\n"
    "- GENEL GEÇER KALİPLER YASAK: 'ARTIK HİÇBİR ŞEY AYNI', 'TAMAMEN DEVRİM', 'BÜYÜK ŞOK', 'HERKES YANILIYOR' "
    "gibi boş iddialar; alt başlıkta bile 'tüm dengeler değişiyor' gibi hiçbir şey söylemeyen cümleler yazma.\n"
    "- HER ALT BAŞLIK BİR SEBEP VERSİN: 'Neden izleyeceksin' sorusuna somut ipucu ver (cevabı değil); "
    "kurmaca süsleme ve abartılı sıfat yığını (devasa, tarihin, efsanevi) kullanma.\n"
    "- 1. SIRA KULLANILACAK KAPAKTIR: 5 alternatifin EN GÜÇLÜ ve EN SOMUT olanı 1. sıraya yazılmalı; "
    "kalitesi düşen alternatifleri son sıraya koy.\n"
    "- ÖRNEK (iyi): ust='ALMAN TEKELİ BİTİYOR' / alt='Lüks sedana 10 yıldır ilk ciddi hamle' — somut pazar + ölçülebilir iddia.\n"
    "- ÖRNEK (kötü): ust='ARTIK HİÇBİR ŞEY AYNI' / alt='Tüm dengeler değişiyor' — somut dayanak yok, kullanılamaz."
)


# Ustalık çıtası: 5 alternatif 5 FARKLI formül kullanır; "Reels uzmanı" ajanı
# (core.kapak_baslik) bunlardan videoyu en çok patlatacak olanı seçer.
KAPAK_USTALIK_KURALI = (
    "🚨 [Kural: Kapak Ustalık Çıtası] — İSTİSNASIZ:\n"
    "- 5 alternatif 5 FARKLI formül kullanır: (1) rakam/fiyat çarpması, (2) ters köşe/çelişki (marka iddiası vs gerçek), "
    "(3) 'sana ne' — Türkiye'ye özel maliyet/erişim, (4) merak boşluğu (sonucu söylemeden), (5) karar anı/uyarı.\n"
    "- ÜST: ilk kelimede dikkat; somut isim veya rakam içersin; soru işareti ve ünlem YOK; boş sıfat yığma.\n"
    "- ALT: üstteki merakı BÜYÜTÜR, cevabı VERMEZ; okuyanın aklına 'neden?' sorusunu getirir.\n"
    "- Yalnız Fact Lock'ta OBSERVED/VERIFIED olan olgulara dayan. Videonun gerçekte vermediği şeyi vaat eden tık tuzağı YASAK.\n"
    "- İlk 3 saniye kancasını ve seslendirmenin ilk cümlesini birebir tekrar etme.\n"
    "- Küçük telefon önizlemesinde 2 saniyede okunacak kadar kısa ve net ol."
)


def _hook_gen_calistir(router, detective_state, fact_state, editorial_state, log, geri_bildirim="", production_notes=""):
    kullanici_notu = kullanici_notu_temizle(production_notes)
    prompt = (
        "Sen otoXtra'nın Kışkırtıcı Kanca Üreticisisin. Dedektifin bulduğu malzemeyi kullanarak "
        "ilk 3 saniyede izleyiciyi şok edecek bir kanca üreteceksin.\n"
        "Şablonlardan birini seç: Efsane_Curutme, Ters_Kose, Negatif_Uyari.\n"
        "Şablon FORMÜLDÜR; metin somut dayanakla (rakam, model, pazar, vergi) doldurulur — formülün kendisini basma.\n"
        "Kapak metni ve ilk 3 saniye kancası ultra viral ve iddialı olmalı; ilk 3 saniye kancası kapak başlığını birebir tekrar etmemeli.\n\n"
        + KAPAK_FORMAT_KURALI
        + "\n\n"
        + KAPAK_KALITE_KURALI
        + "\n\n"
        + KAPAK_USTALIK_KURALI
        + vergi_kilidi_talimati(fact_state)
        + fiyat_talimati(fact_state)
        + kullanici_notu_kurallari(kullanici_notu)
        + anlati_ekseni_talimati({}, fact_state)
    )
    if geri_bildirim:
        prompt += f"\n\n🚨 FINAL QA GERİ BİLDİRİMİ (kapak/kancayı buna göre düzelt): {geri_bildirim}"
    content = girdi_birlestir(
        durumu_metne_donustur('DETECTIVE', detective_state),
        durumu_metne_donustur('FACT LOCK', fact_state),
        durumu_metne_donustur('EDITORIAL', editorial_state),
        kullanici_notu_icerik(kullanici_notu)
    )
    return _run_timed(
        log, "🪝 Hook Generator Ajan (Kanca Üretimi)",
        lambda: router.metin_uret(content, prompt, HOOK_GEN_SCHEMA, log, arama_kullan=False, model_listesi=KAPAK_MODELLERI),
    )


def _script_writer_calistir(router, hook_state, detective_state, fact_state, editorial_state, video_state, sure_saniye, log, feedback="", hedef_kelime_bilgisi="", mod="DUO", qa_geri_bildirimi="", hedef_kelime=0, segment_butcesi="", mevcut_script=None, mevcut_kelime=0, eksik_kelime=0, production_notes="", independent_candidate=False):
    kullanici_notu = kullanici_notu_temizle(production_notes)
    if mod == "DUO":
        karakter_bilgisi = "Karakterler: Autonoe (şüpheci, zeki kadın), Charon (iddialı, kanıtlayan erkek). İki kişilik doğal muhabbet."
        diyalog_kurallari = (
            "DUO DİYALOG OMURGASI: HOOK → FRICTION → PROOF → REVERSAL → PAYOFF/CALLBACK bir hikâye akışıdır, her adımda ses değiştirme komutu DEĞİL. "
            "Önce sessizce hikâyeyi kur, sonra replikleri yaz: açılışta somut ve doğrulanmış bir izleme vaadi ver, cevabı hemen tüketme; bilgiyi aşamalı açıp gerektiğinde sorgula ve finalde vaadi gerçekten karşıla. "
            "Son soru tek başına payoff değildir; malzemenin desteklemediği bomba, fiyat veya sonuç uydurma.\n"
            "DÜŞÜNCE BLOKLARI: Bir segment aynı kişinin kesintisiz söz aldığı bütündür. Tur/cümle kotası YOK. "
            "Biri fikrini, gerekçesini ve sonucunu 3-5 cümlede veya gerekirse daha uzun anlatabilsin; diğeri onu dinleyip aynı somut meseleye kendi gerekçesiyle cevap versin. "
            "Sırf cümle bitti diye söz değiştirme; aynı kişinin devam eden sözünü yapay biçimde 2-3 replik üst üste parçalama. "
            "CÜMLE BÜTÇESİ ≠ SÖZ ALMA KOTASI: aşağıdaki süre bütçesi toplam cümle sayısını verir, kaç kez söz değişeceğini DEĞİL. "
            "N cümlelik bir metin N tek cümlelik replik değildir; bir konuşmacı çoğu zaman 2-3 cümleyi kesintisiz söyler, diğeri ondan sonra girer. "
            "Kısa videoda bile bir düşünce genellikle iki cümle sürer: gözlem + gerekçe ya da iddia + sonuç aynı blokta kalır. "
            "Tek cümlelik bloklar metnin çoğunluğunu oluşturmasın; cümle cümle kadın-erkek paslaşması metni mekanik yapar.\n"
            "LEXİCAL UPTAKE: Cevap önceki sözün iddiasını, kaygısını veya sonucunu gerçekten ele alsın. "
            "Aynı kelimeyi tekrar edip yeni konuya geçmek cevap değildir. Karşı tarafın sözünü çıkardığında cevap hiç değişmeden çalışıyorsa yeniden yaz. "
            "Bir kişi örneğin kullanım derdini açsın; diğeri o derdin neden önemli olduğunu tartışıp doğrulanmış kanıtla yanıtlasın. "
            "Uzun turlar birbirinden kopuk iki monoloğa dönüşmesin.\n"
            "ATIŞMA VE KIŞKIRTMA: Karşılıklı atışma ve seyirciyi kışkırtan görüşler konuya uygunsa gelsin; her turda itiraz, alay veya espri ZORUNLU DEĞİL. "
            "Katılmak, bir noktayı kabul edip derinleştirmek, düşünerek fikrini değiştirmek de gerçek diyalogdur. "
            "Karakterler metni sırayla okumak yerine kendi istediklerini söylüyor ve birbirini dinliyor gibi dursun. "
            "Şüpheci kadın/kanıtlayan erkek rolleri sabit görev paylaşımı DEĞİL; iki kişi de bilgi verebilir, şüphe duyabilir ve ikna olabilir.\n"
            "KONUŞMA TEPKİLERİ: Kısa tepki repliklerini SERBEST BIRAK ama kota koyma. 'Bir saniye ya!' veya 'Hah!' tek başına doğallık sağlamaz. "
            "Tepkiyi mümkünse aynı kişinin gerekçeli cevabıyla aynı segmentte sürdür; her uzun açıklamayı ünlemle bölme.\n"
            "KARŞILIKLILIK TESTİ (yazmadan önce uygula): her cevabı, önceki repliği sildiğinde oku. "
            "Cevap hâlâ anlamlı ve değişmeden duruyorsa o iki replik bağımsız monologdur; yeniden yaz. "
            "Cevap önceki cümledeki SOMUT ayrıntıyı (sis, ekrandaki 3D görüntü, koldaki katman gibi) adıyla "
            "ele almalı ve onu ilerletmeli: yeni kanıt, itiraz, itiraf, fikir değişimi veya somut sonuç. "
            "Açılışta sorulan/ima edilen merak dizginin sonuna kadar taşınmalı; konu fiyata, genel övgüye ya da "
            "ilgisiz bir yan konuya kaymamalı. Final, açılıştaki somut ayrıntıya geri dönüp sonucu kapatmalı.\n"
            "ASİMETRİK RİTİM: Bazen biri 3 cümle anlatır, diğeri 5 cümleyle karşılık verir; bazen kısa bir cevap yeter. "
            "Bu sayılar örnektir; yeni bir 3/5 rutini kurma, kısa videoda uzun tur zorlaması yapma. "
            "Mekanik kadın-erkek-kadın salınımı kadar sürekli 1/2/1 cümle paslaşması da YASAK; doğal olarak dönüşümlü konuşmak tek başına sorun değildir. "
            "Yeterli süre varsa esas akışı gelişmiş anlatım ve gerekçeli cevap bloklarıyla kur; tamamını kısa paslaşmalardan oluşturma. "
            "Söz değişimini düşüncenin tamamlanması ve anlamlı katkı belirlesin, cümle sayacı değil. "
            "İçerik tonu bilgi/yorum dağılımını belirler, ses değiştirme sırasını DEĞİL; yorum da aynı konuşmacının bloğunda kalabilir.\n"
            "TTS ETİKETİ: Her düşünce bloğuna anlamına uygun tts_tag ver (boş bırakma). "
            "Duygu sürüyorsa aynı etiket sürebilir; sırf çeşitlilik için etiket döndürme veya bloğu parçalama. "
            "[meraklı], [savunarak], [vurgulu], [şaşırarak], [gülerek] gibi etiketler performans içindir, metin değildir.\n"
            "Kapanışta açılıştaki kelime/fikre callback yap; iki bağımsız monolog veya şarkıcı düeti hissi olmasın."
        )
    elif mod == "SOLO_FEMALE":
        karakter_bilgisi = "Karakter: Sadece Autonoe (şüpheci, zeki kadın). Tek kişilik monolog."
        diyalog_kurallari = "Akış: hook → bilgi → dönüş → callback. Diyalog kalıbı, ikinci karaktere hitap veya soru-cevap boşluğu YASAK."
    else:
        karakter_bilgisi = "Karakter: Sadece Charon (iddialı, kanıtlayan erkek). Tek kişilik monolog."
        diyalog_kurallari = "Akış: hook → bilgi → dönüş → callback. Diyalog kalıbı, ikinci karaktere hitap veya soru-cevap boşluğu YASAK."

    etiket_kurali = (
        "Bu etiketler seslendirme talimatıdır; TTS onları kelime olarak OKUMAZ, DUO'da prosodiye çevirir. "
        if mod == "DUO" else
        "SOLO tek Part kullanır: segment etiketleri TTS prosodisine gönderilmez; yalnız genel anlatım stili kullanılır. Etiketleri ASLA kelime olarak okuma. "
    )
    final_kurali = (
        "FİNAL: Senaryoyu kanıtla desteklenen somut sonuçla bitir; açılış vaadini karşıla, doğrulanamayan kesin sonuç uydurma. "
        "Kışkırtıcı tartışma SORU'sunu YALNIZCA yorum_tetikleyici_soru alanına yaz: "
        "izleyicileri ikiye bölecek, yorumlarda tartışmaya itecek o son soru. Segments listesine soru cümlesi KOYMA — "
        "son replik o soruyu kışkırtan kanıta dayalı son bilgi/cümledir; sistem soruyu seslendirmenin en sonuna otomatik ekler.\n"
    )
    if mevcut_script is not None:
        # UZATMA MODU: model sıfırdan "daha uzun yaz" derken kısacık senaryo
        # üretmeye devam ediyordu (155→150→160 kelime). Uzatma yerel ve somut
        # bir görevdir: mevcut metni birebir koru, eksik kelimeleri yeni replik
        # olarak ekle. (Eylül 2026 üretim logundaki kök neden.)
        eski_segments = [s for s in (mevcut_script.get("segments") or []) if isinstance(s, dict) and str(s.get("text", "") or "").strip()]
        eski_soru = str(mevcut_script.get("yorum_tetikleyici_soru") or "").strip()
        satirlar = []
        for i, seg in enumerate(eski_segments, 1):
            sp = str(seg.get("speaker") or "?").strip()
            tag = str(seg.get("tts_tag") or "").strip()
            metin = str(seg.get("text") or "").strip()
            satirlar.append(f"{i}. [{sp}] {tag} {metin}".rstrip())
        mevcut_metin = "\n".join(satirlar) or "(boş)"
        eksik = max(1, int(eksik_kelime or 0))
        eksik_cumle = max(1, round(eksik / CUMLE_KELIME_ORTALAMA))
        prompt = (
            f"Sen otoXtra'nın Sohbet Yazarısın. {karakter_bilgisi}\n"
            f"{diyalog_kurallari}\n"
            "🚨 GÖREV: SENARYO UZATMA — başka hiçbir işlevin yok.\n"
            f"Aşağıdaki mevcut senaryo {int(mevcut_kelime or 0)} kelime. Hedef TOPLAM {int(hedef_kelime or 0)} kelime ({hedef_kelime_bilgisi}).\n"
            f"Yani yaklaşık {eksik_cumle} YENİ CÜMLE (≈{eksik} kelime) üretmen gerekiyor: cümleleri SAY, kelimeleri tek tek saymaya çalışma.\n"
            "KURALLAR:\n"
            "1) MEVCUT REPLİKLERİ SİLME, KISAALTMA, ÖZETLEME VEYA DÜZELTME: çıktıdaki segments listesi önceki replikleri BİREBİR (aynı kelimeler, aynı sıra) içermek ZORUNDA; birini bile değiştirdiysen çıktı otomatik REDDEDİLİR.\n"
            "2) YENİ replikleri mevcut segmentlerin SONUNA ekle; TTS etiketini YALNIZCA tts_tag alanına yaz ([vurgulu], [alaycı], [savunarak], [şaşırarak], [gülerek], [meraklı], [heyecanlı]), text alanına veya cümlenin içine ASLA yazma. "
            "Yeni repliklerin HER BİRİNE anlamına uygun bir tts_tag yaz (boş bırakma, sırf çeşitlilik için etiket döndürme). Doğru speaker ver; yeni repliklere kısa tepki girişiyle başlamak (\"Hah, peki şuna bakın...\") SERBESTTİR ve doğaldır.\n"
            "3) Yeni replikler SADECE girdideki HOOK / DETECTIVE / FACT LOCK (yalnız OBSERVED-VERIFIED) / EDITORIAL verilerinden beslensin: yeni rakam, karşılaştırma, Türkiye maliyeti, kronik şikayet, gerçek kullanım senaryosu getir. "
            "Aynı fikri farklı cümlelerle yeniden anlatmak MÜKERRETTİR ve çıktı otomatik REDDEDİLİR.\n"
            "4) Kapanış sorusu REPLİK DEĞİLDİR: yorum_tetikleyici_soru alanını AYNEN koru ve segments'e soru cümlesi ekleme — sistem soruyu seslendirmenin EN SONUNA otomatik ekler. "
            "Mevcut senaryonun son repliği bir soruysa bu repliği AYNEN KORU ve yeni replikleri ondan ÖNCE ekle; kanıtla desteklenen somut sonucu ayrı yorum sorusundan önce ver.\n"
            f"{etiket_kurali}\n"
            "5) Çıktın TAM senaryo olsun: önceki replikler + yeni replikler.\n\n"
            f"MEVCUT SENARYO (birebir koru):\n{mevcut_metin}"
            + (f"\n\nYORUM SORUSU (aynen koru): {eski_soru}" if eski_soru else "")
        )
    else:
        prompt = (
            f"Sen otoXtra'nın Sohbet Yazarısın. {karakter_bilgisi}\n"
            "Kanca ve Dedektif verilerini kullanarak doğal bir anlatım yaz.\n"
            f"{diyalog_kurallari}\n"
            "TTS ETİKETLERİ: Duygu/vurgu bilgisini YALNIZCA tts_tag alanına yaz. Örnek: [vurgulu], [alaycı], [savunarak], [şaşırarak], [gülerek], [meraklı], [heyecanlı], [kızgin], [fısıldayarak], [duraksayarak]. "
            "Her repliğe anlamına uygun bir etiket yaz, boş bırakma; duygu sürüyorsa aynı etiket sürebilir, sırf çeşitlilik için değiştirme. "
            f"{etiket_kurali}"
            "text alanına, cümle başına veya cümlenin içine etiket, parantez içi sahne yönergesi veya 'vurgulu/alaycı/savunarak' kelimesini yönerge diye YAZMA. "
            "text'te yalnız izleyicinin duyması gereken kelimeler olsun.\n"
            f"{final_kurali}"
            f"🚨 SÜRE SÖZLEŞMESİ: Video {float(sure_saniye or 0):.0f} saniye. {hedef_kelime_bilgisi or 'Seslendirme video süresine uygun uzunlukta olmalı.'} "
            "Kısa senaryo YASAK: bu hedefin belirgin şekilde altında kalan senaryo otomatik REDDEDİLİR ve yeniden yazdırılır. "
            "HEDEF ARALIK HER İKİ YÖNDEN ZORUNLU: verilen minimum ve maksimum kelime sınırlarının İKİSİ de bağlayıcıdır; "
            "metni hedefe yakın uzunlukta üret. Maksimumu aşan metin, minimumun altında kalan metin kadar geçersizdir: "
            "aynı şekilde otomatik REDDEDİLİR ve yeniden yazdırılır. "
            "Hedefi geçmek için gereksiz açıklama ekleme, aynı fikri farklı cümlelerle tekrarlama veya uzun diyalog "
            "turlarıyla metni şişirme; dolgu cümle, tekrar ve keyfi uzun turlar geçerli kelime üretimi sayılmaz. "
            "Uzunluk ayarı yaparken DUO düşünce bloklarını, konuşmacı karşılıklılığını ve doğal diyalog kurallarını bozma; "
            "anlatı akışı ve Fact Lock sadakati korunur.\n"
            f"{segment_butcesi}\n"
        )
    if independent_candidate:
        prompt += ("\n\nBu, bağımsız bir anlatım adayıdır. Kaynağa sadık kalarak açılış, "
                   "görsel olay sırası, ritim ve kapanış için özgün bir yaklaşım geliştir; "
                   "tek bir anlatı formülü veya diğer adaylara benzeme zorunluluğu yoktur.")
    if feedback:
        prompt += f"\n\n🚨 ELEŞTİRMEN GERİ BİLDİRİMİ (Revize Et): {feedback}"
    if qa_geri_bildirimi:
        prompt += (
            "\n\n🚨 FINAL QA BU SENARYONUN ÖNCEKİ SÜRÜMÜNÜ REDDETTİ. Aşağıdaki sorunların HEPSİNİ düzelt; "
            "Fact Lock'ta OBSERVED/VERIFIED olmayan hiçbir iddia, rakam veya özellik kullanma, emin olmadığın bilgiyi çıkar:\n"
            f"{qa_geri_bildirimi}"
        )
    prompt += (
        vergi_kilidi_talimati(fact_state) + fiyat_talimati(fact_state)
        + kullanici_notu_kurallari(kullanici_notu)
        + anlati_ekseni_talimati(video_state, fact_state, mod=mod)
    )

    content = girdi_birlestir(
        durumu_metne_donustur('HOOK', hook_state),
        durumu_metne_donustur('DETECTIVE', detective_state),
        durumu_metne_donustur('FACT LOCK', fact_state),
        durumu_metne_donustur('EDITORIAL', editorial_state),
        durumu_metne_donustur('VIDEO', video_state),
        gozlem_ayrim_bloku(video_state, fact_state),
        kullanici_notu_icerik(kullanici_notu),
        f"VIDEO SÜRESİ: {sure_saniye} saniye"
    )
    try:
        result = _run_timed(
            log, "📝 Script Writer Ajan (Senaryo Yazımı)" if mevcut_script is None else "📝 Script Writer Ajan (Senaryo Uzatma)",
            lambda: router.metin_uret(content, prompt, SCRIPT_WRITER_SCHEMA, log, arama_kullan=False),
        )
    except Exception as exc:
        outcome = "schema_error" if isinstance(exc, StructuredOutputValidationError) else "api_error"
        _ajan_gozlemi(router, log, "writer", "called", outcome, error_type=type(exc).__name__)
        raise
    state = result[0] if isinstance(result, tuple) and result else result
    if isinstance(state, dict) and not state.get("segments"):
        _ajan_gozlemi(router, log, "writer", "called", "empty_response")
    else:
        _ajan_gozlemi(router, log, "writer", "called", "valid_response")
    return result


def _critic_calistir(router, script_state, hook_state, log, qa_geri_bildirimi="", mod="DUO", video_state=None, fact_state=None, ritim_sonucu=None):
    """Critic: zanaatı ölçer AMA hikâyenin eksenini de denetler.

    Kök neden (Aralık 2026): Critic yalnız hook+script görüyordu; yanlış eksen
    üzerine kurulmuş, doğrulanmamış teknik açıklamayı "kanıt" gibi sunan akıcı
    bir senaryo beş boyutta da yüksek puan alabiliyordu. Artık eksen kilidi ve
    gözlem/çıkarım sınırı Critic'e de verilir; kanıtsız teknik iddia kalite
    kusurudur. Boyutlar ve onay eşikleri DEĞİŞMEZ.
    """
    mod = str(mod or "DUO").strip().upper()
    duo_mode = mod == "DUO"
    # Ritim ölçümü çağıran tarafta zaten yapıldıysa TEKRAR hesaplanmaz: aynı
    # metin için iki farklı sonuç üretmek (ve pahalı yeniden ölçüm) önlenir.
    rhythm = None
    if duo_mode:
        rhythm = ritim_sonucu if isinstance(ritim_sonucu, dict) else _duo_ritim_kontrolu(script_state)
    if duo_mode:
        prompt = (
            "Sen zor beğenen bir Türk izleyici-editörsün. Final soru/yorum çağrısını payoff sanma; metni bağımsız değerlendir.\n"
            "Beş boyutu birbirinden BAĞIMSIZ 1-10 puanla; her birinde puanın nedenini tek cümleyle `dimensions.*.reason` alanına yaz:\n"
            "- hook: İlk saniyelerde somut, malzemenin desteklediği izleme sebebi var mı? Soru işareti veya şaşırtıcı rakam tek başına hook değildir.\n"
            "- curiosity_arc: Açılışın vaadi hemen tüketilmeden bilgi aşamalı gelişiyor, ortada yeni kanıt/itirazla canlı kalıyor mu? "
            "Açılışta kurulan somut merak (ör. görüntüdeki bir ayrıntı) sonraki bloklarda adıyla takip edilmiyorsa ve konu "
            "başka bir yere (fiyat, genel övgü, ilgisiz yan konu) kayıyorsa bu boyut 6'nın altındadır.\n"
            "- dialogue_reciprocity: Konuşmacılar önceki iddiaya/kaygıya özel, gerekçeli karşılık veriyor mu? "
            "SİLME TESTİ: ikinci konuşmacının repliğini tek başına okuduğunda hâlâ anlamlı ve DEĞİŞMEDEN duruyorsa "
            "birbirinden bağımsız iki monolog vardır; bu boyut ≤5 puan almalı. Sırayla konuşmak, konuşmacılar dönüşümlü "
            "olduğu için tek başına bu boyutu kurtarmaz; kısa doğal tepki de tek başına kusur değildir.\n"
            "- rhythm: Gerçek söz alma blokları doğal mı, yoksa 1 cümlelik mekanik kadın-erkek salınımı mı? Bitişik aynı-speaker segmentlerini tek blok say; bir uzun düşünce ve kısa/uzun cevap doğaldır. Kısa tepki veya kısa video tek başına kusur değildir.\n"
            "- payoff: Final, açılışın somut vaadini gerçekten karşılıyor mu? Yalnızca kapanış sorusu/callback etiketi payoff değildir. "
            "Final, açılıştaki SOMUT ayrıntıya dönüp onun sonucunu söylemiyorsa (sadece genel bir yorum veya yorum çağrısı varsa) "
            "bu boyut 6'nın altındadır.\n"
            "Genel `score` ayrıca verilsin; hiçbir genel puan tek bir kritik boyutun eksiğini örtemez. `approved` ancak genel puan en az 7 ve HER boyut en az 6 ise true olabilir. Redde `feedback`, başarısız boyutu ve uygulanabilir düzeltmeyi kısa söylesin. Sabit tur/cümle şablonu önerme, Fact Lock dışına çıkma.\n"
            "EKSEN VE KANIT DENETİMİ (boyutlara EK bir boyut değil): aşağıda anlatı ekseni ve gözlem/çıkarım sınırı veriliyor. "
            "Eksen 'gorsel_olay' ise metin videoda görülen olayı anlatmalı; görüntüdeki etkinin NEDENİNİ (malzeme, kaplama, film, "
            "sistem adı) doğrulanmış kaynak yokken kesin dille açıklıyorsa script kanıtsız iddia kurmuş demektir: approved=true verme, "
            "feedback'te bu iddiayı ve yerine ne konacağını söyle. Eksen 'gorsel_olay' diye metni zorla tekniksizleştirme; gözlemlenebilir "
            "ayrıntı, şaşkınlık ve doğal komiklik değerli içeriktir. İki konuşmacı aynı olayı bağımsız iki monolog gibi anlatıyorsa "
            "dialogue_reciprocity düşük olmalı; sabit tur/cümle sayısı, zorunlu kısa tepki veya mekanik uzun blok önerme."
        )
        if rhythm and rhythm.get("not_measured"):
            # Ölçüm yapılamadı: oran YOK. "0%" yazmak ölçülmemiş metni
            # "oranlar sıfır" gibi gösterip Critic'i yanıltıyordu.
            prompt += (
                "\n\nDETERMİNİSTİK RİTİM ÖLÇÜMÜ YAPILAMADI: metinde ölçülebilir anlamlı "
                f"söz alma bulunamadı ({rhythm.get('total_words', 0)} kelime; tamamı kısa tepki veya "
                "etiket). Oran bilgisi YOKTUR (tek-cümle/geçiş oranı hesaplanmadı). "
                "Bunu doğallık kanıtı sayma: bloklar yalnız kısa tepkilerden kuruluyorsa ve "
                "düşünce geliştirmiyorsa rhythm ve dialogue_reciprocity boyutlarını 6'nın altında puanla."
            )
        elif rhythm and not rhythm["passed"]:
            prompt += (
                "\n\nDETERMİNİSTİK RİTİM ÖLÇÜMÜ DE FAIL: "
                f"{rhythm['turn_count']} anlamlı blok, tek-cümle oranı {rhythm['single_sentence_ratio']:.0%}, "
                f"konuşmacı değişim oranı {rhythm['alternation_ratio']:.0%}."
            )
        elif rhythm and rhythm.get("exception_reason") and not rhythm.get("not_measured"):
            # Kısa metinler ritim kapısından muaf geçer; bu durumda mekanik
            # tek-cümleli salınımı YALNIZ Critic yakalayabilir.
            prompt += (
                "\n\nNOT — RİTİM KAPISI MUAFİYETİ: bu metin kısa olduğu için "
                f"({rhythm.get('exception_reason')}) deterministik ritim kapısına takılmadı; "
                f"tek-cümle oranı {rhythm.get('single_sentence_ratio', 0):.0%}, "
                f"geçiş oranı {rhythm.get('alternation_ratio', 0):.0%}. "
                "Kısa olması onu otomatik olarak doğal yapmaz: bloklar tek cümlelik ve kesintisiz "
                "kadın-erkek salınımıysa rhythm boyutunu 6'nın altında puanla. Buna karşılık gerçek kısa "
                "tepkiler ('Oha!', 'Yok artık!') ve birkaç tamamlanmış blok kusur değildir."
            )
        schema = CRITIC_SCHEMA
        label = "🔥 Critic Ajan (Ölçülebilir dramaturji değerlendirmesi)"
    else:
        # SOLO, PR #13'teki scalar Critic sözleşmesini korur.
        prompt = (
            "Sen trol, şüpheci ve zor beğenen bir Türk izleyicisisin. Bu senaryoyu oku.\n"
            "Robotik mi? Sıkıcı mı? Sonundaki soru yorum yaptıracak kadar kışkırtıcı mı?\n"
            "Karakterler metni sırayla okuyormuş gibi mi (cümleler tek tek, kadın-erkek-kadın mekanik salınımında), yoksa gerçekten atışıp kendi istediklerini söylüyorlar gibi mi? "
            "İki konuşmacı varsa: Her biri düşüncesini tamamlayabiliyor mu, yoksa 1/1 ya da 1/2/1 cümle paslaşmasına mı sıkışmış? "
            "3-5 cümlelik veya daha uzun, anlamlı bir söz alma kusur değildir; kısa videoda uzun tur zorunlu değildir. "
            "Cevap gerçekten önceki kişinin kaygısına/iddiasına gerekçeli karşılık mı, yoksa kelime tekrarından sonra bağımsız anlatım mı? "
            "Kısa tepki replikleri, atışma, eşit konuşma payı veya sürekli etiket değişimi zorunlu DEĞİL; eksiklikleri tek başına red gerekçesi değildir. "
            "Aynı konuşmacının ardışık segmentlerini tek söz alma olarak değerlendir; JSON'u bölerek sahte ritim yaratmayı önerme.\n"
            "Eğer 10 üzerinden 7 veya üzeriyse approved: true yap.\n"
            "Değilse approved: false yap ve SADECE NET BİR REVİZE TALİMATI (feedback) ver. Uzatma."
        )
        if qa_geri_bildirimi:
            prompt += (
                "\n\nBAĞLAM: Bu senaryo, Final QA'nın aşağıdaki gerekçelerle reddettiği önceki sürümün "
                "düzeltilmiş hâlidir. Bu sorunlar gerçekten giderilmiş mi, onu da değerlendir; giderilmemişse "
                "approved: false ver. Revize talimatın bu düzeltmeleri GERİ ALDIRMAMALI ve doğrulanmamış "
                "iddia, rakam ya da özellik ekletmemeli:\n"
                f"{qa_geri_bildirimi}"
            )
        schema = CRITIC_SCALAR_SCHEMA
        label = "🔥 Critic Ajan (Trol İzleyici Eleştirisi)"
    if duo_mode and qa_geri_bildirimi:
        prompt += (
            "\n\nBAĞLAM: Final QA önceki sürümde aşağıdaki sorunları buldu. Bu sürümde gerçekten giderilip giderilmediğini ayrıca kontrol et; "
            "giderilmediyse onaylama. Düzeltmeyi geri alma veya doğrulanmamış iddia/rakam/özellik ekletme:\n"
            f"{qa_geri_bildirimi}"
        )
    # Eksen kilidi + gözlem/çıkarım sınırı yalnız DUO değerlendirmesine eklenir;
    # SOLO sözleşmesi (scalar critic) değişmeden kalır.
    if duo_mode:
        prompt += anlati_ekseni_talimati(video_state, fact_state, mod=mod)
    content = girdi_birlestir(
        durumu_metne_donustur('HOOK', hook_state),
        durumu_metne_donustur('SCRIPT', script_state),
        gozlem_ayrim_bloku(video_state, fact_state) if duo_mode else "",
    )
    return _run_timed(
        log, label,
        lambda: router.metin_uret(content, prompt, schema, log, arama_kullan=False),
    )


def _metadata_editorial_ozeti(editorial_state):
    """Metadata'ya yalnız seçilmiş ana açı için gereken kısa editorial bağlamı ver."""
    editorial = _object_state_or_empty(editorial_state)
    if not editorial:
        return {}
    summary = {
        key: editorial[key]
        for key in (
            "selected_story_category", "core_story", "selection_rationale",
            "why_it_matters", "primary_facts", "audience_trigger",
        )
        if editorial.get(key) not in (None, "", [])
    }
    options = editorial.get("story_options")
    try:
        index = int(editorial.get("selected_story_index"))
    except (TypeError, ValueError):
        index = -1
    if isinstance(options, list) and 0 <= index < len(options) and isinstance(options[index], dict):
        selected = options[index]
        summary["selected_story"] = {
            key: selected[key]
            for key in ("isim", "kategori", "dayanak")
            if selected.get(key) not in (None, "")
        }
    return summary


def _metadata_gen_calistir(
    router, script_state, hook_state, fact_state, log, ton=None,
    production_notes="", editorial_state=None,
):
    kullanici_notu = kullanici_notu_temizle(production_notes)
    # Caption + hashtag kuralları caption_prompt.txt'teki TEK KAYNAK prompttan
    # gelir (700-850 karakter, TAM 5 hashtag, Fact Lock sınırları, artifact yasağı)
    # + reels_baslik talimatı. Asıl Metadata ajanı da artık seçilmiş editorial
    # açıyı görür; model/API çağrısı veya seri bağımlılık eklenmez.
    prompt = (
        metadata_promptunu_olustur(ton) + vergi_kilidi_talimati(fact_state) + fiyat_talimati(fact_state)
        + kullanici_notu_kurallari(kullanici_notu)
    )
    editorial_summary = _metadata_editorial_ozeti(editorial_state)
    content = girdi_birlestir(
        durumu_metne_donustur('HOOK', hook_state),
        durumu_metne_donustur('SCRIPT', script_state),
        durumu_metne_donustur('EDITORIAL BRIEF (seçilmiş ana açı)', editorial_summary),
        durumu_metne_donustur('FACT LOCK', fact_state),
        kullanici_notu_icerik(kullanici_notu)
    )
    return _run_timed(
        log, "🏷️ Metadata Generator Ajan (Başlık & Caption)",
        lambda: router.metin_uret(content, prompt, METADATA_GEN_SCHEMA, log, arama_kullan=False),
    )


def _critic_karari_gecerli_mi(durum):
    """Critic adaya GERÇEK bir karar (approved/rejected) verdi mi?

    `unverified` (API hatası/geçersiz yanıt) ve `skipped` durumlarında
    değerlendirme YOKTUR; puan ve boyut üretilmemiştir. Bu ayrım hem aday
    teşhisinde hem raporda korunur.
    """
    if not isinstance(durum, dict):
        return False
    return str(durum.get("status") or "").strip().lower() in {"approved", "rejected"}


def _critic_yanitini_dogrula(critic_state, mod="DUO"):
    """Critic yanıtını doğrular; yeni boyutlu sözleşme yalnızca DUO içindir.

    SOLO mevcut PR #13 scalar Critic sözleşmesini ve skor/onay tutarlılığını
    korur. DUO'da her kritik boyutun gerekçesi ve eşiği ayrıca doğrulanır.
    """
    if critic_state is None or (isinstance(critic_state, str) and not critic_state.strip()):
        return None, "empty_response"
    if isinstance(critic_state, str):
        try:
            critic_state = json.loads(critic_state.strip())
        except (TypeError, ValueError, json.JSONDecodeError):
            return None, "parse_error"
    if not isinstance(critic_state, dict):
        return None, "schema_error"
    if not critic_state:
        return None, "empty_response"

    mode = str(mod or "DUO").strip().upper()
    duo_mode = mode not in {"SOLO_FEMALE", "SOLO_MALE"}
    schema = CRITIC_SCHEMA if duo_mode else CRITIC_SCALAR_SCHEMA
    required_fields = ("score", "dimensions", "approved", "feedback") if duo_mode else ("score", "approved", "feedback")
    if any(field not in critic_state for field in required_fields):
        return None, "missing_fields"
    try:
        validate_structured_output(critic_state, schema, "Critic")
    except StructuredOutputValidationError:
        return None, "schema_error"

    score = critic_state.get("score")
    approved = critic_state.get("approved")
    # bool bir int alt sınıfıdır; puan olarak kabul edilmemeli.
    if type(score) is not int or not 1 <= score <= 10 or type(approved) is not bool:
        return None, "schema_error"

    if not duo_mode:
        if (score >= CRITIC_ONAY_ESIGI) != approved:
            return None, "inconsistent_decision"
        return critic_state, None

    dimensions = critic_state.get("dimensions") or {}
    required_dimensions = list(CRITIC_BOYUT_ETIKETLERI)
    dimension_failures = []
    for name in required_dimensions:
        detail = dimensions.get(name) or {}
        reason = str(detail.get("reason") or "").strip()
        if not reason:
            return None, "schema_error"
        boyut_puani = detail.get("score")
        if type(boyut_puani) is not int or not 1 <= boyut_puani <= 10:
            return None, "schema_error"
        if boyut_puani < CRITIC_BOYUT_ONAY_ESIGI:
            dimension_failures.append({
                "dimension": name,
                "label": CRITIC_BOYUT_ETIKETLERI[name],
                "score": boyut_puani,
                "reason": reason,
            })

    genel_puan_yeterli = score >= CRITIC_ONAY_ESIGI
    boyutlar_yeterli = not dimension_failures
    expected_approval = genel_puan_yeterli and boyutlar_yeterli
    if approved != expected_approval:
        # Kritik bir boyut başarısızken yanlış `true`, geçerli bir red olarak
        # normalize edilir ve o boyuta özel Writer feedback'i üretir.
        if approved is True and not boyutlar_yeterli:
            approved = False
        else:
            return None, "inconsistent_decision"

    state = dict(critic_state)
    state["approved"] = approved
    state["dimension_failures"] = dimension_failures
    if dimension_failures:
        notes = [
            f"{item['label']} {item['score']}/10: {item['reason']}"
            for item in dimension_failures
        ]
        state["feedback"] = (
            "Başarısız kritik boyut(lar): " + "; ".join(notes)
            + ". Yalnız bu açığı, Fact Lock dışına çıkmadan düzelt."
        )[:900]
    elif not approved and not str(state.get("feedback") or "").strip():
        weakest = min(required_dimensions, key=lambda name: dimensions[name]["score"])
        weakest_reason = str(dimensions[weakest].get("reason") or "").strip()
        state["feedback"] = (
            f"Genel senaryo puanı {score}/10. En zayıf uygulanabilir boyut "
            f"{CRITIC_BOYUT_ETIKETLERI[weakest]} ({dimensions[weakest]['score']}/10): "
            f"{weakest_reason} Bu bulguyu Fact Lock dışına çıkmadan düzelt."
        )[:900]
    return state, None


def _critic_skoru(critic_state):
    state = _object_state_or_empty(critic_state)
    score = state.get("score")
    if type(score) is not int or not 1 <= score <= 10:
        return None
    return float(score)


def _critic_onayladi_mi(critic_state, mod="DUO"):
    state, error = _critic_yanitini_dogrula(critic_state, mod=mod)
    return bool(error is None and state["approved"] and state["score"] >= CRITIC_ONAY_ESIGI)


def _critic_kayitli_onay_gecerli_mi(critic, mod="DUO"):
    """Kayıtlı DUO onayında boyutları, SOLO'da PR #13 scalar kararı doğrula."""
    if not isinstance(critic, dict) or critic.get("status") != "approved":
        return False
    score = critic.get("score")
    evaluations = critic.get("evaluations")
    if not (
        type(score) is int and CRITIC_ONAY_ESIGI <= score <= 10
        and critic.get("approved") is True
        and type(evaluations) is int and 1 <= evaluations <= (2 if str(mod or "DUO").strip().upper().startswith("SOLO_") else 3)
    ):
        return False
    mode = str(mod or "DUO").strip().upper()
    if mode in {"SOLO_FEMALE", "SOLO_MALE"}:
        return True

    dimensions = critic.get("dimensions")
    if not isinstance(dimensions, dict):
        return False
    for name in CRITIC_BOYUT_ETIKETLERI:
        detail = dimensions.get(name)
        if not isinstance(detail, dict):
            return False
        value = detail.get("score")
        reason = detail.get("reason")
        if (
            type(value) is not int
            or value < CRITIC_BOYUT_ONAY_ESIGI
            or value > 10
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            return False
    return True


def _critic_hata_nedeni(exc):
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


def _critic_kontrolu(router, script_state, hook_state, log, qa_geri_bildirimi, evaluation, mod="DUO", video_state=None, fact_state=None, ritim_sonucu=None):
    """Critic'i mevcut isteğe bağlı-ajan yük politikasıyla çalıştırır; sonuç asla fail-open değildir."""
    if _asiri_yukte_atla_mi(router, atlanabilir=True):
        log("⏭️ 🔥 Critic Ajan atlandı: API yakın zamanda aşırı yük verdi; senaryo onaylanmadı.")
        _stage(log, "critic", "skipped", "Aşırı yük nedeniyle atlandı (onaylanmadı)",
               meta={"call_status": "skipped", "outcome": "overload_skip"})
        _ajan_gozlemi(router, log, "critic", "skipped", "overload_skip", skip_reason="overload_skip")
        return {"status": "skipped", "reason": "overload_skip", "evaluations": 0}
    try:
        with _istege_bagli_router_baglami(router):
            raw_state, _model = _critic_calistir(
                router, script_state, hook_state, log,
                qa_geri_bildirimi=qa_geri_bildirimi, mod=mod,
                video_state=video_state, fact_state=fact_state,
                ritim_sonucu=ritim_sonucu,
            )
    except Exception as exc:
        reason = _critic_hata_nedeni(exc)
        log(
            f"⚠️ 🔥 Critic Ajan kullanılamadı ({reason}); senaryo onaylanmadı: "
            f"{type(exc).__name__}: {str(exc)[:160]}"
        )
        _stage(log, "critic", "failed" if reason == "api_error" else "unverified",
               f"Doğrulanamadı ({reason}); onaylanmadı",
               meta={"call_status": "failed" if reason == "api_error" else "completed",
                     "outcome": reason, "error_type": type(exc).__name__})
        _ajan_gozlemi(router, log, "critic", "called", reason, error_type=type(exc).__name__)
        return {"status": "unverified", "reason": reason, "evaluations": evaluation}

    state, reason = _critic_yanitini_dogrula(raw_state, mod=mod)
    if reason is not None:
        log(f"⚠️ Critic yanıtı geçersiz ({reason}); senaryo onaylanmadı.")
        _stage(log, "critic", "unverified", f"Çağrı tamamlandı; yanıt geçersiz ({reason}), onaylanmadı",
               meta={"call_status": "completed", "outcome": reason})
        return {"status": "unverified", "reason": reason, "evaluations": evaluation}
    if state["approved"]:
        reason = ""
    elif state.get("dimension_failures"):
        reason = "critical_dimension_failed"
    elif state["score"] < CRITIC_ONAY_ESIGI:
        reason = "score_below_threshold"
    else:
        reason = "critic_rejected"
    _stage(log, "critic", "done" if state["approved"] else "warning",
           f"Onaylandı (skor {state['score']})" if state["approved"] else f"Reddedildi ({reason}, skor {state['score']})",
           meta={"call_status": "completed", "outcome": "approved" if state["approved"] else "rejected", "reason": reason})
    _ajan_gozlemi(router, log, "critic", "called", "valid_response")
    result = {
        "status": "approved" if state["approved"] else "rejected",
        "reason": reason,
        "score": state["score"],
        "approved": state["approved"],
        "feedback": state["feedback"],
        "evaluations": evaluation,
    }
    if str(mod or "DUO").strip().upper() not in {"SOLO_FEMALE", "SOLO_MALE"}:
        result["dimensions"] = state["dimensions"]
        result["dimension_failures"] = state.get("dimension_failures", [])
    return result


def _hook_fallback(editorial_state):
    """Hook ajanı geçici olarak kullanılamazsa Editorial brief'ten güvenli kanca türetir."""
    editorial = _object_state_or_empty(editorial_state)
    territories = editorial.get("potential_hook_territories")
    ilk = ""
    if isinstance(territories, list):
        ilk = next((str(x).strip() for x in territories if str(x).strip()), "")
    elif isinstance(territories, str):
        ilk = territories.strip()
    core_story = str(editorial.get("core_story") or "").strip()
    basliklar = kapak_basliklarini_normalize_et(None, editorial, {}, {"ilk_3_saniye_kanca": ilk or core_story})
    return {
        "secilen_sablon": "Ters_Kose",
        "kapak_basliklari": basliklar,
        "kapak_metni": basliklar[0]["ust"] if basliklar else " ".join((ilk or core_story).split()[:4]),
        "ilk_3_saniye_kanca": ilk or core_story,
    }


def _kapak_basliklarini_hazirla(hook_state, editorial_state, detective_state, log, ajan_basarili=True):
    """Hook ajanının kapak setini kurala göre doğrular; eksikse 5'e tamamlar ve
    hook_state'i güncellenmiş kapak seti ile döndürür (ana == ust)."""
    hook_state = dict(_object_state_or_empty(hook_state))
    ham = hook_state.get("kapak_basliklari") or hook_state.get("kapak_metni") or ""
    if ajan_basarili:
        basliklar = kapak_basliklarini_normalize_et(ham, editorial_state, detective_state, hook_state, log)
    else:
        # Hook ajanı düştü: set yerel fallback'ten geliyor; logda "Hook ajanı 5
        # geçerli alternatif verdi" diye yanıltıcı rapor verilmez.
        basliklar = kapak_basliklarini_normalize_et(ham, editorial_state, detective_state, hook_state)
        log(f"⚠️ Kapak başlıkları: Hook ajanı kullanılamadı; {len(basliklar)} alternatif Editorial/Detective verisinden yerel olarak üretildi.")
    hook_state["kapak_basliklari"] = basliklar
    hook_state["kapak_metni"] = basliklar[0]["ust"] if basliklar else str(hook_state.get("kapak_metni") or "")
    log("🎯 Kapak başlıkları (Üst/Alt) hazır:\n" + kapak_basliklarini_metne_dok(basliklar))
    return hook_state, basliklar


def _turkiye_ilgi_kancasi_getir(fact_state):
    """Fact Lock'taki en yüksek önem puanlı Türkiye ilgi sinyalini güvenli anlatımla döndürür."""
    sinyaller = (fact_state or {}).get("turkiye_ilgi_sinyalleri") if isinstance(fact_state, dict) else []
    if not isinstance(sinyaller, list):
        return ""
    en_iyi = None
    for s in sinyaller:
        if not isinstance(s, dict):
            continue
        try:
            puan = float(s.get("onem_puani") or 0)
        except (TypeError, ValueError):
            puan = 0.0
        if en_iyi is None or puan > en_iyi[0]:
            en_iyi = (puan, s)
    if en_iyi is None:
        return ""
    return str(en_iyi[1].get("guvenli_anlatim") or en_iyi[1].get("bulgu") or "").strip()


class _HazirSonuc:
    """Future benzeri: arka plan iş parçacığı açılamazsa senkron sonuç taşır."""

    def __init__(self, value=None, exc=None):
        self._value, self._exc = value, exc

    def result(self, timeout=None):
        if self._exc is not None:
            raise self._exc
        return self._value

    def cancel(self):
        return False


def _arka_plan_baslat(fn, ad):
    """fn'i tek iş parçacıklı havuzda başlatır; havuz açılamazsa senkron çalıştırır."""
    try:
        havuz = ThreadPoolExecutor(max_workers=1, thread_name_prefix=ad)
    except Exception:
        try:
            return _HazirSonuc(fn())
        except Exception as exc:  # pragma: no cover
            return _HazirSonuc(exc=exc)
    future = havuz.submit(fn)
    havuz.shutdown(wait=False)
    return future


def _metadata_arka_planda_baslat(
    router, script_state, hook_state, fact_state, log, ton=None,
    production_notes="", editorial_state=None,
):
    def _calistir():
        _stage(log, "caption", "running", "Metadata üretimi")
        return _istege_bagli_ajan(
            log, "🏷️ Metadata Generator Ajan",
            lambda: _metadata_gen_calistir(
                router, script_state, hook_state, fact_state, log, ton=ton,
                production_notes=production_notes, editorial_state=editorial_state,
            ),
            {},
            router=router,
            atlanabilir=True,
        )

    return _arka_plan_baslat(_calistir, "metadata")


def _metadata_sonucu_al(future, log):
    try:
        state, _ = future.result()
    except Exception as exc:
        log(f"⚠️ 🏷️ Metadata Generator Ajan kullanılamadı; güvenli varsayılanla devam ediliyor: {type(exc).__name__}: {str(exc)[:160]}")
        return {}
    return _object_state_or_empty(state)


# --- Ana döngü -----------------------------------------------------------------

def _mod_coz(mod_karari):
    """mod_karari dict veya (arka planda hesaplanan karar için) dict döndüren
    callable olabilir; geçerli mod adına indirger (varsayılan DUO)."""
    if callable(mod_karari):
        try:
            mod_karari = mod_karari()
        except Exception:
            mod_karari = {}
    mod = str((mod_karari or {}).get("mode") or "DUO").strip().upper() if isinstance(mod_karari, dict) else "DUO"
    return mod if mod in {"DUO", "SOLO_FEMALE", "SOLO_MALE"} else "DUO"


def _hook_uret(router, detective_state, fact_state, editorial_state, log, geri_bildirim="", production_notes=""):
    """Hook ajanını çalıştırır ve kapak setini kurala göre 5 Üst/Alt'a tamamlar."""
    hook_state, hook_model = _istege_bagli_ajan(
        log, "🪝 Hook Generator Ajan",
        lambda: _hook_gen_calistir(router, detective_state, fact_state, editorial_state, log, geri_bildirim=geri_bildirim, production_notes=production_notes),
        _hook_fallback(editorial_state),
        router=router,
    )
    ajan_basarili = hook_model not in ("hata", "atlandi")
    if not str(hook_state.get("kapak_metni") or "").strip() and not hook_state.get("kapak_basliklari"):
        hook_state = {**_hook_fallback(editorial_state), **{k: v for k, v in hook_state.items() if v}}
        ajan_basarili = False
    # [Kural: Reels Kapak Yazısı Formatı] — her zaman 5 Üst/Alt alternatifi.
    hook_state, basliklar = _kapak_basliklarini_hazirla(hook_state, editorial_state, detective_state, log, ajan_basarili=ajan_basarili)
    return hook_state, basliklar, ajan_basarili


def _kapak_alanlarini_guncelle(reels_state, hook_state, kapak_basliklari, ilk_uc_saniye=None):
    reels = dict(_object_state_or_empty(reels_state))
    secili = kapak_basliklari[0] if kapak_basliklari else {"ust": hook_state.get("kapak_metni", ""), "alt": ""}
    reels["kapak_basliklari"] = [dict(x) for x in kapak_basliklari]
    reels["hook_families"] = [{
        "kapak_ana": secili.get("ust", ""),
        "kapak_alt": secili.get("alt", ""),
        "ilk_uc_saniye": hook_state.get("ilk_3_saniye_kanca", "") if ilk_uc_saniye is None else ilk_uc_saniye,
    }]
    return reels


def _kapak_kurtarmayi_uygula(future, reels_state, baglam, log):
    """Hook ajanı ilk denemede düştüyse Script/TTS ile paralel yapılan ikinci
    denemenin sonucunu alır; başarılıysa şablon kapakları model kapaklarıyla
    değiştirir. Seslendirmenin açılışı (ilk_uc_saniye) değişmez: o senaryo
    zaten seslendirildi."""
    if future is None:
        return reels_state
    try:
        hook_state, basliklar, basarili = future.result()
    except Exception as exc:
        log(f"⚠️ Kapak kurtarma denemesi hata verdi; yerel kapak seti korunuyor: {type(exc).__name__}: {str(exc)[:160]}")
        return reels_state
    if not basarili or not basliklar:
        log("⚠️ Kapak kurtarma: Hook ajanı ikinci denemede de yanıt vermedi; yerel kapak seti korunuyor.")
        return reels_state
    baglam["hook_state"] = hook_state
    baglam["hook_ajan_basarili"] = True
    ilk = ((_object_state_or_empty(reels_state).get("hook_families") or [{}])[0] or {}).get("ilk_uc_saniye")
    log("✅ Kapak kurtarma: Hook ajanı ikinci denemede yanıt verdi; kapak başlıkları model çıktısıyla güncellendi.")
    return _kapak_alanlarini_guncelle(reels_state, hook_state, basliklar, ilk_uc_saniye=ilk)


def kapaklari_yeniden_uret(router, reels_state, baglam, fact_state, editorial_state, log, qa_geri_bildirimi=""):
    """Yalnız COVER_FAIL için: kapak başlıkları seslendirmeye gömülü değildir;
    Script + TTS yeniden üretilmeden sadece Hook ajanı QA geri bildirimiyle
    tekrar çalıştırılır. reels_state'in kapak alanları güncellenmiş kopyasını döndürür."""
    baglam = baglam if isinstance(baglam, dict) else {}
    detective_state = baglam.get("detective_state") or {}
    hook_state, kapak_basliklari, basarili = _hook_uret(router, detective_state, fact_state, editorial_state, log, geri_bildirim=qa_geri_bildirimi)
    onceki = _object_state_or_empty(reels_state).get("kapak_basliklari")
    if not basarili and onceki and baglam.get("hook_ajan_basarili", True):
        # Yenileme düştü: modelin önceki kapak seti yerel şablonla EZİLMEZ.
        log("⚠️ Kapak yenilemesi: Hook ajanı yanıt vermedi; önceki model kapak seti korunuyor.")
        return reels_state
    baglam["hook_state"] = hook_state
    baglam["hook_ajan_basarili"] = basarili
    # Seslendirme değişmediği için açılış kancası (ilk_uc_saniye) korunur.
    ilk = ((_object_state_or_empty(reels_state).get("hook_families") or [{}])[0] or {}).get("ilk_uc_saniye")
    return _kapak_alanlarini_guncelle(reels_state, hook_state, kapak_basliklari, ilk_uc_saniye=ilk)


def agentic_icerik_uretimi(router, video_state, fact_state, editorial_state, sure_saniye, ton, legacy_voice, log, mod_karari=None, baglam=None, qa_geri_bildirimi="", production_notes=""):
    """4 Ajanlı Viral Üretim Döngüsü (Kelime ve TTS Süre Güvenlik Duvarlı).

    mod_karari: dict veya dict döndüren callable. Callable ise yalnızca Script
      Writer'dan hemen önce çözülür; böylece anlatım modu kararı Detective/Hook
      ile PARALEL hesaplanabilir.
    baglam: (isteğe bağlı, giriş/çıkış) dict. Detective/Hook çıktıları buraya
      yazılır; QA yenilemesinde yeniden kullanılır (aynı veriyle tekrar
      çağrılmaz). baglam["hook_yenile"] True ise Hook yeniden üretilir.
    qa_geri_bildirimi: Final QA'nın reddetme gerekçeleri; Script Writer'a ve
      Critic'e verilir (Critic QA düzeltmelerini denetler, geri aldırmaz).
    production_notes: Kullanıcının videoyla birlikte gönderdiği açıklama. Dört
      ajanın HEPSİNE taşınır (eski sürümde pipeline bu değeri alıp hiçbir ajana
      vermiyordu); öncelik kuralları core.prompts'ta tek kaynaktan gelir.

    Dönüş (9'luplü):
      (reels_state, model, duo_plan, duo_script, ses_basarili,
       kullanilan_ses_modeli, ses_modu, ses_dosyasi, metadata_state)
    """
    baglam = baglam if isinstance(baglam, dict) else {}
    tts_history = baglam.get("tts_measurements")
    if not isinstance(tts_history, list):
        tts_history = baglam["tts_measurements"] = []
    kullanici_notu = kullanici_notu_temizle(production_notes)
    hedef, minimum, maksimum, _, _ = _reels_kelime_ayarlarini_hazirla(sure_saniye, KELIME_HIZI_ORANI)
    hedef_kelime_bilgisi = f"Hedef {hedef} kelime. Kesin aralık {minimum}-{maksimum} kelime."

    # 1. Detective (veri değişmez; QA yenilemesinde bağlamdan yeniden kullanılır,
    # API yoğunsa atlanır)
    # Yalnız BAŞARILI Detective çıktısı yeniden kullanılır; ilk turda düştüyse
    # (boş varsayılan) QA yenilemesinde yeniden denenir.
    if "detective_state" in baglam and baglam.get("detective_basarili", True):
        detective_state = _object_state_or_empty(baglam.get("detective_state"))
        log("♻️ Detective çıktısı önceki turdan yeniden kullanılıyor (API çağrısı yok).")
    else:
        detective_state, detective_model = _istege_bagli_ajan(
            log, "🕵️ Detective Ajan",
            lambda: _detective_calistir(router, video_state, fact_state, editorial_state, log, production_notes=kullanici_notu),
            {},
            router=router,
            atlanabilir=True,
        )
        baglam["detective_state"] = detective_state
        baglam["detective_basarili"] = detective_model not in ("hata", "atlandi")

    # 2. Hook Gen — kapak seti burada üretilir. QA yenilemesinde başarılı Hook
    # yeniden kullanılır; ancak QA kanca/kapak/gerçeklik sorunu bildirdiyse
    # (hook_yenile) ya da önceki Hook yerel yedekten geldiyse yeniden üretilir.
    kapak_kurtarma = None
    onceki_hook = baglam.get("hook_state")
    onceki_hook_basarili = baglam.get("hook_ajan_basarili", True)
    if onceki_hook and not baglam.get("hook_yenile") and onceki_hook_basarili:
        hook_state = dict(onceki_hook)
        kapak_basliklari = [dict(x) for x in (hook_state.get("kapak_basliklari") or []) if isinstance(x, dict)]
        log("♻️ Hook/kapak seti önceki turdan yeniden kullanılıyor (API çağrısı yok).")
    else:
        hook_geri_bildirimi = qa_geri_bildirimi if baglam.get("hook_yenile") else ""
        hook_state, kapak_basliklari, hook_basarili = _hook_uret(
            router, detective_state, fact_state, editorial_state, log,
            geri_bildirim=hook_geri_bildirimi, production_notes=kullanici_notu,
        )
        if not hook_basarili and onceki_hook and onceki_hook_basarili:
            # Yenileme düştü: modelin önceki kancası yerel şablondan iyidir.
            log("⚠️ Hook yenilemesi yanıt vermedi; önceki model kancası/kapak seti korunuyor.")
            hook_state = dict(onceki_hook)
            kapak_basliklari = [dict(x) for x in (hook_state.get("kapak_basliklari") or []) if isinstance(x, dict)]
            hook_basarili = True
        baglam["hook_state"] = hook_state
        baglam["hook_ajan_basarili"] = hook_basarili
        baglam["hook_yenile"] = False
        if not hook_basarili:
            # Kapak başlıkları seslendirmeye gömülü değil: Hook ajanı Script +
            # Critic + TTS ile PARALEL bir kez daha denenir; yanıt verirse şablon
            # kapaklar model kapaklarıyla değiştirilir (kritik yolda bekleme yok).
            log("🪝 Kapak kurtarma: Hook ajanı Script/TTS ile paralel olarak yeniden deneniyor...")
            kapak_kurtarma = _arka_plan_baslat(
                lambda: _hook_uret(router, detective_state, fact_state, editorial_state, log, geri_bildirim=hook_geri_bildirimi, production_notes=kullanici_notu),
                "kapak-kurtarma",
            )

    # Video hattında mod önceden tahmin edilmez: iki formatın gerçek adayları
    # değerlendirilir. Eski doğrudan agentic çağrıları aynı sözleşmeyle kalır.
    secim = None
    if baglam.get("dual_format_selection"):
        from core.candidate_selection import select_candidates, select_remaining
        solo_mode = "SOLO_MALE" if str(legacy_voice).strip().lower() == "charon" else "SOLO_FEMALE"
        onceki_secim = baglam.get("candidate_selection")
        is_reselection = bool(qa_geri_bildirimi and isinstance(onceki_secim, dict))
        _stage(log, "candidates", "running",
               "QA reddi sonrası alternatif finalist seçimi" if is_reselection else "Aday üretimi ve seçimi",
               meta={"trigger": "qa_reselection" if is_reselection else "initial"})
        if is_reselection:
            secim = select_remaining(router, onceki_secim, video_state, fact_state, log, qa_geri_bildirimi)
        else:
            secim = select_candidates(router, video_state, fact_state, editorial_state,
                                       hook_state, detective_state, sure_saniye, solo_mode, log,
                                       production_notes=kullanici_notu, qa_feedback=qa_geri_bildirimi)
        secim_status = str(secim.get("status") or "Bilinmiyor")
        secim_decision = secim.get("decision") if isinstance(secim.get("decision"), dict) else {}
        secim_source = str(secim_decision.get("source") or "")
        kazanan_id = ((secim.get("selected") or {}).get("id") if isinstance(secim.get("selected"), dict) else None) or ""
        if secim_status == "approved" and secim_source == "deterministic_fallback":
            _stage(log, "candidates", "warning",
                   f"Onaylandı (deterministik seçici yedek{': ' + kazanan_id if kazanan_id else ''})",
                   meta={"outcome": "approved_deterministic_selector", "source": secim_source, "candidate_id": kazanan_id})
        elif secim_status == "approved":
            _stage(log, "candidates", "done",
                   f"Onaylandı{': ' + kazanan_id if kazanan_id else ''}",
                   meta={"outcome": "approved", "source": secim_source or "ai", "candidate_id": kazanan_id})
        elif secim_status == "fallback_selected":
            _stage(log, "candidates", "warning",
                   f"Güvenli fallback seçildi{': ' + kazanan_id if kazanan_id else ''}",
                   meta={"outcome": "fallback_selected", "source": secim_source, "candidate_id": kazanan_id})
        else:
            _stage(log, "candidates", "failed", secim_status,
                   meta={"outcome": secim_status, "source": secim_source})
        baglam["candidate_selection"] = secim
        kazanan = secim.get("selected")
        if secim["status"] not in {"approved", "fallback_selected"}:
            # Without an independently verified safe recovery there is no TTS.
            fallback_script = (kazanan or {}).get("script") or {}
            fallback_text = _senaryo_metni(fallback_script)
            fallback_mode = (kazanan or {}).get("mode") or "SOLO_FEMALE"
            summary = {k: v for k, v in secim.items() if k != "selected"}
            summary["winner_id"] = (kazanan or {}).get("id")
            duo_diag, duo_metrics = _selection_duo_bundle(summary, secim, len(tts_history))
            failed_script = {
                "status": "quality_failed", "contract": {"mode": fallback_mode},
                "segments": fallback_script.get("segments") or [], "selection": summary,
                "tts_measurements": list(tts_history), "tts_selected_index": None,
                "quality_failure": {"reason": secim["status"], "target": "VOICEOVER_FAIL"},
            }
            if duo_diag:
                failed_script["candidate_diagnostics"] = duo_diag
                failed_script["production_metrics"] = duo_metrics
            return ({"seslendirme_metni": fallback_text}, "agentic",
                    {"mode": fallback_mode},
                    failed_script,
                    False, None, fallback_mode, "", {})
        mod = kazanan["mode"]
    else:
        # Anlatım modu (arka planda hesaplanıyorsa burada sonucu beklenir).
        mod = _mod_coz(mod_karari)

    son_reels = {}
    son_duo_plan = {}
    son_duo_script = {}
    son_model = 'hata'
    turkiye_kancasi = _turkiye_ilgi_kancasi_getir(fact_state)
    segment_butcesi = _segment_butcesi_olustur(hedef, minimum, maksimum, mod)

    # TTS ve Kelime Güvenlik Döngüsü
    #
    # UZATMA STRATEJİSİ (Eylül 2026: 123 sn video, 355 kelime hedef, model
    # 3 kez denemede 155/150/160 kelime üretti → 1.5x hızlandırmaya rağmen
    # videonun sonu ~25 sn sessiz): "sıfırdan daha uzun yaz" talimatı flash
    # serisinde işe yaramıyor. Kısa senaryo artık TAM YAZIM değil, somut UZATMA
    # göreviyle düzeltiliyor: mevcut replikler birebir korunur, eksik miktar
    # CÜMLE SAYISI olarak verilir (flash kelime sayamaz, cümle sayar), yeni
    # replikler kanıt havuzundan (Fact Lock/Detective/Editorial) beslenir.
    # Uzatma geçersizse (açılış kaybolmuş/kısalma, ortadaki replikler yeniden
    # yazılmış = kopuk senaryo, veya mükerrer replik) önceki senaryo korunur
    # ve kalan denemede tekrar denenir.
    #
    # KAPANIŞ SORUSU (2. tur): soru yalnız `yorum_tetikleyici_soru`
    # alanındadır ve sistem onu seslendirmenin EN SONUNA ekler. Model soruyu
    # son replik olarak da yazarsa `_kapanis_sorusunu_ayristir` replik
    # kopyasını atar: uzatmada soru metnin ortasına gömülmez, seslendirme
    # soruyu iki kez okumaz.
    script_state = {}
    onceki_critic_durumu = None
    duo_candidate_diagnostics = []
    strateji = "yaz"  # "yaz" = sıfırdan/yeniden yaz; "uzat" = mevcut senaryoyu eklemeyle uzat
    kritik_atla = False
    rhythm_check = None
    rhythm_failed = False

    # BULGU D (Ocak 2026): Writer aday bütçesi İŞ GENELİNDE sayılır. Önceki kod
    # aday döngüsünü dış döngünün her turunda (yani her kelime/boş/TTS hatasından
    # sonra) yeniden başlatıyordu: tek bir işte 6 Writer adayı yazılabiliyor ama
    # rapor "3 aday (en fazla 3)" diyordu. Sayaç dış döngüde sıfırlanmaz.
    duo_writer_cagri_sayisi = 0   # Writer çağrısı (API hatası/boş yanıt dahil)
    tts_deneme_sayisi = len(tts_history)  # İş genelindeki TTS denemesi (yeni aday DEĞİLDİR)
    critic_cagri_sayisi = 0       # Critic çağrısı (iş geneli teşhis sayacı)
    # Her reddin gerekçesi birikir; sonraki adaya TÜMÜ birlikte gider.
    geri_bildirim_birikimi = []
    # Ritim redlerinin YAPISAL imzaları (iş geneli). Aynı imza tekrarlandığında
    # Writer'a "aynı yapıyı tekrar üretme" bilgisi sayılabilir talimatla gider;
    # böylece üç aday aynı mekanik dağılımı tekrarlamaz.
    rhythm_imzasi_gecmisi = []

    def _duo_yazma_butcesi_kaldi():
        """DUO'da iş geneli Writer aday bütçesi kaldı mı? (DUO dışında hep True.)"""
        return mod != "DUO" or duo_writer_cagri_sayisi < DUO_MAKS_ADAY

    def _duo_writer_cagrisi_baslat():
        """True ise Writer çağrılabilir; DUO'da her çağrı aday bütçesini tüketir."""
        nonlocal duo_writer_cagri_sayisi
        if mod != "DUO":
            return True
        if duo_writer_cagri_sayisi >= DUO_MAKS_ADAY:
            return False
        duo_writer_cagri_sayisi += 1
        return True

    for deneme in range(VOICE_REGEN_MAX + 1):
        kritik_atla = False
        writer_error = None

        # 3. Script Writer (zorunlu ajan: router'ın aşırı-yük tekrarlarına rağmen
        # düşerse hata yukarı taşınır)
        if secim is not None:
            # Seçici tarafından değerlendirilen birebir metni yeniden yazma.
            script_state = secim["selected"]["script"]
            model_script = secim["selected"].get("writer_model") or "agentic"
        elif strateji == "tts_tekrar":
            # Onaylı metin değişmedi: Writer çağrılmaz, yeni aday sayılmaz.
            # Saklanan Critic onayı bu metin için geçerlidir (aynı metin).
            kritik_atla = True
        elif strateji == "uzat":
            # Kapanış sorusu replik değil: replik listesinde duruyorsa önce
            # çıkar (sistem soruyu en sona ekler) — böylece modelin gördüğü
            # "mevcut senaryo" gövdedir ve soru uzatmada metnin ortasına gömülmez.
            if not _duo_writer_cagrisi_baslat():
                log(
                    f"❌ DUO Writer aday bütçesi tükendi ({duo_writer_cagri_sayisi}/{DUO_MAKS_ADAY}); "
                    "ek replik yazımı yapılmıyor."
                )
                _ajan_gozlemi(router, log, "writer", "skipped", "not_called", skip_reason="writer_budget")
                break
            eski_script = _kapanis_sorusunu_ayristir(dict(script_state), log)
            eski_segments = [seg for seg in (eski_script.get("segments") or []) if isinstance(seg, dict) and str(seg.get("text") or "").strip()]
            eski_parcalar = [str(seg.get("text") or "") for seg in eski_segments]
            onceki_metin = _senaryo_metni(eski_script)
            onceki_adet = _kelime_sayisi(onceki_metin)
            try:
                script_state, model_script = _script_writer_calistir(
                    router, hook_state, detective_state, fact_state, editorial_state,
                    video_state, sure_saniye, log, hedef_kelime_bilgisi=hedef_kelime_bilgisi, mod=mod,
                    qa_geri_bildirimi=qa_geri_bildirimi, hedef_kelime=hedef,
                    mevcut_script=eski_script, mevcut_kelime=onceki_adet, eksik_kelime=hedef - onceki_adet,
                    production_notes=kullanici_notu,
                )
            except Exception as exc:
                if mod != "DUO":
                    raise
                writer_error = exc
                script_state, model_script = {}, "hata"
                log(f"⚠️ DUO Script Writer API hatası: {type(exc).__name__}; aday kalite onayına alınmadı.")
            script_state = _object_state_or_empty(script_state)
            # Model soruyu yeniden replik olarak eklediyse de replik kopyası
            # atılır; kapanış tek sefer, en sonda, alan sorusuyla okunur.
            script_state = _kapanis_sorusunu_ayristir(script_state, log)
            yeni_segments = [seg for seg in (script_state.get("segments") or []) if isinstance(seg, dict) and str(seg.get("text") or "").strip()]
            yeni_metin = _senaryo_metni(script_state)
            # Kabul: uzun + açılış korunmuş + TÜM eski replikler aynı sırada
            # birebir (kopuk senaryo yok) + EKLENTİLER mükerrer değil (korunan
            # eski replikler kontrol dışı — birebir kopya sözleşmedir).
            ek_replikler = _ek_replikler_bul(eski_segments, yeni_segments)
            if not _uzatma_gecerli_mi(onceki_metin, yeni_metin, onceki_adet, _kelime_sayisi(yeni_metin), eski_parcalar=eski_parcalar) \
                    or _tekrarli_replik_var_mi(eski_segments, ek_replikler):
                log("⚠️ Uzatma üretimi geçersiz (açılış/koruma ihlali, kopuk senaryo veya mükerrer replik); önceki senaryo korunuyor.")
                script_state = eski_script
                if deneme >= VOICE_REGEN_MAX:
                    log("⚠️ Kelime aralığı hala düzeltilemedi; en iyi mevcut senaryo ile devam ediliyor.")
                    kritik_atla = True
                else:
                    continue
        else:
            if not _duo_writer_cagrisi_baslat():
                log(
                    f"❌ DUO Writer aday bütçesi tükendi ({duo_writer_cagri_sayisi}/{DUO_MAKS_ADAY}); "
                    "yeni senaryo yazılmıyor."
                )
                _ajan_gozlemi(router, log, "writer", "skipped", "not_called", skip_reason="writer_budget")
                break
            try:
                script_state, model_script = _script_writer_calistir(
                    router, hook_state, detective_state, fact_state, editorial_state,
                    video_state, sure_saniye, log, hedef_kelime_bilgisi=hedef_kelime_bilgisi, mod=mod,
                    qa_geri_bildirimi=qa_geri_bildirimi, hedef_kelime=hedef, segment_butcesi=segment_butcesi,
                    production_notes=kullanici_notu,
                )
            except Exception as exc:
                if mod != "DUO":
                    raise
                writer_error = exc
                script_state, model_script = {}, "hata"
                log(f"⚠️ DUO Script Writer API hatası: {type(exc).__name__}; aday kalite onayına alınmadı.")
            script_state = _object_state_or_empty(script_state)
            # Soru son replik olarak yazıldıysa replik kopyası atılır (bknz.
            # _kapanis_sorusunu_ayristir); seslendirme soruyu iki kez okumaz.
            script_state = _kapanis_sorusunu_ayristir(script_state, log)
        son_model = model_script

        if secim is not None:
            critic_durumu = dict(secim["selected"].get("critic") or {"status": "unverified", "reason": "missing_critic", "evaluations": 0})
            rhythm_check = secim["selected"].get("rhythm_check") or {"passed": True, "reason": "not_duo"}
            rhythm_failed = False
        elif mod == "DUO" and strateji == "tts_tekrar":
            # Aynı onaylı metin için TTS tekrarı: yeni aday YOK, Writer YOK.
            # Kayıtlı onay bu metne aittir ve yeniden kullanılır.
            script_state = _scripti_tts_icin_hazirla(script_state, fact_state, log, mod)
            critic_durumu = {**onceki_critic_durumu, "reused": True}
            log("♻️ TTS yeniden denemesi: onaylı metin değişmedi; Writer/Critic çağrılmıyor.")
        elif mod == "DUO":
            # Kalite adayları VOICE_REGEN_MAX kelime/boş/TTS döngüsünden bağımsızdır.
            # İlk Writer dahil en fazla üç sıfırdan yazılmış aday; her aday kendi
            # normalize edilmiş metniyle ritim ve (ritim geçerse) Critic görür.
            # BULGU D: numaralandırma, liste ve geri bildirim birikimi İŞ GENELİDİR;
            # dış döngü bunları sıfırlamaz (TTS tekrarı aday üretmez).
            # Bu dış tur içindeki ilk aday mı? (Değişmeyen metnin kayıtlı onayı
            # yalnız turun ilk adayında yeniden kullanılabilir.)
            tur_ilk_aday = True
            while len(duo_candidate_diagnostics) < DUO_MAKS_ADAY:
                aday = len(duo_candidate_diagnostics)
                ilk_aday_bu_tur = tur_ilk_aday
                tur_ilk_aday = False
                candidate = {
                    "candidate_number": len(duo_candidate_diagnostics) + 1,
                    "writer_result": "api_error" if writer_error else "received",
                    "writer_error_type": type(writer_error).__name__ if writer_error else None,
                    "revision_feedback": _birikimli_geri_bildirim_metni(geri_bildirim_birikimi),
                    "carried_feedback": [
                        {"candidate": k.get("candidate"), "source": k.get("source")}
                        for k in geri_bildirim_birikimi
                    ],
                    "rhythm_check": None,
                    "critic_called": False,
                    # `critic_called` yalnız çağrı girişimidir; geçerli karar
                    # (approved/rejected) alındıysa critic_evaluated true olur.
                    # API hatası/geçersiz yanıtta puan YOKTUR.
                    "critic_evaluated": False,
                    "critic_not_called_reason": "writer_api_error" if writer_error else "",
                }
                if writer_error:
                    _stage(log, "writer", "failed", f"Model çağrısı başarısız ({type(writer_error).__name__})",
                           meta={"call_status": "failed", "outcome": "api_error", "error_type": type(writer_error).__name__})
                    critic_durumu = {
                        "status": "unverified", "reason": "writer_api_error",
                        "evaluations": critic_cagri_sayisi,
                    }
                    candidate.update({"decision": "rejected", "rejection_reason": "writer_api_error"})
                    duo_candidate_diagnostics.append(candidate)
                    break
                script_state = _scripti_tts_icin_hazirla(script_state, fact_state, log, mod)
                if not script_state.get("segments"):
                    _stage(log, "writer", "warning", "Çağrı tamamlandı; boş senaryo döndü",
                           meta={"call_status": "completed", "outcome": "empty_response"})
                    candidate["writer_result"] = "empty_response"
                    candidate["critic_not_called_reason"] = "writer_empty_response"
                    critic_durumu = {
                        "status": "unverified", "reason": "writer_empty_response",
                        "evaluations": critic_cagri_sayisi,
                    }
                    candidate.update({"decision": "rejected", "rejection_reason": "writer_empty_response"})
                    duo_candidate_diagnostics.append(candidate)
                    break
                rhythm_check = _duo_ritim_kontrolu(script_state)
                candidate["rhythm_check"] = dict(rhythm_check)
                rhythm_failed = not rhythm_check["passed"]
                if rhythm_failed:
                    _stage(log, "writer", "warning", "Çağrı tamamlandı; ritim kapısında reddedildi",
                           meta={"call_status": "completed", "outcome": "validation_failed", "reason": "rhythm_gate_failed"})
                    candidate["critic_not_called_reason"] = "rhythm_gate_failed"
                    # AYNI YAPI TEKRARI: önceki aday(lar) da aynı ritim
                    # imzasıyla (aynı blok/tümü tek cümle) reddedildiyse Writer'a
                    # "önceki talimat uygulanmadı" bilgisi yapısal talimatla
                    # birlikte gider. Aksi halde üç aday aynı N-cümle/N-replik
                    # dağılımını tekrar üretiyordu (Aralık 2026 üretimi).
                    rhythm_imzasi = (
                        rhythm_check.get("reason") or "",
                        int(rhythm_check.get("turn_count") or 0),
                        round(float(rhythm_check.get("single_sentence_ratio") or 0), 2),
                    )
                    tekrar_sayisi = sum(
                        1 for imza in rhythm_imzasi_gecmisi if imza == rhythm_imzasi
                    )
                    rhythm_imzasi_gecmisi.append(rhythm_imzasi)
                    candidate["rhythm_repeat_count"] = tekrar_sayisi
                    ritim_geri_bildirimi = _duo_ritim_geri_bildirimi(
                        rhythm_check, hedef_kelime=hedef, tekrar_sayisi=tekrar_sayisi,
                    )
                    candidate["rhythm_feedback"] = ritim_geri_bildirimi
                    critic_durumu = {
                        "status": "rejected", "reason": "duo_rhythm_revision_failed",
                        "approved": False, "feedback": ritim_geri_bildirimi,
                        "evaluations": critic_cagri_sayisi, "rhythm_check": rhythm_check,
                    }
                    # RİTİM MADDESİ BİRLEŞTİRİLİR (silinmez): aynı yapısal
                    # talimat ikinci kez eklendiğinde birikim bütçesi iki
                    # neredeyse aynı metne bölünüyor ve kırpma talimatın
                    # kendisini yiyordu ("... tek konuşmacının tek se…").
                    # Önceki madde SİLİNMEZ: aday etiketi birleşir
                    # ("Aday 1, 2 · ritim kapısı") ve metin yeni ölçüm +
                    # tekrar uyarısını taşır; böylece hiçbir aday sessizce
                    # düşmez, talimat kırpılmadan Writer'a ulaşır.
                    ritim_kaydi = next(
                        (k for k in geri_bildirim_birikimi if k.get("source") == "ritim kapısı"),
                        None,
                    )
                    if ritim_kaydi is None:
                        geri_bildirim_birikimi.append({
                            "candidate": candidate.get("candidate_number"),
                            "source": "ritim kapısı",
                            "text": ritim_geri_bildirimi,
                            "candidates": [candidate.get("candidate_number")],
                        })
                    else:
                        adaylar = list(ritim_kaydi.get("candidates") or [ritim_kaydi.get("candidate")])
                        adaylar.append(candidate.get("candidate_number"))
                        ritim_kaydi["candidates"] = adaylar
                        ritim_kaydi["candidate"] = ", ".join(str(a) for a in adaylar)
                        ritim_kaydi["text"] = ritim_geri_bildirimi
                elif (kritik_atla and ilk_aday_bu_tur
                      and _critic_kayitli_onay_gecerli_mi(onceki_critic_durumu, mod=mod)):
                    candidate["critic_not_called_reason"] = "stored_approval_reused"
                    critic_durumu = {**onceki_critic_durumu, "reused": True}
                else:
                    # SAYAÇLAR (Ocak 2026, ikinci denetim): gerçek API çağrısı ile
                    # aşırı yük nedeniyle ATLANAN deneme ayrı tutulur. Önceki kod
                    # ikinci deneme `overload_skip` döndüğünde `critic_called=False`
                    # yazıyor ve ilk GERÇEK çağrının bilgisini siliyordu: raporda
                    # aday "Critic çağrılmadı" görünüyordu.
                    critic_api_cagrisi = 0      # gerçekten yapılan API çağrısı
                    critic_atlanan = 0          # overload_skip ile atlanan deneme
                    ilk_durum = None            # ilk gerçek çağrının sonucu
                    critic_cagri_sayisi += 1
                    critic_durumu = _critic_kontrolu(
                        router, script_state, hook_state, log, qa_geri_bildirimi,
                        evaluation=critic_cagri_sayisi, mod=mod,
                        video_state=video_state, fact_state=fact_state,
                        ritim_sonucu=rhythm_check,
                    )
                    if critic_durumu.get("reason") == "overload_skip":
                        critic_atlanan += 1
                        candidate["critic_not_called_reason"] = "overload_skip"
                    else:
                        critic_api_cagrisi += 1
                        ilk_durum = dict(critic_durumu)
                        # İlk GERÇEK çağrının sonucu teşhiste kalır; ek deneme
                        # atlansa da kanıt silinmez.
                        candidate["critic_first_result"] = {
                            "status": str(ilk_durum.get("status") or ""),
                            "reason": str(ilk_durum.get("reason") or ""),
                        }
                    # KÖK NEDEN (Ocak 2026, bağımsız denetim): API hatası/geçersiz
                    # yanıt (`unverified`) veya çelişkili karar durumunda döngü
                    # HEMEN kesiliyordu; 3 aday hakkı varken üretim ilk adayda
                    # bitiyordu. Aynı metin için EN FAZLA BİR ek Critic denemesi
                    # yapılır (yeni Writer adayı üretilmez, maliyet sınırlı kalır).
                    if critic_api_cagrisi and not _critic_karari_gecerli_mi(critic_durumu):
                        candidate["critic_retry_reason"] = critic_durumu.get("reason") or critic_durumu.get("status")
                        critic_cagri_sayisi += 1
                        yeni_durum = _critic_kontrolu(
                            router, script_state, hook_state, log, qa_geri_bildirimi,
                            evaluation=critic_cagri_sayisi, mod=mod,
                            video_state=video_state, fact_state=fact_state,
                            ritim_sonucu=rhythm_check,
                        )
                        if yeni_durum.get("reason") == "overload_skip":
                            # Deneme HİÇ yapılmadı: gerçek API çağrısı sayılmaz ve
                            # ilk çağrının sonucu korunur.
                            critic_atlanan += 1
                            candidate["critic_retry_skipped"] = "overload_skip"
                            log(
                                "⚠️ Critic ek denemesi aşırı yük nedeniyle atlandı; ilk çağrı sonucu "
                                f"korunuyor ({critic_durumu.get('reason') or critic_durumu.get('status')})."
                            )
                        else:
                            critic_api_cagrisi += 1
                            critic_durumu = yeni_durum
                            candidate["critic_retry_called"] = True
                            candidate["critic_retry_evaluated"] = _critic_karari_gecerli_mi(critic_durumu)
                            if not candidate["critic_retry_evaluated"]:
                                log(
                                    "⚠️ Critic aynı aday için ikinci kez de geçerli karar veremedi "
                                    f"({critic_durumu.get('reason') or critic_durumu.get('status')}); aday onaylanmıyor."
                                )
                    candidate["critic_api_calls"] = critic_api_cagrisi
                    candidate["critic_skipped_attempts"] = critic_atlanan
                    # `critic_attempted`: yapılan GERÇEK API çağrısı sayısı.
                    candidate["critic_attempted"] = critic_api_cagrisi
                    # İlk gerçek çağrı bilgisi hiçbir koşulda silinmez.
                    candidate["critic_called"] = bool(critic_api_cagrisi)
                    # Etkin sonuç `critic_durumu`dur: ek deneme ATLANDIysa ilk
                    # çağrının sonucu, yapıldıysa ikinci çağrının sonucu.
                    candidate["critic_evaluated"] = bool(
                        critic_api_cagrisi and _critic_karari_gecerli_mi(critic_durumu)
                    )
                    if critic_api_cagrisi and not candidate["critic_evaluated"]:
                        candidate["critic_unverified"] = True
                critic_detail = {
                    key: critic_durumu[key]
                    for key in ("status", "reason", "score", "approved", "dimensions",
                                "dimension_failures", "feedback", "evaluations")
                    if key in critic_durumu
                }
                candidate["critic"] = critic_detail
                candidate["decision"] = "accepted" if critic_durumu.get("status") == "approved" else "rejected"
                candidate["rejection_reason"] = "" if candidate["decision"] == "accepted" else (
                    critic_durumu.get("reason") or critic_durumu.get("status") or "quality_gate_failed"
                )
                duo_candidate_diagnostics.append(candidate)
                if critic_durumu["status"] == "approved" or not _duo_yazma_butcesi_kaldi():
                    break
                if critic_durumu["status"] == "unverified" and not candidate.get("critic_called"):
                    # Critic aşırı yük nedeniyle hiç çağrılamadı: yeni aday da aynı
                    # duvara çarpar. Fail-closed durulur (sonsuz/kontrolsüz API yok).
                    break
                if candidate.get("critic_retry_skipped"):
                    # Ek deneme aşırı yük nedeniyle HİÇ yapılmadı: Critic erişilemez
                    # durumda. Yeni Writer adayı yazmak aday bütçesini boşa harcar;
                    # fail-closed durulur (kalan bütçe korunur, onay verilmez).
                    log(
                        "❌ Critic erişilemez (ek deneme aşırı yük nedeniyle atlandı); "
                        "kalan Writer aday bütçesi harcanmıyor, senaryo onaylanmıyor."
                    )
                    break
                # API hatası/geçersiz yanıt KALİTE REDDİ DEĞİLDİR: birikime içerik
                # kusuru olarak yazılmaz. Kalan aday hakkı varsa yeni aday, önceki
                # GERÇEK kalite gerekçeleriyle denenir.
                if critic_durumu["status"] == "rejected" and not rhythm_failed:
                    # Ritim reddi gerekçesi yukarıda zaten birikime eklendi;
                    # içerik reddi de aynı listeye girer, üzerine yazmaz.
                    geri_bildirim_birikimi.append({
                        "candidate": candidate.get("candidate_number"), "source": "Critic",
                        "text": critic_durumu.get("feedback") or "Başarısız kalite boyutlarını somut biçimde düzelt.",
                    })
                feedback = _birikimli_geri_bildirim_metni(geri_bildirim_birikimi) or (
                    "Başarısız kalite boyutlarını somut biçimde düzelt."
                    if geri_bildirim_birikimi
                    else ""
                )
                log(
                    "⚠️ Critic/ritim onaylamadı "
                    f"(Score: {critic_durumu.get('score')}). Revize başlatılıyor "
                    f"({len(geri_bildirim_birikimi)} birikmiş gerekçe sonraki adaya taşınıyor)..."
                )
                if not _duo_writer_cagrisi_baslat():
                    log(
                        f"❌ DUO Writer aday bütçesi tükendi ({duo_writer_cagri_sayisi}/{DUO_MAKS_ADAY}); "
                        "yeni aday yazılmıyor."
                    )
                    _ajan_gozlemi(router, log, "writer", "skipped", "not_called", skip_reason="writer_budget")
                    break
                try:
                    yeni, model_script = _script_writer_calistir(
                        router, hook_state, detective_state, fact_state, editorial_state,
                        video_state, sure_saniye, log, feedback=feedback,
                        hedef_kelime_bilgisi=hedef_kelime_bilgisi, mod=mod,
                        qa_geri_bildirimi=qa_geri_bildirimi, hedef_kelime=hedef,
                        segment_butcesi=segment_butcesi, production_notes=kullanici_notu,
                    )
                    yeni = _kapanis_sorusunu_ayristir(_object_state_or_empty(yeni), log)
                except Exception as exc:  # noqa: BLE001 - Writer hatası kalite onayı değildir.
                    critic_durumu["revision_status"] = "api_error"
                    candidate["revision_writer_result"] = "api_error"
                    candidate["revision_writer_error_type"] = type(exc).__name__
                    failed_attempt = {
                        "candidate_number": len(duo_candidate_diagnostics) + 1,
                        "writer_result": "api_error",
                        "writer_error_type": type(exc).__name__,
                        "revision_feedback": feedback,
                        "carried_feedback": [
                            {"candidate": k.get("candidate"), "source": k.get("source")}
                            for k in geri_bildirim_birikimi
                        ],
                        "rhythm_check": None,
                        "critic_called": False,
                        "critic_not_called_reason": "writer_api_error",
                        "decision": "rejected",
                        "rejection_reason": "writer_api_error",
                    }
                    duo_candidate_diagnostics.append(failed_attempt)
                    log(f"⚠️ DUO Writer revizyonu API hatası: {type(exc).__name__}; kalite onayı verilmiyor.")
                    break
                if not yeni.get("segments"):
                    critic_durumu["revision_status"] = "empty_response"
                    failed_attempt = {
                        "candidate_number": len(duo_candidate_diagnostics) + 1,
                        "writer_result": "empty_response",
                        "revision_feedback": feedback,
                        "carried_feedback": [
                            {"candidate": k.get("candidate"), "source": k.get("source")}
                            for k in geri_bildirim_birikimi
                        ],
                        "rhythm_check": None,
                        "critic_called": False,
                        "critic_not_called_reason": "writer_empty_response",
                        "decision": "rejected",
                        "rejection_reason": "writer_empty_response",
                    }
                    duo_candidate_diagnostics.append(failed_attempt)
                    log("⚠️ DUO Writer boş revizyon döndürdü; kalite onayı verilmiyor.")
                    break
                script_state = yeni
                son_model = model_script
            last_candidate = duo_candidate_diagnostics[-1] if duo_candidate_diagnostics else {}
            if (
                critic_durumu["status"] == "rejected"
                and not rhythm_failed
                and aday
                and candidate.get("critic_called")
                and last_candidate.get("candidate_number") == candidate.get("candidate_number")
                and last_candidate.get("writer_result") == "received"
            ):
                critic_durumu["reason"] = "rejected_after_revision"
                candidate["rejection_reason"] = "rejected_after_revision"
            for candidate in duo_candidate_diagnostics:
                diagnostic_log = json.dumps(candidate, ensure_ascii=False, default=str)
                for secret_name in ("GEMINI_API_KEY", "TELEGRAM_BOT_TOKEN"):
                    secret = os.environ.get(secret_name)
                    if secret:
                        diagnostic_log = diagnostic_log.replace(secret, "***")
                diagnostic_log = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]+", r"\1***", diagnostic_log)
                log("DUO aday teşhisi: " + diagnostic_log[:6000])
        else:
            # TTS'e gidecek gerçek metin/segment sırası önce normalize edilir. Aynı
            # konuşmacının ardışık devamı tek düşünce bloğudur; DUO ritim kapısı
            # gerekiyorsa Writer'a bir hedefli revizyon yaptırır ve tekrar ölçer.
            script_state, rhythm_model, rhythm_check, rhythm_rewrite_attempted, rhythm_error = _duo_ritim_kapisi(
                router, script_state, hook_state, detective_state, fact_state, editorial_state,
                video_state, sure_saniye, log, mod=mod, hedef_kelime=hedef,
                hedef_kelime_bilgisi=hedef_kelime_bilgisi, segment_butcesi=segment_butcesi,
                qa_geri_bildirimi=qa_geri_bildirimi, production_notes=kullanici_notu,
            )
            if rhythm_model:
                son_model = rhythm_model
            rhythm_failed = not rhythm_check.get("passed", False)
            if rhythm_rewrite_attempted and not rhythm_failed:
                # Önceki metin için saklanan onay, Writer'ın yeni metnine taşınamaz.
                kritik_atla = False
            if rhythm_failed:
                rhythm_feedback = _duo_ritim_geri_bildirimi(rhythm_check)
                critic_durumu = {
                    "status": "rejected",
                    "reason": "duo_rhythm_revision_failed",
                    "approved": False,
                    "feedback": rhythm_feedback,
                    "evaluations": 0,
                    "rhythm_check": rhythm_check,
                }
                if rhythm_error:
                    critic_durumu["revision_error"] = str(rhythm_error)[:120]
                log("❌ DUO ritim revizyonu sonrası mekanik söz alma devam ediyor; senaryo onaylanmadı.")
            # 4. Critic: yalnız ritim kapısını geçen, TTS'e gidecek aynı içeriği
            # değerlendirir. Geçersiz uzatma ve değişmeyen metin için eski onay ancak
            # aynı ritim-kapılı içerikte yeniden kullanılabilir.
            elif kritik_atla and _critic_kayitli_onay_gecerli_mi(onceki_critic_durumu, mod=mod):
                critic_durumu = {**onceki_critic_durumu, "reused": True}
                log("♻️ Senaryo değişmedi; önceki geçerli Critic onayı yeniden kullanılıyor (API çağrısı yok).")
            elif kritik_atla:
                critic_durumu = {
                    "status": "skipped", "reason": "unchanged_script_without_approval", "evaluations": 0,
                }
                log("❌ Değişmeyen senaryo için doğrulanmış önceki Critic onayı yok; senaryo onaylanmadı.")
            else:
                critic_durumu = _critic_kontrolu(
                    router, script_state, hook_state, log, qa_geri_bildirimi,
                    evaluation=1, mod=mod, video_state=video_state, fact_state=fact_state,
                    ritim_sonucu=rhythm_check,
                )

            # Yalnız geçerli Critic reddi Writer revizyonunu tetikler. Revize script
            # önce normalize edilir ve ritim kapısından yeniden geçer; ikinci Critic
            # değerlendirmesi de başarısızsa mevcut fail-closed sözleşme korunur.
            if not rhythm_failed and critic_durumu["status"] == "rejected":
                feedback = critic_durumu.get("feedback") or "Başarısız kalite boyutlarını somut biçimde düzelt."
                log(f"⚠️ Critic onaylamadı (Score: {critic_durumu.get('score')}). Revize başlatılıyor...")
                revize_state = None
                try:
                    revize_state, revize_model = _script_writer_calistir(
                        router, hook_state, detective_state, fact_state, editorial_state,
                        video_state, sure_saniye, log, feedback=feedback,
                        hedef_kelime_bilgisi=hedef_kelime_bilgisi, mod=mod,
                        qa_geri_bildirimi=qa_geri_bildirimi, hedef_kelime=hedef,
                        segment_butcesi=segment_butcesi, production_notes=kullanici_notu,
                    )
                    revize_state = _object_state_or_empty(revize_state)
                except Exception as exc:
                    critic_durumu["revision_status"] = "api_error"
                    log(f"⚠️ Critic revizesi üretilemedi; ilk senaryo korunuyor: {type(exc).__name__}: {str(exc)[:160]}")
                if revize_state is not None and not revize_state.get("segments"):
                    critic_durumu["revision_status"] = "empty_response"
                    log("⚠️ Revize senaryo boş döndü; ilk senaryo korunuyor ve kalite onayı verilmiyor.")
                if revize_state is not None and revize_state.get("segments"):
                    revize_state = _kapanis_sorusunu_ayristir(revize_state, log)
                    script_state, rhythm_model, rhythm_check, rhythm_rewrite_attempted, rhythm_error = _duo_ritim_kapisi(
                        router, revize_state, hook_state, detective_state, fact_state, editorial_state,
                        video_state, sure_saniye, log, mod=mod, hedef_kelime=hedef,
                        hedef_kelime_bilgisi=hedef_kelime_bilgisi, segment_butcesi=segment_butcesi,
                        qa_geri_bildirimi=qa_geri_bildirimi, production_notes=kullanici_notu,
                    )
                    son_model = rhythm_model or revize_model
                    if not rhythm_check.get("passed", False):
                        critic_durumu = {
                            "status": "rejected",
                            "reason": "duo_rhythm_revision_failed",
                            "approved": False,
                            "feedback": _duo_ritim_geri_bildirimi(rhythm_check),
                            "evaluations": 1,
                            "rhythm_check": rhythm_check,
                            "revision_status": "rhythm_failed",
                        }
                        if rhythm_error:
                            critic_durumu["revision_error"] = str(rhythm_error)[:120]
                        rhythm_failed = True
                        log("❌ Critic revizyonu sonrasında da DUO ritim kapısı geçilmedi; ikinci Critic/TTS çalıştırılmıyor.")
                    else:
                        critic_durumu = _critic_kontrolu(
                            router, script_state, hook_state, log, qa_geri_bildirimi,
                            evaluation=2, mod=mod, video_state=video_state, fact_state=fact_state,
                            ritim_sonucu=rhythm_check,
                        )
                        if critic_durumu["status"] == "approved":
                            log("✅ Revize senaryo ikinci Critic değerlendirmesinden onay aldı.")
                        elif critic_durumu["status"] == "rejected":
                            critic_durumu["reason"] = "rejected_after_revision"
                            log(
                                f"❌ Revize senaryo ikinci Critic kontrolünden de geçemedi; Critic senaryoyu reddetti "
                                f"(Score: {critic_durumu.get('score')}). Revizyon hakkı tükendi."
                            )
                        else:
                            log(
                                f"❌ Revize senaryo ikinci Critic değerlendirmesinde doğrulanamadı "
                                f"({critic_durumu.get('reason')}); kalite onayı verilmiyor."
                            )
        onceki_critic_durumu = dict(critic_durumu)

        # script_state burada zaten TTS'e gidecek biçime normalize edildi; Critic
        # ve ritim kapısı da aynı temizlenmiş/ÖTV kilitli metni gördü.
        # Reels State Emülasyonu (seslendirme metni tek kaynaktan: segments +
        # kapanış sorusu; replik kopyası yukarıda ayrıştırıldı, soru tam bir
        # kez, en sonda durur.)
        segments = [seg for seg in (script_state.get("segments") or []) if isinstance(seg, dict)]
        soru = str(script_state.get("yorum_tetikleyici_soru") or "").strip()
        full_text = _senaryo_metni(script_state)
        kapak_basliklari = kapaklari_otv_kilidine_cek(kapak_basliklari, fact_state, log)
        secili_kapak = kapak_basliklari[0] if kapak_basliklari else {"ust": hook_state.get("kapak_metni", ""), "alt": ""}
        reels_state = {
            "seslendirme_metni": full_text,
            # [Kural: Reels Kapak Yazısı Formatı] 5 alternatif; her biri ust (2-4 kelime, BÜYÜK)
            # + alt (4-7 kelime, cümle düzeni). `ana` == ust (geriye dönük uyumluluk).
            "kapak_basliklari": [dict(x) for x in kapak_basliklari],
            "kapak_format": "ust_alt_5",
            "hook_families": [{
                "kapak_ana": secili_kapak.get("ust", ""),
                "kapak_alt": secili_kapak.get("alt", ""),
                "ilk_uc_saniye": _metni_kilide_cek(hook_state.get("ilk_3_saniye_kanca", ""), fact_state),
            }],
            "turkiye_ilgi_kancasi": _metni_kilide_cek(turkiye_kancasi, fact_state),
            "metadata": {}
        }

        # TTS segmenti: text = yalnız duyulacak sözler. Vurgu `style` alanındadır;
        # router Gemini 3.8'de bunu her turn için speech_metadata olarak gönderir.
        tts_segments = []
        for seg in segments:
            text = str(seg.get("text", "") or "").strip()
            if not text:
                continue
            _konusma, stil = replik_tts_hazirla(text, seg.get("tts_tag"))
            text = _konusma or text
            if mod == "SOLO_FEMALE":
                speaker = "female"
            elif mod == "SOLO_MALE":
                speaker = "male"
            else:
                speaker = str(seg.get("speaker") or "female").strip().lower()
                speaker = speaker if speaker in {"female", "male"} else "female"
            tts_segments.append({"speaker": speaker, "text": text, "style": stil, "tts_tag": str(seg.get("tts_tag") or "")})

        if soru:
            last_speaker = tts_segments[-1].get("speaker", "female") if tts_segments else "female"
            final_speaker = "male" if last_speaker == "female" else "female"
            if mod == "SOLO_FEMALE":
                final_speaker = "female"
            elif mod == "SOLO_MALE":
                final_speaker = "male"
            soru_metin, soru_stil = replik_tts_hazirla(soru, "[vurgulu]")
            tts_segments.append({
                "speaker": final_speaker,
                "text": soru_metin or soru,
                "style": soru_stil,
                "tts_tag": "[vurgulu]",
            })

        selection_summary = None
        if secim is not None:
            selection_summary = {k: v for k, v in secim.items() if k != "selected"}
            selection_summary["winner_id"] = secim["selected"]["id"]
        if secim is not None and mod == "DUO":
            resolved_duo_diagnostics, resolved_metrics = _selection_duo_bundle(selection_summary, secim, tts_deneme_sayisi)
        elif mod == "DUO":
            resolved_duo_diagnostics = duo_candidate_diagnostics
            resolved_metrics = {
                "writer_calls": duo_writer_cagri_sayisi,
                "candidate_budget": DUO_MAKS_ADAY,
                "candidate_count": len(duo_candidate_diagnostics),
                "tts_attempts": tts_deneme_sayisi,
            }
        else:
            resolved_duo_diagnostics = []
            resolved_metrics = {"writer_calls": None, "candidate_budget": None, "candidate_count": None, "tts_attempts": tts_deneme_sayisi}

        duo_script = {
            "status": "ready" if tts_segments else "fallback",
            "segments": tts_segments,
            "contract": {"mode": mod},
            "conversation_design": {},
            "critic": dict(critic_durumu) if mod == "DUO" else {k: v for k, v in critic_durumu.items() if k != "feedback"},
            "rhythm_check": rhythm_check,
            "candidate_diagnostics": resolved_duo_diagnostics,
            "tts_measurements": list(tts_history), "tts_selected_index": None,
            # BULGU D teşhisi: Writer çağrısı, gerçek aday sayısı ve TTS denemesi
            # AYRI raporlanır. TTS yeniden denemesi yeni aday değildir.
            "production_metrics": resolved_metrics,
            "model": "agentic"
        }
        if selection_summary is not None:
            duo_script["selection"] = selection_summary
        if rhythm_failed:
            duo_script["quality_failure"] = {
                "reason": "duo_rhythm_revision_failed",
                "target": "DUO_SCRIPT_FAIL",
                "rhythm_check": rhythm_check,
                "critic": dict(critic_durumu),
                "candidate_diagnostics": duo_candidate_diagnostics,
            }
        elif mod == "DUO" and duo_candidate_diagnostics and duo_candidate_diagnostics[-1].get("writer_result") in {"api_error", "empty_response"}:
            writer_result = duo_candidate_diagnostics[-1]["writer_result"]
            duo_script["quality_failure"] = {
                "reason": "writer_api_error" if writer_result == "api_error" else "writer_empty_response",
                "target": "DUO_SCRIPT_FAIL",
                "critic": dict(critic_durumu),
                "candidate_diagnostics": duo_candidate_diagnostics,
            }
        duo_plan = {"mode": mod, "target_words": hedef}
        son_reels, son_duo_plan, son_duo_script = reels_state, duo_plan, duo_script

        if not tts_segments:
            if mod == "DUO" and duo_candidate_diagnostics:
                failed_candidate = duo_candidate_diagnostics[-1]
                reason = failed_candidate.get("rejection_reason") or "writer_empty_response"
                duo_script["status"] = "quality_failed"
                duo_script["quality_failure"] = {
                    "reason": reason,
                    "target": "DUO_SCRIPT_FAIL",
                    "candidate_diagnostics": duo_candidate_diagnostics,
                    "critic": dict(critic_durumu),
                }
                son_duo_script = duo_script
            if deneme < VOICE_REGEN_MAX:
                strateji = "yaz"
                hedef_kelime_bilgisi = f"Önceki üretimde konuşma segmenti yoktu. Hedef {hedef}, izin verilen {minimum}-{maksimum} kelime; segments alanını mutlaka doldur."
                log(f'⚠️ Script Writer boş senaryo döndürdü; yeniden yazılıyor ({deneme+1}/{VOICE_REGEN_MAX}).')
                continue
            log('❌ Script Writer geçerli senaryo üretemedi.')
            break

        from core.candidate_selection import fallback_authorized, _fact_lock_contradiction
        if _fact_lock_contradiction(script_state, fact_state):
            duo_script["status"] = "quality_failed"
            duo_script["quality_failure"] = {"reason": "fact_lock_contradiction", "target": "VOICEOVER_FAIL"}
            son_duo_script = duo_script
            log("❌ Fact Lock ile kesin çelişki: TTS başlatılmıyor.")
            break
        rejected_texts = baglam.get("qa_fact_rejected_texts") or set()
        if " ".join(full_text.casefold().split()) in rejected_texts:
            duo_script["status"] = "quality_failed"
            duo_script["quality_failure"] = {"reason": "qa_fact_rejected_script", "target": "VOICEOVER_FAIL"}
            son_duo_script = duo_script
            log("❌ Olgusal QA reddi alan metin yeniden TTS'e gönderilmiyor.")
            break
        fallback_valid = fallback_authorized(duo_script) if secim is not None else False
        if fallback_valid:
            log("⚠️ Bağımsız kurtarma: kalite eşiği geçilmedi; güvenli fallback TTS'e uyarıyla gönderiliyor.")
        if secim is not None and secim.get("status") == "fallback_selected":
            gate_valid = fallback_valid
        else:
            gate_valid = _critic_kayitli_onay_gecerli_mi(critic_durumu, mod=mod)
        if not gate_valid:
            duo_script["status"] = "quality_failed"
            son_duo_script = duo_script
            if kapak_kurtarma is not None:
                kapak_kurtarma.cancel()
            log(
                f"❌ Critic kalite kontrolü başarılı değil "
                f"({critic_durumu['status']}:{critic_durumu.get('reason') or 'unknown'}); "
                "doğrulanmamış/reddedilmiş senaryo için TTS ve render başlatılmıyor."
            )
            break

        # Kelime Kontrolü
        adet = _kelime_sayisi(full_text)
        log(f'📝 Agentic Seslendirme uzunluk kontrolü: {adet} kelime | hedef {hedef} | izin verilen {minimum}-{maksimum}')

        if adet < minimum or adet > maksimum:
            sapma = abs(adet - hedef) / float(hedef or 1)
            if sapma <= VOICE_WORD_TOLERANCE_RATIO:
                log(f'🎚️ Kelime sayısı aralık dışında ama tolerans içinde (sapma %{sapma*100:.0f} ≤ %{VOICE_WORD_TOLERANCE_RATIO*100:.0f}); yeniden yazım atlandı, video senkron katmanı dengeleyecek.')
            elif deneme < VOICE_REGEN_MAX:
                if adet < minimum:
                    # Kısa senaryo: sıfırdan yeniden yazım aynı kısa metni geri
                    # getiriyordu; yerine mevcut senaryoyu koruyan UZATMA görevi.
                    strateji = "uzat"
                    hedef_kelime_bilgisi = f"Hedef {hedef} kelime. Kesin aralık {minimum}-{maksimum} kelime."
                    log(f'⚠️ Kelime aralığı dışında (sapma %{sapma*100:.0f}, {adet}<{minimum}); mevcut senaryo KORUNARAK yeni repliklerle uzatılıyor ({deneme+1}/{VOICE_REGEN_MAX}).')
                else:
                    strateji = "yaz"
                    hedef_kelime_bilgisi = f"Önceki üretim {adet} kelimeydi — ÇOK UZUN. Hedef {hedef}, izin verilen {minimum}-{maksimum}; metni bu aralığa KISALT (gereksiz tekrar ve dolgu repliklerini çıkar)."
                    log(f'⚠️ Kelime aralığı dışında (sapma %{sapma*100:.0f}, {adet}>{maksimum}); Script Writer yeniden yazıyor ({deneme+1}/{VOICE_REGEN_MAX}).')
                continue
            else:
                log(
                    f'❌ Kelime hedefi iki yeniden yazım sonrasında da tolerans dışında '
                    f'({adet} kelime; hedef {hedef}, izin verilen {minimum}-{maksimum}, '
                    f'sapma %{sapma*100:.0f} > %{VOICE_WORD_TOLERANCE_RATIO*100:.0f}); TTS başlatılmıyor.'
                )
                duo_script["status"] = "quality_failed"
                duo_script["quality_failure"] = {
                    "reason": "word_count_outside_tolerance",
                    "target": "VOICEOVER_FAIL",
                    "word_count": adet,
                    "target_words": hedef,
                    "minimum_words": minimum,
                    "maximum_words": maksimum,
                    "tolerance_ratio": VOICE_WORD_TOLERANCE_RATIO,
                    "deviation_ratio": sapma,
                }
                son_duo_script = duo_script
                if kapak_kurtarma is not None:
                    kapak_kurtarma.cancel()
                break

        baglam["script_state"] = script_state

        # Metadata yalnız senaryoya bağlıdır (TTS'e değil): TTS (~45 sn) ile
        # EŞZAMANLI başlatılır; seri çalıştırmada ~15 sn ek bekleme yaratıyordu.
        metadata_future = _metadata_arka_planda_baslat(
            router, script_state, hook_state, fact_state, log, ton=ton,
            production_notes=kullanici_notu, editorial_state=editorial_state,
        )

        # TTS Üretimi
        ses_dosyasi = gecici_ses_yolu()
        tts_deneme_sayisi += 1
        measurement = diagnostic(tts_measurement, mod, tts_segments, len(tts_history) + 1)
        if not isinstance(measurement, dict):
            measurement = {"status": "unknown", "agentic_invocation": len(tts_history) + 1, "format": mod}
        tts_history.append(measurement)
        duo_script["tts_measurements"] = list(tts_history)
        _stage(log, "tts", "running", meta={"call_status": "running", "mode": mod})
        with diagnostic_context(tts_invocation, measurement):
            ok, info, mod_tts = _duo_ses_veya_legacy_uret(router, duo_script, full_text, legacy_voice, log, ses_dosyasi)
        diagnostic(tts_result, measurement, ok, info)
        tts_fallback_used = ok and isinstance(measurement.get("fallback"), dict) and measurement["fallback"].get("status") == "succeeded"
        if tts_fallback_used:
            _stage(log, "tts", "warning", f"Yedek TTS ile üretildi ({info})",
                   meta={"call_status": "completed", "outcome": "legacy_fallback", "mode": mod_tts or mod})
        elif ok:
            _stage(log, "tts", "done", "", meta={"call_status": "completed", "outcome": "modern_ok", "mode": mod_tts or mod})
        else:
            _stage(log, "tts", "failed", str(info or "")[:120],
                   meta={"call_status": "failed", "outcome": "failed", "mode": mod})
        if isinstance(duo_script.get("production_metrics"), dict):
            # TTS denemesi sayacı çağrıdan SONRA yazılır: rapor gerçek deneme
            # sayısını gösterir (Writer adayı değildir).
            duo_script["production_metrics"]["tts_attempts"] = tts_deneme_sayisi

        if not ok:
            # Bu senaryo için başlatılan metadata artık geçersiz; sonucu beklenmez.
            metadata_future.cancel()
            temp_dosya_temizle(ses_dosyasi)
            if deneme < VOICE_REGEN_MAX:
                # BULGU D: TTS hatası METİN kalitesi hatası değildir. Onaylı metin
                # korunur (Writer yeni aday yazmaz); yeniden deneme aynı metinle
                # yapılır. Yazılım hatası kullanıcıya "yeni aday" gibi raporlanmaz.
                strateji = "tts_tekrar"
                hedef_kelime_bilgisi = (
                    "TTS üretimi başarısız oldu; metin DEĞİŞMEDEN ses yeniden üretilecek."
                )
                log(
                    f"🔁 TTS üretimi başarısız (deneme {tts_deneme_sayisi}); "
                    "onaylı metin korunuyor, yeni Writer adayı yazılmıyor."
                )
                continue
            return reels_state, "hata", duo_plan, duo_script, False, None, "LEGACY", "", {}

        _stage(log, "wav", "running")
        uyumlu, ses_suresi, oran = _ses_sure_uyumlu_mu(ses_dosyasi, sure_saniye)
        if ses_suresi and ses_suresi > 0:
            wav_status = "done" if uyumlu else "warning"
            wav_detail = (
                f"{ses_suresi:.2f} sn (uyumlu, {oran:.2f}x)" if uyumlu
                else f"{ses_suresi:.2f} sn (oran {oran:.2f}x; tolerans dışı)"
            )
            wav_outcome = "within_tolerance" if uyumlu else "ratio_out_of_tolerance"
        else:
            wav_status, wav_detail, wav_outcome = "warning", "Süre ölçülemedi", "unavailable"
        _stage(log, "wav", wav_status, wav_detail, meta={"outcome": wav_outcome})
        diagnostic(wav_duration, measurement, ses_suresi)
        diagnostic(measurement.update, wav_validation="measured" if ses_suresi and ses_suresi > 0 else "unavailable")
        if not ses_suresi or ses_suresi <= 0:
            diagnostic(measurement.update, status="failed")
        log(f'🎚️ Agentic TTS gerçek süre kontrolü: video {sure_saniye:.2f}s → ses {ses_suresi:.2f}s | oran {oran:.2f}x')
        # Rapor "WAV süresi doğrulandı" iddiasını yalnız bu ölçüm gerçekten
        # yapıldıysa kurabilsin (Ocak 2026: TTS çalışmadan da bu satır basılıyordu).
        sync_note = ""
        if ses_suresi and ses_suresi > 0:
            durum = "uyumlu" if uyumlu else "tolerans dışı (FFmpeg senkronu uygulanacak)"
            sync_note = (
                f"TTS gerçek WAV süresi doğrulandı: video {sure_saniye:.2f}s → ses {ses_suresi:.2f}s "
                f"(oran {oran:.2f}x, {durum})"
            )

        if os.path.exists(ses_dosyasi) and ses_suresi > 0:
            if not uyumlu:
                # Geçerli WAV süre oranı yüzünden ÇÖPE ATILMAZ: her yeniden üretim
                # Script + Critic + TTS API çağrısı demektir. FFmpeg senkron
                # katmanı (0.5x-1.5x video hızı) farkı zaten kapatıyor.
                log(f'🎚️ TTS/video oranı {oran:.2f}x; geçerli WAV korunuyor, video senkron katmanına bırakılıyor.')

            # Başarılı TTS ve Süre. Paralel üretilen metadata alınır ve döngüden çıkılır.
            metadata_state = _metadata_sonucu_al(metadata_future, log)
            metadata_state = sosyal_metni_otv_kilidine_cek(
                metadata_state, ("reels_aciklama", "reels_aciklamasi"), fact_state, log, kanal="aciklama",
            )
            reels_state["metadata"] = metadata_state
            # Gerçek WAV ölçümü yapıldıysa kanıtı senaryo durumuna taşı:
            # rapor katmanı yalnız bu kaydı görürse "doğrulandı" der.
            if sync_note:
                reels_state["sync_note"] = sync_note
            reels_state = _kapak_kurtarmayi_uygula(kapak_kurtarma, reels_state, baglam, log)
            duo_script["tts_selected_index"] = len(tts_history) - 1

            return reels_state, "agentic", duo_plan, duo_script, True, info, mod_tts, ses_dosyasi, metadata_state

        metadata_future.cancel()
        temp_dosya_temizle(ses_dosyasi)

    return son_reels, son_model, son_duo_plan, son_duo_script, False, None, "LEGACY", "", {}

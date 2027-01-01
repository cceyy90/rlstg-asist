"""Sosyal çıktı (Caption / Threads / Hashtag) için ortak yardımcılar.

Telegram worker, social_entry ve guard katmanları bu dosyadan beslenir; böylece
artifact kontrolü, model kimliği ve güvenli fallback metinleri tek yerde tanımlı kalır.
"""
import re

from core.fiyat_kilidi import metindeki_tl_tutarlar, turkiye_fiyati_metni

# Yasak dosya/konum desenleri: file system yolları ve media uzantıları sosyal metin olarak gönderilemez.
_ARTIFACT_PREFIXES = ("/tmp/", "/home/runner/", "data/", "./data/", "../")
_ARTIFACT_EXTENSIONS = (".wav", ".mp3", ".m4a", ".aac", ".mp4", ".mov", ".webm")
_ARTIFACT_EXTENSION_PATTERN = "|".join(
    re.escape(ext.lstrip(".")) for ext in _ARTIFACT_EXTENSIONS
)
_ARTIFACT_EXTENSION_RE = re.compile(
    r"\.(?:" + _ARTIFACT_EXTENSION_PATTERN + r")(?:\b|$)"
)

DEFAULT_HASHTAGS = ["otoxtra", "otomobil", "araba", "otomobilhaber", "arabasever"]


def text(value) -> str:
    """None / boş / sayısal değerleri güvenli string'e çevirir."""
    return str(value or "").strip()


def looks_like_artifact(value) -> bool:
    """Yerel dosya yolu veya medya uzantısı içeren değeri sosyal metin olarak reddeder."""
    s = text(value)
    if not s:
        return True
    lower = s.lower()
    if lower.startswith(_ARTIFACT_PREFIXES):
        return True
    if _ARTIFACT_EXTENSION_RE.search(lower):
        return True
    if "\\tmp\\" in lower or "\\home\\runner\\" in lower:
        return True
    return False


def sanitize_hashtags(raw) -> list:
    """Hashtag listesini temizler: # karakterini kaldırır, geçersiz chars'ı siler."""
    return [
        re.sub(r"[^\wÇĞİÖŞÜçğıöşü-]", "", text(x).lstrip("#"))
        for x in (raw or [])
        if text(x)
    ]


def first_fact(fact_state) -> str:
    """İlk OBSERVED/VERIFIED olguyu döndür; fiyat için URL'li VERIFIED şarttır."""
    facts = (fact_state or {}).get("facts") if isinstance(fact_state, dict) else []
    if not isinstance(facts, list):
        return ""
    eligible_price = turkiye_fiyati_metni(fact_state)
    for item in facts:
        if isinstance(item, dict) and text(item.get("fact")):
            fact_text = text(item.get("fact"))
            status = text(item.get("status")).upper()
            if status in {"OBSERVED", "VERIFIED"}:
                # Direct fallback callers may not have passed through the
                # research normalizer. Do not promote an unverified TL amount.
                if metindeki_tl_tutarlar(fact_text) and fact_text != eligible_price:
                    continue
                return fact_text
    return ""


def limit_social_text(value, max_characters, sentence_ratio=0.6) -> tuple:
    """Metni sınıra indir ve kesimin yarım cümle bırakıp bırakmadığını bildir.

    Dönüş: ``(text, truncated, incomplete)``. Cümle sınırında kesilemiyorsa
    kelime sınırında kesip açık bir üç nokta ekler; böylece yarım metin sessizce
    tamamlanmış içerik gibi görünmez.
    """
    value = str(value or "").strip()
    max_characters = max(1, int(max_characters))
    if len(value) <= max_characters:
        return value, False, False

    prefix = value[:max_characters]
    sentence_ends = [
        match.end()
        for match in re.finditer(r"[.!?][\"’”']?(?=\s|$)", prefix)
    ]
    if sentence_ends and sentence_ends[-1] >= max_characters * sentence_ratio:
        return prefix[:sentence_ends[-1]].rstrip(), True, False

    boundary = prefix.rfind(" ")
    if boundary > 0:
        prefix = prefix[:boundary]
    prefix = prefix.rstrip(" ,;:-")
    prefix = prefix[:max_characters - 1].rstrip() + "…"
    return prefix, True, True


def caption_fallback(fact_state, editorial_state, video_state, *, with_diagnostics=False) -> tuple:
    """Model boş/artifact dönerse yalnız doğrulanmış dayanakla taslak caption üret.

    Varsayılan dönüş eski uyumluluk için ``(text, hashtags)``; pipeline isterse
    kesim teşhisini üçüncü değer olarak alır ve QA'ya kadar taşır.
    """
    fact = first_fact(fact_state)
    # Editorial prose and visual identity may be model-generated rather than a
    # Fact Lock assertion. Do not promote either into QA-unreviewed fallback.
    fiyat = turkiye_fiyati_metni(fact_state)
    parts = ["Bu taslakta yalnız Fact Lock'ta OBSERVED veya VERIFIED dayanak kullanılabilir."]
    if fiyat:
        parts.append(f"Doğrulanmış Türkiye fiyatı: {fiyat}.")
    if fact and fact != fiyat:
        parts.append(fact)
    elif not fact:
        parts.append("Şu an OBSERVED veya VERIFIED durumunda ek bir olgu bulunmuyor.")
    parts.append("Doğrulanmayan fiyat ya da teknik ayrıntı bu taslağa eklenmedi.")
    fallback, truncated, incomplete = limit_social_text("\n\n".join(parts), 900)
    if with_diagnostics:
        return fallback, list(DEFAULT_HASHTAGS), {
            "truncated": truncated,
            "incomplete": incomplete,
        }
    return fallback, list(DEFAULT_HASHTAGS)


def limit_threads_text(value, max_characters=500) -> str:
    """Threads metnini karakter sınırına indir; yarım kesim üç noktayla işaretlenir."""
    return limit_social_text(value, max_characters)[0]


def threads_fallback(fact_state, editorial_state, video_state, *, with_diagnostics=False):
    """Threads için Fact Lock dayanağıyla kısa, açıkça taslak fallback.

    Editorial prose ve görsel kimlik doğrulanmış Fact Lock iddiası değildir.
    Kısa/genel fallback Threads sözleşmesini karşıladığı varsayılmaz; Final QA
    gerçek metni denetler ve bu kaynak etiketi tek başına PASS sayılmaz. İsteğe
    bağlı teşhis dönüşü, ön-kesim bilgisini QA'ya kadar korur.
    """
    fact = first_fact(fact_state)
    fiyat = turkiye_fiyati_metni(fact_state)
    if fact:
        claims = [f"Fact Lock'taki doğrulanmış dayanak şu: {fact}"]
        if fiyat and fiyat not in fact:
            claims.append(f"Doğrulanmış Türkiye fiyatı {fiyat} olarak kaydedilmiş")
        claims.append("Bu veri tek başına bütün kullanım deneyimini açıklamaz; doğrulanmayan çıkarımı kesinleştirmiyorum.")
    else:
        claims = [
            "Fact Lock'ta OBSERVED veya VERIFIED ek olgu yok.",
            "Bu nedenle fiyat ya da teknik sonuç hakkında kesin hüküm kurmuyorum.",
            "Belirsizliği korumak, kanıtsız bir hot take üretmekten daha doğru.",
        ]
    fallback, truncated, incomplete = limit_social_text("Fact Lock: " + " ".join(claims), 500)
    if with_diagnostics:
        return fallback, {"truncated": truncated, "incomplete": incomplete}
    return fallback

"""Anlatı ekseni kilidi — bilgi yoğunluğu düşük videolarda yanlış hikâye ekseni.

KÖK NEDEN (Aralık 2026 DUO kalite reddi, kapı kolu / donmayan yüzey videosu):

Zincirin hiçbir katmanı "bu videonun gücü gözlenen olayın kendisi" bilgisini
taşımıyordu ve her katman bilgi yoğun bir araç incelemesi varsayıyordu:

  * Research promptu fiyat/ÖTV/menzil/beygir ve "en güçlü 3-6 Türkiye ilgi
    sinyali" üretmeyi ZORUNLU kılıyordu. Videoda dışarıdan doğrulanabilir
    hiçbir veri yokken model boşluk bırakmak yerine teknik iddialar üretip
    bunları VERIFIED/INFERENCE sınırında kaydırıyordu ("seramik kaplama",
    "boya koruma filmi" gibi malzeme/etki açıklamaları).
  * Editorial, `fact_strength` ve `turkish_audience_relevance` en ağır iki
    kriter olduğu için bu uydurulmuş teknik adayı en yüksek puanla seçiyor ve
    YANLIŞ HİKÂYE EKSENİNİ Writer'a brief olarak veriyordu (mikro görsel
    detay yalnız "daha güçlü doğrulanmış sinyal yoksa" seçilebiliyordu, ama
    sahte bir "güçlü sinyal" her zaman üretilebildiği için bu istisna hiç
    devreye girmiyordu).
  * Detective "kronik şikayet + ÖTV mağduriyeti", Hook ise "SOMUT DAYANAK
    (rakam/fiyat/ÖTV)" istiyordu; ikisi de kanıtsız videoda Writer'a
    doğrulanmamış teknik malzeme pompalıyordu.
  * Critic yalnız zanaatı (hook/curiosity/reciprocity/rhythm/payoff) ölçtüğü
    için yanlış brief üzerinde kurulmuş, teknik açıklamayı "kanıt" gibi sunan
    ama akıcı iki monolobu yüksek puanlayabiliyordu.
  * QA `fact_check` reddediyor, ama ret üretimden SONRA geldiği için her tur
    aynı yanlış eksen yeniden kuruluyordu (DUO adayları tükeniyor).

DÜZELTME: ekseni metinle "rica" etmek yerine Deterministik olarak Fact Lock
kanıt sayımından hesapla ve aynı kilidi Editorial, Detective, Hook, Writer,
Critic ve Final QA'ya aynı sözlerle taşı. Böylece kanıt yoksa hikâye uydurma
teknik açıklama değil, videoda gerçekten görülen olay olur; çıkarım da ancak
açıkça tahmin diliyle söylenir (Fact Lock korunur).

Bu modül saf/deterministiktir: model çağırmaz, ağa çıkmaz, yeni bağımlılık
getirmez.
"""

from core.fiyat_kilidi import turkiye_fiyati_metni

# Eksen adları — promptlarda ve state içinde aynen bu değerler geçer.
GORSEL_OLAY = "gorsel_olay"
KANIT_YOGUN = "kanit_yogun"

GECERLI_EKSENLER = (GORSEL_OLAY, KANIT_YOGUN)

# Turkce etiketler (log/QA okunurluğu için).
EKSEN_ETIKETLERI = {
    GORSEL_OLAY: "görsel olay (düşük bilgi yoğunluğu)",
    KANIT_YOGUN: "kanıt yoğun (araştırma destekli)",
}

# Bir Türkiye ilgi sinyalinin "yüksek puanlı" sayılması için gereken en düşük
# önem puanı. BU EŞİK EKSEN KARARINA GİRMEZ: puanı modelin kendisi ürettiği
# için sinyaller yalnız raporda sayılır (Ocak 2026, Bulgu E).
SINYAL_ESIK_PUANI = 6.0

_AZAMI_MADDE = 8
_AZAMI_KARAKTER = 220

_OBSERVED_DURUMLAR = frozenset({"OBSERVED", "VERIFIED"})
_CIKARIM_DURUMLAR = frozenset({"INFERENCE", "UNKNOWN"})


def _metin(deger):
    return str(deger or "").strip()


def _kisa(metin):
    """Prompt şişmesini önle: tek satır + karakter tavanı."""
    temiz = " ".join(_metin(metin).split())
    return temiz[:_AZAMI_KARAKTER]


def _puan(deger):
    try:
        return float(deger)
    except (TypeError, ValueError):
        return None


def bilgi_yogunlugunu_olc(video_state=None, fact_state=None):
    """Fact Lock kanıtlarını sayıp videonun anlatı eksenini belirler.

    Kanıt yoğun: dış doğrulanmış tek bir olgu (VERIFIED/CONTRADICTED) ya da TL
    cinsinden doğrulanmış Türkiye fiyatı varsa. Bunların hiçbiri yoksa video,
    görüntünün kendi gösterdiği olayla anlatılır (görsel olay ekseni) — uydurma
    teknik açıklama üretilmez.

    TÜRKİYE İLGİ SİNYALLERİ EKSENİ BELİRLEMEZ (Ocak 2026): `onem_puani` ve
    `bulgu` alanlarını MODELİN KENDİSİ üretir; tek başına "kanıt" değildir.
    Yüksek puanlı bir sinyal ekseni `kanit_yogun` yapabildiği sürece model kendi
    öz-değerlendirmesiyle anlatı eksenini çevirebiliyordu ve ölçüm kendi kendini
    doğruluyordu. Sinyaller SİLİNMEZ: Editorial, Hook, Detective ve QA onları
    aynen kullanmaya devam eder; yalnız eksen kararına girmez. `guclu_turkiye_sinyali`
    alanı bilgi amaçlı raporlanır (0-10 puanı eşiği geçen sinyal sayısı).
    """
    fact_state = fact_state if isinstance(fact_state, dict) else {}
    video_state = video_state if isinstance(video_state, dict) else {}

    sayim = {"OBSERVED": 0, "VERIFIED": 0, "INFERENCE": 0, "UNKNOWN": 0, "CONTRADICTED": 0}
    facts = fact_state.get("facts") if isinstance(fact_state.get("facts"), list) else []
    for item in facts:
        if not isinstance(item, dict):
            continue
        durum = _metin(item.get("status")).upper()
        if durum in sayim:
            sayim[durum] += 1

    dis_kanit = sayim["VERIFIED"] + sayim["CONTRADICTED"]

    sinyaller = fact_state.get("turkiye_ilgi_sinyalleri")
    sinyaller = sinyaller if isinstance(sinyaller, list) else []
    guclu_sinyal = 0
    for sinyal in sinyaller:
        if not isinstance(sinyal, dict):
            continue
        puan = _puan(sinyal.get("onem_puani"))
        if puan is not None and puan >= SINYAL_ESIK_PUANI and _metin(sinyal.get("bulgu")):
            guclu_sinyal += 1

    # FİYAT KANITI: ikinci bir doğrulama mekanizması yok. Eksen, fiyat kilidinin
    # kullandığı `turkiye_fiyati_metni` ile AYNI kontrolü uygular (TL tutarı
    # kalıbı + makul tutar bandı + yurt dışı fiyatı/kur karşılığı eleme).
    # Kök neden (Ocak 2026): burada yalnız "içinde rakam var mı" bakılıyordu,
    # bu yüzden `turkiye_fiyati="2025 model, 450 beygir"` fiyat kanıtı sayılıp
    # ekseni yanlışlıkla `kanit_yogun` yapıyordu.
    fiyat_metni = turkiye_fiyati_metni(fact_state)
    fiyat_var = bool(fiyat_metni)

    # Videoda görülen ama dışarıda doğrulanamayan gözlem sayısı: eksen
    # gerekçesinde "elimizde ne var" bilgisini göstermek için.
    video_gozlem = video_state.get("observed_facts")
    video_gozlem = video_gozlem if isinstance(video_gozlem, list) else []

    # EKSEN YALNIZ GÜVENİLİR KANITLA: VERIFIED/CONTRADICTED fact ya da
    # doğrulanmış Türkiye fiyatı. Modelin kendi verdiği sinyal puanı bu karara
    # girmez (sinyal sayısı yalnız gerekçede/raporda görünür).
    kanit_var = bool(dis_kanit or fiyat_var)
    eksen = KANIT_YOGUN if kanit_var else GORSEL_OLAY
    sinyal_notu = (
        f"{guclu_sinyal} yüksek puanlı Türkiye sinyali model öz-değerlendirmesidir, "
        "eksen kanıtı sayılmaz"
    )

    if eksen == GORSEL_OLAY:
        gerekce = (
            f"Dış doğrulanmış olgu yok (VERIFIED={sayim['VERIFIED']}, "
            f"CONTRADICTED={sayim['CONTRADICTED']}, "
            f"doğrulanmış fiyat={'var' if fiyat_var else 'yok'}; {sinyal_notu}); "
            f"{len(video_gozlem)} videoda gözlem var → hikâye görüntüdeki olaydan kurulur."
        )
    else:
        gerekce = (
            f"Doğrulanmış dış kanıt var (VERIFIED={sayim['VERIFIED']}, "
            f"CONTRADICTED={sayim['CONTRADICTED']}, "
            f"doğrulanmış fiyat={'var' if fiyat_var else 'yok'}; {sinyal_notu}) "
            "→ kanıta dayalı eksen geçerli."
        )

    return {
        "eksen": eksen,
        "eksen_etiketi": EKSEN_ETIKETLERI[eksen],
        "kanit_sayimi": dict(sayim),
        "dis_kanit": dis_kanit,
        "guclu_turkiye_sinyali": guclu_sinyal,
        "dogrulanmis_fiyat": fiyat_var,
        # Doğrulamadan geçen fiyat metni (fiyat kilidiyle aynı kaynak).
        "dogrulanmis_fiyat_metni": fiyat_metni,
        "video_gozlem_sayisi": len(video_gozlem),
        "gerekce": gerekce,
    }


def _gorsel_olay_gozlemleri(video_state):
    kaynak = []
    if isinstance(video_state, dict):
        for anahtar in ("observed_facts", "visual_opportunities"):
            deger = video_state.get(anahtar)
            if isinstance(deger, list):
                kaynak.extend(_kisa(x) for x in deger if _kisa(x))
    # Tekrarları at, ilk N maddeyi koru.
    benzersiz = []
    for madde in kaynak:
        if madde not in benzersiz:
            benzersiz.append(madde)
    return benzersiz[:_AZAMI_MADDE]


def gozlem_ayrim_bloku(video_state=None, fact_state=None):
    """Gözlem / çıkarım / bilinmeyen ayrımını TEK blokta, tekrar etmeden verir.

    Ajanlar Fact Lock JSON'unu zaten görüyor; bu blok onlara hangi cümlenin
    kesin anlatılabileceğini, hangisinin yalnız tahmin diliyle söylenebileceğini
    ayırt ettirir. Kanıt listesi boşsa blok boş döner (prompt şişmez).
    """
    fact_state = fact_state if isinstance(fact_state, dict) else {}
    video_state = video_state if isinstance(video_state, dict) else {}

    kesin, tahmin = [], []
    facts = fact_state.get("facts") if isinstance(fact_state.get("facts"), list) else []
    for item in facts:
        if not isinstance(item, dict):
            continue
        metin = _kisa(item.get("fact"))
        if not metin:
            continue
        durum = _metin(item.get("status")).upper()
        if durum in _OBSERVED_DURUMLAR:
            kesin.append(metin)
        elif durum in _CIKARIM_DURUMLAR:
            tahmin.append(metin)

    for madde in _gorsel_olay_gozlemleri(video_state):
        if not any(madde in mevcut or mevcut in madde for mevcut in kesin):
            kesin.append(madde)

    if isinstance(video_state.get("possible_inference"), list):
        for madde in video_state.get("possible_inference") or []:
            metin = _kisa(madde)
            if metin:
                tahmin.append(metin)
    if isinstance(video_state.get("unknowns"), list):
        for madde in video_state.get("unknowns") or []:
            metin = _kisa(madde)
            if metin:
                tahmin.append(f"BİLİNMİYOR: {metin}")

    kesin = list(dict.fromkeys(kesin))[:_AZAMI_MADDE]
    tahmin = list(dict.fromkeys(tahmin))[:_AZAMI_MADDE]
    if not kesin and not tahmin:
        return ""

    satirlar = ["🚨 GÖZLEM / ÇIKARIM AYRIMI — ZORUNLU:"]
    if kesin:
        satirlar.append("Videoda görülen, kesin dille anlatılabilir (OBSERVED/VERIFIED):")
        satirlar.extend(f"- {madde}" for madde in kesin)
    if tahmin:
        satirlar.append(
            "Doğrulanamayan çıkarım/bilinmeyen — KESİN GERÇEK gibi anlatılamaz. "
            "Yalnız açık tahmin diliyle ('galiba', 'öyle görünüyor', 'olabilir') veya hiç söylenmeden:"
        )
        satirlar.extend(f"- {madde}" for madde in tahmin)
    return "\n".join(satirlar)


def anlati_ekseni_talimati(video_state=None, fact_state=None, mod="DUO"):
    """Eksen kilidinin prompt bloğu. Aynı blok tüm üretim ajanlarına gider.

    mod="SOLO_*" iken diyaloga özgü maddeler eklenmez; SOLO davranışı değişmez.
    """
    olcum = bilgi_yogunlugunu_olc(video_state, fact_state)
    eksen = olcum["eksen"]
    solo = str(mod or "DUO").strip().upper().startswith("SOLO_")

    baslik = (
        "\n\n🚨 ANLATI EKSENİ KİLİDİ — deterministik kanıt sayımıyla belirlendi 🚨\n"
        f"Eksen: {eksen} ({olcum['eksen_etiketi']}).\n"
        f"Gerekçe: {olcum['gerekce']}\n"
        "Bu eksen bu üretim için sözleşmedir; tavsiye değildir ve varsayılan "
        "'araştırma/inceleme' kalıbına yuvarlanamaz.\n"
    )

    if eksen == KANIT_YOGUN:
        return baslik + (
            "Kanıt yoğun videoda doğrulanmış gerçek (fiyat, değer, çelişki, teknik fark) "
            "hikâyeyi taşır; görseller bunun B-roll'udur. Yine de Fact Lock dışına çıkma: "
            "INFERENCE ve UNKNOWN alanları kesin gerçek gibi anlatılamaz.\n"
        )

    kurallar = [
        "HİKÂYE = VİDEODA GÖRÜLEN OLAY. Bu videoda dışarıdan doğrulanmış fiyat, vergi, "
        "menzil, güç ya da teknik veri yok. Hikâyeyi videoda gerçekten olan şeyden kur: "
        "ne yapılıyor, ne görünüyor, neyin sonucu şaşırtıcı.",
        "TEKNİK AÇIKLAMA UYDURMA YASAĞI: Görüntüdeki etkinin NEDENİ (malzeme adı, kaplama türü, "
        "film, kimyasal, yazılım, sistem) Fact Lock'ta OBSERVED/VERIFIED değilse açıklama "
        "yapılmaz. 'Muhtemelen', 'galiba', 'öyle görünüyor' gibi açık tahmin dili kullanılabilir; "
        "kesin neden dili kullanılamaz. Ürün/malzeme adı uydurma; 'seramik kaplama', "
        "'boya koruma filmi' gibi isimleri kanıt yoksa söyleme.",
        "FİYAT/ÖTV/MENZİL/GÜÇ/MENŞE üretme. Türkiye fiyatı, vergi oranı, satış durumu veya "
        "rakip karşılaştırması yoksa bunlar hikâyeye sokulmaz. Ekonomik önem uydurmak yerine "
        "izleyicinin merakını görüntünün kendisi taşısın.",
        "İLGİYİ UZMANLIKLA DEĞİL AYRINTIYLA KUR: şaşkınlık, beklenmedik sonuç, küçük ama merak "
        "uyandıran detay, olayın doğal komikliği, iki kişinin farklı tepkisi yeterli dayanaktır. "
        "Yapay uzmanlık, bilimsel açıklama veya 'işte asıl mesele şu' pozunu zorlama.",
        "GÖZLEM ≠ ÇIKARIM: net görünen ile tahmin edilen ayrı cümlelerde kalsın; izleyici hangi "
        "bilginin görüntüden, hangisinin tahminden geldiğini anlayabilsin.",
    ]
    if not solo:
        kurallar += [
            "DİYALOG BU OLAYDAN BESLENİR: somut bir görsel ayrıntıyla açıl; merakı yeni bir "
            "ayrıntıyla ilerlet. İki konuşmacı aynı olayı iki ayrı monolog gibi anlatmaz: biri "
            "gözlemi/şaşkınlığı ortaya koyar, diğeri bunu geliştirir, sorgular veya farklı açıdan "
            "değerlendirir. İkinci replik, ilk replik çıkarıldığında anlamsız kalmalı.",
            "KAPANIŞ: hikâye görüntünün sunduğu sonucu anlamlı biçimde tamamlasın; klasik ve "
            "konuyla ilgisiz 'siz ne düşünüyorsunuz?' çağrısıyla bitirme. Yorum sorusu "
            "kullanılacaksa bu videodaki SOMUT ayrıntıya bağlansın ve payoff'un yerine geçmesin.",
        ]
    else:
        kurallar.append(
            "Bu içerik tek anlatıcıyla kurulur; diyalog/karşı karakter kalıbı kullanılmaz."
        )
    return baslik + "\n".join(f"- {kural}" for kural in kurallar) + "\n"


# --- Aşama promptlarına giren sabit kurallar ---------------------------------
# Editorial ve Research promptları ayrı .txt dosyalarında yaşar; eksen kuralının
# TEK kaynağı burasıdır (metni iki dosyaya kopyalayıp sapma üretmiyoruz).

ANLATI_EKSENI_RESEARCH_KURALI = """
⸻

🚨 ANLATI EKSENİ — DOĞRULANACAK BİR ŞEY YOKSA BUNU SÖYLE (ZORUNLU) 🚨

Her video teknik bilgi veya derin araştırma gerektirmez. Bazı videoların gücü
görsel şaşkınlık, beklenmedik sonuç, merak edilecek küçük bir ayrıntı, olayın
doğal komikliği veya iki kişinin farklı tepkisidir. Böyle bir videoda:

- Eksik kalan fiyat/vergi/menzil/güç/menşe alanlarını DOLDURMAK İÇİN iddia
  üretme. `facts` listesine yalnız gerçekten doğrulanmış ya da videoda görülen
  bilgiyi koy; gerisi `INFERENCE`/`UNKNOWN` kalır.
- Görüntüdeki bir etkinin NEDENİNİ (malzeme adı, kaplama türü, film, kimyasal,
  yazılım, sistem) tahmin ediyorsan bunu `status: "INFERENCE"` ve açık tahmin
  diliyle yaz. Ürün/malzeme adını ("seramik kaplama", "boya koruma filmi",
  "nano kaplama" vb.) kaynak yoksa VERIFIED yapma, `guvenli_anlatim` içinde
  kesin isim olarak kullanma.
- `turkiye_ilgi_sinyalleri` bu videoda boş kalabilir: dışarıdan doğrulanmış
  sinyal yoksa boş liste döndür. Boş liste hata değildir; uydurulmuş sinyal
  hatadır. En az 3 sinyal üretmek için zorlama YOK.
- Video bir olay/anekdot videosuysa `arastirma_notu` alanına bunu açıkça yaz:
  "Bu videoda dışarıdan doğrulanabilir teknik veri yok; içerik videoda görülen
  olay üzerinden kurulmalı." Bu not sonraki aşamaların eksenini belirler.
"""

ANLATI_EKSENI_EDITORIAL_KURALI = """
⸻

🚨 BİLGİ YOĞUNLUĞU DÜŞÜK VİDEOLAR — EKSEN SEÇİMİ (ZORUNLU) 🚨

Fact Lock'ta VERIFIED/CONTRADICTED olgu, TL cinsinden doğrulanmış Türkiye
fiyatı ve puanı güçlü Türkiye ilgi sinyali YOKSA bu video "bilgi yoğun" bir
araç incelemesi DEĞİLDİR. Bu durumda:

- Ana hikâye (core_story) VİDEODA GÖRÜLEN OLAYDIR: ne yapılıyor, hangi
  ayrıntı şaşırtıyor, sonuç neden beklenmedik, iki kişinin tepkisi nasıl
  ayrışıyor. `visual_support` bu videoda en güçlü kanıttır.
- Yapay teknik bilgi, uzmanlık, bilimsel açıklama veya Türkiye pazarı açısı
  ÜRETME. `story_options` içinde kanıtsız teknik açıklama adayı açma; açtıysan
  `fact_strength` düşük olmalı ve seçilmemeli.
- `primary_facts` yalnız OBSERVED/VERIFIED maddelerden oluşur. INFERENCE
  maddelerini "gözlem" gibi yazma; `things_to_avoid` içine tahmin edilen
  nedenleri (malzeme/kaplama/sistem adları) açıkça ekle.
- `economic_or_practical_impact` ve `turkish_audience_relevance` yokluktan
  dolayı yüksek puanlanmaz. Bu videoda ilgiyi taşıyan şey şaşkınlık, merak ve
  doğal mizahtır; paylaşılma dürtüsü bunlardan doğar.
- `selection_rationale` içinde "görsel olay ekseni" seçildiğini ve nedenini
  (dış doğrulanmış kanıt yok) somut biçimde yaz.
"""

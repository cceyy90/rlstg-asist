"""PR #56 / Revizyon 4 — P2-1, P2-2, P3-5.

P2-1 (Claude bulgusu): İşaret bulunmadığında "en büyük video"nun final kabul
edilmesi, ANALİZ videosunun gerçek finalin yerine geçmesine yol açabiliyordu.
Ayrıca depoda duran doğrulanmış bir artefakt, doğrulanmamış bir adayla
ezilebiliyordu.

P2-2 (Claude bulgusu): Render hiç gerçekleşmediği hâlde hata yolunda analiz
videosu "final" gibi saklanabiliyordu.

Düzeltme: final seçimi artık yalnız alt worker'ın (``telegram_pipeline_worker``)
yazdığı koruma işareti + doğrulanmış SHA-256 kanıtıyla yapılır
(``_final_artefakt_kanitli_aday``). Boyut/uzantı/ad tek başına karar VERMEZ.
Kanıt yoksa dosya final olarak kaydedilmez; klasör saklama süresi boyunca
korunur (veri kaybı yok). Depoda doğrulanmış kopya varsa adayla değiştirilmez.

P3-5 (Claude bulgusu): İşaretteki ``created_at`` eksik/bozuk olduğunda temizlik
istisna ile kesilebiliyordu; artık güvenli parse edilir.
"""
import os
import time

import pytest

from telegram import vds_bot
from telegram.final_artifact import FinalArtifactError, sha256_of

from test_pr56_p1_4_final_artefakt import CHAT_ID, _AUTOIs


def _kanit_yaz(sahne, ad=None, state="unprotected"):
    """Alt worker'ın yazdığı işaretin aynısı (source_name + SHA-256 + boyut)."""
    return sahne.isaret_yaz(state, ad=ad)


# ---------------------------------------------------------------------------
# P2-1: final kararı kanıta dayanır; analiz videosu finali EZEMEZ
# ---------------------------------------------------------------------------


def test_kanit_yoksa_analiz_videosu_final_kaydedilmez(tmp_path, monkeypatch):
    """İşaret yok: klasördeki video final SAYILMAZ, depoya alınmaz."""
    sahne = _AUTOIs(tmp_path, monkeypatch)

    assert sahne.temizle() is False

    assert sahne.is_klasoru.exists(), "kanıtsız video varken klasör silinmemeli"
    assert sahne.depo.exists(sahne.task_id) is False if hasattr(sahne.depo, "exists") else True
    assert not (vds_bot.FINAL_ARTIFACT_ROOT / sahne.task_id).exists()
    assert sahne.karantina_dosyalari() == []
    isaret = vds_bot._final_artefakt_isareti_oku(sahne.is_klasoru)
    assert isaret["reason"] == "final_kaniti_yok"
    assert isaret["source_name"] == "", "kanıtsız aday işarete yazılmamalı"


def test_analiz_videosu_finalden_buyuk_olsa_da_ezemez(tmp_path, monkeypatch):
    """En büyük video değil, KANITLANAN dosya final olur (boyut karar vermez)."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    analiz = sahne.is_klasoru / "analiz_buyuk.mp4"
    analiz.write_bytes(os.urandom(256 * 1024))  # finalden (48 KB) çok daha büyük
    assert analiz.stat().st_size > sahne.final.stat().st_size
    assert _kanit_yaz(sahne, ad=sahne.final.name)

    assert sahne.temizle() is True

    manifest = sahne.depo.read(sahne.task_id)
    assert manifest["sha256"] == sahne.final_sha, "analiz videosu final olarak kaydedildi"
    assert manifest["source_name"] == sahne.final.name
    assert sha256_of(sahne.depo.video_path(sahne.task_id)) == sahne.final_sha
    assert not sahne.is_klasoru.exists()


def test_kanit_yoksa_buyuk_analiz_videosu_kaydedilmez(tmp_path, monkeypatch):
    """Kanıt yokken en büyük video analiz kopyasıysa hiçbir şey final yapılmaz."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    (sahne.is_klasoru / "analiz_buyuk.mp4").write_bytes(os.urandom(256 * 1024))

    assert sahne.temizle() is False

    assert not (vds_bot.FINAL_ARTIFACT_ROOT / sahne.task_id).exists()
    assert sahne.karantina_dosyalari() == []
    assert sahne.is_klasoru.exists()


def test_eski_parent_isareti_kanit_sayilmaz(tmp_path, monkeypatch):
    """Eski sürümün yazdığı (SHA-256'sız) ``unprotected`` işaret kanıt DEĞİL."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    analiz = sahne.is_klasoru / "analiz_buyuk.mp4"
    analiz.write_bytes(os.urandom(256 * 1024))
    # Revizyon 3 öncesi parent işareti: sha256 boş, source_name tahminle yazılmış.
    vds_bot._final_artefakt_isareti_yaz(sahne.is_klasoru, {
        "schema_version": 1, "state": "unprotected", "task_id": sahne.task_id,
        "source_name": analiz.name, "sha256": "", "size_bytes": 0,
        "created_at": time.time(),
    })

    assert vds_bot._final_artefakt_kanitli_aday(
        sahne.is_klasoru, vds_bot._final_artefakt_isareti_oku(sahne.is_klasoru),
    ) is None
    assert sahne.temizle() is False
    assert not (vds_bot.FINAL_ARTIFACT_ROOT / sahne.task_id).exists()


def test_isaret_sha_uyusmuyorsa_kanit_sayilmaz(tmp_path, monkeypatch):
    """İşaretteki SHA-256 dosyayla uyuşmuyorsa aday final kabul edilmez."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    assert sahne.isaret_yaz("unprotected", sha="0" * 64)

    isaret = vds_bot._final_artefakt_isareti_oku(sahne.is_klasoru)
    assert vds_bot._final_artefakt_kanitli_aday(sahne.is_klasoru, isaret) is None
    assert sahne.temizle() is False
    assert not (vds_bot.FINAL_ARTIFACT_ROOT / sahne.task_id).exists()


def test_isaret_baska_dosyayi_gosterirse_kanit_sayilmaz(tmp_path, monkeypatch):
    """``source_name`` klasörde yoksa/symlink ise kanıt yoktur."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    assert sahne.isaret_yaz("unprotected", ad="olmayan.mp4")

    isaret = vds_bot._final_artefakt_isareti_oku(sahne.is_klasoru)
    assert vds_bot._final_artefakt_kanitli_aday(sahne.is_klasoru, isaret) is None


def test_dogrulanmis_artefakt_adayla_degistirilmez(tmp_path, monkeypatch):
    """Depoda DOĞRULANMIŞ kopya varsa iş klasöründeki aday onu EZEMEZ."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    manifest = sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)
    onceki_sha = manifest["sha256"]
    # İş klasörüne FARKLI içerikli yeni bir video düşer (ör. yarım kalmış yeni
    # deneme). Hiçbir işaret yok: aday doğrulanmamış.
    yeni = sahne.is_klasoru / "yeni_deneme.mp4"
    yeni.write_bytes(os.urandom(64 * 1024))
    assert sha256_of(yeni) != onceki_sha

    assert sahne.temizle() is True

    assert sahne.depo.verify(sahne.task_id), "doğrulanmış artefakt bozuldu"
    assert sahne.depo.read(sahne.task_id)["sha256"] == onceki_sha
    assert sha256_of(sahne.depo.video_path(sahne.task_id)) == onceki_sha
    assert not sahne.is_klasoru.exists()
    # Doğrulanmamış aday final olarak KAYDEDİLMEDİ.
    assert sahne.depo.read(sahne.task_id)["source_name"] == sahne.final.name


def test_dogrulanmis_artefakt_ayni_icerikse_klasor_silinir(tmp_path, monkeypatch):
    """Aday depodaki kopyayla AYNI içerikse klasör normal biçimde silinir."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    manifest = sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)

    assert sahne.temizle() is True

    assert not sahne.is_klasoru.exists()
    assert sahne.depo.read(sahne.task_id)["sha256"] == manifest["sha256"]
    assert sahne.depo.verify(sahne.task_id)


def test_yeni_kopya_basarisizsa_onceki_saglam_artefakt_korunur(tmp_path, monkeypatch):
    """Yeniden oluşturma başarısız olursa önceki SAĞLAM artefakt yerinde kalır."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    manifest = sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)
    onceki_sha = manifest["sha256"]
    # Depodaki hedefi boz (kaynak sağlam): preserve yeniden oluşturmaya çalışacak.
    sahne.artefakt_boz()

    from telegram import final_artifact as fa

    def patlat(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(fa.FinalArtifactStore, "_place", patlat)
    with pytest.raises((FinalArtifactError, OSError)):
        sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)

    # Yarım/eski dosya SİLİNMEDİ: hedef hâlâ orada (bozuk olsa da) ve manifest
    # sağlam kaydı gösteriyor; geçici dosya artığı kalmadı.
    hedef = sahne.depo.video_path(sahne.task_id)
    assert hedef.exists(), "başarısız kopyalama mevcut artefaktı sildi"
    artiklar = [y.name for y in hedef.parent.iterdir() if y.name.endswith(".tmp")]
    assert artiklar == []
    assert sahne.depo.read(sahne.task_id)["sha256"] == onceki_sha


def test_gecici_dosya_uzerinden_atomik_degisim(tmp_path, monkeypatch):
    """Yeni kopya önce geçici ada yazılır; hedef ancak doğrulanınca değişir."""
    from telegram import final_artifact as fa

    sahne = _AUTOIs(tmp_path, monkeypatch)
    manifest = sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)
    sahne.artefakt_boz()
    hedef = sahne.depo.video_path(sahne.task_id)

    yerine_koy = []
    gercek_replace = fa.os.replace

    def izle(kaynak, varis):
        yerine_koy.append((str(kaynak), str(varis)))
        return gercek_replace(kaynak, varis)

    monkeypatch.setattr(fa.os, "replace", izle)
    sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)

    assert yerine_koy, "atomik değişim (os.replace) kullanılmadı"
    assert any(kaynak != str(hedef) for kaynak, varis in yerine_koy if str(varis) == str(hedef))
    assert sahne.depo.read(sahne.task_id)["sha256"] == manifest["sha256"]
    assert sahne.depo.verify(sahne.task_id)


# ---------------------------------------------------------------------------
# P2-2: render tamamlanmadıysa analiz videosu final olarak SAKLANMAZ
# ---------------------------------------------------------------------------


def test_render_tamamlanmadan_analiz_videosu_saklanmaz(tmp_path, monkeypatch):
    """Render hiç çalışmadı (işaret yok, sadece analiz kopyaları): kayıt YOK."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    sahne.final.unlink()  # gerçek final render edilmedi
    (sahne.is_klasoru / "analiz_ara.mp4").write_bytes(os.urandom(8 * 1024))
    (sahne.is_klasoru / "giris.mp4").write_bytes(os.urandom(32 * 1024))

    assert sahne.temizle() is False

    assert not (vds_bot.FINAL_ARTIFACT_ROOT / sahne.task_id).exists()
    assert sahne.karantina_dosyalari() == []
    assert sahne.is_klasoru.exists()


def test_render_yarida_kaldiysa_ve_isaret_varsa_dogru_dosya_korunur(tmp_path, monkeypatch):
    """Render bitmiş, koruma başarısız: KANITLI dosya kurtarılır (analiz değil)."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    (sahne.is_klasoru / "analiz_buyuk.mp4").write_bytes(os.urandom(128 * 1024))
    assert _kanit_yaz(sahne, ad=sahne.final.name)

    assert sahne.temizle() is True

    manifest = sahne.depo.read(sahne.task_id)
    assert manifest["sha256"] == sahne.final_sha
    assert sha256_of(sahne.depo.video_path(sahne.task_id)) == sahne.final_sha


# ---------------------------------------------------------------------------
# P3-5: created_at eksik/bozuk → temizlik hata vermez, veri süresiz birikmez
# ---------------------------------------------------------------------------


def _isaret_yaz_created_at(sahne, created_at, *, state="unprotected", ad=None):
    kayit = {
        "schema_version": 1,
        "state": state,
        "task_id": sahne.task_id,
        "source_name": ad if ad is not None else "",
        "sha256": "",
        "size_bytes": 0,
    }
    if created_at is not ...:
        kayit["created_at"] = created_at
    assert vds_bot._final_artefakt_isareti_yaz(sahne.is_klasoru, kayit)


@pytest.mark.parametrize("bozuk", ["", "abc", None, True, []])
def test_gecersiz_created_at_videolu_klasoru_korur(tmp_path, monkeypatch, bozuk):
    """Bozuk/eksik tarih: video varsa klasör saklama süresi boyunca korunur."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    _isaret_yaz_created_at(sahne, bozuk)
    sahne.yaslandir(3 * 24 * 60 * 60)  # 2×JOB_TIMEOUT'tan eski, 14 günden taze

    assert vds_bot._guvenli_zaman(bozuk) is None
    assert vds_bot._kurtarilan_is_klasoru_korunuyor(sahne.is_klasoru) is True

    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))
    assert vds_bot._eski_is_klasorlerini_temizle() == []
    assert sahne.is_klasoru.exists() and sahne.final.exists()


@pytest.mark.parametrize("bozuk", ["", "abc", None, True])
def test_gecersiz_created_at_videosuz_klasor_eski_gibi_silinir(tmp_path, monkeypatch, bozuk):
    """Bozuk tarih + video yok: mevcut temizlik davranışı değişmez."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    sahne.final.unlink()
    (sahne.is_klasoru / "analiz_ara.mp4").unlink()
    (sahne.is_klasoru / "ses.wav").write_bytes(b"x")
    _isaret_yaz_created_at(sahne, bozuk)
    sahne.yaslandir(3 * 24 * 60 * 60)
    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))

    assert vds_bot._kurtarilan_is_klasoru_korunuyor(sahne.is_klasoru) is False
    assert vds_bot._eski_is_klasorlerini_temizle() == [sahne.is_klasoru.name]
    assert not sahne.is_klasoru.exists()


def test_eksik_created_at_alanı_temizligi_durdurmaz(tmp_path, monkeypatch):
    """``created_at`` alanı hiç yoksa da tarama istisna atmaz."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    _isaret_yaz_created_at(sahne, ...)  # alan yok
    sahne.yaslandir(30 * 24 * 60 * 60)  # saklama süresi doldu
    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))

    assert vds_bot._kurtarilan_is_klasoru_korunuyor(sahne.is_klasoru) is False
    assert vds_bot._eski_is_klasorlerini_temizle() == [sahne.is_klasoru.name]
    assert not sahne.is_klasoru.exists()


def test_gecerli_created_at_eski_davranis(tmp_path, monkeypatch):
    """Geçerli tarih: saklama süresi dolunca silinir, tazeyken korunur."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    _isaret_yaz_created_at(sahne, time.time(), ad=sahne.final.name)
    assert vds_bot._guvenli_zaman(time.time()) is not None
    assert vds_bot._kurtarilan_is_klasoru_korunuyor(sahne.is_klasoru) is True

    _isaret_yaz_created_at(sahne, time.time() - 30 * 24 * 60 * 60, ad=sahne.final.name)
    assert vds_bot._kurtarilan_is_klasoru_korunuyor(sahne.is_klasoru) is False


def test_marker_dosyasinda_nan_tarih_temizligi_durdurmaz(tmp_path, monkeypatch):
    """Diskte elle bozulmuş ``NaN`` tarih: parse güvenli, veri korunur."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    # ``_atomic_json`` NaN yazmayı reddeder; bozulma doğrudan dosyaya simüle edilir.
    yol = sahne.is_klasoru / vds_bot.FINAL_ARTEFAKT_ISARET_ADI
    yol.write_text(
        '{"schema_version": 1, "state": "unprotected", "task_id": "%s", '
        '"source_name": "%s", "sha256": "", "size_bytes": 0, "created_at": NaN}'
        % (sahne.task_id, sahne.final.name),
        encoding="utf-8",
    )
    sahne.yaslandir(3 * 24 * 60 * 60)

    isaret = vds_bot._final_artefakt_isareti_oku(sahne.is_klasoru)
    assert vds_bot._guvenli_zaman(isaret.get("created_at")) is None
    assert vds_bot._kurtarilan_is_klasoru_korunuyor(sahne.is_klasoru) is True
    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))
    assert vds_bot._eski_is_klasorlerini_temizle() == []
    assert sahne.final.exists()


def test_baska_gorevin_isareti_kanit_sayilmaz(tmp_path, monkeypatch):
    """İşaretteki ``task_id`` bu klasörün göreviyle uyuşmuyorsa kanıt değildir."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    vds_bot._final_artefakt_isareti_yaz(sahne.is_klasoru, {
        "schema_version": 1, "state": "unprotected", "task_id": "baska_gorev",
        "source_name": sahne.final.name, "sha256": sahne.final_sha,
        "size_bytes": sahne.final.stat().st_size, "created_at": time.time(),
    })

    isaret = vds_bot._final_artefakt_isareti_oku(sahne.is_klasoru)
    assert vds_bot._final_artefakt_kanitli_aday(
        sahne.is_klasoru, isaret, sahne.task_id) is None
    assert sahne.temizle() is False
    assert not (vds_bot.FINAL_ARTIFACT_ROOT / sahne.task_id).exists()

"""PR #56 / P1-4 — AUTO Telegram teslimat hatasında final videonun silinmesi.

Kök neden zinciri: ``job_calistir()`` iş için geçici bir çalışma klasörü açar ve
``TMPDIR`` ile alt worker'a verir. Final video bu klasörün içinde üretilir.
Telegram gönderimi kesin reddedilse ya da sonucu belirsiz kalsa bile parent
worker ``finally`` bloğunda ``shutil.rmtree(is_klasoru)`` çağırıyordu; final
video da o klasörde olduğu için kurtarılabilecek çıktı yok oluyordu.

Çözüm: final video, Telegram'a gönderim DENENMEDEN hemen önce
``data/final_artifacts`` altına alınır (aynı dosya sisteminde ``os.link``,
değilse fsync'li kopya + SHA-256 doğrulaması). Kayıt, AUTO görev kimliğiyle
manifest olarak ve delivery ledger'daki ``recoverable_artifacts`` alanıyla
ilişkilendirilir. Teslimat başarılıysa kopya bırakılır; kesin ret/belirsiz
sonuçta saklanır ve OTOMATİK TEKRAR GÖNDERİM YAPILMAZ.

MANUEL teslimat davranışı değişmedi: kurtarma yalnız AUTO pipeline worker'ında
(``telegram_pipeline_worker``) devreye girer.
"""
import errno
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")
os.environ.setdefault("TELEGRAM_CHAT_ID", "42")

from telegram import telegram_pipeline_worker as worker  # noqa: E402
from telegram import vds_bot  # noqa: E402
from telegram.delivery_ledger import ARTIFACT_KEY, DeliveryLedger  # noqa: E402
from telegram.final_artifact import (  # noqa: E402
    ARTIFACT_NAME, FinalArtifactError, FinalArtifactStore, sha256_of,
)

TASK_ID = "tg_auto_42_500"
CHAT_ID = "42"


class Sahne:
    """Bir AUTO görevinin teslimat sahnesi: iş klasörü + ledger + depo."""

    def __init__(self, tmp_path, monkeypatch, *, task_id=TASK_ID):
        self.task_id = task_id
        self.is_klasoru = tmp_path / f"work_{task_id}"
        self.is_klasoru.mkdir()
        self.final_video = self.is_klasoru / "final.mp4"
        self.final_video.write_bytes(os.urandom(64 * 1024))
        self.depo_koku = tmp_path / "final_artifacts"
        self.ledger = DeliveryLedger(tmp_path / "queue", task_id)
        self.ledger.initialize_assets({"video": "pending", "caption": "pending"})
        monkeypatch.setattr(worker, "_DELIVERY_CONTEXT", (self.ledger, lambda: True))
        monkeypatch.setattr(worker, "FINAL_ARTIFACT_ROOT", self.depo_koku)
        monkeypatch.setattr(worker, "_FINAL_ARTIFACT_STORE", None)
        monkeypatch.setenv("DELIVERY_TASK_ID", task_id)

    # worker yardımcıları -------------------------------------------------
    def koru(self, log=None):
        return worker._preserve_final_video(self.final_video, log or (lambda *_a, **_k: None))

    def teslim_sonucu(self, video_status, log=None):
        return worker._finalize_final_video_artifact(
            self.koru(), {"video": video_status, "caption": "delivered"},
            log or (lambda *_a, **_k: None),
        )

    @property
    def depo(self):
        return FinalArtifactStore(self.depo_koku)

    @property
    def artefakt(self):
        return self.depo.video_path(self.task_id)

    def artefakt_sil(self):
        if self.artefakt.exists():
            self.artefakt.unlink()

    def artefakt_boz(self):
        """Depodaki hedefi AYNI boyutta farklı içerikle bozar (hash tutmaz).

        Depo hedefi kaynağa HARDLINK olabilir; bozma işlemi bağı kopararak
        yapılır ki senaryo "hedef bozuk, KAYNAK sağlam" olsun.
        """
        boyut = self.artefakt.stat().st_size
        self.artefakt.unlink()
        self.artefakt.write_bytes(os.urandom(boyut))

    def is_klasoru_sil(self):
        """Parent worker'ın güvenli ``finally`` temizliği."""
        shutil.rmtree(self.is_klasoru, ignore_errors=True)


@pytest.fixture()
def sahne(tmp_path, monkeypatch):
    return Sahne(tmp_path, monkeypatch)


# --------------------------------------------------------------------------
# Başarılı teslimat
# --------------------------------------------------------------------------
def test_basarili_teslimat_korunan_kopyayi_birakir(sahne):
    manifest = sahne.koru()
    assert manifest["sha256"] == sha256_of(sahne.final_video)
    assert sahne.artefakt.exists() and sahne.depo.verify(sahne.task_id)

    sahne.teslim_sonucu("delivered")

    assert not sahne.artefakt.exists()
    assert not sahne.depo.task_dir(sahne.task_id).exists()
    kayit = sahne.ledger.summary()["recoverable_artifacts"][ARTIFACT_KEY]
    assert kayit["status"] == "released"
    assert kayit["sha256"] == manifest["sha256"]
    # Orijinal final video (teslim edilen dosya) yerinde kalır; temizliği parent
    # worker'ın mevcut akışı yapar.
    assert sahne.final_video.exists()


# --------------------------------------------------------------------------
# Kesin hata / belirsiz sonuç
# --------------------------------------------------------------------------
def test_kesin_teslimat_hatasinda_video_korunur(sahne):
    manifest = sahne.koru()
    sahne.teslim_sonucu("failed")

    assert sahne.artefakt.exists()
    assert sahne.depo.verify(sahne.task_id)
    guncel = sahne.depo.read(sahne.task_id)
    assert guncel["delivery_status"] == "failed_definitive"
    assert guncel["sha256"] == manifest["sha256"]
    kayit = sahne.ledger.summary()["recoverable_artifacts"][ARTIFACT_KEY]
    assert kayit["status"] == "preserved"
    assert kayit["delivery_status"] == "failed_definitive"
    assert kayit["task_id"] == sahne.task_id


def test_belirsiz_teslimatta_video_korunur_ve_tekrar_gonderilmez(sahne, monkeypatch):
    gonderim = []
    monkeypatch.setattr(worker, "send_video", lambda *a, **k: gonderim.append(a) or {})
    monkeypatch.setattr(worker, "requests", type("R", (), {"post": staticmethod(lambda *a, **k: (_ for _ in ()).throw(AssertionError("ağ çağrısı yok")))}))

    manifest = sahne.koru()
    sahne.teslim_sonucu("ambiguous")

    guncel = sahne.depo.read(sahne.task_id)
    assert guncel["delivery_status"] == "ambiguous"
    assert guncel["sha256"] == manifest["sha256"]
    assert sahne.artefakt.exists()
    assert gonderim == []  # otomatik tekrar gönderim YOK
    assert sahne.ledger.summary()["recoverable_artifacts"][ARTIFACT_KEY]["status"] == "preserved"


# --------------------------------------------------------------------------
# Çökme / yeniden başlatma
# --------------------------------------------------------------------------
@pytest.mark.parametrize("kopi_yolu", [False, True])
def test_worker_teslimat_sirasinda_cokse_de_video_korunur(tmp_path, monkeypatch, kopi_yolu):
    sahne = Sahne(tmp_path, monkeypatch)
    if kopi_yolu:
        # Farklı dosya sistemi senaryosu: hardlink başarısız → fsync'li kopya.
        def link_yok(*_a, **_k):
            raise OSError(errno.EXDEV, "cross-device link")

        monkeypatch.setattr(os, "link", link_yok)

    manifest = sahne.koru()
    assert manifest["placement"] == ("copy" if kopi_yolu else "hardlink")

    # Parent worker hiçbir finally çalıştıramadan süreç ölür; ardından güvenli
    # başlangıç temizliği çalışma klasörünü siler.
    sahne.is_klasoru_sil()
    assert not sahne.final_video.exists()

    assert sahne.artefakt.exists()
    assert sahne.depo.verify(sahne.task_id)
    assert sahne.depo.read(sahne.task_id)["delivery_status"] == "pending"
    assert sahne.ledger.summary()["recoverable_artifacts"][ARTIFACT_KEY]["sha256"] == manifest["sha256"]


def test_bot_yeniden_basladiginda_dosya_gorev_iliskisi_korunur(tmp_path, monkeypatch):
    sahne = Sahne(tmp_path, monkeypatch)
    manifest = sahne.koru()
    sahne.is_klasoru_sil()

    # Yeni süreç: depo ve ledger yeniden açılır (bellekte hiçbir şey yok).
    monkeypatch.setattr(worker, "_FINAL_ARTIFACT_STORE", None)
    yeni_depo = FinalArtifactStore(sahne.depo_koku)
    yeni_ledger = DeliveryLedger(tmp_path / "queue", sahne.task_id)

    assert yeni_depo.verify(sahne.task_id)
    assert yeni_depo.read(sahne.task_id)["sha256"] == manifest["sha256"]
    kayit = yeni_ledger.summary()["recoverable_artifacts"][ARTIFACT_KEY]
    assert kayit["task_id"] == sahne.task_id
    assert kayit["sha256"] == manifest["sha256"]
    assert kayit["relative_path"].endswith(ARTIFACT_NAME)


# --------------------------------------------------------------------------
# Bütünlük / hash doğrulaması
# --------------------------------------------------------------------------
def test_hash_dogrulamasi_bozulmayi_yakalar(sahne):
    manifest = sahne.koru()
    assert sahne.depo.verify(sahne.task_id)

    veri = bytearray(sahne.artefakt.read_bytes())
    veri[0] ^= 0xFF
    sahne.artefakt.write_bytes(bytes(veri))

    assert sahne.depo.verify(sahne.task_id) is False
    assert sahne.depo.read(sahne.task_id)["sha256"] == manifest["sha256"]


def test_bozuk_kaynak_depoya_alinmaz(tmp_path, monkeypatch):
    sahne = Sahne(tmp_path, monkeypatch)

    def bozuk_kopya(*_a, **_k):
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(os, "link", bozuk_kopya)
    monkeypatch.setattr(
        "telegram.final_artifact.sha256_of",
        lambda path, chunk=0: "0" * 64 if Path(path).name.startswith(".artifact.") else sha256_of(path),
    )
    with pytest.raises(FinalArtifactError):
        sahne.depo.preserve(sahne.final_video, sahne.task_id)
    assert not sahne.artefakt.exists()


# --------------------------------------------------------------------------
# Görevler arası izolasyon
# --------------------------------------------------------------------------
def test_farkli_gorevlerin_artefaktlari_karismaz(tmp_path, monkeypatch):
    a = Sahne(tmp_path, monkeypatch, task_id="tg_auto_42_601")
    a.final_video.write_bytes(b"A" * 4096)
    a.koru()
    b = Sahne(tmp_path, monkeypatch, task_id="tg_auto_42_602")
    b.depo_koku = a.depo_koku
    b.ledger = DeliveryLedger(tmp_path / "queue", b.task_id)
    b.ledger.initialize_assets({"video": "pending"})
    monkeypatch.setattr(worker, "FINAL_ARTIFACT_ROOT", a.depo_koku)
    monkeypatch.setattr(worker, "_FINAL_ARTIFACT_STORE", None)
    b.final_video.write_bytes(b"B" * 8192)
    b.koru()

    depo = FinalArtifactStore(a.depo_koku)
    assert depo.video_path(a.task_id).read_bytes().startswith(b"A")
    assert depo.video_path(b.task_id).read_bytes().startswith(b"B")
    assert depo.read(a.task_id)["sha256"] != depo.read(b.task_id)["sha256"]

    depo.release(a.task_id, reason="delivered")
    assert not depo.video_path(a.task_id).exists()
    assert depo.verify(b.task_id)


# --------------------------------------------------------------------------
# Saklama politikası ve disk temizliği
# --------------------------------------------------------------------------
def test_disk_temizligi_taze_kurtarilabilir_videoyu_silmez(tmp_path, monkeypatch):
    sahne = Sahne(tmp_path, monkeypatch)
    sahne.koru()
    sahne.teslim_sonucu("ambiguous")

    # Bot yeniden başlar: günlük/başlangıç temizliği kurtarılabilir kaydı silmez.
    silinen = vds_bot._eski_final_artefaktlarini_temizle(lambda *_a, **_k: None)

    assert silinen == []
    assert sahne.artefakt.exists()
    assert sahne.depo.verify(sahne.task_id)


def test_saklama_suresi_dolan_kayit_temizlenir(tmp_path, monkeypatch):
    sahne = Sahne(tmp_path, monkeypatch)
    eski = time.time() - 30 * 24 * 60 * 60
    sahne.depo.preserve(sahne.final_video, sahne.task_id, delivery_status="ambiguous", now=eski)
    sahne.depo.mark_delivery(sahne.task_id, "ambiguous")

    silinen = sahne.depo.cleanup()

    assert silinen == [sahne.task_id]
    assert not sahne.depo.task_dir(sahne.task_id).exists()


def test_defter_teslim_edildi_diyorsa_kayit_birakilir(tmp_path, monkeypatch):
    sahne = Sahne(tmp_path, monkeypatch)
    sahne.koru()
    # Teslimat başarılı oldu ama kayıt bırakılamadan kesinti oldu.
    sahne.ledger.begin("video", 0, 1, lease_valid=lambda: True)
    sahne.ledger.finish("video", 0, "delivered", message_id=10)

    silinen = sahne.depo.cleanup(ledger_delivery=lambda _tid: "delivered")

    assert silinen == [sahne.task_id]
    assert not sahne.artefakt.exists()


def test_defter_belirsiz_diyorsa_kayit_korunur(tmp_path, monkeypatch):
    sahne = Sahne(tmp_path, monkeypatch)
    sahne.koru()
    sahne.ledger.begin("video", 0, 1, lease_valid=lambda: True)
    sahne.ledger.recover()  # sending → ambiguous

    silinen = sahne.depo.cleanup(ledger_delivery=lambda _tid: "ambiguous")

    assert silinen == []
    assert sahne.artefakt.exists()


def test_manifesti_olmayan_taze_kayit_erken_silinmez(tmp_path, monkeypatch):
    """Yarım kalmış (manifest yazılmadan çökme) kayıt da erken silinmez."""
    sahne = Sahne(tmp_path, monkeypatch)
    klasor = sahne.depo.task_dir(sahne.task_id)
    klasor.mkdir(parents=True)
    (klasor / ARTIFACT_NAME).write_bytes(b"yarim" * 1024)

    assert sahne.depo.cleanup() == []
    assert (klasor / ARTIFACT_NAME).exists()


# --------------------------------------------------------------------------
# MANUEL akışı değişmedi
# --------------------------------------------------------------------------
def test_manuel_akis_kurtarma_deposuna_dokunmaz(sahne, monkeypatch):
    """MANUEL teslimatı bu mekanizmayı kullanmaz (kontrollü worker ayrı)."""
    kaynak = Path(__file__).resolve().parents[1] / "telegram" / "controlled_pipeline_worker.py"
    metin = kaynak.read_text(encoding="utf-8")
    assert "final_artifact" not in metin
    assert "_preserve_final_video" not in metin

    # Zamanlanmış görev bağlamı yoksa (eski/legacy çalışma) hiçbir kayıt yapılmaz.
    monkeypatch.setattr(worker, "_DELIVERY_CONTEXT", False)
    monkeypatch.setattr(worker, "_FINAL_ARTIFACT_STORE", None)
    assert worker._preserve_final_video(sahne.final_video, lambda *_a, **_k: None) is None
    assert not sahne.artefakt.exists()


# ==========================================================================
# REVİZYON (denetim bulgusu): koruma kurulamadığında parent temizliği
# ==========================================================================
# Kök neden: ``_preserve_final_video()`` başarısız olduğunda ``process()``
# teslimata devam ediyordu; teslimat başarısız olursa parent worker'ın
# ``finally`` bloğundaki ``shutil.rmtree(is_klasoru)`` final videoyu yine
# siliyordu. Yani kurtarma deposu çalışmadığında kayıp senaryosu açıktı.
#
# Çözüm: alt worker iş klasörüne koruma işareti yazar (``preserved`` /
# ``unprotected``). Parent temizliği artık videoyu KORUNDUĞU KANITLANMADAN
# silmez: depoya almayı yeniden dener, olmazsa DATA_DIR altına görev kimliğiyle
# kopyalar, o da olmazsa klasörü bırakır (başlangıç temizliği de saklama süresi
# dolmadan dokunmaz). MANUEL akışı bu yolu kullanmaz.
# ==========================================================================
import inspect  # noqa: E402


class _AUTOIs:
    """Parent worker temizlik sahnesi: iş klasörü + kurtarma deposu + defter."""

    def __init__(self, tmp_path, monkeypatch, *, task_id=TASK_ID, video_durumu=None):
        self.task_id = task_id
        self.veri = tmp_path / "data"
        self.veri.mkdir()
        self.is_klasoru = tmp_path / f"rlstg_is_{os.getpid()}_500_abcd"
        self.is_klasoru.mkdir()
        self.final = self.is_klasoru / "output_deadbeef.mp4"
        self.final.write_bytes(os.urandom(48 * 1024))
        self.final_sha = sha256_of(self.final)
        # Geçici klasörde başka video dosyaları da olur: işaret/seçim önemli.
        (self.is_klasoru / "analiz_ara.mp4").write_bytes(os.urandom(2 * 1024))
        self.kuyruk = tmp_path / "queue"
        monkeypatch.setattr(vds_bot, "DATA_DIR", self.veri, raising=False)
        monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", self.kuyruk, raising=False)
        monkeypatch.setattr(vds_bot, "FINAL_ARTIFACT_ROOT", tmp_path / "final_artifacts", raising=False)
        monkeypatch.setattr(vds_bot, "_FINAL_ARTEFAKT_DEPOSU", None, raising=False)
        self.ledger = DeliveryLedger(self.kuyruk, task_id)
        self.ledger.initialize_assets({"video": "pending"})
        if video_durumu == "delivered":
            self.ledger.begin("video", 0, 1, lease_valid=lambda: True)
            self.ledger.finish("video", 0, "delivered", message_id=9001)
        if video_durumu == "failed_definitive":
            self.ledger.begin("video", 0, 1, lease_valid=lambda: True)
            self.ledger.finish("video", 0, "failed_definitive")
        elif video_durumu == "ambiguous":
            self.ledger.begin("video", 0, 1, lease_valid=lambda: True)
            self.ledger.finish("video", 0, "ambiguous")
        self.gonderim = []

    @property
    def depo(self):
        return FinalArtifactStore(vds_bot.FINAL_ARTIFACT_ROOT)

    def isaret_yaz(self, state, *, sha=None, ad=None):
        return vds_bot._final_artefakt_isareti_yaz(self.is_klasoru, {
            "schema_version": 1,
            "state": state,
            "task_id": self.task_id,
            "source_name": ad or self.final.name,
            "sha256": sha if sha is not None else sha256_of(self.final),
            "size_bytes": self.final.stat().st_size,
            "created_at": time.time(),
        })

    def temizle(self):
        return vds_bot._guvenli_is_klasoru_temizle(
            self.is_klasoru, {"chat_id": CHAT_ID}, {"task_id": self.task_id},
        )

    def karantina_dosyalari(self):
        return sorted(self.veri.glob(f"{vds_bot.KURTARILAN_FINAL_ONEKI}*"))

    def artefakt_sil(self):
        sahne_video = self.depo.video_path(self.task_id)
        if sahne_video.exists():
            sahne_video.unlink()

    def artefakt_boz(self):
        """Depodaki hedefi AYNI boyutta farklı içerikle bozar (hash tutmaz).

        Hedef kaynağa hardlink olabilir: bağ koparılarak bozulur ki kaynak sağlam
        kalsın ("bozuk hedef, sağlam kaynak" senaryosu).
        """
        yol = self.depo.video_path(self.task_id)
        boyut = yol.stat().st_size
        yol.unlink()
        yol.write_bytes(os.urandom(boyut))

    def yaslandir(self, yas=30 * 24 * 60 * 60):
        """Klasördeki TÜM girdileri eskitir (temizlik yaşı dosyalara bakar)."""
        eski = time.time() - yas
        for yol in sorted(self.is_klasoru.rglob("*")) + [self.is_klasoru]:
            os.utime(yol, (eski, eski))


def test_parent_temizligi_korunan_videoyu_silmez(tmp_path, monkeypatch):
    sahne = _AUTOIs(tmp_path, monkeypatch)
    manifest = sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)
    assert sahne.isaret_yaz("preserved", sha=manifest["sha256"])

    assert sahne.temizle() is True

    assert not sahne.is_klasoru.exists(), "korunan video varken klasör silinmeli"
    assert sahne.depo.verify(sahne.task_id)
    assert sahne.karantina_dosyalari() == []


def test_parent_temizligi_koruma_yoksa_videoyu_kurtarir(tmp_path, monkeypatch):
    """Koruma başarısız (işaret ``unprotected``): parent videoyu görevle kurtarır."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    # Alt worker depoya alamadığında bu işareti yazar (dosya + SHA-256 kanıtı).
    assert sahne.isaret_yaz("unprotected")

    assert sahne.temizle() is True

    assert not sahne.is_klasoru.exists()
    assert sahne.depo.verify(sahne.task_id), "final video depoda doğrulanamadı"
    manifest = sahne.depo.read(sahne.task_id)
    assert manifest["sha256"] == sahne.final_sha
    assert manifest["task_id"] == sahne.task_id
    assert manifest["delivery_status"] == "ambiguous"  # teslimat sonucu belirsiz
    kayit = DeliveryLedger(sahne.kuyruk, sahne.task_id).summary()["recoverable_artifacts"][ARTIFACT_KEY]
    assert kayit["status"] == "preserved" and kayit["task_id"] == sahne.task_id
    assert sahne.gonderim == []  # otomatik tekrar gönderim YOK


def test_kesin_ret_durumunda_kurtarilan_kayit_isaretlenir(tmp_path, monkeypatch):
    sahne = _AUTOIs(tmp_path, monkeypatch, video_durumu="failed_definitive")
    assert sahne.isaret_yaz("unprotected")
    assert sahne.temizle() is True
    assert sahne.depo.read(sahne.task_id)["delivery_status"] == "failed_definitive"
    assert sahne.depo.verify(sahne.task_id)


def test_hardlink_ve_kopya_basarisizsa_son_care_kopya_korunur(tmp_path, monkeypatch):
    """Depo yazamıyorsa video DATA_DIR altında görev kimliğiyle saklanır."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    assert sahne.isaret_yaz("unprotected")
    depo = vds_bot._final_artefakt_deposu()

    def patlat(*_a, **_k):
        raise FinalArtifactError("disk dolu / kopyalama hatası")

    monkeypatch.setattr(depo, "preserve", patlat)

    assert sahne.temizle() is True
    assert not sahne.is_klasoru.exists()

    dosyalar = [y for y in sahne.karantina_dosyalari() if y.suffix == ".mp4"]
    assert len(dosyalar) == 1
    kopya = dosyalar[0]
    assert kopya.name.startswith(f"{vds_bot.KURTARILAN_FINAL_ONEKI}{sahne.task_id}_")
    assert sha256_of(kopya) == sahne.final_sha
    yan_kayit = kopya.with_suffix(kopya.suffix + ".json")
    assert yan_kayit.exists()
    kayit = __import__("json").loads(yan_kayit.read_text(encoding="utf-8"))
    assert kayit["task_id"] == sahne.task_id and kayit["sha256"] == sahne.final_sha
    assert kayit["delivery_status"] == "ambiguous"
    assert kayit["retention_until"] > time.time()
    # Defterde de görevle eşleşiyor.
    defter = DeliveryLedger(sahne.kuyruk, sahne.task_id).summary()["recoverable_artifacts"]
    assert defter[ARTIFACT_KEY]["status"] == "preserved"
    assert defter[ARTIFACT_KEY]["sha256"] == sahne.final_sha


def test_manifest_yazimi_basarisizsa_video_kaybolmaz(tmp_path, monkeypatch):
    """Manifest yazılamazsa depo kaydı kurulamaz: video yine kurtarılır."""
    from telegram import final_artifact as artefakt_modulu

    sahne = _AUTOIs(tmp_path, monkeypatch)

    def patlat(*_a, **_k):
        raise OSError("manifest yazılamadı")

    assert sahne.isaret_yaz("unprotected")
    monkeypatch.setattr(artefakt_modulu, "_atomic_json", patlat)

    assert sahne.temizle() is True
    dosyalar = [y for y in sahne.karantina_dosyalari() if y.suffix == ".mp4"]
    assert len(dosyalar) == 1 and sha256_of(dosyalar[0]) == sahne.final_sha
    assert not sahne.is_klasoru.exists()


def test_disk_yazma_hatasinda_sessiz_kayip_olmaz(tmp_path, monkeypatch):
    """Depo + son çare kopya da başarısızsa klasör SİLİNMEZ."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    depo = vds_bot._final_artefakt_deposu()

    def patlat(*_a, **_k):
        raise FinalArtifactError("depo yazılamıyor")

    def karantina_patlat(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(depo, "preserve", patlat)
    monkeypatch.setattr(vds_bot, "_final_videoyu_karantinaya_al", karantina_patlat)

    assert sahne.temizle() is False
    assert sahne.is_klasoru.exists(), "kurtarılamayan video sessizce silindi"
    assert sahne.final.exists()
    isaret = vds_bot._final_artefakt_isareti_oku(sahne.is_klasoru)
    assert isaret["state"] == "unprotected"
    assert isaret["task_id"] == sahne.task_id
    # Başlangıç temizliği bu klasörü saklama süresi dolmadan silmez.
    assert vds_bot._kurtarilan_is_klasoru_korunuyor(sahne.is_klasoru) is True


def test_baslangic_temizligi_korunan_klasoru_silmez(tmp_path, monkeypatch):
    sahne = _AUTOIs(tmp_path, monkeypatch)
    sahne.isaret_yaz("unprotected")
    sahne.yaslandir()
    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))

    silinen = vds_bot._eski_is_klasorlerini_temizle()

    assert silinen == []
    assert sahne.is_klasoru.exists() and sahne.final.exists()

    # Koruma işareti tazeyse/saklama süresi dolduysa temizlenebilir.
    assert vds_bot._kurtarilan_is_klasoru_korunuyor(
        sahne.is_klasoru, simdi=time.time() + 30 * 24 * 60 * 60,
    ) is False


def test_baslangic_temizligi_iskaretsiz_eski_klasoru_siler(tmp_path, monkeypatch):
    """Koruma işareti olmayan eski klasör davranışı değişmedi."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    sahne.yaslandir()
    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))

    silinen = vds_bot._eski_is_klasorlerini_temizle()

    assert silinen == [sahne.is_klasoru.name]
    assert not sahne.is_klasoru.exists()


def test_karantina_kopyasi_saklama_suresi_dolmadan_silinmez(tmp_path, monkeypatch):
    sahne = _AUTOIs(tmp_path, monkeypatch)
    assert sahne.isaret_yaz("unprotected")
    depo = vds_bot._final_artefakt_deposu()
    monkeypatch.setattr(depo, "preserve", lambda *_a, **_k: (_ for _ in ()).throw(FinalArtifactError("yok")))
    assert sahne.temizle() is True
    kopya = [y for y in sahne.karantina_dosyalari() if y.suffix == ".mp4"]
    assert kopya

    assert vds_bot._eski_kurtarilan_finalleri_temizle() == []
    assert kopya[0].exists()

    eski_zaman = time.time() - 30 * 24 * 60 * 60
    os.utime(kopya[0], (eski_zaman, eski_zaman))
    silinen = vds_bot._eski_kurtarilan_finalleri_temizle()
    assert silinen == [kopya[0].name]
    assert not kopya[0].exists()


def test_restart_sonrasi_kurtarilan_video_gorevle_eslesir(tmp_path, monkeypatch):
    """Deployment yeniden başlasa da dosya↔görev ilişkisi kalıcıdır."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    assert sahne.isaret_yaz("unprotected")
    depo = vds_bot._final_artefakt_deposu()
    monkeypatch.setattr(depo, "preserve", lambda *_a, **_k: (_ for _ in ()).throw(FinalArtifactError("yok")))
    assert sahne.temizle() is True

    # "Yeniden başlatma": yalnız diskteki kayıtlar okunur.
    monkeypatch.setattr(vds_bot, "_FINAL_ARTEFAKT_DEPOSU", None, raising=False)
    defter = DeliveryLedger(sahne.kuyruk, sahne.task_id).summary()["recoverable_artifacts"]
    kayit = defter[ARTIFACT_KEY]
    assert kayit["task_id"] == sahne.task_id
    dosya = sahne.veri / kayit["relative_path"]
    assert dosya.exists()
    assert sha256_of(dosya) == kayit["sha256"]


def test_marker_yazilamasa_da_parent_depoyu_denetler(tmp_path, monkeypatch):
    """İşaret yazılamamış ama depo kaydı varsa: klasör güvenle silinir."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    manifest = sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)
    assert not (sahne.is_klasoru / vds_bot.FINAL_ARTEFAKT_ISARET_ADI).exists()

    assert sahne.temizle() is True

    assert not sahne.is_klasoru.exists()
    assert sahne.depo.read(sahne.task_id)["sha256"] == manifest["sha256"]
    assert sahne.karantina_dosyalari() == []  # gereksiz ikinci kopya yok
    assert len(list(vds_bot.FINAL_ARTIFACT_ROOT.iterdir())) == 1


def test_isaret_korundu_diyor_ama_depo_bossa_video_yeniden_korunur(tmp_path, monkeypatch):
    sahne = _AUTOIs(tmp_path, monkeypatch)
    manifest = sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)
    sahne.isaret_yaz("preserved", sha=manifest["sha256"])
    depo = vds_bot._final_artefakt_deposu()
    depo.release(sahne.task_id)  # depodaki kopya kayboldu (tek kopya tehlikesi)

    assert sahne.temizle() is True

    assert not sahne.is_klasoru.exists()
    assert sahne.depo.verify(sahne.task_id), "işaret 'korundu' dese de dosya kaybolmamalı"


# --- Alt worker işareti ---------------------------------------------------
def test_worker_koruma_isareti_preserved_yazar(tmp_path, monkeypatch):
    import json as _json

    is_klasoru = tmp_path / "is"
    is_klasoru.mkdir()
    final = is_klasoru / "output_abc.mp4"
    final.write_bytes(os.urandom(8 * 1024))
    monkeypatch.setattr(worker, "_marker_path", lambda: is_klasoru / worker.PRESERVE_MARKER_NAME)

    manifest = {"task_id": TASK_ID, "sha256": sha256_of(final), "size_bytes": final.stat().st_size}
    worker._write_final_artifact_marker(final, manifest, lambda *_a, **_k: None)

    kayit = _json.loads((is_klasoru / worker.PRESERVE_MARKER_NAME).read_text(encoding="utf-8"))
    assert kayit["state"] == "preserved"
    assert kayit["sha256"] == manifest["sha256"]
    assert kayit["source_name"] == final.name
    assert kayit["schema_version"] == worker.MARKER_SCHEMA_VERSION


def test_worker_koruma_isareti_unprotected_yazar(tmp_path, monkeypatch):
    import json as _json

    is_klasoru = tmp_path / "is"
    is_klasoru.mkdir()
    final = is_klasoru / "output_abc.mp4"
    final.write_bytes(os.urandom(8 * 1024))
    monkeypatch.setattr(worker, "_marker_path", lambda: is_klasoru / worker.PRESERVE_MARKER_NAME)
    uyarilar = []

    worker._write_final_artifact_marker(final, None, lambda metin, *_a, **_k: uyarilar.append(metin))

    kayit = _json.loads((is_klasoru / worker.PRESERVE_MARKER_NAME).read_text(encoding="utf-8"))
    assert kayit["state"] == "unprotected"
    assert kayit["sha256"] == sha256_of(final)
    assert uyarilar and "korunacak" in uyarilar[0]


def test_worker_isareti_yazilamazsa_uretim_durmaz(tmp_path, monkeypatch):
    final = tmp_path / "output.mp4"
    final.write_bytes(b"x")

    def patlat():
        raise OSError("disk dolu")

    monkeypatch.setattr(worker, "_marker_path", patlat)
    # İstisna yükselmez: teslimat akışı durmaz.
    worker._write_final_artifact_marker(final, None, lambda *_a, **_k: None)


# --- MANUEL akışı değişmedi ----------------------------------------------
def test_manuel_temizligi_bu_koruma_yolunu_kullanmaz():
    kaynak = inspect.getsource(vds_bot._manual_job_calistir)
    assert "_guvenli_is_klasoru_temizle" not in kaynak
    assert "shutil.rmtree(work_dir, ignore_errors=True)" in kaynak
    assert vds_bot.FINAL_ARTEFAKT_ISARET_ADI == ".rlstg_final_artifact.json"


def test_teslim_edilen_video_icin_gereksiz_kopya_birakilmaz(tmp_path, monkeypatch):
    """Teslimat başarılıysa (koruma kurulamamış olsa da) kopya birikmez."""
    sahne = _AUTOIs(tmp_path, monkeypatch, video_durumu="delivered")

    assert sahne.temizle() is True

    assert not sahne.is_klasoru.exists()
    assert sahne.karantina_dosyalari() == []
    assert not (vds_bot.FINAL_ARTIFACT_ROOT / sahne.task_id).exists()


# ==========================================================================
# REVİZYON 3 (denetim bulguları): koruma KANITI gerçek dosya üzerinden
# ==========================================================================
# Bulgular:
#   1. ``_final_artefakt_isareti_guvenilir()`` yalnız manifeste bakıyordu;
#      hedef video silinmiş/bozulmuş olsa da "korundu" sayılabiliyordu.
#   2. ``FinalArtifactStore.preserve()`` mevcut manifest varsa hedef dosyanın
#      hash'ini yeniden doğrulamadan başarılı dönüyordu.
#   3. Karantinada sidecar + teslimat defteri ilişkilendirmesi birlikte
#      başarısız olsa bile koruma başarılı sayılabiliyordu.
#   4. Koruma işareti yazılamadığında yeniden başlatma/yaş temizliği videoyu
#      silebiliyordu.
#
# Düzeltme: koruma ancak hedef dosyanın VARLIĞI + BOYUTU + SHA-256'sı
# doğrulandığında kabul edilir; bozuk hedef kaynak dururken yeniden oluşturulur;
# karantinada en az bir kalıcı ilişkilendirme zorunludur; işaretsiz klasörde
# kurtarılabilecek video varsa saklama süresi boyunca korunur.
# ==========================================================================


def test_manifest_var_ama_video_silinmisse_isaret_guvenilmez(tmp_path, monkeypatch):
    sahne = _AUTOIs(tmp_path, monkeypatch)
    manifest = sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)
    sahne.isaret_yaz("preserved", sha=manifest["sha256"])
    sahne.artefakt_sil()

    isaret = vds_bot._final_artefakt_isareti_oku(sahne.is_klasoru)
    assert vds_bot._final_artefakt_isareti_guvenilir(isaret, sahne.task_id) is False
    assert sahne.depo.verify(sahne.task_id) is False


def test_manifest_var_ama_video_bozulmussa_isaret_guvenilmez(tmp_path, monkeypatch):
    sahne = _AUTOIs(tmp_path, monkeypatch)
    manifest = sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)
    sahne.isaret_yaz("preserved", sha=manifest["sha256"])
    sahne.artefakt_boz()  # aynı boyut, farklı içerik

    isaret = vds_bot._final_artefakt_isareti_oku(sahne.is_klasoru)
    assert vds_bot._final_artefakt_isareti_guvenilir(isaret, sahne.task_id) is False
    assert sahne.depo.verify(sahne.task_id) is False


def test_preserve_bozuk_hedefi_kaynaktan_yeniden_olusturur(sahne):
    """Mevcut kayıt varsa bile hedef doğrulanır; bozuksa yeniden oluşturulur."""
    ilk = sahne.koru()
    assert sahne.depo.verify(sahne.task_id)
    sahne.artefakt_boz()

    ikinci = sahne.koru()

    assert sahne.depo.verify(sahne.task_id), "bozuk hedef yeniden oluşturulmadı"
    assert sha256_of(sahne.artefakt) == sha256_of(sahne.final_video)
    assert ikinci["sha256"] == ilk["sha256"]
    assert ikinci["size_bytes"] == ilk["size_bytes"]


def test_preserve_silinmis_hedefi_yeniden_olusturur(sahne):
    sahne.koru()
    sahne.artefakt_sil()
    assert not sahne.artefakt.exists()

    sahne.koru()

    assert sahne.artefakt.exists() and sahne.depo.verify(sahne.task_id)
    assert sha256_of(sahne.artefakt) == sha256_of(sahne.final_video)


def test_preserve_kaynak_da_yoksa_koruma_basarisiz(sahne):
    sahte = sahne.is_klasoru / "yok.mp4"
    with pytest.raises(FinalArtifactError):
        sahne.depo.preserve(sahte, sahne.task_id)

    sahne.koru()
    sahne.artefakt_boz()
    sahne.final_video.unlink()  # kaynak da yok: yeniden oluşturmak imkânsız
    with pytest.raises(FinalArtifactError):
        sahne.depo.preserve(sahne.final_video, sahne.task_id)


def test_bozuk_depo_hedefi_parent_temizliginde_yeniden_korunur(tmp_path, monkeypatch):
    """İşaret "korundu" dese de bozuk hedef tespit edilir ve video kurtarılır."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    manifest = sahne.depo.preserve(sahne.final, sahne.task_id, chat_id=CHAT_ID)
    sahne.isaret_yaz("preserved", sha=manifest["sha256"])
    sahne.artefakt_boz()  # depodaki hedef bozuldu (kaynak sağlam)

    assert sahne.temizle() is True

    assert not sahne.is_klasoru.exists()
    assert sahne.depo.verify(sahne.task_id), "bozuk hedef kurtarılmadı"
    assert sha256_of(sahne.depo.video_path(sahne.task_id)) == sahne.final_sha
    assert DeliveryLedger(sahne.kuyruk, sahne.task_id).summary()[
        "recoverable_artifacts"
    ][ARTIFACT_KEY]["sha256"] == sahne.final_sha


def test_karantinada_sidecar_ve_defter_basarisizsa_klasor_korunur(tmp_path, monkeypatch):
    """İlişkilendirme yazılamazsa kopya tek başına koruma sayılmaz → klasör kalır."""
    from telegram import delivery_ledger as defter_modulu

    sahne = _AUTOIs(tmp_path, monkeypatch)
    depo = vds_bot._final_artefakt_deposu()
    monkeypatch.setattr(depo, "preserve",
                        lambda *_a, **_k: (_ for _ in ()).throw(FinalArtifactError("depo yok")))

    def patlat(*_a, **_k):
        raise OSError("disk yazma hatası")

    monkeypatch.setattr(defter_modulu, "_atomic_json", patlat)

    assert sahne.temizle() is False
    assert sahne.is_klasoru.exists() and sahne.final.exists(), (
        "ilişkilendirilemeyen kopya yüzünden orijinal klasör silindi"
    )
    isaret = vds_bot._final_artefakt_isareti_oku(sahne.is_klasoru)
    # İşaret de yazılamamış olabilir (aynı atomik yazma yolu); koruma kararı
    # yine "klasörü bırak" olmalı ve yaş temizliği videoyu korumalı.
    assert isaret is None or isaret["state"] == "unprotected"
    assert vds_bot._kurtarilan_is_klasoru_korunuyor(sahne.is_klasoru) is True


def test_karantinada_tek_iliskilendirme_yeterli(tmp_path, monkeypatch):
    """Sidecar yazılamasa da defter ilişkisi varsa koruma geçerlidir."""
    from telegram import delivery_ledger as defter_modulu

    sahne = _AUTOIs(tmp_path, monkeypatch)
    depo = vds_bot._final_artefakt_deposu()
    monkeypatch.setattr(depo, "preserve",
                        lambda *_a, **_k: (_ for _ in ()).throw(FinalArtifactError("depo yok")))

    def patlat(*_a, **_k):
        raise OSError("sidecar yazılamadı")

    assert sahne.isaret_yaz("unprotected")
    monkeypatch.setattr(defter_modulu, "_atomic_json", patlat)
    monkeypatch.setattr(vds_bot, "_kurtarilan_final_kaydet",
                        lambda *a, **k: True)  # defter ilişkisi var sayılır

    assert sahne.temizle() is True
    assert not sahne.is_klasoru.exists()
    kopya = [y for y in sahne.karantina_dosyalari() if y.suffix == ".mp4"]
    assert len(kopya) == 1 and sha256_of(kopya[0]) == sahne.final_sha


def test_isaret_yazilamazsa_yeniden_baslatma_temizligi_klasoru_korur(tmp_path, monkeypatch):
    """İşaret yazılamadıysa yaş temizliği videoyu saklama süresi boyunca silmez."""
    sahne = _AUTOIs(tmp_path, monkeypatch)  # işaret YOK (yazılamamış senaryosu)
    sahne.yaslandir(3 * 24 * 60 * 60)  # 2×JOB_TIMEOUT'tan eski, saklamadan taze
    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))

    assert vds_bot._eski_is_klasorlerini_temizle() == []
    assert sahne.is_klasoru.exists() and sahne.final.exists()

    # Saklama süresi dolunca (14 gün) temizlenebilir.
    sahne.yaslandir(30 * 24 * 60 * 60)
    assert vds_bot._eski_is_klasorlerini_temizle() == [sahne.is_klasoru.name]
    assert not sahne.is_klasoru.exists()


def test_isaretsiz_ve_videosuz_klasor_eskisi_gibi_silinir(tmp_path, monkeypatch):
    """Video yoksa (ör. metin işi) eski güvenli temizlik davranışı korunur."""
    sahne = _AUTOIs(tmp_path, monkeypatch)
    sahne.final.unlink()
    (sahne.is_klasoru / "analiz_ara.mp4").unlink()
    (sahne.is_klasoru / "ses.wav").write_bytes(b"x")
    sahne.yaslandir(3 * 24 * 60 * 60)
    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))

    assert vds_bot._eski_is_klasorlerini_temizle() == [sahne.is_klasoru.name]

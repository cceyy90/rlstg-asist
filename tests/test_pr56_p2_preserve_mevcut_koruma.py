"""PR #56 / Revizyon 5 — P2-1: ``preserve()`` mevcut DOĞRULANMIŞ artefaktı korur.

Kural (yalnız artefakt deposu):
  * Aynı ``task_id`` için depoda **manifesti ve dosyası SHA-256 ile doğrulanan**
    bir artefakt varsa, yeni kaynak FARKLI içerik taşıdığında mevcut dosya
    OTomatik değiştirilmez (``ArtifactConflictError``; kontrollü hata).
  * Mevcut artefakt eksik/bozuksa önceki kurtarma davranışı korunur: sağlam
    kaynak varsa yeniden oluşturulur.
  * Aynı içerikle tekrar çağrı idempotent kalır (ek kopya/hash yok).

Testlerin bir kısmı doğrudan depoyu, bir kısmı worker'ın GERÇEK
``_preserve_final_video()`` çağrısını kapsar.
"""
import os

import pytest

from telegram import telegram_pipeline_worker as worker
from telegram.delivery_ledger import DeliveryLedger
from telegram.final_artifact import (
    ArtifactConflictError,
    FinalArtifactError,
    FinalArtifactStore,
    sha256_of,
)

TASK_ID = "tg_auto_5150_11"
CHAT_ID = "987654"


class _Log:
    def __init__(self):
        self.satirlar = []

    def __call__(self, mesaj):
        self.satirlar.append(str(mesaj))

    def metin(self):
        return "\n".join(self.satirlar)


@pytest.fixture()
def depo(tmp_path):
    return FinalArtifactStore(tmp_path / "final_artifacts")


def _video(klasor, ad, boyut=48 * 1024):
    klasor.mkdir(parents=True, exist_ok=True)
    yol = klasor / ad
    yol.write_bytes(os.urandom(boyut))
    return yol


# ---------------------------------------------------------------------------
# Depo düzeyi
# ---------------------------------------------------------------------------


def test_dogrulanmis_artefakt_farkli_icerikle_degistirilmez(tmp_path, depo):
    """A doğrulanmış hâlde depoda; B farklı içerik → B kaydedilmez, A korunur."""
    a = _video(tmp_path / "is", "A.mp4")
    b = _video(tmp_path / "is", "B.mp4")
    ilk = depo.preserve(a, TASK_ID, chat_id=CHAT_ID)
    a_sha = ilk["sha256"]
    assert depo.verify(TASK_ID)

    with pytest.raises(ArtifactConflictError) as hata:
        depo.preserve(b, TASK_ID, chat_id=CHAT_ID)

    # Kontrollü hata: mesajda görev ve kısa hash'ler var, ham veri yok.
    mesaj = str(hata.value)
    assert TASK_ID in mesaj and a_sha[:12] in mesaj
    assert sha256_of(b)[:12] in mesaj

    # A'nın kaydı ve İÇERİĞİ korunmuş olmalı.
    kayit = depo.read(TASK_ID)
    assert kayit["sha256"] == a_sha
    assert kayit["source_name"] == "A.mp4"
    assert kayit["size_bytes"] == a.stat().st_size
    assert depo.verify(TASK_ID)
    assert sha256_of(depo.video_path(TASK_ID)) == a_sha


def test_ayni_icerikle_tekrar_idempotent(tmp_path, depo):
    """Aynı içerikle tekrar: aynı kayıt döner, hata yok, kopya çoğalmaz."""
    a = _video(tmp_path / "is", "A.mp4")
    ilk = depo.preserve(a, TASK_ID, chat_id=CHAT_ID)
    ikinci = depo.preserve(a, TASK_ID, chat_id=CHAT_ID)

    assert ikinci == ilk
    assert depo.verify(TASK_ID)
    artefaktlar = [y for y in depo.task_dir(TASK_ID).iterdir()
                   if y.name != "artifact.json" and not y.name.endswith(".tmp")]
    assert [y.name for y in artefaktlar] == ["final_video.mp4"]


def test_bozuk_artefakt_saglam_kaynakla_yeniden_olusturulur(tmp_path, depo):
    """Mevcut artefakt BOZUKSA önceki kurtarma davranışı: B ile yeniden kurulur."""
    a = _video(tmp_path / "is", "A.mp4")
    b = _video(tmp_path / "is", "B.mp4")
    depo.preserve(a, TASK_ID, chat_id=CHAT_ID)
    hedef = depo.video_path(TASK_ID)
    hedef.unlink()
    hedef.write_bytes(os.urandom(a.stat().st_size))  # aynı boyut, farklı içerik
    assert depo.verify(TASK_ID) is False

    kayit = depo.preserve(b, TASK_ID, chat_id=CHAT_ID)

    assert kayit["sha256"] == sha256_of(b)
    assert depo.verify(TASK_ID)
    assert sha256_of(depo.video_path(TASK_ID)) == sha256_of(b)


def test_eksik_artefakt_saglam_kaynakla_yeniden_olusturulur(tmp_path, depo):
    """Mevcut artefakt SİLİNMİŞSE yeni sağlam kaynakla yeniden oluşturulur."""
    a = _video(tmp_path / "is", "A.mp4")
    b = _video(tmp_path / "is", "B.mp4")
    depo.preserve(a, TASK_ID, chat_id=CHAT_ID)
    depo.video_path(TASK_ID).unlink()

    kayit = depo.preserve(b, TASK_ID, chat_id=CHAT_ID)

    assert kayit["sha256"] == sha256_of(b)
    assert depo.verify(TASK_ID)


def test_kaynak_yoksa_kontrollu_hata_ve_mevcut_kopya_korunur(tmp_path, depo):
    """Kaynak yoksa: kontrollü hata; mevcut doğrulanmış kopya dokunulmadan kalır."""
    a = _video(tmp_path / "is", "A.mp4")
    depo.preserve(a, TASK_ID, chat_id=CHAT_ID)
    a_sha = depo.read(TASK_ID)["sha256"]

    with pytest.raises(FinalArtifactError):
        depo.preserve(tmp_path / "is" / "yok.mp4", TASK_ID, chat_id=CHAT_ID)

    assert depo.verify(TASK_ID)
    assert depo.read(TASK_ID)["sha256"] == a_sha


def test_farkli_icerik_reddedilirken_disk_kirlenmez(tmp_path, depo):
    """Reddedilen yeni içerik geçici dosya/artık bırakmaz."""
    a = _video(tmp_path / "is", "A.mp4")
    b = _video(tmp_path / "is", "B.mp4")
    depo.preserve(a, TASK_ID, chat_id=CHAT_ID)

    with pytest.raises(ArtifactConflictError):
        depo.preserve(b, TASK_ID, chat_id=CHAT_ID)

    artiklar = [y.name for y in depo.task_dir(TASK_ID).iterdir()
                if y.name.endswith(".tmp")]
    assert artiklar == []


# ---------------------------------------------------------------------------
# Worker'ın GERÇEK ``_preserve_final_video()`` çağrısı
# ---------------------------------------------------------------------------


class _Sahne:
    """Worker'ın gerçek koruma çağrısı için ortam (depo + defter gerçek)."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.is_klasoru = tmp_path / "rlstg_is_5150_11_abcd"
        self.is_klasoru.mkdir()
        self.kuyruk = tmp_path / "queue"
        self.depo_koku = tmp_path / "final_artifacts"
        self.log = _Log()
        monkeypatch.setenv("DELIVERY_TASK_ID", TASK_ID)
        monkeypatch.setenv("TELEGRAM_CHAT_ID", CHAT_ID)
        self.ledger = DeliveryLedger(self.kuyruk, TASK_ID)
        self.ledger.initialize_assets({"video": "pending"})
        monkeypatch.setattr(worker, "_DELIVERY_CONTEXT", (self.ledger, lambda: True))
        monkeypatch.setattr(worker, "FINAL_ARTIFACT_ROOT", self.depo_koku)
        monkeypatch.setattr(worker, "_FINAL_ARTIFACT_STORE", None)

    @property
    def depo(self):
        return FinalArtifactStore(self.depo_koku)

    def koru(self, video):
        return worker._preserve_final_video(video, self.log)

    def isaret_yaz(self, video, manifest):
        worker._write_final_artifact_marker(video, manifest, self.log)


def test_worker_mevcut_dogrulanmis_kopyayi_korur(tmp_path, monkeypatch):
    """Worker'ın gerçek çağrısı: A depoda, aynı göreve B gelir → A korunur."""
    sahne = _Sahne(tmp_path, monkeypatch)
    a = _video(tmp_path / "uretim", "A.mp4")
    b = _video(tmp_path / "uretim", "B.mp4")
    a_sha = sha256_of(a)

    # 1) A doğrulanmış biçimde depoda (önceki başarılı koruma).
    ilk = sahne.koru(a)
    assert ilk["sha256"] == a_sha
    assert sahne.depo.verify(TASK_ID)
    sahne.log.satirlar.clear()

    # 2) Aynı görev için FARKLI içerikli B gelir (kopyalanabilir durumda).
    manifest = sahne.koru(b)

    # 3) Sonuç: B reddedildi, A'nın içeriği ve kaydı korunmuş; çökme yok.
    assert manifest["sha256"] == a_sha
    assert manifest["source_name"] == "A.mp4"
    assert sha256_of(sahne.depo.video_path(TASK_ID)) == a_sha
    assert sahne.depo.verify(TASK_ID)
    assert sha256_of(sahne.depo.video_path(TASK_ID)) != sha256_of(b)
    # Ret gerekçesi loglandı (token/chat id yazılmadan).
    metin = sahne.log.metin()
    assert "korundu" in metin and "reddedildi" in metin
    assert CHAT_ID not in metin


def test_worker_isareti_korunan_dosyayi_gosterir(tmp_path, monkeypatch):
    """Çakışmadan sonra yazılan işaret, KORUNAN dosyanın adını ve hash'ini taşır."""
    sahne = _Sahne(tmp_path, monkeypatch)
    a = _video(tmp_path / "uretim", "A.mp4")
    b = _video(tmp_path / "uretim", "B.mp4")
    a_sha = sha256_of(a)
    sahne.koru(a)

    manifest = sahne.koru(b)
    sahne.isaret_yaz(b, manifest)

    isaret = worker._marker_path().read_text(encoding="utf-8")
    import json

    kayit = json.loads(isaret)
    assert kayit["state"] == "preserved"
    assert kayit["sha256"] == a_sha
    assert kayit["source_name"] == "A.mp4", "işaret yeni adayı (B) göstermemeli"


def test_worker_ayni_icerikle_idempotent(tmp_path, monkeypatch):
    """Worker'ın tekrar çağrısı (aynı içerik) idempotent: tek kopya, hata yok."""
    sahne = _Sahne(tmp_path, monkeypatch)
    a = _video(tmp_path / "uretim", "A.mp4")

    ilk = sahne.koru(a)
    ikinci = sahne.koru(a)

    assert ilk["sha256"] == ikinci["sha256"] == sha256_of(a)
    assert sahne.depo.verify(TASK_ID)
    assert "alındı" in sahne.log.metin()
    assert "reddedildi" not in sahne.log.metin()


def test_worker_bozuk_kopyayi_yeniden_olusturur(tmp_path, monkeypatch):
    """Depodaki kopya bozulursa worker yeni sağlam içerikle yeniden kurar."""
    sahne = _Sahne(tmp_path, monkeypatch)
    a = _video(tmp_path / "uretim", "A.mp4")
    b = _video(tmp_path / "uretim", "B.mp4")
    sahne.koru(a)
    hedef = sahne.depo.video_path(TASK_ID)
    hedef.unlink()
    hedef.write_bytes(os.urandom(a.stat().st_size))
    assert sahne.depo.verify(TASK_ID) is False

    manifest = sahne.koru(b)

    assert manifest["sha256"] == sha256_of(b)
    assert sahne.depo.verify(TASK_ID)


def test_worker_eksik_kopyayi_yeniden_olusturur(tmp_path, monkeypatch):
    """Depodaki kopya silinmişse worker yeniden oluşturur (davranış korunur)."""
    sahne = _Sahne(tmp_path, monkeypatch)
    a = _video(tmp_path / "uretim", "A.mp4")
    b = _video(tmp_path / "uretim", "B.mp4")
    sahne.koru(a)
    sahne.depo.video_path(TASK_ID).unlink()

    manifest = sahne.koru(b)

    assert manifest["sha256"] == sha256_of(b)
    assert sahne.depo.verify(TASK_ID)


def test_worker_reddi_teslimat_defterine_yazilan_kaydi_bozmaz(tmp_path, monkeypatch):
    """Çakışma reddi, defterdeki mevcut (doğrulanmış) artefakt kaydını bozmaz."""
    sahne = _Sahne(tmp_path, monkeypatch)
    a = _video(tmp_path / "uretim", "A.mp4")
    b = _video(tmp_path / "uretim", "B.mp4")
    ilk = sahne.koru(a)
    from telegram.final_artifact import artifact_ledger_record

    sahne.ledger.record_recoverable_artifact(artifact_ledger_record(ilk, "preserved"), "preserved")

    sahne.koru(b)

    kayit = DeliveryLedger(sahne.kuyruk, TASK_ID).summary()["recoverable_artifacts"]
    assert kayit["final_video"]["sha256"] == sha256_of(a)
    assert kayit["final_video"]["status"] == "preserved"

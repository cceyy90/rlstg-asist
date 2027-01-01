"""PR #56 / Revizyon 4 — P2-3: GERÇEK worker zincirinin entegrasyon testleri.

Claude bulgusu: mevcut testler yardımcı fonksiyonları ayrı ayrı doğruluyordu;
gerçek çağrı zinciri (``telegram_pipeline_worker.process()`` → final artefakt
koruma → işaret yazımı → Telegram teslimatı → ``_finalize_final_video_artifact``
→ parent ``_guvenli_is_klasoru_temizle``) bozulduğunda bunu yakalamıyorlardı.

Bu dosyada ilgili fonksiyonlar MOCK'LANMAZ: gerçek ``process()``, gerçek
``FinalArtifactStore`` (manifest + SHA-256 doğrulaması), gerçek
``DeliveryLedger``, gerçek işaret yazımı ve gerçek parent temizliği çalışır.
Yalnızca DIŞ SINIRLAR taklit edilir:

* ``pipeline_calistir`` (ağır üretim: TTS/QA/FFmpeg) — gerçek final dosyasını
  kendisi üretir,
* Telegram HTTP katmanı (``send_message``/``edit_message``/``send_video``),
* ``_setup_env`` (canlı ilerleme mesajı altyapısı).
"""
import os

import pytest

from telegram import telegram_pipeline_worker as worker
from telegram import vds_bot
from telegram.delivery_ledger import DeliveryLedger
from telegram.final_artifact import FinalArtifactError, FinalArtifactStore, sha256_of

TASK_ID = "tg_auto_9001_77"
CHAT_ID = "424242"


class _Log:
    """Worker'ın beklediği log arayüzünün tamamı (yan etkisiz)."""

    def __init__(self):
        self.satirlar = []

    def __call__(self, mesaj):
        self.satirlar.append(str(mesaj))

    def stage(self, *_a, **_k):
        return None

    def finish_details(self):
        return None

    def detail_snapshot(self):
        return {}

    def timing_snapshot(self):
        return {}

    def mark_production_end(self):
        return None

    def close_stage(self):
        return None

    def flush_progress(self):
        return None

    def finish_timing(self, *_a, **_k):
        return None

    def metin(self):
        return "\n".join(self.satirlar)


class Zincir:
    """Gerçek worker + gerçek parent temizliği için tek sahne."""

    def __init__(self, tmp_path, monkeypatch, *, teslimat="basarili"):
        self.tmp = tmp_path
        self.teslimat = teslimat
        # İş klasörü = TMPDIR (worker final videoyu buraya yazar).
        self.is_klasoru = tmp_path / "rlstg_is_9001_77_abcd"
        self.is_klasoru.mkdir()
        self.giris = self.is_klasoru / "77_telegram.mp4"
        self.giris.write_bytes(b"GIRIS-VIDEO" * 200)
        self.final = self.is_klasoru / "output_cafe.mp4"
        self.analiz = self.is_klasoru / "analiz_ara.mp4"
        self.analiz.write_bytes(b"ANALIZ-KOPYASI" * 50)
        self.kuyruk = tmp_path / "queue"
        self.depo_koku = tmp_path / "final_artifacts"
        self.veri = tmp_path / "data"
        self.veri.mkdir()

        self.log = _Log()
        self.gonderimler = []
        self.pipeline_cagrisi = {}

        # --- ortam ---
        monkeypatch.setenv("TMPDIR", str(self.is_klasoru))
        monkeypatch.setenv("TELEGRAM_CHAT_ID", CHAT_ID)
        monkeypatch.setenv("TELEGRAM_UPDATE_ID", "77")
        monkeypatch.setenv("DELIVERY_TASK_ID", TASK_ID)
        monkeypatch.setenv("CONTENT_TONE", "dengeli")

        # --- gerçek defter + depo (dosya tabanlı) ---
        self.ledger = DeliveryLedger(self.kuyruk, TASK_ID)
        self.ledger.initialize_assets({"video": "pending", "caption": "pending"})
        monkeypatch.setattr(worker, "_DELIVERY_CONTEXT", (self.ledger, lambda: True))
        monkeypatch.setattr(worker, "FINAL_ARTIFACT_ROOT", self.depo_koku)
        monkeypatch.setattr(worker, "_FINAL_ARTIFACT_STORE", None)
        monkeypatch.setattr(vds_bot, "DATA_DIR", self.veri, raising=False)
        monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", self.kuyruk, raising=False)
        monkeypatch.setattr(vds_bot, "FINAL_ARTIFACT_ROOT", self.depo_koku, raising=False)
        monkeypatch.setattr(vds_bot, "_FINAL_ARTEFAKT_DEPOSU", None, raising=False)

        # --- sınır taklitleri ---
        monkeypatch.setattr(worker, "send_message",
                            lambda *a, **k: {"result": {"message_id": 5}})
        monkeypatch.setattr(worker, "edit_message", lambda *a, **k: {"ok": True})
        monkeypatch.setattr(worker, "video_duration", lambda *a, **k: 12.0)
        monkeypatch.setattr(worker, "_gemini_analiz_girdisi", lambda *a, **k: (None, {}))
        monkeypatch.setattr(worker, "SmartRouter", lambda *a, **k: object())
        monkeypatch.setattr(worker, "_setup_env", self._setup_env)
        monkeypatch.setattr(worker, "_write_pipeline_result", lambda *a, **k: True)
        monkeypatch.setattr(worker, "_send_video_final_report", lambda *a, **k: [])
        monkeypatch.setattr(worker, "_update_final_report", lambda *a, **k: None)
        monkeypatch.setattr(worker, "_telegram_video_boyutunu_dogrula_ve_sikistir",
                            lambda yol, *a, **k: yol)
        monkeypatch.setattr(worker, "pipeline_calistir", self._pipeline)
        monkeypatch.setattr(worker, "send_video", self._send_video)

    # --- sınır taklitleri ------------------------------------------------
    def _setup_env(self, *_a, **_k):
        return {}, [], [], "dengeli", "dengeli", self.log, lambda *a, **k: None

    def _pipeline(self, **kwargs):
        self.pipeline_cagrisi = kwargs
        if self.teslimat == "render_oncesi_hata":
            raise RuntimeError("render başlamadan pipeline hatası")
        self.final.write_bytes(os.urandom(48 * 1024))  # gerçek final render çıktısı
        return {
            "final_video": str(self.final),
            "reels_aciklamasi": "",
            "reels_hashtagleri": [],
            "threads_aciklamasi": "",
            "qa_pass": True,
            "kapak_basliklari": [],
        }

    def _send_video(self, *_a, **_k):
        """Telegram HTTP sınırı: gerçek ``send_video`` gibi defteri de yazar."""
        self.gonderimler.append(_a[0] if _a else None)
        self.ledger.begin("video", 0, 1, lease_valid=lambda: True)
        if self.teslimat == "hata":
            self.ledger.finish("video", 0, "ambiguous")
            raise worker.TelegramDeliveryError("Telegram 500", status_code=500, ambiguous=True)
        if self.teslimat == "cokme":
            # Süreç çökmesi: defter "pending" kalır (teslim edildiği kanıtlanmadı).
            raise SystemExit("worker beklenmedik şekilde kapandı")
        self.ledger.finish("video", 0, "delivered", message_id=4321)
        return {"ok": True}

    # --- akış -----------------------------------------------------------
    def calistir(self):
        return worker.process(self.giris)

    def parent_temizle(self):
        return vds_bot._guvenli_is_klasoru_temizle(
            self.is_klasoru, {"chat_id": CHAT_ID}, {"task_id": TASK_ID},
        )

    @property
    def depo(self):
        return FinalArtifactStore(self.depo_koku)

    def isaret(self):
        return vds_bot._final_artefakt_isareti_oku(self.is_klasoru)

    def karantina(self):
        return sorted(self.veri.glob(f"{vds_bot.KURTARILAN_FINAL_ONEKI}*"))


# ---------------------------------------------------------------------------
# 1) Başarılı teslimat: koruma → işaret → teslimat → parent temizliği
# ---------------------------------------------------------------------------


def test_basarili_teslimat_zinciri_uctan_uca(tmp_path, monkeypatch):
    zincir = Zincir(tmp_path, monkeypatch)
    final_sha = None

    zincir.calistir()
    final_sha = sha256_of(zincir.final)

    # (a) işaret GERÇEK final dosyasının adını ve doğrulanmış hash'ini taşıyor
    isaret = zincir.isaret()
    assert isaret["state"] == "preserved"
    assert isaret["source_name"] == zincir.final.name
    assert isaret["sha256"] == final_sha
    assert isaret["task_id"] == TASK_ID
    # (b) teslimat gerçekten yapıldı ve deftere yazıldı
    assert zincir.gonderimler == [str(zincir.final)]
    assert zincir.ledger.summary()["assets"]["video"]["status"] == "delivered"
    # (c) başarılı teslimatta korunan kopya bırakılır (release) — mevcut temizlik
    assert not zincir.depo.video_path(TASK_ID).exists()
    kayit = zincir.ledger.summary()["recoverable_artifacts"]["final_video"]
    assert kayit["status"] == "released" and kayit["sha256"] == final_sha

    # (d) parent temizliği: video teslim edilmiş → klasör silinir, kopya birikmez
    assert zincir.parent_temizle() is True
    assert not zincir.is_klasoru.exists()
    assert zincir.karantina() == []


# ---------------------------------------------------------------------------
# 2) Telegram teslimat hatası: artefakt korunur, klasör temizlenir, tekrar YOK
# ---------------------------------------------------------------------------


def test_teslimat_hatasinda_artefakt_korunur_ve_tekrar_gonderilmez(tmp_path, monkeypatch):
    zincir = Zincir(tmp_path, monkeypatch, teslimat="hata")

    zincir.calistir()
    final_sha = sha256_of(zincir.final)

    assert len(zincir.gonderimler) == 1, "teslimat yeniden denendi (otomatik tekrar yok)"
    ozet = zincir.ledger.summary()
    assert ozet["assets"]["video"]["status"] == "ambiguous"
    # Artefakt teslim edilmediği için KORUNDU ve doğrulanabilir.
    assert zincir.depo.verify(TASK_ID)
    assert sha256_of(zincir.depo.video_path(TASK_ID)) == final_sha
    assert zincir.depo.read(TASK_ID)["delivery_status"] == "ambiguous"

    assert zincir.parent_temizle() is True
    assert not zincir.is_klasoru.exists()
    assert zincir.depo.verify(TASK_ID), "belirsiz teslimatta artefakt kayboldu"
    assert zincir.gonderimler == [str(zincir.final)], "otomatik tekrar gönderim yapıldı"


# ---------------------------------------------------------------------------
# 3) Worker beklenmedik şekilde kapanması
# ---------------------------------------------------------------------------


def test_render_oncesi_cokme_analiz_videosunu_final_yapmaz(tmp_path, monkeypatch):
    """Render hiç başlamadı: analiz videosu final olarak SAKLANMAZ (P2-2)."""
    zincir = Zincir(tmp_path, monkeypatch, teslimat="render_oncesi_hata")

    with pytest.raises(RuntimeError):
        zincir.calistir()

    assert zincir.isaret() is None, "render yokken işaret yazılmamalı"
    assert not (zincir.depo_koku / TASK_ID).exists()
    assert not zincir.depo.video_path(TASK_ID).exists()

    assert zincir.parent_temizle() is False
    assert zincir.is_klasoru.exists(), "kanıtsız video varken klasör silinmemeli"
    assert not (zincir.depo_koku / TASK_ID).exists()
    assert zincir.karantina() == []
    promosyon = zincir.isaret()
    assert promosyon["reason"] == "final_kaniti_yok"


def test_teslimat_ortasinda_cokme_marker_ile_kurtarilir(tmp_path, monkeypatch):
    """Koruma+işaret yazıldıktan sonra çökme: parent doğrulanmış işaretle ilerler."""
    zincir = Zincir(tmp_path, monkeypatch, teslimat="cokme")

    with pytest.raises(SystemExit):
        zincir.calistir()

    isaret = zincir.isaret()
    assert isaret["state"] == "preserved"
    assert isaret["sha256"] == sha256_of(zincir.final)
    assert zincir.depo.verify(TASK_ID)
    assert zincir.ledger.summary()["assets"]["video"]["status"] != "delivered"

    assert zincir.parent_temizle() is True
    assert not zincir.is_klasoru.exists()
    assert zincir.depo.verify(TASK_ID), "çökme sonrası artefakt kayboldu"


# ---------------------------------------------------------------------------
# 4) Marker yazılamaması: parent depoyu kendisi denetler
# ---------------------------------------------------------------------------


def test_marker_yazilamazsa_parent_depodan_dogrular(tmp_path, monkeypatch):
    zincir = Zincir(tmp_path, monkeypatch, teslimat="hata")
    # İşaret yolu yazılamaz olsun (bir DİZİN): _atomic_json başarısız olur.
    engel = tmp_path / "marker-engel"
    engel.mkdir()
    monkeypatch.setattr(worker, "_marker_path", lambda: engel / "x.json")
    (engel / "x.json").mkdir()  # hedef de dizin: yazma kesin başarısız

    zincir.calistir()

    assert zincir.isaret() is None, "işaret yazılmamalıydı"
    assert zincir.depo.verify(TASK_ID), "depo kaydı kurulmalıydı"
    assert "koruma işareti yazılamadı" in zincir.log.metin()

    assert zincir.parent_temizle() is True
    assert not zincir.is_klasoru.exists()
    assert zincir.depo.verify(TASK_ID)


# ---------------------------------------------------------------------------
# 5) Artefakt koruma hatası: teslimat durmaz, işaret kanıt taşır
# ---------------------------------------------------------------------------


def test_artefakt_koruma_hatasinda_teslimat_surer(tmp_path, monkeypatch):
    zincir = Zincir(tmp_path, monkeypatch)

    def patlat(*_a, **_k):
        raise FinalArtifactError("disk dolu")

    monkeypatch.setattr(FinalArtifactStore, "preserve", patlat)

    zincir.calistir()

    isaret = zincir.isaret()
    assert isaret["state"] == "unprotected"
    assert isaret["sha256"] == sha256_of(zincir.final), "işaret dosya kanıtı taşımalı"
    assert isaret["size_bytes"] == zincir.final.stat().st_size
    # Üretim/teslimat engellenmedi.
    assert zincir.gonderimler == [str(zincir.final)]
    assert zincir.ledger.summary()["assets"]["video"]["status"] == "delivered"


# ---------------------------------------------------------------------------
# 6) Parent temizliği sırasında kurtarma (koruma başarısız + teslimat belirsiz)
# ---------------------------------------------------------------------------


def test_parent_temizliginde_kurtarma_zinciri(tmp_path, monkeypatch):
    zincir = Zincir(tmp_path, monkeypatch, teslimat="hata")

    def patlat(*_a, **_k):
        raise FinalArtifactError("disk dolu")

    monkeypatch.setattr(FinalArtifactStore, "preserve", patlat)
    zincir.calistir()  # işaret: unprotected + SHA-256 kanıtı
    final_sha = sha256_of(zincir.final)
    assert zincir.isaret()["state"] == "unprotected"
    assert zincir.isaret()["sha256"] == final_sha

    assert zincir.parent_temizle() is True

    assert not zincir.is_klasoru.exists()
    kopyalar = [y for y in zincir.karantina() if y.suffix == ".mp4"]
    assert len(kopyalar) == 1, "kanıtlı video kurtarılmadı"
    assert sha256_of(kopyalar[0]) == final_sha
    kayit = DeliveryLedger(zincir.kuyruk, TASK_ID).summary()["recoverable_artifacts"]
    assert kayit["final_video"]["task_id"] == TASK_ID
    assert kayit["final_video"]["sha256"] == final_sha


# ---------------------------------------------------------------------------
# 7) MANUEL / AUTO ayrımı: koruma zinciri yalnız AUTO'da çalışır
# ---------------------------------------------------------------------------


def test_manuel_akisi_koruma_zincirini_kullanmaz(tmp_path, monkeypatch):
    zincir = Zincir(tmp_path, monkeypatch)
    cagrilar = []
    monkeypatch.setattr(vds_bot, "_guvenli_is_klasoru_temizle",
                        lambda *a, **k: cagrilar.append("auto-temizlik"))
    monkeypatch.setattr(vds_bot, "_worker_calistir", lambda *a, **k: 0)
    monkeypatch.setattr(vds_bot.tempfile, "mkdtemp",
                        lambda **k: str((tmp_path / "manuel_is").mkdir() or tmp_path / "manuel_is"))

    kod = vds_bot._manual_job_calistir({
        "chat_id": CHAT_ID, "type": "text", "stage": "E", "action": "run",
        "update_id": "77", "session_id": "s1", "tone": "dengeli", "text": "x",
    })

    assert kod == 0
    assert cagrilar == [], "MANUEL aşaması AUTO'nun koruma/temizlik yolunu kullandı"
    assert not (tmp_path / "manuel_is").exists(), "MANUEL kendi geçici klasörünü silmeli"
    assert list(zincir.depo_koku.glob("*")) == [], "MANUEL akışı artefakt deposuna yazdı"


def test_auto_akisi_koruma_zincirini_kullanir(tmp_path, monkeypatch):
    zincir = Zincir(tmp_path, monkeypatch)
    zincir.final.write_bytes(os.urandom(48 * 1024))  # çocuk süreç üretti varsayımı
    cagrilar = []
    monkeypatch.setattr(vds_bot, "_guvenli_is_klasoru_temizle",
                        lambda *a, **k: cagrilar.append("auto-temizlik"))
    monkeypatch.setattr(vds_bot, "_worker_calistir", lambda *a, **k: 0)
    monkeypatch.setattr(vds_bot, "send", lambda *a, **k: {"message_id": 1})
    monkeypatch.setattr(vds_bot, "delete_message", lambda *a, **k: None)
    monkeypatch.setattr(vds_bot, "_indirme_boyutunu_dogrula", lambda *a, **k: None)
    monkeypatch.setattr(vds_bot, "video_indir", lambda *a, **k: None)
    monkeypatch.setattr(vds_bot, "_notify_terminal_delivery", lambda *a, **k: None,
                        raising=False)
    monkeypatch.setattr(vds_bot.tempfile, "mkdtemp",
                        lambda **k: str((tmp_path / "auto_is").mkdir() or tmp_path / "auto_is"))

    kod = vds_bot.job_calistir({
        "chat_id": CHAT_ID, "type": "video", "update_id": "77",
        "filename": "giris.mp4", "tone": "dengeli", "file_id": "f", "note": "",
    })

    assert kod == 0
    assert cagrilar == ["auto-temizlik"], "AUTO işi koruma/temizlik zincirini atladı"

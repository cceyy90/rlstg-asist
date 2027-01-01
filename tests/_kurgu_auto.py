"""AUTO final-artifact test sahnesi (B-1).

`_AUTOIs` ve görev sabitleri buradadır. Bu modül bir test dosyası DEĞİLDİR
(pytest toplamaz); gövde eski haliyle birebir taşınmıştır.
"""
import os
import time

# B-2 ile aynı desen: telegram importlarından ÖNCE test varsayılanları.
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")

from telegram import vds_bot  # noqa: E402
from telegram.delivery_ledger import DeliveryLedger  # noqa: E402
from telegram.final_artifact import FinalArtifactStore, sha256_of  # noqa: E402


TASK_ID = "tg_auto_42_500"
CHAT_ID = "42"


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

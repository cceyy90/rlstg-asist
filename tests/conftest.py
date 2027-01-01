"""Test izolasyonu (PR #56).

P1-1 ve P1-4 ile birlikte bot artık iki kalıcı depo kullanıyor:

* ``data/pending_inputs``  — seçim bekleyen girdiler (P1-1)
* ``data/final_artifacts`` — kurtarılabilir final videolar (P1-4)

Bu autouse fixture her testte bu kökleri geçici dizine yönlendirir. Böylece
testler depo içindeki gerçek veriye dokunmaz, testler arasında kalıntı kaydı
taşınmaz ve "önceki testten kalan bekleyen girdi" yanlış sonuç üretmez.

B-2 (test ortam değişkeni izolasyonu): Bu modül tüm test modüllerinden ÖNCE
yüklenir; ``GEMINI_API_KEY`` / ``TELEGRAM_BOT_TOKEN`` test varsayılanları
burada, ``core.config`` (dolaylı olarak da ``telegram.vds_bot``) import
edilmeden ÖNCE tanımlanır. ``core.config`` anahtar yokken import anında
``RuntimeError`` fırlattığı için, bu setdefault'lar tek dosyanın bile ortam
değişkeni tanımlı olmadan çalışmasını sağlar. ``setdefault`` kullanıldığı
için CI'ın sağladığı gerçek değerler korunur, hiçbiri ezilmez.
"""
import os
import sys
import threading
from pathlib import Path

# B-2: core.config / telegram importlarından ÖNCE uygulanmalıdır (aşağıda).
# Değerler CI'daki test değerleriyle aynıdır; ortamda zaten varsa korunur.
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")

# NOT: `pytest` konsol betiği (CI'da `pytest -q`) depo kökünü sys.path'e eklemez
# (`python -m pytest` ekler). Bu conftest test modüllerinden ÖNCE yüklendiği için
# kök yolu burada eklenir; aksi hâlde `import telegram` başarısız olur.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from telegram import vds_bot  # noqa: E402


def pytest_configure(config):
    """Slot döngülerini testte SystemExit ile kapattığımız için o uyarıyı sustur.

    Yalnız ``isci`` iş parçacığının bilinçli SystemExit'i filtrelenir; başka
    iş parçacığı hataları görünür kalır.
    """
    import warnings

    warnings.filterwarnings(
        "ignore",
        category=pytest.PytestUnhandledThreadExceptionWarning,
        message=r"Exception in thread .*isci.*",
    )


@pytest.fixture(autouse=True)
def _izole_kalici_depolar(tmp_path, monkeypatch):
    monkeypatch.setattr(vds_bot, "PENDING_INPUT_ROOT", tmp_path / "pending_inputs", raising=False)
    monkeypatch.setattr(vds_bot, "_PENDING_STORE", None, raising=False)
    monkeypatch.setattr(vds_bot, "_SON_PENDING_TEMIZLIGI", 0.0, raising=False)
    monkeypatch.setattr(vds_bot, "FINAL_ARTIFACT_ROOT", tmp_path / "final_artifacts", raising=False)
    monkeypatch.setattr(vds_bot, "_FINAL_ARTEFAKT_DEPOSU", None, raising=False)
    monkeypatch.setattr(vds_bot, "AGIR_RENDER_KILIDI", threading.Lock(), raising=False)
    worker = sys.modules.get("telegram.telegram_pipeline_worker")
    if worker is not None:
        monkeypatch.setattr(
            worker, "FINAL_ARTIFACT_ROOT", tmp_path / "worker_final_artifacts", raising=False,
        )
        monkeypatch.setattr(worker, "_FINAL_ARTIFACT_STORE", None, raising=False)
    yield

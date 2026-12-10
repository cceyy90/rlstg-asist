"""Root güncelleyicinin uçtan uca davranışı (gerçek deploy/update.sh ile).

Kapsam: yetkili istek, zaten güncel, GitHub erişim hatası, release hazırlama
hatası, bağımlılık hatası, sağlık kontrolü hatası, readiness/restart hatası,
otomatik rollback, drain checkpoint reddi, akış sırasında kesinti (SIGTERM) ve
recovery, yarım kalmış geçişin açılış kurtarıcısıyla toparlanması, kalıcı
kullanıcı verisinin korunması.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from guncelleme_kabuk import GuncellemeOrtami, git_ortami_gerekli  # noqa: E402

pytestmark = pytest.mark.skipif(not git_ortami_gerekli(), reason="git gerekli")
KOK = Path(__file__).resolve().parents[1]


@pytest.fixture()
def ortam(tmp_path, monkeypatch):
    """Güncelleme ortamı; kalıcı veri ve sırlar gerçek yollara dokunmaz."""
    monkeypatch.setenv("RLSTG_UPDATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("RLSTG_GITHUB_SECRET_FILE", str(tmp_path / "rlstg.github.env"))
    monkeypatch.setenv("RLSTG_UPDATE_PATH_UNIT", str(tmp_path / "rlstg-update.path"))
    monkeypatch.setenv("RLSTG_UPDATE_LOCK_FILE", str(tmp_path / "update.lock"))
    monkeypatch.setenv("RLSTG_SERVICE", "rlstg-bot.service")
    import updateflow
    monkeypatch.setattr(updateflow, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(updateflow, "REQUEST_FILE", tmp_path / "state" / "update-request.json")
    monkeypatch.setattr(updateflow, "PROCESSING_FILE", tmp_path / "state" / "update-request.processing.json")
    monkeypatch.setattr(updateflow, "TRANSACTION_FILE", tmp_path / "state" / "update-transaction.json")
    monkeypatch.setattr(updateflow, "STATUS_FILE", tmp_path / "state" / "update-status.json")
    monkeypatch.setattr(updateflow, "CHECKPOINT_REQUEST_FILE", tmp_path / "state" / "update-checkpoint-request.json")
    monkeypatch.setattr(updateflow, "CHECKPOINT_RESULT_FILE", tmp_path / "state" / "update-checkpoint-result.json")
    monkeypatch.setattr(updateflow, "NOTIFY_LOCK", tmp_path / "state" / "update-notify.lock")
    monkeypatch.setattr(updateflow, "LOCK_FILE", tmp_path / "update.lock")
    monkeypatch.setattr(updateflow, "GITHUB_SECRET_FILE", tmp_path / "rlstg.github.env")
    monkeypatch.setattr(updateflow, "UPDATE_PATH_UNIT", tmp_path / "rlstg-update.path")
    o = GuncellemeOrtami(tmp_path)
    o.sahte_ag()
    return o


# --- 1/3: başarılı güncelleme ve zaten güncel ------------------------------

def test_yetkili_guncelleme_basarili_ve_release_degisir(ortam):
    eski, yeni = ortam.depo_ve_release()
    ortam.istek_yaz()
    # Kalıcı kullanıcı verisi (indirilen video + kuyruk)
    (ortam.data / "pending").mkdir(parents=True, exist_ok=True)
    (ortam.data / "1234_kullanici.mp4").write_bytes(b"video")
    (ortam.data / "pending" / "99.json").write_text("{}", encoding="utf-8")

    sonuc = ortam.calistir()

    assert sonuc.returncode == 0, sonuc.stdout + sonuc.stderr
    assert ortam.aktif_rev() == yeni, "current yeni release'i göstermeli"
    assert (ortam.app / "releases" / yeni / ".venv" / "bin" / "python").exists()
    durum = ortam.durum()
    assert durum["status"] == "succeeded" and durum["request_id"] == "a" * 32
    assert durum["old_rev"] == eski and durum["new_rev"] == yeni
    assert not ortam.istek_var(), "tamamlanan istek dosyası silinmeli"
    assert not ortam.journal_var(), "başarılı işlem journal'ı kapatılmalı"
    # 12: kalıcı veri korunur
    assert (ortam.data / "1234_kullanici.mp4").read_bytes() == b"video"
    assert (ortam.data / "pending" / "99.json").exists()
    # data/ release ağacından ayrıdır (symlink kalıcı dizine)
    assert (ortam.app / "releases" / yeni / "data").is_symlink()
    assert (ortam.app / "releases" / yeni / "data").resolve() == ortam.data.resolve()


def test_zaten_guncel_ise_degisiklik_yapilmaz(ortam):
    eski, _ = ortam.depo_ve_release()
    # origin/main eski sürüme çekilir
    ortam.origin_main_ayarla(eski)
    ortam.istek_yaz()
    sonuc = ortam.calistir()
    assert sonuc.returncode == 0, sonuc.stdout + sonuc.stderr
    assert ortam.aktif_rev() == eski
    durum = ortam.durum()
    assert durum["status"] == "succeeded"
    assert "Zaten" in durum["message"]
    assert not ortam.istek_var()


# --- 4: GitHub erişim hatası ----------------------------------------------

def test_github_erisim_hatasi_release_degistirmez(ortam):
    eski, _ = ortam.depo_ve_release()
    # Güvenilir olmayan origin: güvenlik kontrolü güncellemeyi reddeder.
    subprocess.run(["git", "remote", "set-url", "origin", "https://example.com/x.git"],
                   cwd=ortam.app, check=True)
    ortam.istek_yaz()
    sonuc = ortam.calistir()
    assert sonuc.returncode != 0
    assert ortam.aktif_rev() == eski
    assert sonuc.returncode != 0
    assert not ortam.journal_var()


def test_token_dosyasi_yoksa_reddedilir(ortam):
    eski, _ = ortam.depo_ve_release()
    ortam.token_file.unlink()
    ortam.istek_yaz()
    sonuc = ortam.calistir()
    assert sonuc.returncode != 0
    assert ortam.aktif_rev() == eski
    assert "token" in ortam.durum()["message"].lower()


# --- 5: release hazırlama hatası ------------------------------------------

def test_yerel_degisiklik_varsa_guncelleme_reddedilir(ortam):
    eski, _ = ortam.depo_ve_release()
    (ortam.app / "requirements.txt").write_text("bozuldu\n", encoding="utf-8")
    ortam.istek_yaz()
    sonuc = ortam.calistir()
    assert sonuc.returncode != 0
    assert ortam.aktif_rev() == eski
    assert "local edits" in sonuc.stderr
    assert not (ortam.app / "releases").glob("*").__next__() is None


# --- 6: bağımlılık kurulum hatası -----------------------------------------

def test_bagimlilik_hatasi_etkin_surumu_korur(ortam):
    eski, yeni = ortam.depo_ve_release(deps_kirik=True)
    ortam.istek_yaz()
    sonuc = ortam.calistir()
    assert sonuc.returncode != 0
    assert ortam.aktif_rev() == eski
    durum = ortam.durum()
    assert durum["status"] == "failed" and "Python" in durum["message"]
    assert not (ortam.app / "releases" / yeni).exists(), "başarısız aday silinmeli"
    assert not ortam.journal_var()


# --- 7: sağlık kontrolü başarısızlığı -------------------------------------

@pytest.mark.parametrize("senaryo", ["ag", "import", "ortam"])
def test_aday_saglik_hatasi_rollback(ortam, senaryo):
    eski, yeni = ortam.depo_ve_release(
        saglik_bozuk=(senaryo == "ag"),
        saglik_import_hatasi=(senaryo == "import"),
        telegram_kirik=(senaryo == "ortam"))
    ortam.istek_yaz()
    sonuc = ortam.calistir()
    assert sonuc.returncode != 0, sonuc.stdout + sonuc.stderr
    assert ortam.aktif_rev() == eski
    durum = ortam.durum()
    assert durum["status"] == "failed"
    assert "ön kontrol" in durum["message"].lower()
    assert not (ortam.app / "releases" / yeni).exists()
    # Tanı kaydı yalnız root dizininde (0700) tutulur, dosyalar 0600'dür.
    kayitlar = ortam.diag_kayitlari()
    assert kayitlar, "başarısız ön kontrol kaydı saklanmalı"
    assert all(mod == 0o600 for _, mod in kayitlar)
    assert ortam.diag.stat().st_mode & 0o777 == 0o700


# --- 8/9: readiness hatası ve otomatik rollback ---------------------------

def test_yeni_surum_hazir_olmazsa_otomatik_rollback(ortam):
    eski, yeni = ortam.depo_ve_release()
    (ortam.stub_root / "fail.start").touch()
    (ortam.stub_root / "fail.restart").touch()
    ortam.istek_yaz()
    sonuc = ortam.calistir()
    assert sonuc.returncode != 0
    # Rollback restart işlemi de başarısız: fail-closed mesaj
    durum = ortam.durum()
    assert durum["status"] == "failed"
    assert not (ortam.stub_root / "service.state").read_text().strip() == "active"
    assert not (ortam.app / "releases" / yeni).exists()


def test_rollback_basarili_oldugunda_eski_surum_aktif(ortam):
    """start ilk çağrıda başarısız, rollback restart'ında başarılı."""
    eski, yeni = ortam.depo_ve_release()
    systemctl = ortam.stubs / "systemctl"
    systemctl.write_text(systemctl.read_text(encoding="utf-8").replace(
        'if [ -f "$STUB_ROOT/fail.start" ]; then touch "$state_file.failed"; exit 1; fi',
        'if [ -f "$STUB_ROOT/fail.start" ]; then rm -f "$STUB_ROOT/fail.start"; '
        'echo inactive > "$state_file"; exit 1; fi'), encoding="utf-8")
    (ortam.stub_root / "fail.start").touch()
    ortam.istek_yaz()
    sonuc = ortam.calistir()
    assert sonuc.returncode != 0, sonuc.stdout + sonuc.stderr
    assert ortam.aktif_rev() == eski, "otomatik rollback eski sürümü seçmeli"
    assert (ortam.stub_root / "restart.count").read_text().strip() == "1"
    assert ortam.durum()["status"] == "failed"
    assert not ortam.journal_var()


# --- 10: eşzamanlı çift istek --------------------------------------------

def test_es_zamanli_ikinci_istek_reddedilir(ortam):
    import updateflow
    ortam.depo_ve_release()
    (ortam.tmp / "rlstg-update.path").write_text("", encoding="utf-8")
    basarili, _, ilk_id = updateflow.enqueue_update(42, 42)
    assert basarili, ilk_id
    basarili2, mesaj2, _ = updateflow.enqueue_update(42, 42)
    assert not basarili2 and "zaten" in mesaj2.lower()
    # Kilit dolu iken (güncelleme sürerken) de reddedilir
    (ortam.state / "update-transaction.json").write_text("{}", encoding="utf-8")
    basarili3, mesaj3, _ = updateflow.enqueue_update(42, 42)
    assert not basarili3


def test_ikinci_istek_calistirilirken_de_reddedilir(ortam):
    """İstek dosyası işlenirken gelen tekrar çalıştırma çift geçiş yapmaz."""
    eski, yeni = ortam.depo_ve_release()
    ortam.istek_yaz(request_id="b" * 32)
    ortam.istek_yaz(request_id="c" * 32)  # ikinci istek aynı dosyayı ezer
    ortam.calistir()
    # Yalnızca son geçerli istek bir kez uygulanır
    assert ortam.aktif_rev() == yeni
    assert ortam.durum()["request_id"] == "c" * 32


# --- 11: sinyal/kesinti ve recovery --------------------------------------

def test_sigterm_kesintisi_eski_surumu_geri_getirir(ortam):
    eski, yeni = ortam.depo_ve_release()
    # Geçişten hemen sonra SIGTERM alacak şekilde service start'ı geciktir.
    systemctl = ortam.stubs / "systemctl"
    systemctl.write_text(systemctl.read_text(encoding="utf-8").replace(
        '  start)\n    if [ -f "$STUB_ROOT/fail.start" ]',
        '  start)\n    sleep 3\n    if [ -f "$STUB_ROOT/fail.start" ]'), encoding="utf-8")
    ortam.istek_yaz()
    env = ortam.ortam()
    surec = subprocess.Popen(ortam.kabuk("bash", str(ortam.app / "deploy" / "update.sh"),
                                        "--telegram", env=env),
                             env=env, cwd=str(ortam.app),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, start_new_session=True)
    dur = threading.Event()
    bot_thread = threading.Thread(target=ortam._bot_taklidi, args=(dur,), daemon=True)
    bot_thread.start()
    # Geçiş tamamlanana kadar bekle (current yeni release'e döndüğünde)
    for _ in range(400):
        try:
            if Path(os.path.realpath(ortam.app / "current")).name == yeni:
                break
        except OSError:
            pass
        time.sleep(0.05)
    gecis_goruldu = ortam.aktif_rev() == yeni
    os.killpg(surec.pid, signal.SIGTERM)
    cikti, _ = surec.communicate(timeout=120)
    dur.set()
    bot_thread.join(timeout=5)
    assert gecis_goruldu, cikti
    assert surec.returncode != 0, cikti
    assert ortam.aktif_rev() == eski, f"kesinti sonrası eski sürüm seçilmeli:\n{cikti}"
    assert (ortam.stub_root / "service.state").read_text().strip() == "active"
    assert not ortam.journal_var(), "kurtarma sonrası journal kapatılmalı"


def test_yarim_kalan_gecis_ayni_guncelleyiciyle_toparlanir(ortam):
    """Güç kesintisi sonrası aynı updater seçili adayı yeniden doğrular."""
    eski, yeni = ortam.depo_ve_release()
    ortam.release_aktif_yap(yeni)
    (ortam.stub_root / "service.state").write_text("inactive", encoding="utf-8")
    (ortam.state / "update-transaction.json").write_text(json.dumps({
        "request_id": "d" * 32, "old_target": str(ortam.app / "releases" / eski),
        "new_target": str(ortam.app / "releases" / yeni), "new_rev": yeni,
    }), encoding="utf-8")

    sonuc = ortam.kurtarma_calistir()
    assert sonuc.returncode == 0, sonuc.stdout + sonuc.stderr
    assert ortam.aktif_rev() == yeni
    assert not ortam.journal_var()
    assert (ortam.stub_root / "service.state").read_text().strip() == (
        "active")


def test_bozuk_journal_fail_closed(ortam):
    eski, _ = ortam.depo_ve_release()
    (ortam.state / "update-transaction.json").write_text("{bozuk", encoding="utf-8")
    sonuc = ortam.kurtarma_calistir()
    assert sonuc.returncode != 0
    assert ortam.aktif_rev() == eski
    assert ortam.journal_var(), "bozuk journal korunmalı (fail-closed)"


# --- drain checkpoint -----------------------------------------------------

def test_aktif_is_varken_drain_reddedilir_ve_release_degismez(ortam):
    eski, yeni = ortam.depo_ve_release()
    (ortam.stub_root / "checkpoint.mode").write_text("fail", encoding="utf-8")
    ortam.istek_yaz()
    sonuc = ortam.calistir()
    assert sonuc.returncode != 0
    assert ortam.aktif_rev() == eski
    durum = ortam.durum()
    assert durum["status"] == "failed" and "checkpoint" in durum["message"]
    assert not (ortam.app / "releases" / yeni).exists()


def test_checkpoint_yaniti_yoksa_guncelleme_iptal(ortam):
    eski, _ = ortam.depo_ve_release()
    (ortam.stub_root / "checkpoint.mode").write_text("ignore", encoding="utf-8")
    ortam.istek_yaz()
    ortam.calistir(env=ortam.ortam(RLSTG_CHECKPOINT_WAIT_SECONDS=1))
    assert ortam.aktif_rev() == eski
    assert "checkpoint" in ortam.durum()["message"].lower()
    assert "systemctl stop" not in (ortam.stub_root / "systemctl.log").read_text()


# --- 12: kalıcı veri / worker güvenliği ----------------------------------

def test_gorunmez_dosyalar_ve_sirlar_release_degisiminde_korunur(ortam):
    eski, yeni = ortam.depo_ve_release()
    (ortam.data / "final_42.mp4").write_bytes(b"final")
    (ortam.data / "pending").mkdir(exist_ok=True)
    (ortam.data / "pending" / "917684495.json").write_text('{"x":1}', encoding="utf-8")
    gizli_once = subprocess.check_output(ortam._root_komut("cat", str(ortam.env_file)))
    ortam.istek_yaz()
    assert ortam.calistir().returncode == 0
    assert ortam.aktif_rev() == yeni
    assert (ortam.data / "final_42.mp4").read_bytes() == b"final"
    assert (ortam.data / "pending" / "917684495.json").exists()
    assert subprocess.check_output(ortam._root_komut("cat", str(ortam.env_file))) == gizli_once, ".env değişmemeli"
    assert ortam.token_file.exists()


def test_eski_release_temizligi_yalnizca_fazlalari_siler(ortam):
    eski, yeni = ortam.depo_ve_release()
    ortam.istek_yaz()
    assert ortam.calistir().returncode == 0
    assert (ortam.app / "releases" / eski).exists(), "önceki release rollback için korunur"


def test_polling_readiness_yoksa_onceki_release_yeniden_baslatilir(ortam):
    eski, yeni = ortam.depo_ve_release()
    systemctl = ortam.stubs / "systemctl"
    systemctl.write_text(systemctl.read_text().replace(
        '  start)\n',
        '  start)\n    echo "READY=1 yok: getUpdates başarısız" >&2\n'
        '    echo inactive > "$state_file"; exit 1\n'), encoding="utf-8")
    ortam.istek_yaz()
    sonuc = ortam.calistir()
    assert sonuc.returncode != 0
    assert ortam.aktif_rev() == eski
    assert ortam.durum()["status"] == "failed"
    assert (ortam.stub_root / "service.state").read_text().strip() == "active"
    assert (ortam.stub_root / "restart.count").read_text().strip() == "1"
    assert not ortam.journal_var()
    assert not (ortam.app / "releases" / yeni).exists()


def test_sifreli_yedek_hatasi_release_gecisini_iptal_eder(ortam):
    eski, _ = ortam.depo_ve_release()
    ortam.istek_yaz()
    sonuc = ortam.calistir(env=ortam.ortam(RLSTG_BACKUP_RECIPIENT=str(ortam.tmp / 'yok.pem')))
    assert sonuc.returncode != 0
    assert ortam.aktif_rev() == eski
    assert ortam.durum()['status'] == 'failed'
    assert 'yedek' in ortam.durum()['message']
    assert (ortam.stub_root / 'service.state').read_text().strip() == 'active'
    assert subprocess.run(ortam._root_komut(
        'test', '!', '-e', str(ortam.tmp / 'backup-work/backup-plaintext.tar'))).returncode == 0

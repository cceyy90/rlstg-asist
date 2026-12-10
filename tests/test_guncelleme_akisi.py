"""Root güncelleyicinin uçtan uca davranışı (gerçek deploy/update.sh ile).

Kapsam: yetkili istek, zaten güncel, GitHub erişim hatası, release hazırlama
hatası, bağımlılık hatası, sağlık kontrolü hatası, readiness/restart hatası,
otomatik rollback, drain checkpoint reddi, akış sırasında kesinti (SIGTERM) ve
recovery, yarım kalmış geçişin aynı updater ile toparlanması, kalıcı
kullanıcı verisinin korunması.
"""
from __future__ import annotations

import importlib.util
import json
import os
import queue
import signal
import subprocess
import sys
import time
import threading
from pathlib import Path

import pytest

import updateflow
from telegram import vds_bot as bot

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from guncelleme_kabuk import GuncellemeOrtami, git_ortami_gerekli  # noqa: E402

pytestmark = pytest.mark.skipif(not git_ortami_gerekli(), reason="git gerekli")


@pytest.fixture()
def ortam(tmp_path, monkeypatch):
    """Güncelleme ortamı; kalıcı veri ve sırlar gerçek yollara dokunmaz."""
    monkeypatch.setenv("RLSTG_UPDATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("RLSTG_GITHUB_SECRET_FILE", str(tmp_path / "rlstg.github.env"))
    monkeypatch.setenv("RLSTG_UPDATE_PATH_UNIT", str(tmp_path / "rlstg-update.path"))
    monkeypatch.setenv("RLSTG_UPDATE_LOCK_FILE", str(tmp_path / "update.lock"))
    monkeypatch.setenv("RLSTG_SERVICE", "rlstg-bot.service")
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
    env_once = subprocess.check_output(ortam._root_komut("cat", str(ortam.env_file)))
    token_once = subprocess.check_output(ortam._root_komut("cat", str(ortam.token_file)))
    (ortam.data / ".working").write_bytes(b"work")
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
    assert (ortam.data / "pending" / "99.json").read_text() == "{}"
    assert (ortam.data / ".working").read_bytes() == b"work"
    assert subprocess.check_output(ortam._root_komut("cat", str(ortam.env_file))) == env_once
    assert subprocess.check_output(ortam._root_komut("cat", str(ortam.token_file))) == token_once
    assert (ortam.app / "releases" / eski).exists(), "önceki release rollback için korunur"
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

@pytest.mark.parametrize("senaryo", ["telegram", "import"])
def test_aday_saglik_hatasi_rollback(ortam, senaryo):
    eski, yeni = ortam.depo_ve_release(
        saglik_import_hatasi=(senaryo == "import"),
        telegram_kirik=(senaryo == "telegram"))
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


def test_tekrar_guncelleme_istegi_tek_protokolle_reddedilir(ortam, monkeypatch):
    from telegram import vds_bot as bot
    import updateflow
    ortam.depo_ve_release()
    (ortam.tmp / "rlstg-update.path").touch()
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "42")
    video_pending = {"video": {"created": time.time(), "file_id": "F1"}}
    monkeypatch.setattr(bot, "PENDING", video_pending.copy())
    messages = []
    monkeypatch.setattr(bot, "send", lambda chat_id, text: messages.append(text))
    bot.guncelle_komutu(42, 42)
    first = updateflow.REQUEST_FILE.read_bytes()
    bot.guncelle_komutu(42, 42)
    assert updateflow.REQUEST_FILE.read_bytes() == first
    assert updateflow.read_status()["status"] == "queued"
    assert "zaten" in messages[-1].lower()
    assert bot.PENDING == video_pending, "update dedup video/ton kuyruğuna yazmamalı"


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

    sonuc = ortam.calistir(telegram=False)
    assert sonuc.returncode == 0, sonuc.stdout + sonuc.stderr
    assert ortam.aktif_rev() == yeni
    assert not ortam.journal_var()
    assert (ortam.stub_root / "service.state").read_text().strip() == (
        "active")


def test_bozuk_journal_fail_closed(ortam):
    eski, _ = ortam.depo_ve_release()
    (ortam.state / "update-transaction.json").write_text("{bozuk", encoding="utf-8")
    sonuc = ortam.calistir(telegram=False)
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


# --- polling / worker güvenliği ----------------------------------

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


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'deploy' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_release_sha_not_checkout_head(monkeypatch, tmp_path):
    release = tmp_path / 'releases' / ('a' * 40)
    release.mkdir(parents=True)
    monkeypatch.setattr(bot, 'ROOT', release)
    monkeypatch.setattr(bot.subprocess, 'run', lambda *a, **k: pytest.fail('git çağrılmamalı'))
    assert bot._calisan_surum() == 'aaaaaaa'


def test_checkpoint_wait_is_bounded_by_300(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(updateflow.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(updateflow.time, 'sleep', lambda n: clock.__setitem__(0, clock[0] + n))
    monkeypatch.setattr(updateflow, 'read_checkpoint_result', lambda _: None)
    assert updateflow.wait_checkpoint_result('x', 900) == ''
    assert clock[0] == 300


def test_busy_job_waits_then_checkpoint_wins_queue_race(monkeypatch):
    jobs = queue.Queue()
    monkeypatch.setattr(bot, 'JOBS', jobs)
    monkeypatch.setattr(bot, 'STATE', {'running': True, 'paused': False})
    request = {'request_id': 'a' * 32}
    monkeypatch.setattr(updateflow, 'read_checkpoint_request', lambda: request)
    responses = []
    monkeypatch.setattr(updateflow, 'read_checkpoint_result', lambda _: responses[-1] if responses else None)
    monkeypatch.setattr(updateflow, 'write_checkpoint_result',
                        lambda *a: responses.append(a) or True)
    bot._checkpoint_yanitla()
    assert not responses and not bot.STATE['paused']
    with bot.WORK_LOCK:
        bot.STATE['running'] = False
    barrier = threading.Barrier(3)
    taken = []

    def checkpoint():
        barrier.wait()
        bot._checkpoint_yanitla()

    def dequeue():
        barrier.wait()
        taken.append(bot._siradaki_is())

    threads = [threading.Thread(target=f) for f in (checkpoint, dequeue)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert taken == [None] and jobs.qsize() == 0
    assert responses[0][1] == 'succeeded' and bot.STATE['paused']
    # İstek iptal edilince mevcut yeni iş kabulü/kuyruk davranışı devam eder.
    request = None
    jobs.put({'id': 1})
    assert bot._siradaki_is() == {'id': 1}


@pytest.mark.parametrize("succeeds", [False, True])
def test_ready_only_after_successful_getupdates(monkeypatch, tmp_path, succeeds):
    class Stop(BaseException):
        pass

    monkeypatch.setattr(bot, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(bot, '_token', lambda: 'test')
    monkeypatch.setattr(bot, 'env_dosyasini_yukle', lambda: None)
    monkeypatch.setattr(bot, '_eski_is_klasorlerini_temizle', lambda _: None)
    monkeypatch.setattr(bot, '_eski_orijinal_videolari_temizle', lambda _: None)
    monkeypatch.setattr(bot.threading.Thread, 'start', lambda _: None)
    monkeypatch.setattr(bot, '_checkpoint_yanitla', lambda: None)
    monkeypatch.setattr(updateflow, 'notify_pending', lambda _: None)
    monkeypatch.setattr(bot.time, 'sleep', lambda _: None)
    events = []
    monkeypatch.setattr(bot, '_systemd_bildir', lambda msg: events.append('ready'))
    calls = [0]

    def api(method, *args, **kwargs):
        events.append(method)
        if method == 'deleteWebhook':
            return True
        calls[0] += 1
        if calls[0] == 1:
            assert 'ready' not in events
            raise RuntimeError('poll bağlantısı başarısız')
        if calls[0] == 2:
            assert 'ready' not in events
            if not succeeds:
                raise Stop()
            return []
        raise Stop()

    monkeypatch.setattr(bot, 'api', api)
    with pytest.raises(Stop):
        bot.main()
    assert events == (['deleteWebhook', 'getUpdates', 'getUpdates', 'ready', 'getUpdates']
                      if succeeds else ['deleteWebhook', 'getUpdates', 'getUpdates'])


def test_real_rlstg_state_permissions(tmp_path, request):
    if subprocess.run(['sudo', '-n', 'true']).returncode:
        pytest.skip('parolasız sudo gerekli')
    if subprocess.run(['id', 'rlstg'], capture_output=True).returncode:
        subprocess.run(['sudo', '-n', 'useradd', '--system', '--user-group',
                        '--no-create-home', '--shell', '/usr/sbin/nologin', 'rlstg'], check=True)
    for path in [tmp_path, *tmp_path.parents]:
        if path in (Path('/tmp'), Path('/')):
            break
        path.chmod(path.stat().st_mode | 0o055)
    state = tmp_path / 'state'
    request.addfinalizer(lambda: subprocess.run(['sudo', '-n', 'rm', '-rf', str(state)], check=True))
    subprocess.run(['sudo', '-n', 'install', '-d', '-o', 'rlstg', '-g', 'rlstg', '-m', '0750', str(state)], check=True)
    import shutil
    shutil.copy2(ROOT / 'updateflow.py', tmp_path / 'updateflow.py')
    (tmp_path / 'updateflow.py').chmod(0o644)
    env = [f'PYTHONPATH={tmp_path}', f'RLSTG_UPDATE_STATE_DIR={state}']
    subprocess.run(['sudo', '-n', 'env', *env, 'python3', '-c',
                    "import updateflow as u; u._atomic_json(u.STATUS_FILE, {'status':'running'})"], check=True)
    code = """
import updateflow as u
assert u.read_status()['status'] == 'running'
u._atomic_json(u.STATUS_FILE, {'status':'queued'})
u._atomic_json(u.REQUEST_FILE, {'request_id':'a'*32})
u._atomic_json(u.CHECKPOINT_RESULT_FILE, {'status':'succeeded'})
assert u.read_status()['status'] == 'queued'
"""
    subprocess.run(['sudo', '-n', '-u', 'rlstg', 'env', *env, 'python3', '-c', code], check=True)


@pytest.mark.parametrize('failure', [None, 'install', 'busy', 'copy'])
def test_legacy_migration_preserves_all_files_and_restores_service(monkeypatch, tmp_path, failure):
    migration = load('migrate-vds')
    source = tmp_path / 'home/rlstg/rlstg-asist'
    app = tmp_path / 'opt/rlstg-asist'
    lib = tmp_path / 'var/lib/rlstg'
    etc = tmp_path / 'etc'
    source.mkdir(parents=True)
    (source / 'data/pending').mkdir(parents=True)
    (source / 'pending').mkdir()
    files = {'.env': b'TELEGRAM_BOT_TOKEN=test\n', 'data/video.mp4': b'video',
             'data/pending/1.json': b'queue1', 'pending/2.json': b'queue2',
             'queue.json': b'queue', 'work/result.bin': b'work', '.hidden': b'hidden'}
    for rel, data in files.items():
        path = source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (app / 'deploy').mkdir(parents=True)
    (app / 'deploy/install.sh').touch()
    units = etc / 'systemd/system'
    units.mkdir(parents=True)
    (units / 'rlstg-bot.service').write_text('old unit')
    cgroup = tmp_path / 'cgroup/old.service'
    cgroup.mkdir(parents=True)
    (cgroup / 'cgroup.procs').write_text('123\n456\n' if failure == 'busy' else '123\n')
    monkeypatch.setattr(migration, 'CGROUP_ROOT', cgroup.parent)
    monkeypatch.setattr(migration.shutil, 'chown', lambda *a, **kw: None)
    commands = []
    active = [True]

    def run(*args, **kwargs):
        commands.append(args)
        stdout = ''
        if args[:2] == ('systemctl', 'show'):
            stdout = (str(source) if 'WorkingDirectory' in args[-2] else
                      '' if 'DropInPaths' in args[-2] else '/old.service')
        elif args[:2] == ('systemctl', 'is-enabled'):
            stdout = 'enabled'
        elif args[0] == 'bash':
            if kwargs['env']['RLSTG_INSTALL_PREPARE'] == '1':
                (lib / 'data/pending').mkdir(parents=True)
            else:
                (units / 'rlstg-bot.service').write_text('new unit')
                if failure == 'install':
                    raise subprocess.CalledProcessError(1, args)
                active[0] = True
        elif args[:2] == ('systemctl', 'stop'):
            active[0] = False
        elif args[:2] == ('systemctl', 'start'):
            active[0] = True
        return subprocess.CompletedProcess(args, 0, stdout, '')

    monkeypatch.setattr(migration, 'run', run)
    if failure == 'copy':
        monkeypatch.setattr(migration, 'verified_copy', lambda *a: (_ for _ in ()).throw(OSError('disk full')))
    if failure:
        with pytest.raises((RuntimeError, OSError, subprocess.CalledProcessError)):
            migration.migrate(source, app, lib, etc)
        assert active[0]
        assert (units / 'rlstg-bot.service').read_text() == 'old unit'
        if failure in {'busy', 'copy'}:
            assert ('systemctl', 'thaw', 'rlstg-bot.service') in commands
    else:
        backup = migration.migrate(source, app, lib, etc)
        assert backup.stat().st_mode & 0o777 == 0o700
        for rel, data in files.items():
            assert (backup / 'source' / rel).read_bytes() == data
            assert (lib / 'legacy-work' / rel).read_bytes() == data
        assert (etc / 'rlstg.env').read_bytes() == files['.env']
        assert (lib / 'data/pending/1.json').read_bytes() == b'queue1'
        assert (lib / 'data/pending/2.json').read_bytes() == b'queue2'
        assert active[0]
    for rel, data in files.items():
        assert (source / rel).read_bytes() == data


def test_queued_job_is_not_lost_to_checkpoint(monkeypatch):
    jobs = queue.Queue()
    jobs.put({'id': 1})
    monkeypatch.setattr(bot, 'JOBS', jobs)
    monkeypatch.setattr(bot, 'STATE', {'running': False, 'paused': False})
    monkeypatch.setattr(updateflow, 'read_checkpoint_request', lambda: {'request_id': 'a' * 32})
    monkeypatch.setattr(updateflow, 'read_checkpoint_result', lambda _: None)
    responses = []
    monkeypatch.setattr(updateflow, 'write_checkpoint_result', lambda *a: responses.append(a) or True)
    assert bot._siradaki_is() == {'id': 1}
    assert bot.STATE['running'] and not responses
    with bot.WORK_LOCK:
        bot.STATE['running'] = False
        jobs.task_done()
    bot._checkpoint_yanitla()
    assert responses[0][1] == 'succeeded'


def test_migration_pending_conflict_preserves_both(tmp_path):
    migration = load('migrate-vds')
    source, target = tmp_path / 'old', tmp_path / 'new'
    source.mkdir()
    target.mkdir()
    (source / '1.json').write_bytes(b'old')
    (target / '1.json').write_bytes(b'new')
    with pytest.raises(RuntimeError):
        migration.merge_pending(source, target)
    assert (source / '1.json').read_bytes() == b'old'
    assert (target / '1.json').read_bytes() == b'new'


def test_restart_uses_process_exit_not_privileged_commands(monkeypatch):
    monkeypatch.setattr(bot, 'chat_allowed', lambda _: True)
    monkeypatch.setattr(bot, '_bot_mesgul', lambda: False)
    monkeypatch.setattr(bot, 'send', lambda *a: None)
    monkeypatch.setattr(bot, 'RESTART_EXIT', threading.Event())
    monkeypatch.setattr(bot, 'STATE', {'running': False, 'paused': False})
    monkeypatch.setattr(bot, 'MAINTENANCE_FD', None)
    monkeypatch.setattr(updateflow, 'try_acquire_maintenance_lock', lambda: (123, None))
    monkeypatch.setattr(updateflow, 'enqueue_update', lambda *a: pytest.fail('restart güncelleme yapamaz'))
    monkeypatch.setattr(bot.subprocess, 'run', lambda *a, **k: pytest.fail('sudo/systemctl çağrılamaz'))
    bot.restart_komutu(42)
    assert bot.RESTART_EXIT.is_set() and bot.STATE['paused']
    assert bot.MAINTENANCE_FD == 123
    assert bot._siradaki_is() is None


def test_only_reference_services_and_in_script_recovery():
    units = {p.name for p in (ROOT / 'deploy/systemd').iterdir()}
    assert units == {'rlstg-bot.service', 'rlstg-update.service', 'rlstg-update.path'}
    updater = (ROOT / 'deploy/update.sh').read_text()
    for name in ('recover_interrupted_switch', 'rollback_and_fail',
                 'restore_service_if_interrupted', 'validate_release_access'):
        assert f'{name}()' in updater
    assert 'surum_kurtarma' not in updater
    assert not (ROOT / 'deploy/rlstg-restart.sudoers').exists()
    assert 'Restart=always' in (ROOT / 'deploy/systemd/rlstg-bot.service').read_text()

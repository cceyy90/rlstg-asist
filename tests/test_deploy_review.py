"""PR inceleme regresyonları; VDS'ye bağlanmaz."""
import importlib.util
from pathlib import Path
import queue
import subprocess
import threading

import pytest

import updateflow
from telegram import vds_bot as bot

ROOT = Path(__file__).resolve().parents[1]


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
    monkeypatch.setattr(bot, '_checkpoint_yanitla', lambda _: None)
    monkeypatch.setattr(bot, '_guncelleme_duyurusu', lambda: None)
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


def test_restart_is_exact_noninteractive_authorized_command(monkeypatch):
    monkeypatch.setattr(bot, 'chat_allowed', lambda _: True)
    monkeypatch.setattr(bot, '_bot_mesgul', lambda: False)
    monkeypatch.setattr(bot, 'send', lambda *a: None)
    monkeypatch.setattr(updateflow, 'try_acquire_maintenance_lock', lambda: (1, None))
    monkeypatch.setattr(updateflow, 'release_maintenance_lock', lambda _: None)
    monkeypatch.setattr(updateflow, 'enqueue_update', lambda *a: pytest.fail('restart güncelleme yapamaz'))
    commands = []
    monkeypatch.setattr(bot.subprocess, 'run', lambda cmd, **kw:
                        commands.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    bot.restart_komutu(42)
    assert commands == [['sudo', '-n', '/usr/bin/systemctl', '--no-block', 'restart', 'rlstg-bot.service']]
    rule = (ROOT / 'deploy/rlstg-restart.sudoers').read_text()
    assert 'NOPASSWD: /usr/bin/systemctl --no-block restart rlstg-bot.service' in rule
    assert '*' not in rule


def test_real_rlstg_state_permissions(tmp_path, request):
    if subprocess.run(['sudo', '-n', 'true']).returncode:
        pytest.skip('root veya parolasız sudo gerekli')
    # Yalnız sandbox'ta gerçek servis kimliği; mevcut kullanıcıya dokunulmaz.
    if subprocess.run(['id', 'rlstg'], capture_output=True).returncode:
        subprocess.run(['sudo', '-n', 'useradd', '--system', '--user-group',
                        '--no-create-home', '--shell', '/usr/sbin/nologin', 'rlstg'], check=True)
    for path in [tmp_path, *tmp_path.parents]:
        if path == Path('/tmp') or path == Path('/'):
            break
        path.chmod(path.stat().st_mode | 0o055)
    state = tmp_path / 'update'
    request.addfinalizer(lambda: subprocess.run(['sudo', '-n', 'rm', '-rf', str(state)], check=True))
    subprocess.run(['sudo', '-n', 'python3', str(ROOT / 'deploy/state-permissions.py'),
                    str(state), 'rlstg'], check=True)
    lease = state / 'checkpoint-request.json'
    script = "import os,sys; p=sys.argv[1]; open(p,'w').write('{}'); os.chmod(p,0o640)"
    subprocess.run(['sudo', '-n', 'python3', '-c', script, str(lease)], check=True)
    subprocess.run(['sudo', '-n', 'chgrp', 'rlstg', str(lease)], check=True)
    import shutil
    shutil.copy2(ROOT / 'updateflow.py', tmp_path / 'updateflow.py')
    (tmp_path / 'updateflow.py').chmod(0o644)
    subprocess.run(['sudo', '-n', 'env', f'PYTHONPATH={tmp_path}',
                    f'RLSTG_UPDATE_STATE_DIR={state}', 'python3', '-c',
                    "import updateflow as u; u._atomic_json(u.STATUS_FILE, {'status':'running'})"], check=True)
    code = '''
import json, os, pathlib
import updateflow as u
assert u.read_status()['status'] == 'running'
u._atomic_json(u.STATUS_FILE, {'status':'queued'})
u._atomic_json(u.REQUEST_FILE, {'request_id':'a'*32})
u._atomic_json(u.CHECKPOINT_RESULT_FILE, {'status':'succeeded'})
assert u.read_status()['status'] == 'queued'
assert u.CHECKPOINT_REQUEST_FILE.read_text() == '{}'
for target in [u.TRANSACTION_FILE, u.CHECKPOINT_REQUEST_FILE]:
    try:
        target.write_text('bad')
    except PermissionError:
        pass
    else:
        raise AssertionError('root alanına yazabildi')
try:
    u.CHECKPOINT_REQUEST_FILE.unlink()
except PermissionError:
    pass
else:
    raise AssertionError('root lease silinebildi')
'''
    subprocess.run(['sudo', '-n', '-u', 'rlstg', 'env', f'PYTHONPATH={tmp_path}',
                    f'RLSTG_UPDATE_STATE_DIR={state}', 'python3', '-c', code], check=True)
    assert state.stat().st_uid == 0
    assert state.stat().st_mode & 0o777 == 0o750
    assert subprocess.check_output(['sudo', '-n', 'stat', '-c', '%u:%a',
                                    str(state / 'bot')], text=True).strip() == '0:770'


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


def test_state_reader_rejects_symlinks_and_fifos(tmp_path):
    import os
    real = tmp_path / 'real'
    real.write_text('{"x": 1}')
    link = tmp_path / 'link'
    link.symlink_to(real)
    fifo = tmp_path / 'fifo'
    os.mkfifo(fifo)
    assert updateflow._read_json(real) == {'x': 1}
    assert updateflow._read_json(link) is None
    assert updateflow._read_json(fifo) is None


def test_actual_sudoers_policy_allows_only_exact_restart(tmp_path):
    import os
    if subprocess.run(['sudo', '-n', 'true']).returncode:
        pytest.skip('parolasız sudo gerekli')
    if subprocess.run(['id', 'rlstg'], capture_output=True).returncode:
        pytest.skip('izin testi servis kullanıcısını hazırlamalı')
    rule = f'/etc/sudoers.d/rlstg-review-test-{os.getpid()}'
    subprocess.run(['sudo', '-n', 'install', '-o', 'root', '-g', 'root', '-m', '0440',
                    str(ROOT / 'deploy/rlstg-restart.sudoers'), rule], check=True)
    try:
        subprocess.run(['sudo', '-n', 'visudo', '-cf', rule], check=True, capture_output=True)
        for command, allowed in [
            (['/usr/bin/systemctl', '--no-block', 'restart', 'rlstg-bot.service'], True),
            (['/usr/bin/systemctl', '--no-block', 'restart', 'rlstg-update.service'], False),
            (['/usr/bin/systemctl', '--no-block', 'restart', 'ssh.service'], False),
            (['/usr/bin/systemctl', 'start', 'rlstg-bot.service'], False),
            (['/bin/sh'], False),
        ]:
            result = subprocess.run(['sudo', '-n', '-u', 'rlstg', 'sudo', '-n', '-l', *command],
                                    capture_output=True)
            assert (result.returncode == 0) == allowed, command
    finally:
        subprocess.run(['sudo', '-n', 'rm', '-f', rule], check=True)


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

"""Güncelleme akışı test koşum takımı (kabuk).

Referanstan uyarlanan gerçek `deploy/update.sh` dosyasını geçici bir
kök dizinde, SAHTE `systemctl`/`runuser`/`systemd-run` araçlarıyla çalıştırır.
Böylece release hazırlama, ön kontrol, atomik geçiş, readiness beklemesi,
otomatik rollback, drain checkpoint'i ve kesinti kurtarması üretim kodunun
kendisiyle sınanır — testlerde yeniden yazılmış bir kopya ile değil.

Gerçek sistem durumuna dokunulmaz: hiçbir gerçek systemd komutu çalışmaz,
gerçek Telegram/GitHub bağlantısı kurulmaz (git ağ erişimi kapalı).
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
UPDATE_SH = REPO / "deploy" / "update.sh"
# Test release'i: gerçek saglik modülü + import edilebilir minimal modüller.
RELEASE_FILES = ("requirements.txt", "updateflow.py", "core/__init__.py",
                 "core/config.py", "telegram/__init__.py", "telegram/vds_bot.py",
                 "telegram/telegram_pipeline_worker.py", "telegram/saglik.py",
                 "deploy/prune-releases.py", "backup.py")


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True).stdout.strip()


def _yaz(yol: Path, icerik: str, mod: int = 0o755) -> None:
    yol.parent.mkdir(parents=True, exist_ok=True)
    yol.write_text(textwrap.dedent(icerik), encoding="utf-8")
    yol.chmod(mod)


SYSTEMCTL_STUB = """\
#!/bin/bash
# Sahte systemctl: servis durumu STATE dosyasında tutulur.
SERVICE=rlstg-bot.service
state_file="$STUB_ROOT/service.state"
restart_count="$STUB_ROOT/restart.count"
log_file="$STUB_ROOT/systemctl.log"
echo "systemctl $*" >> "$log_file"
cmd=${1:-}
case "$cmd" in
  is-active)
    if [ -f "$state_file" ] && [ "$(cat "$state_file")" = active ]; then exit 0; fi
    exit 3 ;;
  start)
    if [ -f "$STUB_ROOT/fail.start" ]; then touch "$state_file.failed"; exit 1; fi
    echo active > "$state_file"
    # Kullanıcıya dönük sahte "checkpoint" yanıtı: bot hazır olduğunda onaylar.
    python3 "$STUB_ROOT/bot_stub.py" respond || exit 1
    exit 0 ;;
  stop)
    echo inactive > "$state_file"
    exit 0 ;;
  restart)
    if [ -f "$STUB_ROOT/fail.restart" ]; then exit 1; fi
    echo $(( $(cat "$restart_count" 2>/dev/null || echo 0) + 1 )) > "$restart_count"
    echo active > "$state_file"
    exit 0 ;;
  reset-failed)
    exit 0 ;;
  enable)
    exit 0 ;;
  status)
    echo "SERVICE STATUS (stub)"; exit 0 ;;
esac
exit 0
"""

SYSTEMD_RUN_STUB = """\
#!/bin/bash
# Sahte systemd-run: --property=WorkingDirectory/Environment/EnvironmentFile
# uygulanır (üretimdeki systemd-run --wait --pipe semantiği); kullanıcı
# değiştirme testte yapılmaz. Yalnız verilen komut çalışır.
workdir=$PWD
declare -a ek_env=()
declare -a args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --quiet|--wait|--pipe|--collect) shift ;;
    --property=WorkingDirectory=*) workdir=${1#--property=WorkingDirectory=}; shift ;;
    --property=EnvironmentFile=*|--property=User=*|--property=Group=*|--property=Type=*) shift ;;
    --property=Environment=*) ek_env+=("${1#--property=Environment=}"); shift ;;
    --property=*) shift ;;
    *) args+=("$1"); shift ;;
  esac
done
if [ ${#args[@]} -eq 0 ] || [ ! -x "${args[0]}" ]; then
  echo "sahte systemd-run: calistirilabilir komut yok (${args[0]:-})" >&2
  exit 1
fi
cd "$workdir" || exit 1
env PYTHONPATH="$STUB_ROOT/sahte_ag:$PYTHONPATH" "${ek_env[@]}" "${args[@]}"
"""


RUNUSER_STUB = """\
#!/bin/bash
# Sahte runuser: rlstg kullanıcısını test için var olan bir kullanıcıya eşler,
# sonra GERÇEK runuser'ı çağırır (izin testi gerçek olsun).
if [ "${1:-}" = "-u" ]; then shift 2; fi
[ "${1:-}" = "--" ] && shift
exec /usr/sbin/runuser -u "${STUB_SERVICE_USER:-nobody}" -- "$@"
"""

GIT_STUB = """\
#!/bin/bash
# Sahte git: yalnızca `fetch` ağ yerine yerel "origin/main" işaretini kullanır.
# Testler gerçek GitHub deposuna ASLA bağlanmaz.
if [ "$1" = "-C" ]; then repo=$2; shift 2; else repo=$PWD; fi
args=("$@")
for a in "${args[@]}"; do
  if [ "$a" = "fetch" ]; then
    if [ -f "$STUB_ROOT/fail.fetch" ]; then
      echo "fatal: unable to access remote (test)" >&2
      exit 128
    fi
    hedef=$(cat "$STUB_ROOT/origin-main") || exit 1
    /usr/bin/git -C "$repo" update-ref refs/remotes/origin/main "$hedef" || exit 1
    exit 0
  fi
done
exec /usr/bin/git "$@"
"""

BOT_STUB = """\
#!/usr/bin/env python3
# YALNIZCA TEST: botun checkpoint davranışı (accept / fail / ignore).
import json, os, pathlib, sys
root = pathlib.Path(os.environ["STUB_ROOT"])
state = pathlib.Path(os.environ.get("RLSTG_UPDATE_STATE_DIR", root / "update"))
request = state / "update-checkpoint-request.json"
result = state / "update-checkpoint-result.json"
if len(sys.argv) > 1 and sys.argv[1] == "respond" and request.exists():
    mode = (root / "checkpoint.mode")
    value = mode.read_text().strip() if mode.exists() else "accept"
    if value != "ignore":
        payload = json.loads(request.read_text())
        result.write_text(json.dumps(
            {"request_id": payload["request_id"],
             "status": "failed" if value == "fail" else "succeeded",
             "reason": "test"}))
sys.exit(0)
"""

SAHTE_TELEGRAM = """\
# Yalnizca testlerde: Telegram Bot API cagrisini ag olmadan yanitlar.
import io
import json
import urllib.error
import urllib.request


class _Cevap:
    def __init__(self, govde):
        self._govde = govde
        self.status = 200

    def read(self):
        return self._govde

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _urlopen(istek, *args, **kwargs):
    url = istek if isinstance(istek, str) else getattr(istek, "full_url", str(istek))
    if "api.telegram.org" not in url:
        raise urllib.error.URLError("testlerde dis ag erisimi kapali")
    if "bad" in url:
        raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b""))
    return _Cevap(json.dumps({"ok": True, "result": {"is_bot": True,
                                                     "username": "test_bot"}}).encode())


urllib.request.urlopen = _urlopen
"""


def root_erisimi_var() -> bool:
    """Test süreci root olarak ya da parolasız sudo ile root olabiliyor mu?"""
    if os.geteuid() == 0:
        return True
    if shutil.which("sudo") is None:
        return False
    try:
        return subprocess.run(["sudo", "-n", "true"], capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class GuncellemeOrtami:
    """Geçici bir APP_DIR / STATE_DIR / release ağacı kurar."""

    def __init__(self, tmp_path: Path, *, app_dir: Path | None = None):
        self.root = root_erisimi_var()
        # Güncelleyici root çalışır; izin testleri gerçek bir servis kullanıcısıyla
        # yapılsın diye "nobody" kullanılır (rlstg kullanıcısı testte yok).
        self.service_user = "root" if os.geteuid() == 0 else "nobody"
        # runuser/install "grup" olarak yalnızca gerçek bir grup adı kabul eder.
        try:
            import grp
            import pwd
            self.service_group = grp.getgrgid(pwd.getpwnam(self.service_user).pw_gid).gr_name
        except (KeyError, ImportError):
            self.service_group = self.service_user
        self.tmp = tmp_path
        # Yolun tamamı test kullanıcısı tarafından geçilebilir olmalı.
        for yol in (tmp_path, *tmp_path.parents):
            if str(yol) in {"/", "/tmp", "/home"}:
                continue
            try:
                yol.chmod(yol.stat().st_mode | 0o055)
            except OSError:
                pass
        self.app = app_dir or (tmp_path / "opt" / "rlstg-asist")
        self.state = tmp_path / "state"
        self.data = tmp_path / "data"
        self.stubs = tmp_path / "stubs"
        self.diag = tmp_path / "diag"
        self.env_file = tmp_path / "rlstg.env"
        self.token_file = tmp_path / "rlstg.github.env"
        self.stub_root = tmp_path / "stub-root"
        self.app.mkdir(parents=True, exist_ok=True)
        self.data.mkdir(parents=True, exist_ok=True)
        self.state.mkdir(parents=True, exist_ok=True)
        self.stubs.mkdir(parents=True, exist_ok=True)
        self.stub_root.mkdir(parents=True, exist_ok=True)
        self.diag.mkdir(parents=True, exist_ok=True)
        self.diag.chmod(0o700)
        self._ortam_hazirla()

    # ---- kurulum yardımcıları -------------------------------------------
    def _root_komut(self, *komut: str) -> list[str]:
        if os.geteuid() == 0:
            return [*komut]
        return ["sudo", "-n", *komut]

    def _ortam_hazirla(self):
        self.env_file.write_text(
            "TELEGRAM_BOT_TOKEN=123456:TEST-token-value-long-enough\n"
            "GEMINI_API_KEY=test-key\nALLOWED_CHAT_IDS=42\nTELEGRAM_CHAT_ID=42\n",
            encoding="utf-8")
        self.token_file.write_text("GH_READ_TOKEN=github_pat_test\n", encoding="utf-8")
        self.token_file.chmod(0o600)
        if self.root:
            # Üretim kuralı: /etc/rlstg.github.env root:root 0600
            subprocess.run(self._root_komut("chown", "0:0", str(self.token_file)),
                           check=False, capture_output=True)
            subprocess.run(self._root_komut("chown", "0:0", str(self.env_file)),
                           check=False, capture_output=True)
            subprocess.run(self._root_komut("chmod", "0640", str(self.env_file)),
                           check=False, capture_output=True)
        _yaz(self.stubs / "systemctl", SYSTEMCTL_STUB)
        _yaz(self.stubs / "systemd-run", SYSTEMD_RUN_STUB)
        _yaz(self.stubs / "runuser", RUNUSER_STUB)
        _yaz(self.stubs / "git", GIT_STUB)
        _yaz(self.stub_root / "bot_stub.py", BOT_STUB)
        (self.stub_root / "service.state").write_text("active", encoding="utf-8")
        (self.stub_root / "update.lock").write_text("", encoding="utf-8")
        subprocess.run(self._root_komut("chown", f"root:{self.service_group}", str(self.stub_root / "update.lock")), check=True)
        subprocess.run(self._root_komut("chmod", "0660", str(self.stub_root / "update.lock")), check=True)
        (self.stub_root / "checkpoint.mode").write_text("accept", encoding="utf-8")
        self.cert = self.tmp / "recipient.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-days", "1", "-subj", "/CN=rlstg-test", "-keyout",
                        str(self.tmp / "test-key.pem"), "-out", str(self.cert)],
                       check=True, capture_output=True)
        subprocess.run(self._root_komut("chown", "root:root", str(self.cert)), check=True)

    def sahte_ag(self, *, panzehir: bool = False):
        """Telegram getMe çağrısını yerel sahte sunucuya çeviren sitecustomize."""
        hedef = self.stub_root / "sahte_ag"
        if panzehir:
            _yaz(hedef / "sitecustomize.py", "import os\nos.environ['RLSTG_CHECK_NETWORK']='0'\n")
            return
        _yaz(hedef / "sitecustomize.py", "import sahte_telegram  # noqa: F401\n")
        _yaz(hedef / "sahte_telegram.py", SAHTE_TELEGRAM, mod=0o644)

    def depo_ve_release(self, *, deps_kirik: bool = False, saglik_bozuk: bool = False,
                        telegram_kirik: bool = False, saglik_import_hatasi: bool = False):
        """Gerçek bir Git deposu + iki release hazırlar (eski etkin, yeni aday)."""
        depo = self.app
        if not (depo / ".git").exists():
            git("init", "-q", "-b", "main", cwd=depo)
            git("config", "user.email", "test@example.com", cwd=depo)
            git("config", "user.name", "Test", cwd=depo)
            git("remote", "add", "origin", "https://github.com/cceyy90/rlstg-asist.git", cwd=depo)
        (depo / "telegram").mkdir(exist_ok=True)
        (depo / "deploy").mkdir(exist_ok=True)
        # Eski sürüm (ilk commit)
        for rel in RELEASE_FILES:
            hedef = depo / rel
            hedef.parent.mkdir(parents=True, exist_ok=True)
            if rel == "telegram/saglik.py":
                shutil.copy2(REPO / "telegram" / "saglik.py", hedef)
            elif rel == "updateflow.py":
                shutil.copy2(REPO / "updateflow.py", hedef)
            elif rel == "deploy/prune-releases.py":
                shutil.copy2(REPO / "deploy" / "prune-releases.py", hedef)
                hedef.chmod(0o755)
            elif rel == "backup.py":
                shutil.copy2(REPO / "backup.py", hedef)
            elif rel.endswith("__init__.py"):
                hedef.write_text("", encoding="utf-8")
            elif rel == "core/config.py":
                hedef.write_text("TON_DENGELI = 'dengeli'\n", encoding="utf-8")
            elif rel.endswith(".py"):
                hedef.write_text("# test sürümü\n", encoding="utf-8")
            else:
                hedef.write_text("# eski sürüm\n", encoding="utf-8")
        (depo / ".gitignore").write_text(".venv/\n/releases/\n/current\n", encoding="utf-8")
        shutil.copy2(UPDATE_SH, depo / "deploy" / "update.sh")
        shutil.copy2(REPO / "deploy" / "git-askpass.sh", depo / "deploy" / "git-askpass.sh")
        (depo / "deploy" / "git-askpass.sh").chmod(0o755)
        git("add", "-A", cwd=depo)
        git("commit", "-qm", "ilk", cwd=depo)
        eski = git("rev-parse", "HEAD", cwd=depo)
        self.release_kur(eski, ad="eski")
        self.release_aktif_yap(eski)

        # Yeni sürüm (ikinci commit)
        (depo / "requirements.txt").write_text("bos-paket==1.0\n", encoding="utf-8")
        if saglik_import_hatasi:
            (depo / "telegram" / "__init__.py").write_text("import kesinlikle_yok_modul\n",
                                                          encoding="utf-8")
        git("add", "-A", cwd=depo)
        git("commit", "-qm", "yeni", cwd=depo)
        yeni = git("rev-parse", "HEAD", cwd=depo)
        # Güncelleyici gerçek ağa çıkmaz: sahte git fetch bu işaretten beslenir.
        (self.stub_root / "origin-main").write_text(yeni + "\n", encoding="utf-8")
        self.release_kur(yeni, ad="yeni", deps_kirik=deps_kirik, saglik_bozuk=saglik_bozuk,
                         telegram_kirik=telegram_kirik)
        # Umask 077 olan ortamlarda da servis kullanıcısı okuyabilsin.
        self._erisim_ayarla(self.app)
        return eski, yeni

    def release_kur(self, rev: str, *, ad: str, deps_kirik: bool = False,
                    saglik_bozuk: bool = False, telegram_kirik: bool = False):
        """Aday release'i güncelleyicinin göreceği biçimde (venv dahil) hazırlar."""
        yol = self.app / "releases" / rev
        yol.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "archive", rev, "-o", str(self.tmp / f"{ad}.tar")],
                       cwd=str(self.app), check=True, capture_output=True)
        subprocess.run(["tar", "-xf", str(self.tmp / f"{ad}.tar"), "-C", str(yol)], check=True)
        # venv: gerçek yorumlayıcı + gerçek pip sarmalayıcısı (test kancası).
        # Bağımlılık kurulumu ve pip check ağa çıkmaz; davranış test edilir.
        shutil.rmtree(yol / ".venv", ignore_errors=True)
        subprocess.run(["/usr/bin/python3", "-m", "venv", "--without-pip",
                        str(yol / ".venv")], check=True, capture_output=True)
        # Bağımlılık kurulumu ağa çıkmaz: güncelleyiciye sahte pip verilir.
        sahte_pip = self.stub_root / "pip-sarmalayici.py"
        if not sahte_pip.exists():
            _yaz(sahte_pip, f"""\
#!{sys.executable}
# YALNIZCA TEST: pip çağrılarını ağsız taklit eder.
import os
import sys
args = sys.argv[1:]
if "install" in args and os.path.exists(os.environ.get("STUB_DEPS_KIRIK", "")):
    print("ERROR: No matching distribution found for bos-paket==1.0", file=sys.stderr)
    raise SystemExit(1)
raise SystemExit(0)
""", mod=0o755)
        if deps_kirik:
            (self.stub_root / "deps.kirik").touch()
        if not (yol / "data").exists():
            (yol / "data").symlink_to(self.data)
        # Sağlık senaryoları hazırlığı TAMAMLANMIŞ staging'i taklit eder:
        # güncelleyici yalnız ".stage-hazir" damgalı adayı yeniden kullanır.
        if saglik_bozuk or telegram_kirik:
            (yol / ".stage-hazir").write_text("", encoding="utf-8")
        # telegram.saglik davranışı: gerçek modülün kopyası + test kancası.
        # Kanca main() sarmalar; kontroller aynı gerçek kodla yapılır.
        if saglik_bozuk or telegram_kirik:
            orijinal = (yol / "telegram" / "saglik.py").read_text(encoding="utf-8")
            ek = []
            if saglik_bozuk:
                ek.append("    import os\n"
                          "    os.environ['RLSTG_CHECK_NETWORK'] = '0'\n"
                          "    print('✗ getMe atlandı (test senaryosu)', flush=True)\n"
                          "    print('SONUC: SAGLIK_HATASI', flush=True)\n"
                          "    return 1\n")
            else:
                ek.append("    os.environ['TELEGRAM_BOT_TOKEN'] = 'bad'\n"
                          "    os.environ.pop('RLSTG_CHECK_NETWORK', None)\n"
                          "    return _orijinal_main(argv)\n")
            # Kanca `__main__` bloğundan ÖNCE eklenir (blok gerçek main'i çağırır).
            ayrac = '\nif __name__ == "__main__":\n'
            govde, kuyruk = orijinal.split(ayrac, 1)
            (yol / "telegram" / "saglik.py").write_text(
                govde
                + "\n_orijinal_main = main\n"
                + "def main(argv=None):\n"
                + "".join(ek)
                + ayrac
                + kuyruk,
                encoding="utf-8")
        return yol

    def diag_kayitlari(self) -> list[tuple[str, int]]:
        """Tanı dizini 0700 root'a aittir; içerik root köprüsüyle okunur."""
        betik = ("import os,sys\n"
                 "d=sys.argv[1]\n"
                 "print('\\n'.join(f'{n} {os.stat(os.path.join(d,n)).st_mode & 0o777:o}'\n"
                 "                for n in sorted(os.listdir(d))))\n")
        sonuc = subprocess.run(self._root_komut("python3", "-c", betik, str(self.diag)),
                               capture_output=True, text=True, timeout=60)
        sonuc.check_returncode()
        kayitlar = []
        for satir in sonuc.stdout.splitlines():
            parca = satir.split()
            if len(parca) == 2:
                kayitlar.append((parca[0], int(parca[1], 8)))
        return kayitlar

    def origin_main_ayarla(self, rev: str) -> None:
        """Sahte origin'in main işaretini ayarlar (fetch bunu kullanır)."""
        (self.stub_root / "origin-main").write_text(rev + "\n", encoding="utf-8")

    def release_aktif_yap(self, rev: str):
        current = self.app / "current"
        if current.is_symlink() or current.exists():
            current.unlink()
        current.symlink_to(self.app / "releases" / rev)

    # ---- istek / durum ---------------------------------------------------
    def istek_yaz(self, request_id: str = "a" * 32, chat_id: int = 42) -> Path:
        istek = self.state / "update-request.json"
        istek.write_text(json.dumps({
            "request_id": request_id, "chat_id": chat_id, "requested_by": chat_id,
            "created_at": 1}), encoding="utf-8")
        (self.state / "update-status.json").write_text(json.dumps({
            "request_id": request_id, "chat_id": chat_id, "requested_by": chat_id,
            "status": "queued", "message": "İstek alındı.", "notified": False}),
            encoding="utf-8")
        return istek

    def durum(self) -> dict:
        try:
            return json.loads((self.state / "update-status.json").read_text(encoding="utf-8"))
        except PermissionError:
            return json.loads(subprocess.check_output(
                self._root_komut("cat", str(self.state / "update-status.json")), text=True))
        except (OSError, ValueError):
            return {}

    def ortam(self, **ek) -> dict:
        env = {
            "PATH": f"{self.stubs}:{os.environ.get('PATH', '')}",
            "HOME": str(self.tmp),
            "PYTHONPATH": str(self.stub_root / "sahte_ag"),
            "STUB_ROOT": str(self.stub_root),
            "RLSTG_APP_DIR": str(self.app),
            "RLSTG_UPDATE_STATE_DIR": str(self.state),
            "RLSTG_DATA_DIR": str(self.data),
            "RLSTG_ENV_FILE": str(self.env_file),
            "RLSTG_GITHUB_SECRET_FILE": str(self.token_file),
            "RLSTG_SERVICE": "rlstg-bot.service",
            "RLSTG_SERVICE_USER": self.service_user,
            "RLSTG_SERVICE_GROUP": self.service_group,
            "STUB_SERVICE_USER": self.service_user,
            "RLSTG_BACKUP_RECIPIENT": str(self.cert),
            "RLSTG_BACKUP_DIR": str(self.tmp / "backups"),
            "RLSTG_BACKUP_WORK_DIR": str(self.tmp / "backup-work"),
            "RLSTG_DIAGNOSTIC_DIR": str(self.diag),
            "RLSTG_UPDATE_LOCK_FILE": str(self.stub_root / "update.lock"),
            "RLSTG_CHECKPOINT_WAIT_SECONDS": "5",
            "RLSTG_PIP_CMD": f"{sys.executable} {self.stub_root / 'pip-sarmalayici.py'}",
            "STUB_DEPS_KIRIK": str(self.stub_root / "deps.kirik"),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        env.update({k: str(v) for k, v in ek.items()})
        return env

    def kabuk(self, *komut: str, env: dict | None = None,
              sarmala: bool = False) -> list[str]:
        """Komutu (gerekirse `sudo -n env ...` ile) çalıştırılacak biçimde döndürür.

        sarmala=True: bakım kilidini ÖNCEDEN alan bir dış katmanı taklit eder
        (`exec 9>>kilit; flock 9; exec update.sh`). Gerçek VDS'te güncelleyici
        tek katmandır; bu mod yalnız kilidin miras alındığı durumun çakışmadığını
        kanıtlamak için kullanılır.
        """
        env = env or self.ortam()
        if sarmala:
            kilit = env["RLSTG_UPDATE_LOCK_FILE"]
            ic = (f'exec 9>>"{kilit}" || exit 1; flock -w 60 9 || exit 1; '
                  f'exec {shlex.join(komut)}')
            komut = ("bash", "-c", ic)
        if self.root and os.geteuid() != 0:
            return ["sudo", "-n", "env", *[f"{k}={v}" for k, v in env.items()], *komut]
        return [*komut]

    def _bot_taklidi(self, dur: "threading.Event"):
        """Çalışan botun checkpoint davranışını taklit eder (poll döngüsü gibi)."""
        istek_yolu = Path(self.ortam()["RLSTG_UPDATE_STATE_DIR"]) / "update-checkpoint-request.json"
        cevap_yolu = Path(self.ortam()["RLSTG_UPDATE_STATE_DIR"]) / "update-checkpoint-result.json"
        gorulen = None
        while not dur.is_set():
            # İstek dosyası root tarafından 0640 root:<servis grubu> yazılır.
            # Gerçek bot grup üyeliği sayesinde okur; test süreci okumak için
            # root köprüsünü kullanır (izin modeli üretimdekiyle aynı kalır).
            try:
                veri = json.loads(istek_yolu.read_text(encoding="utf-8"))
            except PermissionError:
                try:
                    veri = json.loads(subprocess.run(
                        self._root_komut("cat", str(istek_yolu)),
                        capture_output=True, text=True, timeout=30).stdout)
                except (OSError, ValueError, subprocess.SubprocessError):
                    time.sleep(0.05)
                    continue
            except (OSError, ValueError):
                time.sleep(0.05)
                continue
            rid = str(veri.get("request_id", ""))
            if rid and rid != gorulen and not cevap_yolu.exists():
                gorulen = rid
                mod = (self.stub_root / "checkpoint.mode")
                mod = mod.read_text().strip() if mod.exists() else "accept"
                if mod == "ignore":
                    continue
                durum = "failed" if mod == "fail" else "succeeded"
                try:
                    cevap_yolu.write_text(json.dumps(
                        {"request_id": rid, "status": durum, "reason": "test"}),
                        encoding="utf-8")
                except OSError:
                    pass
            time.sleep(0.05)

    def calistir(self, *, telegram: bool = True, env: dict | None = None,
                 komut: list[str] | None = None,
                 sarmala: bool = False) -> subprocess.CompletedProcess:
        self.kilit_sifirla()
        env = env or self.ortam()
        komut = komut or ["bash", str(UPDATE_SH)] + (["--telegram"] if telegram else [])
        dur = threading.Event()
        bot = threading.Thread(target=self._bot_taklidi, args=(dur,), daemon=True)
        bot.start()
        try:
            return subprocess.run(self.kabuk(*komut, env=env, sarmala=sarmala), env=env,
                                  cwd=str(self.app), capture_output=True, text=True,
                                  timeout=600)
        finally:
            dur.set()
            bot.join(timeout=5)

    def _erisim_ayarla(self, dizin: Path) -> None:
        """Servis kullanıcısı test dosyalarını okuyabilsin (0755 / 0644).

        Üretimde release ağacı zaten 0755/0644'tür; umask 022 açıksa gerek yoktur.
        Kapalıysa yalnız test ortamı için genişletilir.
        """
        for kok, klasorler, dosyalar in os.walk(dizin):
            try:
                os.chmod(kok, 0o755)
            except OSError:
                pass
            for ad in dosyalar:
                try:
                    yol = Path(kok) / ad
                    if yol.is_symlink():
                        continue
                    mod = yol.stat().st_mode & 0o777
                    os.chmod(yol, mod | 0o004)
                except OSError:
                    pass

    def kilit_sifirla(self):
        """Yeni bir bakım kilidi: önceki testin kilit FD'si sızmasın."""
        yol = Path(self.ortam()["RLSTG_UPDATE_LOCK_FILE"])
        if yol.exists():
            yol.unlink()
        yol.write_text("", encoding="utf-8")
        subprocess.run(self._root_komut("chown", f"root:{self.service_group}", str(yol)), check=True)
        subprocess.run(self._root_komut("chmod", "0660", str(yol)), check=True)

    def kurtarma_calistir(self, env: dict | None = None) -> subprocess.CompletedProcess:
        # Same updater performs journal recovery, just like indtkp.
        return self.calistir(telegram=False, env=env)

    # ---- sorgular --------------------------------------------------------
    def aktif_rev(self) -> str:
        return Path(os.path.realpath(self.app / "current")).name

    def istek_var(self) -> bool:
        return (self.state / "update-request.json").exists()

    def journal_var(self) -> bool:
        return (self.state / "update-transaction.json").exists()


def git_ortami_gerekli() -> bool:
    return shutil.which("git") is not None and hasattr(os, "symlink")


def dosya_modu(yol: Path) -> int:
    return stat.S_IMODE(yol.stat().st_mode)

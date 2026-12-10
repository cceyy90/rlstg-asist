#!/usr/bin/env python3
"""Eski VDS için yedekli geçiş; yalnız operatör açıkça çalıştırır."""
import argparse
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile

CGROUP_ROOT = Path("/sys/fs/cgroup")

UNITS = ("rlstg-bot.service", "rlstg-update.service", "rlstg-update.path",
         "rlstg-recovery.service")


def run(*args, **kwargs):
    kwargs.setdefault("check", True)
    kwargs.setdefault("capture_output", True)
    return subprocess.run(args, text=True, **kwargs)


def verified_copy(source: Path, target: Path):
    """Kaynağı silmeden tam kopyala, dosyaları byte düzeyinde doğrula."""
    import filecmp
    if target.exists():
        raise RuntimeError(f"Hedef zaten var; üzerine yazılmadı: {target}")
    shutil.copytree(source, target, symlinks=True)
    for path in source.rglob("*"):
        other = target / path.relative_to(source)
        if path.is_symlink():
            if not other.is_symlink() or os.readlink(path) != os.readlink(other):
                raise RuntimeError("Symlink kopyası doğrulanamadı")
        elif path.is_file() and not filecmp.cmp(path, other, shallow=False):
            raise RuntimeError("Dosya kopyası doğrulanamadı")


def merge_pending(source: Path, target: Path):
    """İki disk kuyruğunu birleştir; farklı içerikli aynı isimde fail-closed."""
    import filecmp
    target.mkdir(exist_ok=True)
    for path in source.rglob("*"):
        dest = target / path.relative_to(source)
        if path.is_symlink() or dest.is_symlink():
            raise RuntimeError("Pending içinde symlink; otomatik birleştirilmedi")
        if path.is_dir():
            dest.mkdir(exist_ok=True)
        elif dest.exists():
            if not dest.is_file() or not filecmp.cmp(path, dest, shallow=False):
                raise RuntimeError("Pending dosya çakışması; eski servis korunuyor")
        else:
            shutil.copy2(path, dest)
            if not filecmp.cmp(path, dest, shallow=False):
                raise RuntimeError("Pending kopyası doğrulanamadı")


def migrate(source=Path("/home/rlstg/rlstg-asist"), app=Path("/opt/rlstg-asist"),
            lib=Path("/var/lib/rlstg"), etc=Path("/etc")):
    """Sabit eski servis: doğrula -> hazırla -> dondur/yedekle -> geçiş -> doğrula.

    Operatör önce aktif iş, bellek kuyruğu ve ton seçimi bekleyen istekleri
    bitirmiş olmalıdır. Eski ağacı veya yedeği hiçbir koşulda silmez.
    """
    source = source.resolve()
    for name in (".env", "data", "pending"):
        if (source / name).is_symlink():
            raise RuntimeError("Eski veri/ortam symlink; otomatik geçiş yapılmadı")
    unitdir = etc / "systemd/system"
    envfile = etc / "rlstg.env"
    data = lib / "data"
    if not (source / ".env").is_file() or not (app / "deploy/install.sh").is_file():
        raise RuntimeError("Eski .env veya yeni doğrulanmış installer yok")
    cwd = run("systemctl", "show", "rlstg-bot.service", "--property=WorkingDirectory", "--value").stdout.strip()
    if Path(cwd).resolve() != source:
        raise RuntimeError("Servis WorkingDirectory eski kurulumla eşleşmiyor")
    run("systemctl", "is-active", "--quiet", "rlstg-bot.service")
    if run("systemctl", "show", "rlstg-bot.service", "--property=DropInPaths", "--value").stdout.strip():
        raise RuntimeError("Eski serviste özel drop-in var; otomatik geçiş yapılmadı")
    if (envfile.exists() or envfile.is_symlink() or data.is_symlink()
            or data.exists() and any(data.iterdir())
            or (app / "current").exists() or (app / "current").is_symlink()):
        raise RuntimeError("Yeni yerleşimde mevcut veri/ortam/current var; üzerine yazılmadı")
    backup_root = lib / "migration-backups"
    backup_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(backup_root, 0o700)
    backup = Path(tempfile.mkdtemp(prefix="legacy-", dir=backup_root))
    os.chmod(backup, 0o700)
    saved = backup / "units"
    saved.mkdir()
    for unit in UNITS:
        path = unitdir / unit
        if path.exists() or path.is_symlink():
            if path.is_symlink():
                (saved / unit).symlink_to(os.readlink(path))
            else:
                shutil.copy2(path, saved / unit)
    enabled = run("systemctl", "is-enabled", "rlstg-bot.service", check=False).stdout.strip()
    frozen = stopped = switched = False
    try:
        shutil.copy2(source / ".env", envfile)
        os.chmod(envfile, 0o640)
        env = dict(os.environ, RLSTG_INSTALL_PREPARE="1")
        run("bash", str(app / "deploy/install.sh"), env=env, capture_output=False)
        run("systemctl", "freeze", "rlstg-bot.service")
        frozen = True
        cgroup = run("systemctl", "show", "rlstg-bot.service", "--property=ControlGroup", "--value").stdout.strip()
        group = CGROUP_ROOT / cgroup.lstrip("/")
        tasks = set()
        for procs in group.rglob("cgroup.procs"):
            tasks.update(procs.read_text().split())
        if not cgroup.startswith("/") or not tasks or len(tasks) != 1:
            raise RuntimeError("Eski servis boşta değil veya cgroup doğrulanamadı; geçiş iptal")
        # Donmuş servis yedek alınırken yeni iş başlatamaz/dosyaları değiştiremez.
        verified_copy(source, backup / "source")
        run("systemctl", "stop", "rlstg-bot.service")
        stopped = True
        frozen = False
        # Tüm çalışma/kuyruk dosyalarının ayrıca byte doğrulamalı kopyası korunur.
        # Tam çalışma ağacı root-only yedekte tutulur; ikinci açık sır kopyası yok.
        (lib / "legacy-work").symlink_to(backup / "source", target_is_directory=True)
        if (data / "pending").is_dir() and not any((data / "pending").iterdir()):
            (data / "pending").rmdir()
        if data.exists():
            if any(data.iterdir()):
                raise RuntimeError("Hedef data hazırlık sırasında değişti")
            data.rmdir()
        if (backup / "source/data").is_dir():
            verified_copy(backup / "source/data", data)
        else:
            data.mkdir()
        if (backup / "source/pending").is_dir():
            # Çakışma varsa üzerine yazmak yerine fail-closed ve eski servise dönüş.
            merge_pending(backup / "source/pending", data / "pending")
        shutil.chown(data, user="rlstg", group="rlstg")
        for path in data.rglob("*"):
            if not path.is_symlink():
                shutil.chown(path, user="rlstg", group="rlstg")
        switched = True
        run("bash", str(app / "deploy/install.sh"), env=dict(os.environ, RLSTG_INSTALL_PREPARE="0"), capture_output=False)
        run("systemctl", "is-active", "--quiet", "rlstg-bot.service")
        return backup
    except BaseException:
        if switched:
            run("systemctl", "stop", "rlstg-update.path", "rlstg-bot.service", check=False)
            for unit in UNITS:
                dest = unitdir / unit
                if dest.exists() or dest.is_symlink():
                    dest.unlink()
                old = saved / unit
                if old.is_symlink():
                    dest.symlink_to(os.readlink(old))
                elif old.exists():
                    shutil.copy2(old, dest)
            run("systemctl", "daemon-reload")
            if enabled == "enabled":
                run("systemctl", "enable", "rlstg-bot.service")
        if frozen:
            run("systemctl", "thaw", "rlstg-bot.service", check=False)
        if stopped or switched:
            run("systemctl", "start", "rlstg-bot.service")
            run("systemctl", "is-active", "--quiet", "rlstg-bot.service")
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-idle", action="store_true", required=True,
                        help="Aktif iş, bellek kuyruğu ve ton seçimi bekleyen istek yok")
    parser.parse_args()
    if os.geteuid() != 0:
        parser.error("root gerekli")
    def interrupted(signum, frame):
        raise KeyboardInterrupt("Geçiş kesildi; eski servis geri yükleniyor")
    signal.signal(signal.SIGTERM, interrupted)
    print(f"Geçiş doğrulandı. Eski kurulum silinmedi. Yedek: {migrate()}")


if __name__ == "__main__":
    main()

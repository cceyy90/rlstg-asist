#!/usr/bin/env python3
"""Root journal/lease ile botun atomik yazdığı dosyaların dizinlerini ayırır."""
import os
from pathlib import Path
import grp
import sys


def configure(state: Path, group: str):
    gid = grp.getgrnam(group).gr_gid
    for path, mode in ((state, 0o750), (state / "bot", 0o770)):
        if path.is_symlink() or path.exists() and not path.is_dir():
            raise ValueError(f"Güvensiz durum dizini: {path}")
        path.mkdir(parents=True, exist_ok=True)
        os.chown(path, 0, gid)
        os.chmod(path, mode)


if __name__ == "__main__":
    configure(Path(sys.argv[1]), sys.argv[2])

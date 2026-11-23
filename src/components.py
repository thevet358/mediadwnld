"""Внешние компоненты: yt-dlp.exe, ffmpeg и Deno.

Они лежат в папке bin рядом с программой. Сборка на GitHub кладёт их туда
сразу, а если их нет (или нужно переустановить), программа скачивает их сама.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Optional

from core import Paths

IS_WINDOWS = sys.platform == "win32"
EXE = ".exe" if IS_WINDOWS else ""

COMPONENTS = {
    "yt-dlp": {
        "title": "yt-dlp (скачивание)",
        "url": "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe",
        "files": ["yt-dlp.exe"],
        "zip": False,
    },
    "ffmpeg": {
        "title": "ffmpeg (склейка и конвертация)",
        "url": "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/"
               "ffmpeg-master-latest-win64-gpl-shared.zip",
        "files": ["ffmpeg.exe", "ffprobe.exe"],
        "zip": True,
    },
    "deno": {
        "title": "Deno (нужен для YouTube)",
        "url": "https://github.com/denoland/deno/releases/latest/download/"
               "deno-x86_64-pc-windows-msvc.zip",
        "files": ["deno.exe"],
        "zip": True,
    },
}


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    """Папка для настроек. Рядом с программой, чтобы её можно было носить с собой."""
    d = app_dir() / "data"
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / ".write_test"
        probe.write_text("ok")
        probe.unlink()
        return d
    except OSError:
        fallback = Path(os.environ.get("APPDATA", Path.home())) / "MediaDownloader"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def bin_dir() -> Path:
    return app_dir() / "bin"


def _find(name: str) -> Optional[str]:
    local = bin_dir() / f"{name}{EXE}"
    if local.exists():
        return str(local)
    return shutil.which(name)   # для запуска из исходников не на Windows


def resolve_paths() -> Optional[Paths]:
    ytdlp = _find("yt-dlp")
    if not ytdlp:
        return None
    ffmpeg = _find("ffmpeg")
    return Paths(
        ytdlp=ytdlp,
        ffmpeg_dir=str(Path(ffmpeg).parent) if ffmpeg else None,
        deno=_find("deno"),
    )


def missing() -> list[str]:
    result = []
    for name in ("yt-dlp", "ffmpeg", "deno"):
        if not _find(name):
            result.append(name)
    return result


def install(name: str, progress: Callable[[int, int], None],
            cancelled: Callable[[], bool]) -> None:
    """Скачивает компонент в bin. Бросает исключение при ошибке."""
    info = COMPONENTS[name]
    target = bin_dir()
    target.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(info["url"], headers={"User-Agent": "MediaDownloader"})
    with tempfile.TemporaryDirectory() as tmp:
        tmp_file = Path(tmp) / "download"
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp_file, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                if cancelled():
                    raise RuntimeError("Отменено")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                progress(done, total)

        if not info["zip"]:
            shutil.move(str(tmp_file), target / info["files"][0])
            return

        with zipfile.ZipFile(tmp_file) as z:
            for member in z.infolist():
                if member.is_dir():
                    continue
                base = Path(member.filename).name
                # ffmpeg: берём exe и dll из папки bin архива, ffplay не нужен
                in_bin = "/bin/" in member.filename or "/" not in member.filename
                wanted = base in info["files"] or (name == "ffmpeg" and in_bin and base.endswith(".dll"))
                if not wanted:
                    continue
                with z.open(member) as src, open(target / base, "wb") as dst:
                    shutil.copyfileobj(src, dst)

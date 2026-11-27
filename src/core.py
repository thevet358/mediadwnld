"""Логика без интерфейса: собирает аргументы для yt-dlp и разбирает его ответы.

Здесь нет Qt, поэтому этот файл легко проверять отдельно.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, asdict
from typing import Optional

# ---------------------------------------------------------------- справочники

VIDEO_CODECS = [
    ("any", "Любой (лучшее качество)"),
    ("h264", "H.264 (играет везде, обычно до 1080p)"),
    ("vp9", "VP9"),
    ("av1", "AV1 (меньше размер, нужен свежий плеер)"),
]
# Фильтр yt-dlp: какие видеопотоки подходят под выбранный кодек
CODEC_FILTER = {
    "h264": "[vcodec~='^(avc1|h264)']",
    "vp9": "[vcodec~='^vp0?9']",
    "av1": "[vcodec^=av01]",
}
CODEC_SORT = {"h264": "vcodec:h264", "vp9": "vcodec:vp9", "av1": "vcodec:av01"}

CONTAINERS = [("mp4", "MP4"), ("mkv", "MKV")]

AUDIO_FORMATS = [
    ("mp3", "MP3"),
    ("m4a", "M4A (AAC)"),
    ("opus", "Opus"),
    ("flac", "FLAC (без потерь)"),
    ("wav", "WAV (без сжатия)"),
    ("original", "Оригинал (без перекодирования)"),
]
LOSSY_AUDIO = {"mp3", "m4a", "opus"}
BITRATES = [64, 96, 128, 160, 192, 256, 320]
# Если исходный звук уже в этом кодеке, yt-dlp копирует его как есть и
# игнорирует битрейт. Чтобы выбранный битрейт применился, берём другой исходник.
SAME_CODEC_PREFIX = {"m4a": "mp4a", "opus": "opus", "mp3": "mp3"}

STANDARD_HEIGHTS = [4320, 2160, 1440, 1080, 720, 480, 360, 240, 144]

COOKIE_MODES = [
    ("none", "Без входа в аккаунт"),
    ("firefox", "Взять из Firefox"),
    ("chrome", "Взять из Chrome"),
    ("edge", "Взять из Edge"),
    ("file", "Файл cookies.txt"),
]

PROGRESS_MARK = "@@P|"
PROGRESS_TEMPLATE = (
    "download:" + PROGRESS_MARK +
    "%(progress.status)s|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
    "%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s"
)

STAGES = {
    "[Merger]": "Склеиваю видео и звук",
    "[ExtractAudio]": "Конвертирую аудио",
    "[SponsorBlock]": "Ищу рекламные вставки",
    "[ModifyChapters]": "Вырезаю рекламу",
    "[EmbedThumbnail]": "Встраиваю обложку",
    "[ThumbnailsConvertor]": "Готовлю обложку",
    "[Metadata]": "Записываю название и автора",
    "[FixupM3u8]": "Исправляю контейнер",
    "[VideoRemuxer]": "Меняю контейнер",
}


# ---------------------------------------------------------------- данные

@dataclass
class Paths:
    ytdlp: str
    ffmpeg_dir: Optional[str] = None
    deno: Optional[str] = None


@dataclass
class JobOptions:
    url: str = ""
    mode: str = "video"              # video | audio
    height: Optional[int] = 1080     # None = максимум
    vcodec: str = "any"
    container: str = "mp4"
    audio_format: str = "mp3"
    audio_bitrate: Optional[int] = 192   # None = как в исходнике
    playlist: bool = False
    is_playlist: bool = False        # заполняется после анализа
    skip_downloaded: bool = True
    embed: bool = True
    sponsorblock: bool = False
    clip: bool = False                   # скачать только фрагмент
    clip_start: Optional[float] = None   # секунды, None = с начала
    clip_end: Optional[float] = None     # секунды, None = до конца
    clip_precise: bool = False           # точная обрезка (перекодирование)
    cookies_mode: str = "none"
    cookies_file: str = ""
    output_dir: str = ""
    title: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class HeightOption:
    height: int
    fps: Optional[float] = None
    codecs: list = field(default_factory=list)
    size: Optional[int] = None       # байты, вместе со звуком


@dataclass
class Analysis:
    title: str = ""
    uploader: str = ""
    duration: Optional[float] = None
    extractor: str = ""
    is_playlist: bool = False
    count: int = 0
    heights: list = field(default_factory=list)   # [HeightOption]
    audio_codec: str = ""
    audio_abr: Optional[float] = None
    audio_size: Optional[int] = None


# ---------------------------------------------------------------- аргументы

def common_args(paths: Paths, opts: JobOptions) -> list[str]:
    args = ["--newline", "--color", "never", "--no-mtime", "--ignore-config"]
    if paths.ffmpeg_dir:
        args += ["--ffmpeg-location", paths.ffmpeg_dir]
    if paths.deno:
        args += ["--js-runtimes", f"deno:{paths.deno}"]
    if opts.cookies_mode == "file" and opts.cookies_file:
        args += ["--cookies", opts.cookies_file]
    elif opts.cookies_mode in ("firefox", "chrome", "edge"):
        args += ["--cookies-from-browser", opts.cookies_mode]
    return args


def analyze_args(paths: Paths, opts: JobOptions) -> list[str]:
    args = common_args(paths, opts)
    args += ["-J", "--flat-playlist", "--no-warnings"]
    args.append("--yes-playlist" if opts.playlist else "--no-playlist")
    args += ["--", opts.url]
    return args


def video_format(opts: JobOptions) -> tuple[str, str]:
    """Возвращает (строка -f, строка -S)."""
    flt = CODEC_FILTER.get(opts.vcodec, "")
    if flt:
        fmt = f"bv*{flt}+ba/b{flt}/bv*+ba/b"
    else:
        fmt = "bv*+ba/b"
    sort = []
    if opts.height:
        sort.append(f"res:{opts.height}")
    if opts.vcodec in CODEC_SORT:
        sort.append(CODEC_SORT[opts.vcodec])
    if opts.container == "mp4":
        sort.append("acodec:aac")   # AAC в MP4 совместимее, чем Opus
    return fmt, ",".join(sort)


def audio_format_selector(opts: JobOptions) -> str:
    prefix = SAME_CODEC_PREFIX.get(opts.audio_format)
    if opts.audio_format in LOSSY_AUDIO and opts.audio_bitrate and prefix:
        return f"ba[acodec!^={prefix}]/ba/b"
    return "ba/b"


def output_template(opts: JobOptions) -> str:
    # у фрагмента в имени файла будет время: "Название [id] 00-10-00 - 00-25-30.mp3"
    clip = " %(section_start>%H-%M-%S|00-00-00)s - %(section_end>%H-%M-%S|конец)s" if opts.clip else ""
    if opts.playlist and opts.is_playlist:
        return ("%(playlist_title|Плейлист).80B/%(playlist_index)03d - %(title).120B [%(id)s]"
                + clip + ".%(ext)s")
    return "%(title).150B [%(id)s]" + clip + ".%(ext)s"


def parse_time(text: str) -> Optional[float]:
    """'90', '1:30', '1:02:03', '1:30.5' -> секунды. Пусто -> None. Ошибка -> ValueError."""
    t = (text or "").strip().replace(",", ".")
    if not t:
        return None
    parts = t.split(":")
    if len(parts) > 3 or any(p.strip() == "" for p in parts):
        raise ValueError(text)
    nums = [float(p) for p in parts]          # бросит ValueError на буквах
    if any(n < 0 for n in nums) or any(n >= 60 for n in nums[1:]):
        raise ValueError(text)
    sec = 0.0
    for n in nums:
        sec = sec * 60 + n
    return sec


def section_arg(opts: JobOptions) -> str:
    def num(x: float) -> str:
        return f"{x:g}"
    start = num(opts.clip_start) if opts.clip_start else "0"
    end = num(opts.clip_end) if opts.clip_end is not None else "inf"
    return f"*{start}-{end}"


def download_args(paths: Paths, opts: JobOptions, archive_dir: str) -> list[str]:
    args = common_args(paths, opts)
    args += [
        "--progress-template", PROGRESS_TEMPLATE,
        "--concurrent-fragments", "4",
        "--trim-filenames", "180",
        "-P", opts.output_dir,
        "-o", output_template(opts),
    ]
    args.append("--yes-playlist" if opts.playlist else "--no-playlist")
    if opts.playlist and opts.skip_downloaded:
        name = "archive_audio.txt" if opts.mode == "audio" else "archive_video.txt"
        args += ["--download-archive", os.path.join(archive_dir, name)]

    if opts.mode == "audio":
        args += ["-f", audio_format_selector(opts), "-x"]
        if opts.audio_format != "original":
            args += ["--audio-format", opts.audio_format]
        if opts.audio_format in LOSSY_AUDIO and opts.audio_bitrate:
            args += ["--audio-quality", f"{opts.audio_bitrate}K"]
        can_embed_cover = opts.audio_format != "wav"
    else:
        fmt, sort = video_format(opts)
        args += ["-f", fmt]
        if sort:
            args += ["-S", sort]
        # merge: когда видео и звук отдельно; remux: когда сайт отдаёт один готовый файл
        args += ["--merge-output-format", opts.container, "--remux-video", opts.container]
        can_embed_cover = True

    if opts.embed:
        args += ["--embed-metadata"]
        if can_embed_cover:
            args += ["--embed-thumbnail", "--convert-thumbnails", "jpg"]
    if opts.sponsorblock:
        args += ["--sponsorblock-remove", "sponsor,selfpromo,interaction"]
    if opts.clip:
        args += ["--download-sections", section_arg(opts)]
        if opts.clip_precise:
            args += ["--force-keyframes-at-cuts"]
    args += ["--", opts.url]
    return args


def describe(opts: JobOptions) -> str:
    text = _describe_format(opts)
    if opts.clip:
        a = human_time(opts.clip_start or 0)
        b = human_time(opts.clip_end) if opts.clip_end is not None else "конец"
        text += f", фрагмент {a}-{b}"
    return text


def _describe_format(opts: JobOptions) -> str:
    if opts.mode == "audio":
        name = dict(AUDIO_FORMATS)[opts.audio_format].split(" (")[0]
        if opts.audio_format in LOSSY_AUDIO:
            br = f"{opts.audio_bitrate} kbps" if opts.audio_bitrate else "битрейт как в исходнике"
            return f"Аудио {name}, {br}"
        return f"Аудио {name}"
    h = f"{opts.height}p" if opts.height else "максимум"
    codec = dict(VIDEO_CODECS)[opts.vcodec].split(" (")[0]
    return f"Видео {h}, {codec}, {opts.container.upper()}"


# ---------------------------------------------------------------- разбор вывода

def _num(s: str) -> Optional[float]:
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


@dataclass
class Progress:
    status: str
    downloaded: Optional[float]
    total: Optional[float]
    speed: Optional[float]
    eta: Optional[float]

    @property
    def percent(self) -> Optional[float]:
        if self.downloaded is not None and self.total:
            return max(0.0, min(100.0, self.downloaded * 100.0 / self.total))
        return None


def parse_progress(line: str) -> Optional[Progress]:
    if not line.startswith(PROGRESS_MARK):
        return None
    parts = line[len(PROGRESS_MARK):].split("|")
    if len(parts) < 6:
        return None
    status, done, total, estimate, speed, eta = parts[:6]
    return Progress(status, _num(done), _num(total) or _num(estimate), _num(speed), _num(eta))


_ITEM_RE = re.compile(r"Downloading (?:item|video) (\d+) of (\d+)")


def parse_item(line: str) -> Optional[tuple[int, int]]:
    m = _ITEM_RE.search(line)
    return (int(m.group(1)), int(m.group(2))) if m else None


_FFMPEG_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")


def parse_ffmpeg_time(line: str) -> Optional[float]:
    """Строка прогресса ffmpeg ('frame=... time=00:01:05.20 ...') -> секунды."""
    if not (line.startswith("frame=") or line.startswith("size=")):
        return None
    m = _FFMPEG_TIME_RE.search(line)
    if not m:
        return None
    h, mnt, sec = m.groups()
    return int(h) * 3600 + int(mnt) * 60 + float(sec)


def parse_stage(line: str) -> Optional[str]:
    for key, text in STAGES.items():
        if line.startswith(key):
            return text
    return None


def codec_name(vcodec: str) -> str:
    v = (vcodec or "").lower()
    if v.startswith(("avc1", "h264")):
        return "H.264"
    if v.startswith(("vp09", "vp9")):
        return "VP9"
    if v.startswith("av01"):
        return "AV1"
    if v.startswith(("hev1", "hvc1", "h265")):
        return "H.265"
    return v.split(".")[0].upper() if v else ""


def _fmt_size(f: dict, duration: Optional[float]) -> Optional[int]:
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get("tbr") and duration:
        size = f["tbr"] * 1000 / 8 * duration
    return int(size) if size else None


def parse_analysis(data: dict) -> Analysis:
    a = Analysis(
        title=data.get("title") or data.get("id") or "",
        uploader=data.get("uploader") or data.get("channel") or "",
        duration=data.get("duration"),
        extractor=data.get("extractor_key") or data.get("extractor") or "",
    )
    if data.get("_type") == "playlist" or "entries" in data:
        a.is_playlist = True
        entries = data.get("entries") or []
        a.count = data.get("playlist_count") or len(entries)
        return a

    formats = data.get("formats") or []
    audio_only = [f for f in formats
                  if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    best_audio = max(audio_only, key=lambda f: f.get("abr") or f.get("tbr") or 0, default=None)
    if best_audio:
        a.audio_codec = (best_audio.get("acodec") or "").split(".")[0]
        a.audio_abr = best_audio.get("abr") or best_audio.get("tbr")
        a.audio_size = _fmt_size(best_audio, a.duration)

    by_height: dict[int, HeightOption] = {}
    best_tbr: dict[int, float] = {}
    for f in formats:
        if f.get("vcodec") in (None, "none") or not f.get("height"):
            continue
        h = int(f["height"])
        opt = by_height.setdefault(h, HeightOption(height=h))
        if f.get("fps") and (opt.fps or 0) < f["fps"]:
            opt.fps = f["fps"]
        c = codec_name(f.get("vcodec"))
        if c and c not in opt.codecs:
            opt.codecs.append(c)
        tbr = f.get("tbr") or 0
        if tbr >= best_tbr.get(h, -1):
            best_tbr[h] = tbr
            size = _fmt_size(f, a.duration)
            if size and f.get("acodec") in (None, "none") and a.audio_size:
                size += a.audio_size
            opt.size = size
    a.heights = sorted(by_height.values(), key=lambda o: o.height, reverse=True)
    return a


def human_size(n: Optional[float]) -> str:
    if not n:
        return ""
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return f"{n:.0f} {unit}" if unit in ("Б", "КБ", "МБ") else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def human_time(sec: Optional[float]) -> str:
    if sec is None:
        return ""
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def audio_size_estimate(kbps: int, duration: Optional[float]) -> Optional[int]:
    """Размер аудиофайла: килобиты в секунду × секунды / 8 = килобайты."""
    if not duration:
        return None
    return int(kbps * 1000 / 8 * duration)

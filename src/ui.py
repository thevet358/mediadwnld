"""Окно программы."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QProcess, QProcessEnvironment, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog,
    QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow,
    QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QRadioButton,
    QSplitter, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

import components
from core import (
    parse_time, parse_ffmpeg_time,
    AUDIO_FORMATS, BITRATES, CONTAINERS, COOKIE_MODES, LOSSY_AUDIO, STANDARD_HEIGHTS,
    VIDEO_CODECS, Analysis, JobOptions, analyze_args, audio_size_estimate, describe,
    download_args, human_size, human_time, parse_analysis, parse_item, parse_progress,
    parse_stage,
)

APP_NAME = "Media Downloader"
SETTINGS_KEYS = ["mode", "height", "vcodec", "container", "audio_format", "audio_bitrate",
                 "playlist", "skip_downloaded", "embed", "sponsorblock", "clip_precise", "cookies_mode",
                 "cookies_file", "output_dir"]


def process_env() -> QProcessEnvironment:
    env = QProcessEnvironment.systemEnvironment()
    env.insert("PYTHONIOENCODING", "utf-8")
    env.insert("PYTHONUTF8", "1")
    return env


def open_path(path: str) -> None:
    if not path or not os.path.exists(path):
        return
    if sys.platform == "win32":
        os.startfile(path)  # noqa
    else:
        subprocess.Popen(["xdg-open", path])


def friendly_error(text: str) -> str:
    t = text.lower()
    rules = [
        (("could not copy chrome cookie", "failed to decrypt with dpapi", "cookie database"),
         "Не удалось взять cookies из браузера. Закрой браузер полностью или используй Firefox / файл cookies.txt."),
        (("sign in to confirm", "login required", "log in", "requires authentication",
          "rate-limit reached", "use --cookies"),
         "Сайт требует вход в аккаунт. Выбери cookies из браузера или файл cookies.txt."),
        (("unsupported url",), "Эта ссылка не поддерживается."),
        (("private video", "this video is private"), "Видео приватное."),
        (("requested format is not available",),
         "Такого качества нет. Нажми «Анализ» и выбери из списка."),
        (("http error 404",), "Не найдено (ошибка 404). Проверь ссылку."),
        (("http error 403",), "Сайт не отдал файл (ошибка 403). Попробуй «Компоненты → Обновить yt-dlp»."),
        (("no space left", "errno 28"), "Закончилось место на диске."),
        (("unable to download", "getaddrinfo", "timed out", "connection"),
         "Проблема с интернетом или сайт не отвечает."),
    ]
    for keys, msg in rules:
        if any(k in t for k in keys):
            return msg
    return text.replace("ERROR:", "").strip()[:200] or "Неизвестная ошибка, подробности в журнале."


# ---------------------------------------------------------------- компоненты

class InstallThread(QThread):
    progress = Signal(str, int, int)
    finished_ok = Signal(bool, str)

    def __init__(self, names: list[str]):
        super().__init__()
        self.names = names
        self.cancel = False

    def run(self):
        try:
            for name in self.names:
                components.install(name, lambda d, t, n=name: self.progress.emit(n, d, t),
                                   lambda: self.cancel)
            self.finished_ok.emit(True, "")
        except Exception as e:  # noqa
            self.finished_ok.emit(False, str(e))


class InstallDialog(QDialog):
    def __init__(self, parent, names: list[str]):
        super().__init__(parent)
        self.setWindowTitle("Установка компонентов")
        self.setMinimumWidth(460)
        self.ok = False
        lay = QVBoxLayout(self)
        titles = ", ".join(components.COMPONENTS[n]["title"] for n in names)
        lay.addWidget(QLabel(f"Скачиваю: {titles}"))
        self.label = QLabel("Подключаюсь...")
        self.bar = QProgressBar()
        lay.addWidget(self.label)
        lay.addWidget(self.bar)
        btn = QPushButton("Отмена")
        btn.clicked.connect(self._cancel)
        lay.addWidget(btn, alignment=Qt.AlignRight)
        self.thread = InstallThread(names)
        self.thread.progress.connect(self._progress)
        self.thread.finished_ok.connect(self._done)
        self.thread.start()

    def _progress(self, name, done, total):
        title = components.COMPONENTS[name]["title"]
        if total:
            self.bar.setRange(0, 100)
            self.bar.setValue(int(done * 100 / total))
            self.label.setText(f"{title}: {human_size(done)} из {human_size(total)}")
        else:
            self.bar.setRange(0, 0)
            self.label.setText(f"{title}: {human_size(done)}")

    def _cancel(self):
        self.thread.cancel = True

    def _done(self, ok, err):
        self.ok = ok
        if not ok:
            QMessageBox.warning(self, "Ошибка", f"Не удалось скачать компоненты:\n{err}")
        self.accept() if ok else self.reject()


# ---------------------------------------------------------------- очередь

@dataclass
class Job:
    opts: JobOptions
    state: str = "queued"       # queued | running | done | error | stopped
    last_error: str = ""
    item: str = ""
    part: int = 0
    stop_requested: bool = False
    clip_len: Optional[float] = None    # длина фрагмента в секундах, если известна
    bar: Optional[QProgressBar] = field(default=None, repr=False)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(980, 760)
        self.settings_path = components.data_dir() / "settings.json"
        self.settings = self._load_settings()
        self.analysis: Optional[Analysis] = None
        self.analysis_url = ""
        self.analyzer: Optional[QProcess] = None
        self.proc: Optional[QProcess] = None
        self.jobs: list[Job] = []
        self.current: Optional[Job] = None
        self._buf = ""
        self._build_ui()
        self._apply_settings()
        self._fill_video_quality()
        self._fill_bitrates()
        QTimer.singleShot(300, self._check_components)

    # ------------------------------------------------------------ интерфейс

    def _build_ui(self):
        root = QWidget()
        main = QVBoxLayout(root)

        # Ссылки
        url_box = QGroupBox("1. Ссылки (можно несколько, каждая с новой строки)")
        ul = QGridLayout(url_box)
        self.urls = QPlainTextEdit()
        self.urls.setPlaceholderText("https://www.youtube.com/watch?v=...\nhttps://vk.com/video...")
        self.urls.setFixedHeight(64)
        self.urls.textChanged.connect(self._urls_changed)
        btn_paste = QPushButton("Вставить")
        btn_paste.clicked.connect(self._paste)
        self.btn_analyze = QPushButton("Анализ")
        self.btn_analyze.setToolTip("Показывает, какое качество реально доступно для первой ссылки")
        self.btn_analyze.clicked.connect(self._analyze)
        ul.addWidget(self.urls, 0, 0, 2, 1)
        ul.addWidget(btn_paste, 0, 1)
        ul.addWidget(self.btn_analyze, 1, 1)
        self.info = QLabel()
        self.info.setWordWrap(True)
        self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        ul.addWidget(self.info, 2, 0, 1, 2)
        main.addWidget(url_box)

        # Что качать
        fmt_box = QGroupBox("2. Что скачивать")
        fl = QGridLayout(fmt_box)
        self.rb_video = QRadioButton("Видео")
        self.rb_audio = QRadioButton("Только аудио")
        grp = QButtonGroup(self)
        grp.addButton(self.rb_video)
        grp.addButton(self.rb_audio)
        self.rb_video.toggled.connect(self._mode_changed)
        mode_row = QHBoxLayout()
        mode_row.addWidget(self.rb_video)
        mode_row.addWidget(self.rb_audio)
        mode_row.addStretch()
        fl.addLayout(mode_row, 0, 0, 1, 2)

        self.video_box = QGroupBox("Видео")
        vl = QGridLayout(self.video_box)
        self.cb_height = QComboBox()
        self.cb_vcodec = QComboBox()
        for key, title in VIDEO_CODECS:
            self.cb_vcodec.addItem(title, key)
        self.cb_container = QComboBox()
        for key, title in CONTAINERS:
            self.cb_container.addItem(title, key)
        vl.addWidget(QLabel("Качество:"), 0, 0)
        vl.addWidget(self.cb_height, 0, 1)
        vl.addWidget(QLabel("Кодек:"), 1, 0)
        vl.addWidget(self.cb_vcodec, 1, 1)
        vl.addWidget(QLabel("Формат файла:"), 2, 0)
        vl.addWidget(self.cb_container, 2, 1)
        vhint = QLabel("4K и выше YouTube отдаёт только в VP9/AV1. Если файл не открывается "
                       "на телефоне или ТВ, выбери кодек H.264 (обычно до 1080p).")
        vhint.setWordWrap(True)
        vhint.setStyleSheet("color: gray;")
        vl.addWidget(vhint, 3, 0, 1, 2)
        vl.setColumnStretch(1, 1)

        self.audio_box = QGroupBox("Аудио")
        al = QGridLayout(self.audio_box)
        self.cb_afmt = QComboBox()
        for key, title in AUDIO_FORMATS:
            self.cb_afmt.addItem(title, key)
        self.cb_afmt.currentIndexChanged.connect(self._afmt_changed)
        self.cb_bitrate = QComboBox()
        al.addWidget(QLabel("Формат:"), 0, 0)
        al.addWidget(self.cb_afmt, 0, 1)
        al.addWidget(QLabel("Битрейт:"), 1, 0)
        al.addWidget(self.cb_bitrate, 1, 1)
        self.ahint = QLabel()
        self.ahint.setWordWrap(True)
        self.ahint.setStyleSheet("color: gray;")
        al.addWidget(self.ahint, 2, 0, 1, 2)
        al.setColumnStretch(1, 1)

        fl.addWidget(self.video_box, 1, 0)
        fl.addWidget(self.audio_box, 1, 1)
        main.addWidget(fmt_box)

        # Опции
        opt_box = QGroupBox("3. Настройки")
        ol = QGridLayout(opt_box)
        self.ch_playlist = QCheckBox("Скачать весь плейлист / канал")
        self.ch_playlist.toggled.connect(self._playlist_toggled)
        self.ch_skip = QCheckBox("В плейлисте пропускать уже скачанное")
        self.ch_embed = QCheckBox("Встроить обложку и название в файл")
        self.ch_sponsor = QCheckBox("Вырезать рекламные вставки (SponsorBlock, только YouTube)")
        ol.addWidget(self.ch_playlist, 0, 0)
        ol.addWidget(self.ch_skip, 0, 1)
        ol.addWidget(self.ch_embed, 1, 0)
        ol.addWidget(self.ch_sponsor, 1, 1)

        # Фрагмент по времени
        self.ch_clip = QCheckBox("Только фрагмент:")
        self.ch_clip.setToolTip("Скачать не всё видео, а кусок с одного времени до другого")
        self.ch_clip.toggled.connect(self._clip_changed)
        self.ed_clip_start = QLineEdit()
        self.ed_clip_start.setPlaceholderText("начало")
        self.ed_clip_end = QLineEdit()
        self.ed_clip_end.setPlaceholderText("конец")
        for ed in (self.ed_clip_start, self.ed_clip_end):
            ed.setMaximumWidth(90)
            ed.setToolTip("Формат: 90 (секунды), 1:30 (минуты:секунды) или 1:02:03 (часы:минуты:секунды). "
                          "Пустое поле: с самого начала / до самого конца.")
            ed.textChanged.connect(self._clip_changed)
        self.ch_precise = QCheckBox("Точная обрезка")
        self.ch_precise.setToolTip(
            "Без галочки: быстро, но начало может сдвинуться на несколько секунд "
            "к ближайшему ключевому кадру.\nС галочкой: точно до секунды, но видео "
            "перекодируется, это заметно дольше.")
        self.lb_clip = QLabel()
        self.lb_clip.setStyleSheet("color: gray;")
        clip_row = QHBoxLayout()
        clip_row.addWidget(self.ch_clip)
        clip_row.addWidget(QLabel("с"))
        clip_row.addWidget(self.ed_clip_start)
        clip_row.addWidget(QLabel("до"))
        clip_row.addWidget(self.ed_clip_end)
        clip_row.addWidget(self.ch_precise)
        clip_row.addWidget(self.lb_clip, 1)
        ol.addLayout(clip_row, 2, 0, 1, 2)

        self.cb_cookies = QComboBox()
        for key, title in COOKIE_MODES:
            self.cb_cookies.addItem(title, key)
        self.cb_cookies.setToolTip("Нужно для Instagram и закрытого контента. "
                                   "Самый надёжный вариант: файл cookies.txt или Firefox.")
        self.cb_cookies.currentIndexChanged.connect(self._cookies_changed)
        self.ed_cookies = QLineEdit()
        self.ed_cookies.setPlaceholderText("Путь к cookies.txt")
        self.btn_cookies = QPushButton("Файл...")
        self.btn_cookies.clicked.connect(self._pick_cookies)
        crow = QHBoxLayout()
        crow.addWidget(QLabel("Вход в аккаунт:"))
        crow.addWidget(self.cb_cookies)
        crow.addWidget(self.ed_cookies, 1)
        crow.addWidget(self.btn_cookies)
        ol.addLayout(crow, 3, 0, 1, 2)

        self.ed_out = QLineEdit()
        btn_out = QPushButton("Выбрать...")
        btn_out.clicked.connect(self._pick_out)
        btn_open = QPushButton("Открыть")
        btn_open.clicked.connect(lambda: open_path(self.ed_out.text()))
        orow = QHBoxLayout()
        orow.addWidget(QLabel("Папка:"))
        orow.addWidget(self.ed_out, 1)
        orow.addWidget(btn_out)
        orow.addWidget(btn_open)
        ol.addLayout(orow, 4, 0, 1, 2)
        main.addWidget(opt_box)

        # Кнопки
        brow = QHBoxLayout()
        self.btn_download = QPushButton("Скачать")
        self.btn_download.setMinimumHeight(36)
        self.btn_download.setStyleSheet("font-weight: bold;")
        self.btn_download.clicked.connect(self._enqueue)
        self.btn_stop = QPushButton("Стоп")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop)
        btn_clear = QPushButton("Убрать завершённые")
        btn_clear.clicked.connect(self._clear_done)
        self.btn_comp = QToolButton()
        self.btn_comp.setText("Компоненты")
        self.btn_comp.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(self)
        a1 = QAction("Обновить yt-dlp (если что-то перестало качаться)", self)
        a1.triggered.connect(self._update_ytdlp)
        a2 = QAction("Переустановить yt-dlp, ffmpeg и Deno", self)
        a2.triggered.connect(lambda: self._install(list(components.COMPONENTS)))
        menu.addAction(a1)
        menu.addAction(a2)
        self.btn_comp.setMenu(menu)
        brow.addWidget(self.btn_download, 2)
        brow.addWidget(self.btn_stop)
        brow.addWidget(btn_clear)
        brow.addWidget(self.btn_comp)
        main.addLayout(brow)

        # Очередь и журнал
        split = QSplitter(Qt.Vertical)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Название", "Настройки", "Статус", "Прогресс"])
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.Interactive)
        self.table.setColumnWidth(2, 260)
        self.table.setColumnWidth(3, 120)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.cellDoubleClicked.connect(self._row_double)
        self.table.setToolTip("Двойной клик открывает папку с файлом")
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(3000)
        self.log.setPlaceholderText("Журнал работы yt-dlp")
        split.addWidget(self.table)
        split.addWidget(self.log)
        split.setSizes([220, 160])
        main.addWidget(split, 1)

        self.setCentralWidget(root)
        self.statusBar().showMessage("Готов к работе")

    # ------------------------------------------------------------ настройки

    def _load_settings(self) -> dict:
        try:
            return json.loads(self.settings_path.read_text(encoding="utf-8"))
        except Exception:  # noqa
            return {}

    def _save_settings(self):
        data = {k: v for k, v in self._options("").to_dict().items() if k in SETTINGS_KEYS}
        try:
            self.settings_path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
        except OSError:
            pass

    def _apply_settings(self):
        s = {**JobOptions().to_dict(), **self.settings}
        if not s.get("output_dir"):
            s["output_dir"] = str(Path.home() / "Downloads" / "Media Downloader")
        (self.rb_audio if s["mode"] == "audio" else self.rb_video).setChecked(True)
        self._select(self.cb_vcodec, s["vcodec"])
        self._select(self.cb_container, s["container"])
        self._select(self.cb_afmt, s["audio_format"])
        self._select(self.cb_cookies, s["cookies_mode"])
        self.ch_playlist.setChecked(bool(s["playlist"]))
        self.ch_skip.setChecked(bool(s["skip_downloaded"]))
        self.ch_embed.setChecked(bool(s["embed"]))
        self.ch_sponsor.setChecked(bool(s["sponsorblock"]))
        self.ch_precise.setChecked(bool(s["clip_precise"]))
        self._clip_changed()
        self.ed_cookies.setText(s["cookies_file"])
        self.ed_out.setText(s["output_dir"])
        self._wanted_height = s["height"]
        self._wanted_bitrate = s["audio_bitrate"]
        self._mode_changed()
        self._cookies_changed()
        self._afmt_changed()
        self._show_info()

    @staticmethod
    def _select(combo: QComboBox, value):
        i = combo.findData(value)
        if i >= 0:
            combo.setCurrentIndex(i)

    def _options(self, url: str) -> JobOptions:
        is_pl = self.ch_playlist.isChecked()
        if self.analysis and url == self.analysis_url:
            is_pl = self.analysis.is_playlist
        title = self.analysis.title if (self.analysis and url == self.analysis_url) else ""
        return JobOptions(
            url=url,
            mode="audio" if self.rb_audio.isChecked() else "video",
            height=self.cb_height.currentData(),
            vcodec=self.cb_vcodec.currentData(),
            container=self.cb_container.currentData(),
            audio_format=self.cb_afmt.currentData(),
            audio_bitrate=self.cb_bitrate.currentData(),
            playlist=self.ch_playlist.isChecked(),
            is_playlist=is_pl,
            skip_downloaded=self.ch_skip.isChecked(),
            embed=self.ch_embed.isChecked(),
            sponsorblock=self.ch_sponsor.isChecked(),
            cookies_mode=self.cb_cookies.currentData(),
            cookies_file=self.ed_cookies.text().strip(),
            output_dir=self.ed_out.text().strip(),
            title=title,
            clip=self.ch_clip.isChecked(),
            clip_start=self._safe_time(self.ed_clip_start),
            clip_end=self._safe_time(self.ed_clip_end),
            clip_precise=self.ch_precise.isChecked(),
        )

    @staticmethod
    def _safe_time(ed: QLineEdit):
        try:
            return parse_time(ed.text())
        except ValueError:
            return None

    def _clip_check(self) -> str:
        """Пустая строка, если фрагмент задан правильно, иначе текст ошибки."""
        if not self.ch_clip.isChecked():
            return ""
        try:
            start = parse_time(self.ed_clip_start.text())
            end = parse_time(self.ed_clip_end.text())
        except ValueError:
            return "Время пиши так: 90, 1:30 или 1:02:03"
        if start is None and end is None:
            return "Укажи начало и/или конец фрагмента"
        if end is not None and end <= (start or 0):
            return "Конец должен быть позже начала"
        dur = self.analysis.duration if self.analysis else None
        if dur and start is not None and start >= dur:
            return f"Начало дальше конца видео ({human_time(dur)})"
        return ""

    def _clip_changed(self):
        on = self.ch_clip.isChecked()
        for w in (self.ed_clip_start, self.ed_clip_end, self.ch_precise):
            w.setEnabled(on)
        if not on:
            self.lb_clip.setText("")
            return
        err = self._clip_check()
        if err:
            self.lb_clip.setStyleSheet("color: #c0392b;")
            self.lb_clip.setText(err)
            return
        start = self._safe_time(self.ed_clip_start) or 0
        end = self._safe_time(self.ed_clip_end)
        if end is None and self.analysis and self.analysis.duration:
            end = self.analysis.duration
        self.lb_clip.setStyleSheet("color: gray;")
        self.lb_clip.setText(f"Длина фрагмента: {human_time(end - start)}" if end is not None
                             else "До конца видео")

    # ------------------------------------------------------------ реакции UI

    def _mode_changed(self):
        video = self.rb_video.isChecked()
        self.video_box.setEnabled(video)
        self.audio_box.setEnabled(not video)

    def _afmt_changed(self):
        fmt = self.cb_afmt.currentData()
        self.cb_bitrate.setEnabled(fmt in LOSSY_AUDIO)
        self._update_audio_hint()

    def _cookies_changed(self):
        file_mode = self.cb_cookies.currentData() == "file"
        self.ed_cookies.setEnabled(file_mode)
        self.btn_cookies.setEnabled(file_mode)

    def _playlist_toggled(self):
        if self.analysis:
            self.analysis = None
            self.analysis_url = ""
            self._fill_video_quality()
            self._fill_bitrates()
            self._show_info("Настройка плейлиста изменилась. Нажми «Анализ» ещё раз, "
                            "если хочешь увидеть точное качество.")

    def _urls_changed(self):
        if self.analysis and self._urls()[:1] != [self.analysis_url]:
            self.analysis = None
            self.analysis_url = ""
            self._fill_video_quality()
            self._fill_bitrates()
            self._show_info()

    def _paste(self):
        text = QGuiApplication.clipboard().text().strip()
        if not text:
            return
        cur = self.urls.toPlainText().strip()
        self.urls.setPlainText(f"{cur}\n{text}" if cur else text)

    def _pick_out(self):
        d = QFileDialog.getExistingDirectory(self, "Куда сохранять", self.ed_out.text())
        if d:
            self.ed_out.setText(d)

    def _pick_cookies(self):
        f, _ = QFileDialog.getOpenFileName(self, "Файл cookies.txt", "", "Cookies (*.txt);;Все файлы (*)")
        if f:
            self.ed_cookies.setText(f)

    def _urls(self) -> list[str]:
        out = []
        for line in self.urls.toPlainText().splitlines():
            line = line.strip()
            if re.match(r"^https?://", line, re.I) and line not in out:
                out.append(line)
        return out

    # ------------------------------------------------------------ списки качества

    def _fill_video_quality(self):
        keep = self.cb_height.currentData() if self.cb_height.count() else self._wanted_height
        self.cb_height.clear()
        a = self.analysis
        if a and a.heights:
            self.cb_height.addItem("Максимальное доступное", None)
            for o in a.heights:
                parts = [f"{o.height}p"]
                if o.fps and o.fps > 31:
                    parts[0] += f"{o.fps:.0f}"
                if o.codecs:
                    parts.append("/".join(o.codecs))
                if o.size:
                    parts.append(f"~{human_size(o.size)}")
                self.cb_height.addItem("  ·  ".join(parts), o.height)
            heights = [o.height for o in a.heights]
        else:
            self.cb_height.addItem("Максимальное доступное", None)
            for h in STANDARD_HEIGHTS:
                label = {4320: "8K", 2160: "4K", 1440: "2K"}.get(h)
                self.cb_height.addItem(f"до {h}p" + (f" ({label})" if label else ""), h)
            heights = STANDARD_HEIGHTS
        if keep is None:
            self.cb_height.setCurrentIndex(0)
        else:
            # точное совпадение или ближайшее меньшее
            lower = [h for h in heights if h <= keep]
            self._select(self.cb_height, max(lower) if lower else min(heights))

    def _fill_bitrates(self):
        keep = self.cb_bitrate.currentData() if self.cb_bitrate.count() else self._wanted_bitrate
        self.cb_bitrate.clear()
        dur = self.analysis.duration if self.analysis else None
        self.cb_bitrate.addItem("Как в исходнике", None)
        for br in BITRATES:
            size = audio_size_estimate(br, dur)
            self.cb_bitrate.addItem(f"{br} kbps" + (f"  ·  ~{human_size(size)}" if size else ""), br)
        self._select(self.cb_bitrate, keep)
        self._update_audio_hint()

    def _update_audio_hint(self):
        fmt = self.cb_afmt.currentData()
        a = self.analysis
        lines = []
        if a and a.audio_abr:
            lines.append(f"Исходный звук: {a.audio_codec} ~{a.audio_abr:.0f} kbps. "
                         "Битрейт выше исходного не улучшит звук, только увеличит файл.")
        if fmt in ("flac", "wav"):
            lines.append("Без потерь: файл большой, но звук не станет лучше исходника.")
        elif fmt == "original":
            lines.append("Звук сохраняется как есть, без потери качества и конвертации.")
        else:
            lines.append("Для разговорных подкастов обычно хватает 96-128 kbps.")
        self.ahint.setText("\n".join(lines))

    def _show_info(self, extra: str = ""):
        self._clip_changed()
        a = self.analysis
        if not a:
            text = extra or "Нажми «Анализ», чтобы увидеть точное доступное качество (необязательно)."
            self.info.setText(text)
            return
        if a.is_playlist:
            text = f"<b>Плейлист:</b> {a.title}  ·  выпусков: {a.count or '?'}"
        else:
            bits = [f"<b>{a.title}</b>"]
            if a.uploader:
                bits.append(a.uploader)
            if a.duration:
                bits.append(human_time(a.duration))
            if a.extractor:
                bits.append(a.extractor)
            text = "  ·  ".join(bits)
        self.info.setText(text)

    # ------------------------------------------------------------ анализ

    def _paths(self):
        p = components.resolve_paths()
        if not p:
            if QMessageBox.question(self, APP_NAME, "Не найден yt-dlp. Скачать компоненты сейчас?") \
                    == QMessageBox.Yes:
                self._install(components.missing())
                p = components.resolve_paths()
        return p

    def _analyze(self):
        urls = self._urls()
        if not urls:
            QMessageBox.information(self, APP_NAME, "Вставь ссылку, которая начинается с http.")
            return
        paths = self._paths()
        if not paths:
            return
        if self.analyzer and self.analyzer.state() != QProcess.NotRunning:
            return
        url = urls[0]
        opts = self._options(url)
        self.btn_analyze.setEnabled(False)
        self.btn_analyze.setText("Анализ...")
        self.info.setText("Получаю информацию о ссылке...")
        self.analyzer = QProcess(self)
        self.analyzer.setProcessEnvironment(process_env())
        self.analyzer.finished.connect(lambda code, _s, u=url: self._analyzed(code, u))
        self.analyzer.errorOccurred.connect(self._analyze_failed)
        self.analyzer.start(paths.ytdlp, analyze_args(paths, opts))

    def _analyze_failed(self, err):
        if err == QProcess.FailedToStart:
            self.btn_analyze.setEnabled(True)
            self.btn_analyze.setText("Анализ")
            self.info.setText("Не удалось запустить yt-dlp. Попробуй «Компоненты → Переустановить».")

    def _analyzed(self, code: int, url: str):
        self.btn_analyze.setEnabled(True)
        self.btn_analyze.setText("Анализ")
        out = bytes(self.analyzer.readAllStandardOutput()).decode("utf-8", "replace")
        err = bytes(self.analyzer.readAllStandardError()).decode("utf-8", "replace")
        for line in err.splitlines():
            if line.strip():
                self._log(line)
        try:
            data = json.loads(out) if code == 0 and out.strip() else None
        except json.JSONDecodeError:
            data = None
        if not data:
            errors = [l for l in err.splitlines() if "ERROR" in l]
            msg = friendly_error(errors[-1] if errors else err)
            self.info.setText(f"<span style='color:#c0392b'>Не получилось: {msg}</span>")
            return
        self.analysis = parse_analysis(data)
        self.analysis_url = url
        if self.analysis.is_playlist and not self.ch_playlist.isChecked():
            self.ch_playlist.blockSignals(True)
            self.ch_playlist.setChecked(True)
            self.ch_playlist.blockSignals(False)
        self._fill_video_quality()
        self._fill_bitrates()
        self._show_info()

    # ------------------------------------------------------------ очередь

    def _enqueue(self):
        urls = self._urls()
        if not urls:
            QMessageBox.information(self, APP_NAME, "Вставь хотя бы одну ссылку.")
            return
        out = self.ed_out.text().strip()
        if not out:
            QMessageBox.information(self, APP_NAME, "Выбери папку для сохранения.")
            return
        try:
            Path(out).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            QMessageBox.warning(self, APP_NAME, f"Не могу создать папку:\n{e}")
            return
        if self.cb_cookies.currentData() == "file" and not os.path.isfile(self.ed_cookies.text().strip()):
            QMessageBox.information(self, APP_NAME, "Выбран вход через cookies.txt, но файл не найден.")
            return
        clip_err = self._clip_check()
        if clip_err:
            QMessageBox.information(self, APP_NAME, f"Фрагмент: {clip_err}")
            return
        if not self._paths():
            return
        for url in urls:
            self._add_job(self._options(url))
        self._save_settings()
        self.urls.clear()
        # фрагмент относится к конкретной ссылке, поэтому после добавления сбрасываем его
        self.ch_clip.setChecked(False)
        self.ed_clip_start.clear()
        self.ed_clip_end.clear()
        self._start_next()

    def _add_job(self, opts: JobOptions):
        job = Job(opts=opts)
        if opts.clip:
            end = opts.clip_end
            if end is None and self.analysis and opts.url == self.analysis_url:
                end = self.analysis.duration
            if end is not None:
                job.clip_len = end - (opts.clip_start or 0)
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(opts.title or opts.url))
        self.table.setItem(row, 1, QTableWidgetItem(describe(opts)))
        self.table.setItem(row, 2, QTableWidgetItem("В очереди"))
        job.bar = QProgressBar()
        job.bar.setValue(0)
        self.table.setCellWidget(row, 3, job.bar)
        self.jobs.append(job)

    def _row_of(self, job: Job) -> int:
        return self.jobs.index(job)

    def _set_status(self, job: Job, text: str):
        item = self.table.item(self._row_of(job), 2)
        if item:
            item.setText(text)
            item.setToolTip(text)

    def _set_title(self, job: Job, text: str):
        item = self.table.item(self._row_of(job), 0)
        if item and text:
            item.setText(text)

    def _start_next(self):
        if self.proc and self.proc.state() != QProcess.NotRunning:
            return
        job = next((j for j in self.jobs if j.state == "queued"), None)
        if not job:
            self.current = None
            self.btn_stop.setEnabled(False)
            done = sum(1 for j in self.jobs if j.state == "done")
            self.statusBar().showMessage(f"Очередь пуста. Скачано: {done}")
            return
        paths = components.resolve_paths()
        if not paths:
            job.state = "error"
            self._set_status(job, "Ошибка: нет yt-dlp")
            return
        self.current = job
        job.state = "running"
        self._buf = ""
        self._set_status(job, "Запуск...")
        if job.opts.clip:
            job.bar.setRange(0, 0)   # «бегущая» полоса, пока не появится прогресс
        self.btn_stop.setEnabled(True)
        args = download_args(paths, job.opts, str(components.data_dir()))
        self._log(f"\n=== {job.opts.url}  ({describe(job.opts)})")
        self.proc = QProcess(self)
        self.proc.setProcessEnvironment(process_env())
        self.proc.setProcessChannelMode(QProcess.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self._read_output)
        self.proc.finished.connect(self._finished)
        self.proc.errorOccurred.connect(self._proc_error)
        self.proc.start(paths.ytdlp, args)

    def _proc_error(self, err):
        if err == QProcess.FailedToStart and self.current:
            job = self.current
            job.state = "error"
            self._set_status(job, "Ошибка: не удалось запустить yt-dlp")
            self.current = None
            QTimer.singleShot(0, self._start_next)

    def _read_output(self):
        if not self.proc:
            return
        self._buf += bytes(self.proc.readAllStandardOutput()).decode("utf-8", "replace")
        lines = re.split(r"[\r\n]", self._buf)
        self._buf = lines.pop()
        for line in lines:
            if line.strip():
                self._handle_line(line.strip())

    def _handle_line(self, line: str):
        job = self.current
        if not job:
            return
        prog = parse_progress(line)
        if prog:
            pct = prog.percent
            if pct is not None:
                job.bar.setRange(0, 100)
                job.bar.setValue(int(pct))
            bits = []
            if job.item:
                bits.append(job.item)
            if job.part > 1:
                bits.append(f"часть {job.part}")
            if pct is not None:
                bits.append(f"{pct:.0f}%")
            if prog.speed:
                bits.append(f"{human_size(prog.speed)}/с")
            if prog.eta:
                bits.append(f"осталось {human_time(prog.eta)}")
            self._set_status(job, "  ·  ".join(bits) or "Загрузка...")
            return
        if job.opts.clip:
            t = parse_ffmpeg_time(line)
            if t is not None:
                if job.clip_len:
                    pct = max(0.0, min(100.0, t * 100 / job.clip_len))
                    job.bar.setRange(0, 100)
                    job.bar.setValue(int(pct))
                    self._set_status(job, f"Фрагмент: {pct:.0f}%  ·  {human_time(t)} из {human_time(job.clip_len)}")
                else:
                    self._set_status(job, f"Фрагмент: скачано {human_time(t)}")
                return
        self._log(line)
        item = parse_item(line)
        if item:
            job.item = f"Выпуск {item[0]} из {item[1]}"
            job.part = 0
        stage = parse_stage(line)
        if stage:
            self._set_status(job, (f"{job.item}  ·  " if job.item else "") + stage)
        if line.startswith("[download] Destination:"):
            job.part += 1
            if not job.opts.is_playlist or not job.opts.playlist:
                name = Path(line.split(":", 1)[1].strip()).stem
                self._set_title(job, re.sub(r"\.f\d+$", "", name))
        if line.startswith("[download] ") and line.endswith("has already been downloaded"):
            if not job.opts.playlist:
                path = line[len("[download] "):-len(" has already been downloaded")]
                self._set_title(job, Path(path).stem)
            self._set_status(job, "Файл уже есть в папке")
        if "has already been recorded in the archive" in line:
            self._set_status(job, "Уже скачано раньше, пропускаю")
        if line.startswith("ERROR"):
            job.last_error = line

    def _finished(self, code: int, _status):
        if self._buf.strip():
            self._handle_line(self._buf.strip())
            self._buf = ""
        job = self.current
        self.current = None
        if job:
            if job.stop_requested:
                job.state = "stopped"
                self._set_status(job, "Остановлено")
            elif code == 0:
                job.state = "done"
                job.bar.setRange(0, 100)
                job.bar.setValue(100)
                self._set_status(job, "Готово" + (f"  ·  {job.item}" if job.item else ""))
            else:
                job.state = "error"
                job.bar.setRange(0, 100)
                self._set_status(job, "Ошибка: " + friendly_error(job.last_error or "код " + str(code)))
        QTimer.singleShot(0, self._start_next)

    def _kill_tree(self):
        if not self.proc or self.proc.state() == QProcess.NotRunning:
            return
        pid = self.proc.processId()
        if sys.platform == "win32" and pid:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                           capture_output=True)
        else:
            self.proc.kill()

    def _stop(self):
        for j in self.jobs:
            if j.state == "queued":
                j.state = "stopped"
                self._set_status(j, "Отменено")
        if self.current:
            self.current.stop_requested = True
            self._kill_tree()

    def _clear_done(self):
        for i in reversed(range(len(self.jobs))):
            if self.jobs[i].state in ("done", "error", "stopped"):
                self.table.removeRow(i)
                del self.jobs[i]

    def _row_double(self, row: int, _col: int):
        if 0 <= row < len(self.jobs):
            open_path(self.jobs[row].opts.output_dir)

    # ------------------------------------------------------------ компоненты

    def _check_components(self):
        miss = components.missing()
        if not miss:
            return
        titles = "\n".join("• " + components.COMPONENTS[n]["title"] for n in miss)
        if QMessageBox.question(
                self, APP_NAME,
                f"Не хватает компонентов:\n{titles}\n\nСкачать их сейчас? (примерно 100-200 МБ)"
        ) == QMessageBox.Yes:
            self._install(miss)

    def _install(self, names: list[str]):
        if self.proc and self.proc.state() != QProcess.NotRunning:
            QMessageBox.information(self, APP_NAME, "Сначала дождись окончания загрузки или нажми «Стоп».")
            return
        dlg = InstallDialog(self, names)
        dlg.exec()
        if dlg.ok:
            self.statusBar().showMessage("Компоненты установлены")

    def _update_ytdlp(self):
        paths = self._paths()
        if not paths:
            return
        if self.proc and self.proc.state() != QProcess.NotRunning:
            QMessageBox.information(self, APP_NAME, "Сначала дождись окончания загрузки или нажми «Стоп».")
            return
        self._log("\n=== Обновление yt-dlp")
        self.statusBar().showMessage("Обновляю yt-dlp...")
        p = QProcess(self)
        p.setProcessEnvironment(process_env())
        p.setProcessChannelMode(QProcess.MergedChannels)
        p.readyReadStandardOutput.connect(
            lambda: [self._log(l) for l in bytes(p.readAllStandardOutput())
                     .decode("utf-8", "replace").splitlines() if l.strip()])
        p.finished.connect(lambda code, _s: self.statusBar().showMessage(
            "yt-dlp обновлён" if code == 0 else "Не удалось обновить, подробности в журнале"))
        p.start(paths.ytdlp, ["-U"])
        self._updater = p

    # ------------------------------------------------------------ прочее

    def _log(self, text: str):
        self.log.appendPlainText(text)

    def closeEvent(self, event):
        if self.proc and self.proc.state() != QProcess.NotRunning:
            if QMessageBox.question(self, APP_NAME, "Идёт загрузка. Остановить и выйти?") != QMessageBox.Yes:
                event.ignore()
                return
            if self.current:
                self.current.stop_requested = True
            self._kill_tree()
        self._save_settings()
        event.accept()

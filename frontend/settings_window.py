import ctypes
import os
import sys
from ctypes import wintypes

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QFileInfo,
    QParallelAnimationGroup,
    QPoint,
    QPropertyAnimation,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
    qVersion,
)
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileIconProvider,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from backend.config import APP_VERSION, get_app_dir
from backend.hotkeys import HotkeyManager
from backend.i18n import (
    detect_system_ui_lang,
    get_available_ui_languages,
    load_locale,
    t,
)
from backend.languages import LANGUAGES, get_lang_name, get_win_ocr_tag
from backend.logging_setup import set_verbose
from backend.ocr_engines import WindowsOcrEngine, reset_ocr_lang_cache
from backend.runtime_manager import (
    BACKENDS_CONFIG,
    detect_best_backend,
    get_installed_backend,
    is_backend_supported,
)
from backend.translators import ENGINE_LABELS
from backend.window_tracker import WindowInfo, get_running_games
from frontend.theme import PALETTE, apply_theme
from frontend.translate_window import _load_ui_icon
from frontend.widgets import (
    BusyBar,
    GlowingPinButton,
    HotkeyRecorder,
    SegmentedControl,
    StatusPill,
    Toast,
    ToggleSwitch,
)

TRANSLATORS = [
    ("google", "Google"),
    ("mymemory", "MyMemory"),
    ("opus", "Opus-MT"),
    ("nllb", "NLLB-200"),
    ("qwen", "LLM"),
]


def get_translator_hint(ident: str, default: str = "") -> str:
    hints = {
        "google": t(
            "hint.engine.google",
            "Онлайн-сервис Google. Требуется интернет, качество хорошее.",
        ),
        "mymemory": t(
            "hint.engine.mymemory",
            "Онлайн-сервис MyMemory. Есть лимиты запросов, качество среднее.",
        ),
        "opus": t(
            "hint.engine.opus",
            "Локальная модель Opus-MT (~300 МБ). Только en→ru, работает офлайн.",
        ),
        "nllb": t(
            "hint.engine.nllb",
            "Локальная модель NLLB-200 (~2.5 ГБ). Работает офлайн, качество выше.",
        ),
        "qwen": t(
            "hint.engine.qwen",
            "Локальная нейросеть (GGUF). Работает полностью офлайн на вашей видеокарте или процессоре через движок llama.cpp.",
        ),
    }
    return hints.get(ident, default)


OCR_ENGINES = [
    ("windows", "Windows OCR"),
    ("easyocr", "EasyOCR (PyTorch)"),
    ("rapidocr", "RapidOCR"),
]


def get_ocr_hint(ident: str, default: str = "") -> str:
    hints = {
        "windows": t(
            "hint.ocr.windows",
            "Нативный системный движок Windows 10/11. Молниеносное чтение (~15 мс), 0 МБ VRAM.",
        ),
        "easyocr": t(
            "hint.ocr.easyocr", "Классический движок на PyTorch. Задержка ~500 мс."
        ),
        "rapidocr": t(
            "hint.ocr.rapidocr",
            "Легковесный ONNX-движок. Высокая точность на сложных стилизованных шрифтах, иероглифах и манге.",
        ),
    }
    return hints.get(ident, default)


OCR_DIRECTIONS = [
    ("horizontal", "→  Горизонтальный"),
    ("vertical", "↓  Вертикальный (Tategaki)"),
]


# ============================================================
# Встроенный баннер обновления внизу окна настроек
# ============================================================
class _UpdateBanner(QFrame):
    update_clicked = Signal(dict)
    snooze_clicked = Signal(dict)
    close_clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("UpdateBanner")
        self._manifest_data = {}
        self.hide()

        # Явный стильный контейнер с янтарной рамкой
        self.setStyleSheet("""
            QFrame#UpdateBanner {
                background-color: #221f1c;
                border: 1px solid #e08e45;
                border-radius: 10px;
            }
        """)

        v = QVBoxLayout(self)
        v.setContentsMargins(14, 10, 14, 12)
        v.setSpacing(8)

        # Верхняя строчка: Заголовок + Крестик закрытия
        top_h = QHBoxLayout()
        top_h.setContentsMargins(0, 0, 0, 0)
        self.lbl_title = QLabel("Доступно обновление ScreenTale")
        # Принудительно делаем текст заголовка светлым и читаемым
        self.lbl_title.setStyleSheet(
            "font-weight: 600; font-size: 13px; color: #f2ede4; background: transparent;"
        )
        top_h.addWidget(self.lbl_title, 1)

        self.btn_close = QPushButton("✕")
        self.btn_close.setObjectName("BannerCloseBtn")
        self.btn_close.setFixedSize(22, 22)
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.setStyleSheet("""
            QPushButton#BannerCloseBtn {
                background: transparent;
                border: none;
                border-radius: 4px;
                color: #9c9388;
                font-size: 13px;
                font-weight: bold;
                padding: 0px;
            }
            QPushButton#BannerCloseBtn:hover {
                background: rgba(224, 142, 69, 0.25);
                color: #f2ede4;
            }
        """)
        self.btn_close.clicked.connect(self._on_close)
        top_h.addWidget(self.btn_close)
        v.addLayout(top_h)

        # Полоса прогресса и статус
        self.progress_bar = BusyBar()
        self.progress_bar.hide()
        v.addWidget(self.progress_bar)

        self.lbl_status = QLabel("")
        self.lbl_status.setObjectName("Hint")
        self.lbl_status.hide()
        v.addWidget(self.lbl_status)

        # Нижняя строчка: Кнопки действий
        self.btn_layout = QHBoxLayout()
        self.btn_layout.setContentsMargins(0, 0, 0, 0)
        self.btn_layout.setSpacing(8)

        self.btn_update = QPushButton("⚡ Обновить сейчас")
        self.btn_update.setObjectName("UpdateBtn")
        self.btn_update.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_update.setStyleSheet("""
            QPushButton#UpdateBtn {
                background-color: #e08e45;
                color: #1a1816;
                font-weight: 600;
                border: none;
                border-radius: 7px;
                padding: 6px 14px;
            }
            QPushButton#UpdateBtn:hover {
                background-color: #f59e0b;
            }
        """)
        self.btn_update.clicked.connect(self._on_update)

        self.btn_snooze = QPushButton("Напомнить через 7 дней")
        self.btn_snooze.setObjectName("BannerSnoozeBtn")
        self.btn_snooze.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_snooze.setStyleSheet("""
            QPushButton#BannerSnoozeBtn {
                background: transparent;
                border: 1px solid #3d3731;
                border-radius: 7px;
                color: #f2ede4;
                font-size: 12px;
                padding: 6px 12px;
            }
            QPushButton#BannerSnoozeBtn:hover {
                background: #2c2824;
                border-color: #e08e45;
            }
        """)
        self.btn_snooze.clicked.connect(self._on_snooze)

        self.btn_layout.addWidget(self.btn_update)
        self.btn_layout.addWidget(self.btn_snooze)
        self.btn_layout.addStretch(1)
        v.addLayout(self.btn_layout)

    def show_update(self, manifest_data: dict):
        self._manifest_data = manifest_data
        ver = manifest_data.get("version", "")
        self.lbl_title.setText(f"Доступна новая версия ScreenTale v{ver}!")
        self.show()

    def set_downloading_state(self, status_text: str):
        self.btn_update.hide()
        self.btn_snooze.hide()
        self.btn_close.hide()
        self.progress_bar.show()
        self.progress_bar.start_indeterminate()
        self.lbl_status.show()
        self.lbl_status.setText(status_text)

    def update_progress(self, percent: int, label: str):
        if percent < 0:
            self.progress_bar.start_indeterminate()
        else:
            self.progress_bar.set_value(percent)
        self.lbl_status.setText(label)

    def _on_update(self):
        self.update_clicked.emit(self._manifest_data)

    def _on_snooze(self):
        self.snooze_clicked.emit(self._manifest_data)
        self.hide()

    def _on_close(self):
        self.close_clicked.emit()
        self.hide()


class _VramPollTask(QRunnable):
    """Фоновый опрос VRAM (не блокирует GUI-поток на NVML)."""

    def __init__(self, report_ready):
        super().__init__()
        self._report_ready = report_ready

    def run(self):
        from backend.translators import get_vram_info

        info = get_vram_info()
        try:
            self._report_ready(info)
        except RuntimeError:
            pass


class SettingsWindow(QWidget):
    download_model_requested = Signal(str)
    delete_model_requested = Signal(str)
    download_gguf_requested = Signal(dict)
    delete_gguf_requested = Signal(str)
    clear_all_cache_requested = Signal()
    install_runtime_requested = Signal(str)
    _vram_info_ready = Signal(object)

    @property
    def HOTKEY_ACTIONS(self):
        return (
            ("single", t("hotkey.single", "Перевести выделенную область")),
            ("auto", t("hotkey.auto", "Авто-перевод: вкл/выкл")),
            ("pause", t("hotkey.pause", "Пауза авто-перевода")),
            (
                "toggle_window",
                t("hotkey.toggle_window", "Показать/скрыть окно перевода"),
            ),
            ("stop", t("hotkey.stop", "Остановить текущий перевод")),
            ("clear", t("hotkey.clear", "Очистить историю переводов")),
            ("ghost", t("hotkey.ghost", "Сквозной клик (Ghost mode): вкл/выкл")),
        )

    def __init__(
        self, settings, hotkeys: HotkeyManager, on_exit=None, hide_on_close=True
    ):
        super().__init__()
        self.settings = settings
        self.hotkeys = hotkeys
        self.on_exit = on_exit
        self._hide_on_close = hide_on_close
        self._action_titles = dict(self.HOTKEY_ACTIONS)
        self._gpu_available = True
        self._vram_polling = False
        self._vram_info_ready.connect(self._on_vram_info_ready)

        self.setWindowTitle("ScreenTale — Настройки")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Window
            | Qt.WindowType.WindowMinimizeButtonHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(840, 600)

        self._drag_pos = None

        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(0)

        self.container = QFrame()
        self.container.setObjectName("SettingsContainer")
        outer_layout.addWidget(self.container)

        root = QHBoxLayout(self.container)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_sidebar())

        right_panel = QWidget()
        rv = QVBoxLayout(right_panel)
        rv.setContentsMargins(0, 0, 0, 14)
        rv.setSpacing(6)
        rv.addWidget(self._build_top_bar())
        rv.addWidget(self._build_content(), 1)

        self.update_banner = _UpdateBanner(self)
        rv.addWidget(self.update_banner)

        root.addWidget(right_panel, 1)

        self.toast = Toast(self, left_offset=200)
        self._saved_timer = QTimer(self)
        self._saved_timer.setSingleShot(True)
        self._saved_timer.setInterval(450)
        self._saved_timer.timeout.connect(
            lambda: self.toast.show_toast("Настройки сохранены")
        )

        self.settings.changed.connect(self._on_setting_changed)
        self._sync_from_settings()

        if sys.platform == "win32":
            try:
                import ctypes

                hwnd = int(self.winId())

                # 1. Скругление углов в Windows 11
                val = ctypes.c_int(2)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, 33, ctypes.byref(val), ctypes.sizeof(val)
                )

                # 2. Включаем реакцию на клики по Панели задач Windows (WS_MINIMIZEBOX + WS_SYSMENU)
                user32 = ctypes.windll.user32
                style = user32.GetWindowLongW(hwnd, -16)  # -16 = GWL_STYLE
                # 0x00020000 = WS_MINIMIZEBOX, 0x00080000 = WS_SYSMENU
                user32.SetWindowLongW(hwnd, -16, style | 0x00020000 | 0x00080000)
                # 0x0027 = SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER (применяем стиль)
                user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0027)

            except Exception:
                pass

    def _build_top_bar(self):
        """Верхняя плашка с кнопками «Свернуть» и «Закрыть»."""
        top_bar = QWidget()
        top_bar.setFixedHeight(38)
        h = QHBoxLayout(top_bar)
        h.setContentsMargins(0, 5, 8, 0)
        h.setSpacing(4)
        h.addStretch(1)

        btn_min = QPushButton("—")
        btn_min.setObjectName("WinBtn")
        btn_min.setToolTip("Свернуть")
        btn_min.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_min.clicked.connect(self._animate_minimize)

        btn_close = QPushButton("✕")
        btn_close.setObjectName("WinBtnClose")
        btn_close.setToolTip("Закрыть в трей")
        btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_close.clicked.connect(self.hide)

        h.addWidget(btn_min)
        h.addWidget(btn_close)
        return top_bar

    # ---------------- каркас ----------------
    def _build_sidebar(self):
        frame = QFrame()
        frame.setObjectName("Sidebar")
        frame.setFixedWidth(200)
        v = QVBoxLayout(frame)
        v.setContentsMargins(12, 16, 12, 14)
        v.setSpacing(4)

        # Горизонтальный блок: Логотип + (Название + Версия)
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(8)

        # 1. Поиск и отрисовка logo.png
        logo_path = os.path.join(get_app_dir(), "logo.png")
        if not os.path.exists(logo_path) and hasattr(sys, "_MEIPASS"):
            logo_path = os.path.join(sys._MEIPASS, "logo.png")

        if os.path.exists(logo_path):
            logo_lbl = QLabel()
            pix = QPixmap(logo_path).scaled(
                64,
                64,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            logo_lbl.setPixmap(pix)
            logo_lbl.setFixedSize(64, 64)
            header_layout.addWidget(logo_lbl)

        # 2. Текстовая колонка
        text_layout = QVBoxLayout()
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(2)
        text_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        title = QLabel("ScreenTale")
        title.setObjectName("AppTitle")
        ver = QLabel(f"{t('sidebar.version', 'версия')} {APP_VERSION}")
        ver.setObjectName("Version")

        text_layout.addWidget(title)
        text_layout.addWidget(ver)
        header_layout.addLayout(text_layout, 1)

        v.addLayout(header_layout)
        v.addSpacing(14)

        # ========================================================
        # Глобальный переключатель режимов (над меню разделов)
        # ========================================================
        self.mode_seg = SegmentedControl([("chat", ""), ("inplace", "")])
        self.mode_seg.valueChanged.connect(self._on_overlay_mode_changed)

        if "chat" in self.mode_seg._buttons:
            btn = self.mode_seg._buttons["chat"]
            btn.setToolTip(
                "«Окно-чат» — классическое окно со скроллом и историей переводов."
            )
            btn.setIcon(_load_ui_icon("chat_32.png"))
            btn.setIconSize(QSize(24, 24))

        if "inplace" in self.mode_seg._buttons:
            btn = self.mode_seg._buttons["inplace"]
            btn.setToolTip(
                "«In-Place» — нативное замещение текста прямо в игре поверх оригинала (клик ПКМ закрывает перевод)."
            )
            btn.setIcon(_load_ui_icon("inplace_32.png"))
            btn.setIconSize(QSize(24, 24))

        v.addWidget(self.mode_seg)
        v.addSpacing(10)

        # ---------------- Меню разделов ----------------

        self.nav = QListWidget()
        self.nav.setObjectName("Nav")
        nav_names = (
            t("sidebar.general", "Общие"),
            t("sidebar.translation", "Перевод"),
            t("sidebar.hotkeys", "Горячие клавиши"),
            t("sidebar.advanced", "Продвинутые"),
            t("sidebar.about", "О программе"),
        )
        for name in nav_names:
            self.nav.addItem(QListWidgetItem(name))
        v.addWidget(self.nav, 1)

        # ========================================================
        # Выбор игры для привязки (Discord-Style)
        # ========================================================
        self.btn_game_profile = GlowingPinButton(
            t("sidebar.pin_game", "Привязать к игре ▾")
        )
        self.btn_game_profile.setObjectName("Ghost")
        self.btn_game_profile.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_game_profile.setToolTip(
            t(
                "sidebar.pin_game_tip",
                "Привязать оверлей к окну игры (авто-скрытие при Alt+Tab)",
            )
        )
        self.btn_game_profile.clicked.connect(self._show_game_picker_menu)
        v.addWidget(self.btn_game_profile)
        v.addSpacing(4)

        # ВЫБОР ЯЗЫКА ИНТЕРФЕЙСА
        self.btn_ui_lang = QPushButton("Язык / Language ▾")
        self.btn_ui_lang.setObjectName("Ghost")
        self.btn_ui_lang.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_ui_lang.setToolTip(
            "Сменить язык интерфейса программы / Change UI language"
        )
        self.btn_ui_lang.clicked.connect(self._show_ui_lang_menu)
        v.addWidget(self.btn_ui_lang)
        v.addSpacing(6)

        btn_exit = QPushButton(t("sidebar.exit", "Выйти из программы"))
        btn_exit.setObjectName("Danger")
        btn_exit.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_exit.clicked.connect(self._handle_exit)
        v.addWidget(btn_exit)
        return frame

    def _open_windows_language_settings(self):
        """Открывает окно 'Язык и регион' в параметрах Windows 10/11."""
        try:
            os.startfile("ms-settings:regionlanguage")
        except Exception as e:
            self.toast.show_toast(f"Не удалось открыть параметры: {e}")

    def _copy_powershell_ocr_cmd(self):
        """Копирует команду в буфер обмена."""
        cmd = self._get_current_ocr_cmd()
        QApplication.instance().clipboard().setText(cmd)
        self.toast.show_toast(
            "Команда скопирована! Запустите PowerShell от админа и вставьте (Ctrl+V).",
            ms=3500,
        )

    def _on_recheck_ocr_lang(self):
        """Сбрасывает кэш и проверяет установку пакета."""
        src_lang = self.settings.get("src_lang", "en")
        tag = get_win_ocr_tag(src_lang)

        # Сбрасываем кэш
        reset_ocr_lang_cache(tag)

        # Проверяем наличие
        win_eng = WindowsOcrEngine(default_lang=tag)
        res = win_eng.check_language_support(tag)
        ok = res[0] if (isinstance(res, tuple) and len(res) == 2) else bool(res)

        if ok:
            # Ура! Пакет появился
            self.ocr_lang_warn_frame.hide()
            self.toast.show_toast(
                f"Пакет {tag} успешно найден! Windows OCR активирован.", ms=3000
            )
            self.settings.changed.emit("ocr_engine", "windows")
        else:
            self.toast.show_toast(
                "Пакет пока не обнаружен. Убедитесь, что процесс в окне консоли завершён.",
                ms=3500,
            )

    def _update_ocr_lang_warning(self):
        """Обновляет текст и видимость адаптивной плашки."""
        engine = self.settings.get("ocr_engine", "windows")
        src_lang = self.settings.get("src_lang", "en")

        if engine != "windows":
            self.ocr_lang_warn_frame.hide()
            return

        tag = get_win_ocr_tag(src_lang)
        win_eng = WindowsOcrEngine(default_lang=tag)
        res = win_eng.check_language_support(tag)
        ok = res[0] if (isinstance(res, tuple) and len(res) == 2) else bool(res)

        if not ok:
            lang_name = get_lang_name(src_lang)
            fallback_note = (
                "Сейчас сканирование временно выполняет встроенный RapidOCR (Азия / Манга).\n"
                if src_lang in ("ja", "zh")
                else ""
            )

            self.lbl_ocr_warn_title.setText(
                f"⚠️ Пакет Windows OCR не найден: [{lang_name} ({tag})]"
            )
            self.lbl_ocr_warn_text.setText(
                f"{fallback_note}"
                f"Для быстрого нативного распознавания (10–15 мс) установите официальный модуль Windows:"
            )

            # Обновляем текст в блоке терминала под текущий язык
            cmd = self._get_current_ocr_cmd()
            self.lbl_terminal_code.setText(f"> {cmd}")

            self.ocr_lang_warn_frame.show()
        else:
            self.ocr_lang_warn_frame.hide()

    def _on_streamer_toggled(self, checked):
        self.settings.set("streamer_mode", bool(checked))
        self._saved_timer.start()

    def _on_inplace_mouse_toggled(self, checked):
        self.settings.set("inplace_mouse_actions", bool(checked))
        self._saved_timer.start()

    def _get_current_ocr_cmd(self) -> str:
        """Генерирует точную команду PowerShell для текущего языка."""
        src_lang = self.settings.get("src_lang", "en")
        tag = get_win_ocr_tag(src_lang)
        return f'Add-WindowsCapability -Online -Name "Language.OCR~~~{tag}~0.0.1.0"'

    def _run_powershell_ocr_elevated(self):
        """Запускает окно PowerShell от имени Администратора для установки пакета."""
        if sys.platform != "win32":
            return

        cmd = self._get_current_ocr_cmd()
        # Запускаем PowerShell с открытым окном, чтобы пользователь видел реальный прогресс загрузки Windows
        ps_script = (
            f'Write-Host "ScreenTale: Установка компонента Windows OCR..." -ForegroundColor Yellow; '
            f"{cmd}; "
            f'Write-Host "\n[OK] Готово! Закройте это окно, вернитесь в ScreenTale и нажмите «Обновить статус»." -ForegroundColor Green; '
            f"pause"
        )

        try:
            # Запрос UAC (окно подтверждения прав администратора)
            ret = ctypes.windll.shell32.ShellExecuteW(
                None,
                "runas",
                "powershell.exe",
                f'-NoExit -Command "{ps_script}"',
                None,
                1,  # SW_SHOWNORMAL (показываем окно терминала)
            )
            if ret > 32:
                self.toast.show_toast(
                    "Установщик запущен в отдельном окне. После завершения нажмите «Обновить статус».",
                    ms=4500,
                )
            else:
                self.toast.show_toast(
                    "Запуск отменён (требуются права администратора).", ms=3000
                )
        except Exception as e:
            self.toast.show_toast(f"Не удалось запустить установщик: {e}", ms=3500)

    def _build_content(self):
        self.pages = QStackedWidget()
        self.pages.addWidget(self._wrap(self._page_general()))
        self.pages.addWidget(self._wrap(self._page_translation()))
        self.pages.addWidget(self._wrap(self._page_hotkeys()))
        self.pages.addWidget(self._wrap(self._page_advanced()))
        self.pages.addWidget(self._wrap(self._page_about()))
        self.nav.currentRowChanged.connect(self.pages.setCurrentIndex)
        self.nav.setCurrentRow(0)
        return self.pages

    def _wrap(self, page):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(page)
        return scroll

    def _update_vram_monitor(self):
        if self._vram_polling:
            return
        self._vram_polling = True
        QThreadPool.globalInstance().start(_VramPollTask(self._vram_info_ready.emit))

    def _on_vram_info_ready(self, info):
        self._vram_polling = False
        if info is not None:
            used_b, total_b, gpu_name = info
            used_gb = used_b / (1024**3)
            total_gb = total_b / (1024**3)
            pct = min(int((used_b / max(total_b, 1)) * 100), 100)
            name_str = f" · {gpu_name}" if gpu_name else ""
            vram_lbl = t("ui.trans.vram_label", "Видеопамять (VRAM):")
            self.lbl_vram_text.setText(
                f"{vram_lbl} {used_gb:.1f} / {total_gb:.1f} ГБ ({pct}%){name_str}"
            )
            self.vram_bar.set_value(pct)
            self.vram_widget.show()
        else:
            self.vram_widget.hide()

    def showEvent(self, event):
        super().showEvent(event)
        if hasattr(self, "_vram_timer"):
            self._update_vram_monitor()
            self._vram_timer.start()
            self._play_restore_animation()

    def hideEvent(self, event):
        super().hideEvent(event)
        if hasattr(self, "_vram_timer"):
            self._vram_timer.stop()

    def _populate_lang_combos(self):
        """Заполняет комбобоксы языков названиями на текущем языке интерфейса (EN или RU)."""
        cur_src = self.combo_src_lang.currentData() or self.settings.get(
            "src_lang", "en"
        )
        cur_dst = self.combo_dst_lang.currentData() or self.settings.get(
            "dst_lang", "ru"
        )

        self.combo_src_lang.blockSignals(True)
        self.combo_dst_lang.blockSignals(True)
        self.combo_src_lang.clear()
        self.combo_dst_lang.clear()

        # Определяем текущий язык интерфейса
        ui_lang = self.settings.get("ui_lang", "auto")
        is_en = (
            (detect_system_ui_lang() == "en")
            if ui_lang == "auto"
            else (ui_lang == "en")
        )

        for code, info in LANGUAGES.items():
            # На английском интерфейсе пишем 'English', 'Japanese', на русском — 'Английский', 'Японский'
            name = info.get("name_en", info["name"]) if is_en else info["name"]
            item_text = f"[{code.upper()}]  {name}"
            self.combo_src_lang.addItem(item_text, code)
            self.combo_dst_lang.addItem(item_text, code)

        # Восстанавливаем выбранные пары
        idx_src = self.combo_src_lang.findData(cur_src)
        idx_dst = self.combo_dst_lang.findData(cur_dst)
        if idx_src >= 0:
            self.combo_src_lang.setCurrentIndex(idx_src)
        if idx_dst >= 0:
            self.combo_dst_lang.setCurrentIndex(idx_dst)

        self.combo_src_lang.blockSignals(False)
        self.combo_dst_lang.blockSignals(False)

    def _on_lang_combo_changed(self):
        src = self.combo_src_lang.currentData()
        dst = self.combo_dst_lang.currentData()
        if src and dst:
            cur_src = self.settings.get("src_lang", "en")
            cur_dst = self.settings.get("dst_lang", "ru")
            if src != cur_src or dst != cur_dst:
                self.settings.set_language_pair(src, dst)
                self._saved_timer.start()

    def _update_lang_lock_state(self):
        """Блокирует или разблокирует выбор языков в зависимости от выбранного движка."""
        engine = self.settings.get("translator", "google")
        is_opus = engine == "opus"

        if is_opus:
            # Принудительно выставляем EN -> RU
            self.settings.set_language_pair("en", "ru")
            self.combo_src_lang.setEnabled(False)
            self.combo_dst_lang.setEnabled(False)
            self.btn_swap_langs.setEnabled(False)
            self.lbl_lang_lock_hint.show()
        else:
            self.combo_src_lang.setEnabled(True)
            self.combo_dst_lang.setEnabled(True)
            self.btn_swap_langs.setEnabled(True)
            self.lbl_lang_lock_hint.hide()

    def _on_swap_langs_clicked(self):
        src = self.combo_src_lang.currentData()
        dst = self.combo_dst_lang.currentData()
        if src and dst:
            self.settings.set_language_pair(dst, src)
            self._saved_timer.start()

    # ---------------- хелперы ----------------
    def _card(self, title=None):
        card = QFrame()
        card.setObjectName("Card")
        v = QVBoxLayout(card)
        v.setContentsMargins(16, 14, 16, 16)
        v.setSpacing(10)
        if title:
            t = QLabel(title)
            t.setObjectName("CardTitle")
            v.addWidget(t)
        return card, v

    def _option_row(self, text, control, hint=None):
        w = QWidget()
        w.setObjectName("Row")
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(10)
        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(2)
        left.addWidget(QLabel(text))
        if hint:
            hl = QLabel(hint)
            hl.setObjectName("Hint")
            hl.setWordWrap(True)
            left.addWidget(hl)
        h.addLayout(left, 1)
        h.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        return w

    def _page(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)
        return page, v

    def _build_catalog_item_row(self, item: dict) -> QWidget:
        w = QWidget()
        w.setObjectName("Row")
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 4, 0, 4)
        h.setSpacing(8)

        # Переводим бейдж и описание под конкретную модель из каталога
        m_id = item.get("id", "")
        key_id = (
            "hymt"
            if "hy" in m_id
            else (
                "qwen" if "qwen" in m_id else ("sakura" if "sakura" in m_id else m_id)
            )
        )
        badge_text = t(f"model.{key_id}.badge", item.get("badge", ""))
        desc_text = t(f"model.{key_id}.desc", item.get("desc", ""))

        left = QVBoxLayout()
        left.setSpacing(2)

        t_row = QHBoxLayout()
        t_lbl = QLabel(f"<b>{item['title']}</b> ({item['approx_size']})")
        b_lbl = QLabel(badge_text)
        b_lbl.setStyleSheet("color: #9c9388; font-size: 11px;")
        t_row.addWidget(t_lbl)
        t_row.addWidget(b_lbl)
        t_row.addStretch(1)

        d_lbl = QLabel(desc_text)
        d_lbl.setObjectName("Hint")
        d_lbl.setWordWrap(True)

        left.addLayout(t_row)
        left.addWidget(d_lbl)
        h.addLayout(left, 1)

        btn_dl = QPushButton(t("btn.download", "⬇ Скачать"))
        btn_dl.setObjectName("Ghost")
        btn_dl.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_dl.clicked.connect(
            lambda _=False, it=item: self.download_gguf_requested.emit(it)
        )

        btn_del = QPushButton(t("btn.delete", "Удалить"))
        btn_del.setObjectName("Danger")
        btn_del.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_del.clicked.connect(
            lambda _=False, fn=item["filename"]: self._confirm_delete_gguf(fn)
        )

        h.addWidget(btn_dl)
        h.addWidget(btn_del)

        w._btn_dl = btn_dl
        w._btn_del = btn_del
        return w

    def _open_models_folder(self):
        from backend.llama_server import get_models_dir

        os.startfile(get_models_dir())

    def _confirm_delete_gguf(self, filename: str):
        ans = QMessageBox.question(
            self,
            "Удаление модели",
            f"Удалить файл модели {filename} с диска?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.delete_gguf_requested.emit(filename)

    def _on_gguf_combo_changed(self, index):
        filename = self.gguf_combo.currentText()
        if filename and filename != self.settings.get("selected_gguf"):
            self.settings.set("selected_gguf", filename)
            self._saved_timer.start()
            # Не вызываем _update_cache_display() целиком, чтобы не сбрасывать комбобокс во время выбора!

    # ---------------- страница: Общие ----------------
    def _page_general(self):
        page, v = self._page()

        # ========================================================
        # Карточка: Внешний вид
        # ========================================================
        card, cv = self._card(t("ui.general.theme_title", "Внешний вид"))

        self.theme_seg = SegmentedControl(
            [
                ("dark", t("theme.amber", "Янтарная")),
                ("dark_classic", t("theme.dark", "Тёмная")),
                ("light", t("theme.light", "Светлая")),
            ]
        )
        self.theme_seg.setMinimumWidth(260)
        cv.addWidget(
            self._option_row(t("ui.general.theme", "Тема оформления"), self.theme_seg)
        )
        self.theme_seg.valueChanged.connect(self._on_theme_changed)
        frow = QWidget()
        frow.setObjectName("Row")
        fh = QHBoxLayout(frow)
        fh.setContentsMargins(0, 0, 0, 0)
        fh.setSpacing(10)
        fh.addWidget(QLabel(t("ui.general.font_size", "Размер шрифта")))
        fh.addStretch(1)
        self.font_slider = QSlider(Qt.Orientation.Horizontal)
        self.font_slider.setRange(10, 28)
        self.font_slider.setMinimumWidth(200)
        self.font_val = QLabel("14")
        self.font_val.setObjectName("Hint")
        self.font_val.setFixedWidth(26)
        self.font_val.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        fh.addWidget(self.font_slider)
        fh.addWidget(self.font_val)
        cv.addWidget(frow)

        self.preview_frame = QFrame()
        self.preview_frame.setObjectName("Preview")
        pv = QVBoxLayout(self.preview_frame)
        pv.setContentsMargins(14, 10, 14, 10)
        self.preview_label = QLabel(
            "The quick brown fox jumps over the lazy dog.\n"
            "Быстрый перевод текста с экрана — 0123."
        )
        self.preview_label.setWordWrap(True)
        pv.addWidget(self.preview_label)
        cv.addWidget(self.preview_frame)

        # Прозрачность подложки окна перевода (фоновой плашки)
        frow = QWidget()
        frow.setObjectName("Row")
        fh = QHBoxLayout(frow)
        fh.setContentsMargins(0, 0, 0, 0)
        fh.setSpacing(10)
        fh.addWidget(QLabel(t("ui.general.frame_opacity", "Прозрачность фона")))
        fh.addStretch(1)
        self.frame_opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.frame_opacity_slider.setRange(0, 100)
        self.frame_opacity_slider.setMinimumWidth(200)
        self.frame_opacity_val = QLabel("78 %")
        self.frame_opacity_val.setObjectName("Hint")
        self.frame_opacity_val.setFixedWidth(38)
        self.frame_opacity_val.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        fh.addWidget(self.frame_opacity_slider)
        fh.addWidget(self.frame_opacity_val)
        cv.addWidget(frow)

        # Прозрачность самого текста (независимо от подложки)
        trow = QWidget()
        trow.setObjectName("Row")
        th = QHBoxLayout(trow)
        th.setContentsMargins(0, 0, 0, 0)
        th.setSpacing(10)
        th.addWidget(QLabel(t("ui.general.text_opacity", "Прозрачность текста")))
        th.addStretch(1)
        self.text_opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.text_opacity_slider.setRange(20, 100)
        self.text_opacity_slider.setMinimumWidth(200)
        self.text_opacity_val = QLabel("100 %")
        self.text_opacity_val.setObjectName("Hint")
        self.text_opacity_val.setFixedWidth(38)
        self.text_opacity_val.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        th.addWidget(self.text_opacity_slider)
        th.addWidget(self.text_opacity_val)
        cv.addWidget(trow)

        # Адаптивная прозрачность подложки (подстройка под фон вокруг окна).
        # Ползунок frame_opacity выше при этом задаёт НИЖНЮЮ границу: адаптация
        # только поднимает прозрачность от неё к потолку на светлом фоне.
        self.adaptive_opacity_toggle = ToggleSwitch()
        cv.addWidget(
            self._option_row(
                t("ui.general.adaptive_opacity", "Адаптивная прозрачность фона"),
                self.adaptive_opacity_toggle,
                t(
                    "ui.general.adaptive_opacity_hint",
                    "Подложка темнеет на светлом фоне и прозрачнеет на тёмном — "
                    "текст всегда читаем. Ползунок выше задаёт нижнюю границу.",
                ),
            )
        )

        v.addWidget(card)

        card2, c2 = self._card(t("ui.general.behavior_title", "Поведение"))
        self.autocopy_toggle = ToggleSwitch()
        c2.addWidget(
            self._option_row(
                t("ui.general.autocopy", "Копировать перевод в буфер обмена"),
                self.autocopy_toggle,
                t(
                    "ui.general.autocopy_hint",
                    "Результат перевода всегда доступен по Ctrl+V.",
                ),
            )
        )
        self.streamer_toggle = ToggleSwitch()
        c2.addWidget(
            self._option_row(
                t(
                    "ui.general.streamer_mode",
                    "Режим стримера (скрывать перевод от OBS и скриншотов)",
                ),
                self.streamer_toggle,
                t(
                    "ui.general.streamer_hint",
                    "Если включено — перевод виден только вам, но не попадает на стримы и скриншоты.",
                ),
            )
        )
        self.streamer_toggle.toggled.connect(self._on_streamer_toggled)

        self.inplace_mouse_toggle = ToggleSwitch()
        c2.addWidget(
            self._option_row(
                t(
                    "ui.general.inplace_mouse",
                    "Управление мышью в In-Place (СКМ / ПКМ)",
                ),
                self.inplace_mouse_toggle,
                t(
                    "ui.general.inplace_mouse_hint",
                    "Пока плашки перевода видны на экране: СКМ — точечный перевод под курсором, "
                    "ПКМ — скрыть плашки. Использует глобальный опрос мыши Windows.",
                ),
            )
        )
        self.inplace_mouse_toggle.toggled.connect(self._on_inplace_mouse_toggled)
        v.addWidget(card2)
        v.addStretch(1)

        self.font_slider.valueChanged.connect(self._on_font_slider)
        self.frame_opacity_slider.valueChanged.connect(self._on_frame_opacity_slider)
        self.text_opacity_slider.valueChanged.connect(self._on_text_opacity_slider)
        self.adaptive_opacity_toggle.toggled.connect(self._on_adaptive_opacity)
        self.autocopy_toggle.toggled.connect(self._on_autocopy)
        return page

    def _on_theme_changed(self, ident):
        apply_theme(QApplication.instance(), ident)
        self._update_preview_font(
            self.font_slider.value()
        )  # перечитать цвет текста превью
        self.settings.set("theme", ident)
        self._saved_timer.start()

    def _on_overlay_mode_changed(self, mode):
        self.settings.set("overlay_mode", mode)
        self._saved_timer.start()

    def _on_font_slider(self, value):
        self.font_val.setText(str(value))
        self._update_preview_font(value)
        self.settings.set("font_size", value)
        self._saved_timer.start()

    def _on_auto_delay_slider(self, value):
        val = (value // 50) * 50  # округляем с шагом 50 мс
        self.auto_delay_val.setText(f"{val} мс")
        self.settings.set("auto_delay_ms", val)
        self._saved_timer.start()

    def _update_preview_font(self, size):
        self.preview_label.setStyleSheet(
            f"font-size: {int(size)}px; color: {PALETTE['text']};"
        )

    def _on_frame_opacity_slider(self, value):
        self.frame_opacity_val.setText(f"{value} %")
        self.settings.set("frame_opacity", value / 100.0)
        self._saved_timer.start()

    def _on_text_opacity_slider(self, value):
        self.text_opacity_val.setText(f"{value} %")
        self.settings.set("text_opacity", value / 100.0)
        self._saved_timer.start()

    def _on_adaptive_opacity(self, checked):
        self.settings.set("adaptive_opacity", bool(checked))
        self._saved_timer.start()

    def _on_autocopy(self, checked):
        self.settings.set("auto_copy", bool(checked))
        self._saved_timer.start()

    def _on_verbose_toggled(self, checked):
        self.settings.set("verbose_log", bool(checked))
        set_verbose(bool(checked))  # сразу применить к глобальному флагу logging_setup
        if checked:
            self.toast.show_toast(
                "Подробный лог включён — не забудь выключить после отладки", ms=4000
            )
        else:
            self._saved_timer.start()

    # ---------------- страница: Перевод ----------------

    def _page_translation(self):
        page, v = self._page()

        # ========================================================
        # Карточка 0: Языковая пара (Any-to-Any)
        # ========================================================
        card_lang, c_lang = self._card(t("ui.trans.pair_title", "Языковая пара"))

        # Подсказка о блокировке для Opus-MT
        self.lbl_lang_lock_hint = QLabel(
            "🔒 Opus-MT поддерживает только перевод с английского на русский (EN ➔ RU)"
        )
        self.lbl_lang_lock_hint.setObjectName("Hint")
        self.lbl_lang_lock_hint.setStyleSheet("color: #e08e45; font-size: 11px;")
        self.lbl_lang_lock_hint.setWordWrap(True)
        self.lbl_lang_lock_hint.hide()  # По умолчанию скрыта
        c_lang.addWidget(self.lbl_lang_lock_hint)

        pair_row = QWidget()
        pair_row.setObjectName("Row")
        p_lay = QHBoxLayout(pair_row)
        p_lay.setContentsMargins(0, 4, 0, 4)
        p_lay.setSpacing(10)

        # 1. Селектор исходного языка (С какого читаем)
        v_src = QVBoxLayout()
        v_src.setSpacing(4)
        lbl_src = QLabel(t("ui.trans.src_lang", "Исходный язык:"))
        lbl_src.setObjectName("Hint")
        self.combo_src_lang = QComboBox()
        self.combo_src_lang.setObjectName("LangCombo")
        self.combo_src_lang.setMinimumWidth(180)
        self.combo_src_lang.setMaxVisibleItems(14)

        # ФИКС МЕРЦАНИЯ И ПРОСВЕЧИВАНИЯ
        src_view = QListView()
        src_view.setUniformItemSizes(True)
        self.combo_src_lang.setView(src_view)
        if self.combo_src_lang.view().window():
            self.combo_src_lang.view().window().setWindowFlags(
                Qt.WindowType.Popup
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.NoDropShadowWindowHint
            )
        self.combo_src_lang.wheelEvent = lambda event: event.ignore()
        v_src.addWidget(lbl_src)
        v_src.addWidget(self.combo_src_lang)

        # 2. Кнопка быстрой смены мест (⇄)
        self.btn_swap_langs = QPushButton("⇄")
        self.btn_swap_langs.setObjectName("Ghost")
        self.btn_swap_langs.setToolTip("Поменять языки местами")
        self.btn_swap_langs.setFixedSize(36, 32)
        self.btn_swap_langs.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_swap_langs.clicked.connect(self._on_swap_langs_clicked)

        # 3. Селектор целевого языка (На какой переводим)
        v_dst = QVBoxLayout()
        v_dst.setSpacing(4)
        lbl_dst = QLabel(t("ui.trans.dst_lang", "Целевой язык:"))
        lbl_dst.setObjectName("Hint")
        self.combo_dst_lang = QComboBox()
        self.combo_dst_lang.setObjectName("LangCombo")
        self.combo_dst_lang.setMinimumWidth(180)
        self.combo_dst_lang.setMaxVisibleItems(14)

        # ФИКС МЕРЦАНИЯ И ПРОСВЕЧИВАНИЯ
        dst_view = QListView()
        dst_view.setUniformItemSizes(True)
        self.combo_dst_lang.setView(dst_view)
        if self.combo_dst_lang.view().window():
            self.combo_dst_lang.view().window().setWindowFlags(
                Qt.WindowType.Popup
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.NoDropShadowWindowHint
            )
        self.combo_dst_lang.wheelEvent = lambda event: event.ignore()
        v_dst.addWidget(lbl_dst)
        v_dst.addWidget(self.combo_dst_lang)

        # Заполняем оба списка 12 языками
        self._populate_lang_combos()

        p_lay.addLayout(v_src, 1)
        p_lay.addWidget(self.btn_swap_langs, 0, Qt.AlignmentFlag.AlignBottom)
        p_lay.addLayout(v_dst, 1)
        c_lang.addWidget(pair_row)

        # ========================================================
        # Баннер отсутствия языкового пакета Windows OCR (Внутри карточки языков)
        # ========================================================
        self.ocr_lang_warn_frame = QFrame()
        self.ocr_lang_warn_frame.setObjectName("OcrWarnFrame")
        self.ocr_lang_warn_frame.setStyleSheet("""
            QFrame#OcrWarnFrame {
                background-color: #201d1a;
                border: 1px solid #e08e45;
                border-radius: 9px;
            }
            QFrame#TerminalBox {
                background-color: #121110;
                border: 1px solid #3d3731;
                border-radius: 6px;
            }
            QLabel#TerminalText {
                font-family: 'Consolas', 'Courier New', monospace;
                font-size: 10.5px;
                color: #e08e45;
                background: transparent;
            }
            QPushButton#OcrPrimaryBtn {
                background-color: #e08e45;
                color: #1a1816;
                font-weight: 600;
                font-size: 12px;
                border: none;
                border-radius: 6px;
                padding: 6px 14px;
            }
            QPushButton#OcrPrimaryBtn:hover {
                background-color: #f59e0b;
            }
            QPushButton#OcrSecondaryBtn {
                background: rgba(255, 255, 255, 0.05);
                border: 1px solid rgba(255, 255, 255, 0.16);
                border-radius: 6px;
                color: #f2ede4;
                font-size: 12px;
                padding: 6px 12px;
            }
            QPushButton#OcrSecondaryBtn:hover {
                background: rgba(224, 142, 69, 0.2);
                border-color: #e08e45;
            }
        """)

        warn_v = QVBoxLayout(self.ocr_lang_warn_frame)
        warn_v.setContentsMargins(14, 12, 14, 12)
        warn_v.setSpacing(8)

        # 1. Заголовок
        self.lbl_ocr_warn_title = QLabel("⚠️ Пакет Windows OCR не установлен")
        self.lbl_ocr_warn_title.setStyleSheet(
            "font-weight: 600; color: #e08e45; font-size: 13px;"
        )
        warn_v.addWidget(self.lbl_ocr_warn_title)

        # 2. Пояснение без упоминания раскладок
        self.lbl_ocr_warn_text = QLabel()
        self.lbl_ocr_warn_text.setObjectName("Hint")
        self.lbl_ocr_warn_text.setWordWrap(True)
        self.lbl_ocr_warn_text.setStyleSheet(
            "color: #d6cfc7; font-size: 12px; line-height: 1.4;"
        )
        warn_v.addWidget(self.lbl_ocr_warn_text)

        # 3. Визуальный блок терминала (Bash / PowerShell)
        term_frame = QFrame()
        term_frame.setObjectName("TerminalBox")
        term_lay = QHBoxLayout(term_frame)
        term_lay.setContentsMargins(10, 7, 10, 7)

        self.lbl_terminal_code = QLabel()
        self.lbl_terminal_code.setObjectName("TerminalText")
        self.lbl_terminal_code.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        term_lay.addWidget(self.lbl_terminal_code, 1)

        warn_v.addWidget(term_frame)

        # 4. Пояснение под кодом
        lbl_hint_after = QLabel(
            "💡 Команда устанавливает ТОЛЬКО модуль OCR (без добавления лишней раскладки клавиатуры)."
        )
        lbl_hint_after.setObjectName("Hint")
        lbl_hint_after.setStyleSheet("color: #9c9388; font-size: 11px;")
        warn_v.addWidget(lbl_hint_after)

        # 5. Кнопки действий (все три в один ряд)
        warn_btn_row = QHBoxLayout()
        warn_btn_row.setContentsMargins(0, 4, 0, 0)
        warn_btn_row.setSpacing(8)

        # 1. Главная кнопка
        btn_run_ps = QPushButton("Установить в 1 клик")
        btn_run_ps.setObjectName("OcrPrimaryBtn")
        btn_run_ps.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_run_ps.clicked.connect(self._run_powershell_ocr_elevated)

        # 2. Кнопка копирования
        btn_copy = QPushButton("Скопировать")
        btn_copy.setObjectName("OcrSecondaryBtn")
        btn_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_copy.clicked.connect(self._copy_powershell_ocr_cmd)

        # 3. Кнопка проверки
        btn_recheck = QPushButton("Обновить статус")
        btn_recheck.setObjectName("OcrSecondaryBtn")
        btn_recheck.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_recheck.clicked.connect(self._on_recheck_ocr_lang)

        warn_btn_row.addWidget(btn_run_ps)
        warn_btn_row.addWidget(btn_copy)
        warn_btn_row.addWidget(btn_recheck)
        warn_btn_row.addStretch(1)
        warn_v.addLayout(warn_btn_row)

        self.ocr_lang_warn_frame.hide()
        c_lang.addWidget(self.ocr_lang_warn_frame)

        v.addWidget(card_lang)

        self.combo_src_lang.currentIndexChanged.connect(self._on_lang_combo_changed)
        self.combo_dst_lang.currentIndexChanged.connect(self._on_lang_combo_changed)

        # ========================================================
        # Карточка 1: Движок перевода
        # ========================================================
        card, cv = self._card(t("ui.trans.engine_title", "Движок перевода"))
        self.translator_seg = SegmentedControl(TRANSLATORS)
        cv.addWidget(self.translator_seg)

        self.translator_hint = QLabel()
        self.translator_hint.setObjectName("Hint")
        self.translator_hint.setWordWrap(True)
        cv.addWidget(self.translator_hint)

        # Виджет монитора VRAM (над комбобоксом и под описанием движка)
        self.vram_widget = QWidget()
        self.vram_widget.setObjectName("Row")
        vram_lay = QVBoxLayout(self.vram_widget)
        vram_lay.setContentsMargins(0, 6, 0, 6)
        vram_lay.setSpacing(4)

        vram_header = QHBoxLayout()
        vram_header.setContentsMargins(0, 0, 0, 0)
        self.lbl_vram_text = QLabel(t("ui.trans.vram", "Видеопамять (VRAM): —"))
        self.lbl_vram_text.setObjectName("Hint")
        self.lbl_vram_text.setStyleSheet("font-size: 11px; color: #9c9388;")
        vram_header.addWidget(self.lbl_vram_text)
        vram_header.addStretch(1)

        self.vram_bar = BusyBar()
        self.vram_bar.setFixedHeight(5)

        vram_lay.addLayout(vram_header)
        vram_lay.addWidget(self.vram_bar)
        cv.addWidget(self.vram_widget)

        # Таймер опроса VRAM каждые 3 секунды (работает ТОЛЬКО при открытых настройках)
        self._vram_timer = QTimer(self)
        self._vram_timer.setInterval(3000)
        self._vram_timer.timeout.connect(self._update_vram_monitor)

        # 1. Управление моделями Opus / NLLB (Статус + Кнопки)
        self.model_ctrl_row = QWidget()
        self.model_ctrl_row.setObjectName("Row")
        mch = QHBoxLayout(self.model_ctrl_row)
        mch.setContentsMargins(0, 4, 0, 0)
        mch.setSpacing(10)

        self.model_pill = StatusPill()
        self.model_pill.set_state(
            "off", t("ui.trans.model_not_loaded", "Локальная модель не загружена")
        )
        mch.addWidget(self.model_pill, 1)

        self.btn_download_model = QPushButton("⬇ Скачать модель")
        self.btn_download_model.setObjectName("Ghost")
        self.btn_download_model.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_download_model.clicked.connect(self._on_download_clicked)
        self.btn_download_model.hide()

        self.btn_delete_model = QPushButton("Удалить")
        self.btn_delete_model.setObjectName("Danger")
        self.btn_delete_model.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_delete_model.clicked.connect(self._on_delete_model_clicked)
        self.btn_delete_model.hide()

        mch.addWidget(self.btn_download_model)
        mch.addWidget(self.btn_delete_model)
        cv.addWidget(self.model_ctrl_row)

        self.model_bar = BusyBar()
        self.model_bar.hide()
        cv.addWidget(self.model_bar)

        self.model_hint = QLabel("")
        self.model_hint.setObjectName("Hint")
        self.model_hint.setWordWrap(True)
        self.model_hint.hide()
        cv.addWidget(self.model_hint)

        # --- Блок управления движком llama.cpp ---
        self.runtime_ctrl_row = QWidget()
        self.runtime_ctrl_row.setObjectName("Row")
        r_lay = QHBoxLayout(self.runtime_ctrl_row)
        r_lay.setContentsMargins(0, 6, 0, 0)
        r_lay.setSpacing(10)

        self.runtime_pill = StatusPill()
        r_lay.addWidget(self.runtime_pill, 1)

        self.btn_install_runtime = QPushButton("Установить движок для LLM")
        self.btn_install_runtime.setObjectName("Ghost")
        self.btn_install_runtime.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_install_runtime.clicked.connect(self._show_runtime_menu)
        r_lay.addWidget(self.btn_install_runtime)

        cv.addWidget(self.runtime_ctrl_row)

        self.runtime_bar = BusyBar()
        self.runtime_bar.hide()
        cv.addWidget(self.runtime_bar)

        self.runtime_hint = QLabel("")
        self.runtime_hint.setObjectName("Hint")
        self.runtime_hint.setWordWrap(True)
        self.runtime_hint.hide()
        cv.addWidget(self.runtime_hint)
        # ----------------------------------------

        # 2. Выбор GGUF файла (ComboBox + кнопка папки)
        self.gguf_select_row = QWidget()
        self.gguf_select_row.setObjectName("Row")
        gh = QHBoxLayout(self.gguf_select_row)
        gh.setContentsMargins(0, 6, 0, 0)
        gh.setSpacing(10)

        self.gguf_combo = QComboBox()
        self.gguf_combo.setObjectName("GgufCombo")
        self.gguf_combo.setMinimumWidth(220)
        self.gguf_combo.wheelEvent = lambda event: event.ignore()
        self.gguf_combo.currentIndexChanged.connect(self._on_gguf_combo_changed)

        self.btn_open_models_dir = QPushButton(
            t("ui.trans.models_folder", "📂 Папка models")
        )
        self.btn_open_models_dir.setObjectName("Ghost")
        self.btn_open_models_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_models_dir.clicked.connect(self._open_models_folder)

        gh.addWidget(QLabel(t("ui.trans.model_file", "Файл модели:")))
        gh.addWidget(self.gguf_combo, 1)
        gh.addWidget(self.btn_open_models_dir)
        cv.addWidget(self.gguf_select_row)

        # 3. Каталог проверенных GGUF-моделей
        self.catalog_frame = QFrame()
        self.catalog_frame.setObjectName("Card")
        cat_v = QVBoxLayout(self.catalog_frame)
        cat_v.setContentsMargins(12, 10, 12, 12)
        cat_v.setSpacing(8)

        lbl_cat_title = QLabel(
            t("ui.trans.catalog_title", "Каталог проверенных моделей GGUF")
        )
        lbl_cat_title.setStyleSheet(
            "font-weight: 600; color: #e08e45; font-size: 12px;"
        )
        cat_v.addWidget(lbl_cat_title)

        self.catalog_rows = {}
        from backend.llama_server import GGUF_CATALOG

        for item in GGUF_CATALOG:
            crow = self._build_catalog_item_row(item)
            cat_v.addWidget(crow)
            self.catalog_rows[item["filename"]] = crow

        cv.addWidget(self.catalog_frame)

        # 4. Общий кэш на диске
        cache_row = QWidget()
        cache_row.setObjectName("Row")
        ch = QHBoxLayout(cache_row)
        ch.setContentsMargins(0, 8, 0, 0)
        ch.setSpacing(10)

        self.lbl_cache_total = QLabel("Локальные модели на диске: 0 МБ")
        self.lbl_cache_total.setObjectName("Hint")
        self.lbl_cache_total.setToolTip(
            t(
                "ui.trans.cache_tooltip",
                "В Windows кэш может дублировать файлы и накапливать старые ревизии весов.\n"
                "Кнопка «Очистить весь кэш» позволяет легко сбросить все накопленные дубликаты.",
            )
        )
        ch.addWidget(self.lbl_cache_total, 1)

        self.btn_clear_all = QPushButton(t("ui.trans.clear_cache", "Очистить весь кэш"))
        self.btn_clear_all.setObjectName("Ghost")
        self.btn_clear_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_clear_all.clicked.connect(self._on_clear_all_cache_clicked)
        ch.addWidget(self.btn_clear_all)

        cv.addWidget(cache_row)

        self.translator_seg.valueChanged.connect(self._on_translator_changed)
        v.addWidget(card)

        # ========================================================
        # Карточка 2: Распознавание текста (OCR)
        # ========================================================
        card_ocr, c_ocr = self._card(
            t("ui.trans.ocr_title", "Распознавание текста (OCR)")
        )
        self.ocr_seg = SegmentedControl(OCR_ENGINES)
        c_ocr.addWidget(self.ocr_seg)

        self.ocr_hint = QLabel()
        self.ocr_hint.setObjectName("Hint")
        self.ocr_hint.setWordWrap(True)
        c_ocr.addWidget(self.ocr_hint)

        self.dir_seg = SegmentedControl(OCR_DIRECTIONS, vertical=True)
        self.dir_seg.setMinimumWidth(210)
        self.dir_row = self._option_row(
            t("ui.trans.ocr_direction", "Направление текста"),
            self.dir_seg,
            "Режим Tategaki (сверху-вниз, справа-налево) для японских новелл и манги.",
        )
        c_ocr.addWidget(self.dir_row)

        self.ocr_pill = StatusPill()
        c_ocr.addWidget(self.ocr_pill)

        self.ocr_seg.valueChanged.connect(self._on_ocr_changed)
        self.dir_seg.valueChanged.connect(self._on_dir_changed)
        v.addWidget(card_ocr)

        # ========================================================
        # Карточка 3: Производительность
        # ========================================================
        card2, c2 = self._card(t("ui.trans.perf_title", "Производительность"))
        self.gpu_toggle = ToggleSwitch()
        c2.addWidget(
            self._option_row(
                t("ui.trans.gpu", "Ускорение на GPU (NVIDIA CUDA)"),
                self.gpu_toggle,
                t(
                    "ui.trans.gpu_hint",
                    "Переключение перезапускает OCR-движок. Требуется CUDA.",
                ),
            )
        )

        self.gpu_pill = StatusPill()
        c2.addWidget(self.gpu_pill)

        self.gpu_bar = BusyBar()
        self.gpu_bar.hide()
        c2.addWidget(self.gpu_bar)
        self.gpu_toggle.toggled.connect(self._on_gpu_toggled)
        v.addWidget(card2)

        v.addStretch(1)
        return page

    def _update_cache_display(self):
        from backend.llama_server import GGUF_CATALOG, get_installed_models
        from backend.translators import (
            _MODEL_SPECS,
            ENGINE_QWEN,
            LOCAL_ENGINES,
            format_size,
            get_total_cache_size,
            is_model_cached,
        )

        engine = self.settings.get("translator", "google")
        total_size = get_total_cache_size()
        disk_lbl = t("ui.trans.disk_cache", "Локальные модели на диске:")
        self.lbl_cache_total.setText(f"{disk_lbl} {format_size(total_size)}")
        self.btn_clear_all.setEnabled(total_size > 0)

        # Режим Qwen / GGUF
        if engine == ENGINE_QWEN:
            self.model_ctrl_row.hide()
            self.runtime_ctrl_row.show()
            self.gguf_select_row.show()
            self.catalog_frame.show()

            # Обновляем статус рантайма через i18n
            active_lbl = t("ui.trans.runtime_active", "Движок llama.cpp:")
            missing_lbl = t(
                "ui.trans.runtime_missing", "Движок llama.cpp: не установлен"
            )
            change_lbl = t("ui.trans.runtime_change", "Сменить движок")
            install_lbl = t("ui.trans.runtime_install", "Установить движок")

            installed_backend = get_installed_backend()
            if installed_backend and installed_backend in BACKENDS_CONFIG:
                b_name = (
                    BACKENDS_CONFIG[installed_backend]["title"].split("(")[0].strip()
                )
                self.runtime_pill.set_state("ok", f"{active_lbl} {b_name}")
                self.btn_install_runtime.setText(change_lbl)
            else:
                self.runtime_pill.set_state("off", missing_lbl)
                self.btn_install_runtime.setText(install_lbl)

            installed = get_installed_models()
            installed_names = [m["filename"] for m in installed]

            # 1. Обновляем элементы комбобокса ТОЛЬКО если список файлов на диске реально изменился:
            current_items = [
                self.gguf_combo.itemText(i) for i in range(self.gguf_combo.count())
            ]
            if current_items != installed_names:
                self.gguf_combo.blockSignals(True)
                self.gguf_combo.clear()
                for m in installed:
                    self.gguf_combo.addItem(m["filename"])
                self.gguf_combo.blockSignals(False)

            # 2. Ищем сохранённую модель без чувствительности к регистру букв:
            cur_selected = str(self.settings.get("selected_gguf", "")).strip()
            match_idx = -1
            for i in range(self.gguf_combo.count()):
                if self.gguf_combo.itemText(i).lower() == cur_selected.lower():
                    match_idx = i
                    break

            self.gguf_combo.blockSignals(True)
            if match_idx >= 0:
                self.gguf_combo.setCurrentIndex(match_idx)
            elif self.gguf_combo.count() > 0:
                self.gguf_combo.setCurrentIndex(0)
                self.settings.set("selected_gguf", self.gguf_combo.currentText())
            self.gguf_combo.blockSignals(False)

            # 3. Обновляем кнопки каталога (Скачать / Удалить)
            for item in GGUF_CATALOG:
                fn = item["filename"]
                row = self.catalog_rows.get(fn)
                if row:
                    is_inst = any(
                        fn.lower() == name.lower() for name in installed_names
                    )
                    row._btn_dl.setVisible(not is_inst)
                    row._btn_del.setVisible(is_inst)

            return

        # Стандартный режим Opus / NLLB
        self.runtime_ctrl_row.hide()
        self.runtime_bar.hide()
        self.runtime_hint.hide()
        self.gguf_select_row.hide()
        self.catalog_frame.hide()

        if engine not in LOCAL_ENGINES:
            self.model_ctrl_row.hide()
            self.btn_download_model.hide()
            self.btn_delete_model.hide()
            return

        self.model_ctrl_row.show()
        is_cached, size = is_model_cached(engine)
        spec = _MODEL_SPECS.get(engine, {})
        approx = spec.get("approx_size", "")

        dl_btn_txt = t("btn.download", "⬇ Скачать")
        del_btn_txt = t("btn.delete", "Удалить")
        ready_txt = t("ui.trans.model_ready", "Скачана и готова")
        missing_txt = t("ui.trans.model_missing", "Не скачана")

        if is_cached:
            self.model_pill.set_state("ok", f"{ready_txt} ({format_size(size)})")
            self.btn_download_model.hide()
            self.btn_delete_model.setText(del_btn_txt)
            self.btn_delete_model.show()
        else:
            self.model_pill.set_state("off", f"{missing_txt} ({approx})")
            self.btn_download_model.setText(f"{dl_btn_txt} ({approx})")
            self.btn_download_model.show()
            self.btn_delete_model.hide()

    def _on_download_clicked(self):
        engine = self.settings.get("translator", "opus")
        self.btn_download_model.setEnabled(False)
        self.download_model_requested.emit(engine)

    def _on_delete_model_clicked(self):
        from backend.translators import ENGINE_LABELS, format_size, is_model_cached

        engine = self.settings.get("translator", "opus")
        _, size = is_model_cached(engine)
        title = ENGINE_LABELS.get(engine, engine)

        ans = QMessageBox.question(
            self,
            "Удаление модели",
            f"Удалить локальную модель {title} ({format_size(size)}) с диска?\n"
            f"При следующем использовании её потребуется скачать заново.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.delete_model_requested.emit(engine)

    def _on_clear_all_cache_clicked(self):
        from backend.translators import format_size, get_total_cache_size

        total = get_total_cache_size()
        ans = QMessageBox.question(
            self,
            "Очистка кэша",
            f"Удалить все скачанные локальные модели ({format_size(total)})?\n"
            f"Кэш будет полностью очищен.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.clear_all_cache_requested.emit()

    def model_finished(self, state, message):
        self.model_bar.hide()
        self.model_hint.hide()
        self.btn_download_model.setEnabled(True)
        self.model_pill.set_state(state, message)
        self._update_cache_display()

    def _on_translator_changed(self, ident):
        self.translator_hint.setText(get_translator_hint(ident))
        self.settings.set("translator", ident)
        self._update_lang_lock_state()
        self._saved_timer.start()
        # TODO(этап 2): контроллер подписан на settings.changed('translator')
        # и в QThread загрузит/выгрузит локальную модель (с прогрессом в gpu_bar).

    def _on_ocr_changed(self, ident):
        self.ocr_hint.setText(get_ocr_hint(ident))
        self.settings.set("ocr_engine", ident)
        self.dir_row.setVisible(ident == "rapidocr")
        self._update_ocr_lang_warning()
        self._saved_timer.start()

    def on_active_ocr_changed(self, engine_id: str):
        """Реагирует на фактическую смену движка под капотом (например, при авто-откате)."""
        self.dir_row.setVisible(engine_id == "rapidocr")

    def _on_dir_changed(self, ident):
        self.settings.set("ocr_direction", ident)
        self._saved_timer.start()

    def _on_gpu_toggled(self, checked):
        self.settings.set("gpu", bool(checked))
        gpu_txt = (
            t("ui.trans.gpu_active", "GPU: ускорение активно")
            if checked
            else t("ui.trans.gpu_cpu_mode", "CPU: стандартный режим")
        )
        self.gpu_pill.set_state("ok" if checked else "off", gpu_txt)
        self._saved_timer.start()

    def gpu_apply_finished(self, success: bool, is_gpu: bool, message: str = ""):
        """Шов для бэкенда: OCR-воркер закончил переключение."""
        self.gpu_toggle.setEnabled(self._gpu_available)
        self.gpu_bar.hide()
        self.gpu_toggle.blockSignals(True)
        self.gpu_toggle.setChecked(bool(is_gpu))
        self.gpu_toggle.blockSignals(False)
        if success and is_gpu:
            self.gpu_pill.set_state(
                "ok", t("ui.trans.gpu_active", "GPU: ускорение активно")
            )
        elif success:
            self.gpu_pill.set_state(
                "off", t("ui.trans.gpu_cpu_mode", "CPU: стандартный режим")
            )
        else:
            err_pfx = t("ui.trans.error_prefix", "Ошибка:")
            self.gpu_pill.set_state("error", f"{err_pfx} {message}")

        # ---------------- статус локальной модели (швы для контроллера) ----------------

    def model_load_started(self):
        self.model_pill.set_state(
            "busy", t("ui.trans.model_loading", "Загрузка локальной модели…")
        )
        self.model_hint.show()
        self.model_hint.setText(t("ui.trans.preparing", "Подготовка…"))
        self.model_bar.show()
        self.model_bar.start_indeterminate()

    def model_progress(self, percent, label):
        if not self.model_bar.isVisible():
            self.model_bar.show()
            self.model_hint.show()
        if percent < 0:
            self.model_bar.start_indeterminate()
        else:
            self.model_bar.set_value(percent)
        self.model_hint.setText(label)

    def _show_runtime_menu(self):
        """Умное меню выбора бэкенда с проверкой железа и отметкой активного."""
        menu = QMenu(self)
        best = detect_best_backend()
        best_title = (
            BACKENDS_CONFIG.get(best, {}).get("title", best).split("(")[0].strip()
        )
        current_backend = get_installed_backend()

        # 1. Автоопределение
        act_auto = menu.addAction(f"Авто: {best_title} (Рекомендуется)")
        act_auto.triggered.connect(lambda: self.install_runtime_requested.emit(best))
        menu.addSeparator()

        # 2. Список доступных бэкендов
        for b_id, cfg in BACKENDS_CONFIG.items():
            supported, reason = is_backend_supported(b_id)
            title = cfg["title"]
            is_active = b_id == current_backend

            # Формируем читаемую подпись
            if is_active:
                label = f"✓ {title} (Установлен)"
            elif not supported:
                label = f"  {title} (Недоступно: {reason})"
            else:
                label = f"  {title}"

            act = menu.addAction(label)

            if not supported:
                # Если железо не поддерживает — выключаем пункт и вешаем подсказку
                act.setEnabled(False)
                act.setToolTip(f"Невозможно запустить: {reason}")
            else:
                act.triggered.connect(
                    lambda _=False, b=b_id: self.install_runtime_requested.emit(b)
                )

        self.btn_install_runtime.setEnabled(True)

        # Выравнивание строго под кнопкой по правому краю
        menu_width = menu.sizeHint().width()
        btn_pos = self.btn_install_runtime.mapToGlobal(QPoint(0, 0))
        x = btn_pos.x() + self.btn_install_runtime.width() - menu_width
        y = btn_pos.y() + self.btn_install_runtime.height() + 4

        menu.exec(QPoint(x, y))

    def runtime_load_started(self):
        self.runtime_pill.set_state(
            "busy", t("ui.trans.runtime_installing", "Установка движка…")
        )
        self.btn_install_runtime.setEnabled(False)
        self.runtime_hint.show()
        self.runtime_hint.setText(t("ui.trans.preparing", "Подготовка…"))
        self.runtime_bar.show()
        self.runtime_bar.start_indeterminate()

    def runtime_progress(self, percent: int, label: str):
        if not self.runtime_bar.isVisible():
            self.runtime_bar.show()
            self.runtime_hint.show()
        if percent < 0:
            self.runtime_bar.start_indeterminate()
        else:
            self.runtime_bar.set_value(percent)
        self.runtime_hint.setText(label)

    def runtime_finished(self, backend_id: str):
        self.runtime_bar.hide()
        self.runtime_hint.hide()
        self.btn_install_runtime.setEnabled(True)
        self._update_cache_display()

    def runtime_failed(self, backend_id: str, error: str):
        self.runtime_bar.hide()
        err_pfx = t("ui.trans.error_prefix", "Ошибка:")
        self.runtime_hint.setText(f"{err_pfx} {error}")
        self.runtime_hint.show()
        self.btn_install_runtime.setEnabled(True)
        self.runtime_pill.set_state(
            "error", t("ui.trans.runtime_failed", "Сбой установки")
        )

    def model_loaded(self, engine_id):
        pfx = t("ui.trans.model_ready_prefix", "Модель готова:")
        self.model_finished("ok", f"{pfx} {ENGINE_LABELS.get(engine_id, engine_id)}")

    def model_failed(self, engine_id, error):
        pfx = t("ui.trans.model_failed_prefix", "Ошибка загрузки модели:")
        self.model_finished("error", f"{pfx} {error}")

    def set_gpu_available(self, available: bool):
        """Вызывается, когда OCR-воркер проверил наличие CUDA."""
        self._gpu_available = bool(available)
        if available:
            self.gpu_toggle.setEnabled(True)
            self.gpu_toggle.setToolTip("")
            return
        self.gpu_toggle.blockSignals(True)
        self.gpu_toggle.setChecked(False)
        self.gpu_toggle.setEnabled(False)
        self.gpu_toggle.blockSignals(False)
        self.gpu_toggle.setToolTip(
            t("ui.trans.gpu_cuda_missing", "CUDA не обнаружена — доступен только CPU")
        )

    # ---------------- страница: Горячие клавиши ----------------
    def _page_hotkeys(self):
        page, v = self._page()
        card, cv = self._card(t("ui.hotkeys.title", "Горячие клавиши"))

        hint = QLabel(
            t(
                "ui.hotkeys.hint",
                "Кликните по кнопке и нажмите новое сочетание. Esc — отмена. "
                "Нужен Ctrl или Alt (либо F-клавиша).",
            )
        )
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        cv.addWidget(hint)

        self.recorders = {}
        for action, title in self.HOTKEY_ACTIONS:
            rec = HotkeyRecorder()
            rec.sequenceCaptured.connect(
                lambda label, mods, vk, a=action: self._apply_hotkey(a, label, mods, vk)
            )
            self.recorders[action] = rec
            cv.addWidget(self._option_row(title, rec))

        reset_row = QWidget()
        reset_row.setObjectName("Row")
        rh = QHBoxLayout(reset_row)
        rh.setContentsMargins(0, 0, 0, 0)
        rh.addStretch(1)
        btn_reset = QPushButton(t("ui.hotkeys.reset", "Вернуть стандартные"))
        btn_reset.setObjectName("Ghost")
        btn_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_reset.clicked.connect(self._reset_hotkeys)
        rh.addWidget(btn_reset)
        cv.addWidget(reset_row)

        v.addWidget(card)
        v.addStretch(1)
        return page

    def _apply_hotkey(self, action, label, mods, vk):
        rec = self.recorders[action]
        old = dict(self.settings.get("hotkeys")[action])

        conflict = next(
            (
                a
                for a, hk in self.settings.get("hotkeys").items()
                if a != action and hk["mods"] == mods and hk["vk"] == vk
            ),
            None,
        )
        if conflict:
            rec.set_display(old["label"])
            rec.show_error(
                f"Уже занято: «{self._action_titles.get(conflict, conflict)}»"
            )
            return

        self.hotkeys.unregister(action)
        if self.hotkeys.register(action, mods, vk):
            self.settings.set_hotkey(action, label, mods, vk)
            self._saved_timer.start()
        else:
            self.hotkeys.register(action, old["mods"], old["vk"])
            rec.set_display(old["label"])
            rec.show_error("Сочетание занято другой программой")

    def _reset_hotkeys(self):
        self.hotkeys.shutdown()
        self.settings.reset_defaults(["hotkeys"])  # changed -> обновит рекордеры
        report = self.hotkeys.apply_all(self.settings.get("hotkeys"))
        if not all(report.values()):
            self.toast.show_toast(
                "Часть стандартных сочетаний занята другими программами"
            )
        else:
            self._saved_timer.start()

    def _page_advanced(self):
        page, v = self._page()

        # ========================================================
        # Карточка 1: Процессор и нейросети
        # ========================================================
        card_cpu, c_cpu = self._card(t("ui.adv.cpu_title", "Процессор и нейросети"))

        import os

        total_cores = os.cpu_count() or 4
        # os.cpu_count() может вернуть None в песочницах/контейнерах;
        # используем уже защищённый total_cores, иначе None // 2 роняет TypeError.
        self._auto_threads = max(1, (total_cores // 2) - 1)

        # 1. Заголовок
        lbl_threads = QLabel(t("ui.adv.threads", "Потоки процессора (CPU Threads)"))
        c_cpu.addWidget(lbl_threads)

        # 2. Полноразмерный слайдер + значение
        s_row = QHBoxLayout()
        s_row.setContentsMargins(0, 0, 0, 0)
        s_row.setSpacing(12)

        self.threads_slider = QSlider(Qt.Orientation.Horizontal)
        self.threads_slider.setRange(0, total_cores)  # 0 = Авто
        self.threads_slider.setSingleStep(1)

        self.threads_val = QLabel("Авто")
        self.threads_val.setObjectName("Hint")
        self.threads_val.setFixedWidth(75)
        self.threads_val.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

        s_row.addWidget(self.threads_slider, 1)
        s_row.addWidget(self.threads_val)
        c_cpu.addLayout(s_row)

        # 3. Развернутое описание под слайдером на всю ширину
        thl = QLabel(
            t(
                "ui.adv.threads_hint",
                "Выделенные ядра для нейросети. 'Авто' оставляет половину ядер процессора для системы и игр (левое положение).\n"
                "⚠️ Внимание: изменение значения перезапускает локальный сервер нейросети (занимает 1–3 сек).",
            )
        )
        thl.setObjectName("Hint")
        thl.setWordWrap(True)
        c_cpu.addWidget(thl)
        v.addWidget(card_cpu)

        # ========================================================
        # Карточка 2: Авто-режим захвата
        # ========================================================
        card_auto, c_auto = self._card(t("ui.adv.auto_title", "Авто-режим захвата"))

        # 1. Заголовок
        lbl_delay = QLabel(t("ui.adv.delay", "Задержка распознавания (Дебаунс)"))
        c_auto.addWidget(lbl_delay)

        # 2. Полноразмерный слайдер + значение
        d_row = QHBoxLayout()
        d_row.setContentsMargins(0, 0, 0, 0)
        d_row.setSpacing(12)

        self.auto_delay_slider = QSlider(Qt.Orientation.Horizontal)
        self.auto_delay_slider.setRange(200, 2000)
        self.auto_delay_slider.setSingleStep(50)

        self.auto_delay_val = QLabel("800 мс")
        self.auto_delay_val.setObjectName("Hint")
        self.auto_delay_val.setFixedWidth(75)
        self.auto_delay_val.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

        d_row.addWidget(self.auto_delay_slider, 1)
        d_row.addWidget(self.auto_delay_val)
        c_auto.addLayout(d_row)

        # 3. Описание снизу
        dhl = QLabel(
            t(
                "ui.adv.delay_hint",
                "Пауза для стабилизации текста перед отправкой для перевода (200–2000 мс).",
            )
        )
        dhl.setObjectName("Hint")
        dhl.setWordWrap(True)
        c_auto.addWidget(dhl)
        v.addWidget(card_auto)

        # ========================================================
        # Карточка 3: Диагностика и логирование
        # ========================================================
        card_diag, c_diag = self._card(t("ui.adv.diag_title", "Диагностика"))
        self.verbose_toggle = ToggleSwitch()
        c_diag.addWidget(
            self._option_row(
                t("ui.adv.verbose", "Подробный лог (для отладки)"),
                self.verbose_toggle,
                t(
                    "ui.adv.verbose_hint",
                    "В app.log пишется полный текст OCR и переводов без обрезки."
                    "Включайте только при поиске ошибок.",
                ),
            )
        )
        v.addWidget(card_diag)

        # Подключаем сигналы
        # Создаем таймер отложенного применения (debounce) для потоков CPU
        self._threads_timer = QTimer(self)
        self._threads_timer.setSingleShot(True)
        self._threads_timer.setInterval(
            1000
        )  # Ждем 1 сек после остановки слайдера для кол-ва ядер CPU
        self._threads_timer.timeout.connect(self._apply_threads_setting)

        # Текст на слайдере меняем на лету, а сервер перезапускаем ТОЛЬКО при отпускании мыши
        self.threads_slider.valueChanged.connect(self._on_threads_slider_changed)
        self.threads_slider.sliderReleased.connect(self._apply_threads_setting)
        self.auto_delay_slider.valueChanged.connect(self._on_auto_delay_slider)
        self.verbose_toggle.toggled.connect(self._on_verbose_toggled)

        v.addStretch(1)
        return page

    def _update_threads_display(self, value):
        """Мгновенно обновляет подпись рядом со слайдером без лагов."""
        if value == 0:
            self.threads_val.setText(f"Авто ({getattr(self, '_auto_threads', 4)})")
        else:
            self.threads_val.setText(f"{value} яд.")

    def _on_threads_slider_changed(self, value):
        """Срабатывает при движении: обновляет текст и взводит таймер."""
        self._update_threads_display(value)
        # Если юзер еще двигает ползунок — перезапуск откладывается
        self._threads_timer.start()

    def _apply_threads_setting(self):
        """Применяет настройку ТОЛЬКО когда юзер остановился или отпустил мышь."""
        self._threads_timer.stop()
        new_val = self.threads_slider.value()
        current_saved = self.settings.get("cpu_threads", 0)

        # ЗАЩИТА: если покрутил туда-обратно и вернул то же значение — сервер НЕ трогаем!
        if new_val == current_saved:
            return

        self.settings.set("cpu_threads", new_val)
        self._saved_timer.start()

    # ---------------- страница: О программе ----------------
    def _page_about(self):
        page, v = self._page()
        card, cv = self._card(t("ui.about.title", "О программе"))

        cv.addWidget(QLabel(f"ScreenTale {APP_VERSION}"))
        cv.addWidget(
            QLabel(f"Python {os.sys.version.split()[0]} · PySide6 · Qt {qVersion()}")
        )

        btns = QWidget()
        btns.setObjectName("Row")
        bh = QHBoxLayout(btns)
        bh.setContentsMargins(0, 0, 0, 0)
        b_folder = QPushButton(t("ui.about.open_folder", "Открыть папку приложения"))
        b_folder.setObjectName("Ghost")
        b_folder.clicked.connect(lambda: os.startfile(get_app_dir()))
        b_sysinfo = QPushButton(
            t("ui.about.copy_sysinfo", "Скопировать данные о системе")
        )
        b_sysinfo.setObjectName("Ghost")
        b_sysinfo.clicked.connect(self._copy_sysinfo)
        bh.addWidget(b_folder)
        bh.addWidget(b_sysinfo)
        bh.addStretch(1)
        cv.addWidget(btns)

        # 🥚 Пасхалка: карточка благодарности тестировщику
        card_thanks, cv_thanks = self._card(
            t("ui.about.thanks_title", "Особая благодарность")
        )
        thanks = QLabel(
            t(
                "ui.about.thanks_text",
                "Главному тестировщику — за выдержку, мужество и страдания в версии 0.4.",
            )
        )
        thanks.setObjectName("Hint")
        thanks.setWordWrap(True)
        cv_thanks.addWidget(thanks)

        v.addWidget(card)
        v.addWidget(card_thanks)
        v.addStretch(1)
        return page

    def _copy_sysinfo(self):
        from PySide6 import __version__ as pyside_ver

        QApplication.instance().clipboard().setText(
            f"ScreenTale {APP_VERSION}\n"
            f"Python: {os.sys.version.split()[0]}\n"
            f"PySide6: {pyside_ver}\nQt: {qVersion()}"
        )
        self.toast.show_toast("Скопировано в буфер обмена")

    # ---------------- реакция на settings.changed ----------------
    def _sync_from_settings(self):
        self.theme_seg.set_value(self.settings.get("theme", "dark"))
        self._on_setting_changed("font_size", self.settings.get("font_size"))
        self._on_setting_changed(
            "frame_opacity", self.settings.get("frame_opacity", 0.78)
        )
        self._on_setting_changed("text_opacity", self.settings.get("text_opacity", 1.0))
        self._on_setting_changed(
            "adaptive_opacity", self.settings.get("adaptive_opacity", False)
        )
        self._on_setting_changed("auto_copy", self.settings.get("auto_copy"))
        self._on_setting_changed("translator", self.settings.get("translator"))
        self._on_setting_changed("hotkeys", self.settings.get("hotkeys"))
        self._on_setting_changed("verbose_log", self.settings.get("verbose_log"))
        self._on_setting_changed(
            "auto_delay_ms", self.settings.get("auto_delay_ms", 800)
        )
        self._on_setting_changed(
            "streamer_mode", self.settings.get("streamer_mode", False)
        )
        self._on_setting_changed(
            "inplace_mouse_actions", self.settings.get("inplace_mouse_actions", True)
        )
        is_gpu = bool(self.settings.get("gpu"))
        self.gpu_toggle.blockSignals(True)
        self.gpu_toggle.setChecked(is_gpu)
        self.gpu_toggle.blockSignals(False)
        gpu_txt = (
            t("ui.trans.gpu_active", "GPU: ускорение активно")
            if is_gpu
            else t("ui.trans.gpu_cpu_mode", "CPU: стандартный режим")
        )
        self.gpu_pill.set_state(
            "ok" if is_gpu else "off",
            gpu_txt,
        )
        self._update_cache_display()
        # NOTE: ранее _on_setting_changed("ocr_engine", ...) вызывался дважды
        # подряд (один раз напрямую, второй — через current_ocr). Это двойная
        # работа: перерисовка OCR-хинта и проверка предупреждения о языке.
        current_ocr = self.settings.get("ocr_engine", "windows")
        self._on_setting_changed("ocr_engine", current_ocr)
        self._on_setting_changed(
            "ocr_direction", self.settings.get("ocr_direction", "horizontal")
        )
        self.dir_row.setVisible(current_ocr == "rapidocr")
        self._on_setting_changed("src_lang", self.settings.get("src_lang", "en"))
        self._on_setting_changed("dst_lang", self.settings.get("dst_lang", "ru"))
        self._on_setting_changed("cpu_threads", self.settings.get("cpu_threads", 0))
        self._update_lang_lock_state()
        self._update_ocr_lang_warning()
        self.mode_seg.set_value(self.settings.get("overlay_mode", "chat"))
        self._update_ui_lang_button_text()

    def _on_setting_changed(self, key, value):
        if key == "font_size":
            self.font_slider.blockSignals(True)
            self.font_slider.setValue(int(value))
            self.font_val.setText(str(value))
            self.font_slider.blockSignals(False)
            self._update_preview_font(int(value))
        elif key == "auto_copy":
            self.autocopy_toggle.blockSignals(True)
            self.autocopy_toggle.setChecked(bool(value))
            self.autocopy_toggle.blockSignals(False)
        elif key == "translator":
            self.translator_seg.set_value(value)
            self.translator_hint.setText(get_translator_hint(value))
            self._update_cache_display()
        elif key == "hotkeys" or key.startswith("hotkeys."):
            hks = self.settings.get("hotkeys")
            for action, rec in self.recorders.items():
                rec.set_display(hks.get(action, {}).get("label", "—"))
        elif key == "verbose_log":
            self.verbose_toggle.blockSignals(True)
            self.verbose_toggle.setChecked(bool(value))
            self.verbose_toggle.blockSignals(False)
            set_verbose(bool(value))
        elif key == "auto_delay_ms":
            val = int(value)
            self.auto_delay_slider.blockSignals(True)
            self.auto_delay_slider.setValue(val)
            self.auto_delay_val.setText(f"{val} мс")
            self.auto_delay_slider.blockSignals(False)
        elif key == "ocr_engine":
            self._update_ocr_lang_warning()
            self.ocr_seg.set_value(value)
            self.ocr_hint.setText(get_ocr_hint(value))
            self.dir_row.setVisible(value == "rapidocr")
        elif key == "ocr_direction":
            self.dir_seg.set_value(value)
        elif key == "language_pair":
            src, dst = value
            self._update_ocr_lang_warning()

            # Обновляем комбобокс исходящего языка
            idx_src = self.combo_src_lang.findData(src)
            if idx_src >= 0:
                self.combo_src_lang.blockSignals(True)
                self.combo_src_lang.setCurrentIndex(idx_src)
                self.combo_src_lang.blockSignals(False)

            # Обновляем комбобокс целевого языка
            idx_dst = self.combo_dst_lang.findData(dst)
            if idx_dst >= 0:
                self.combo_dst_lang.blockSignals(True)
                self.combo_dst_lang.setCurrentIndex(idx_dst)
                self.combo_dst_lang.blockSignals(False)

        elif key == "cpu_threads":
            val = int(value)
            self.threads_slider.blockSignals(True)
            self.threads_slider.setValue(val)
            self._update_threads_display(val)
            self.threads_slider.blockSignals(False)
            if val == 0:
                self.threads_val.setText(f"Авто ({getattr(self, '_auto_threads', 4)})")
            else:
                self.threads_val.setText(f"{val} яд.")
            self.threads_slider.blockSignals(False)
        elif key == "frame_opacity":
            pct = round(float(value) * 100)
            self.frame_opacity_slider.blockSignals(True)
            self.frame_opacity_slider.setValue(pct)
            self.frame_opacity_val.setText(f"{pct} %")
            self.frame_opacity_slider.blockSignals(False)
        elif key == "text_opacity":
            pct = round(float(value) * 100)
            self.text_opacity_slider.blockSignals(True)
            self.text_opacity_slider.setValue(pct)
            self.text_opacity_val.setText(f"{pct} %")
            self.text_opacity_slider.blockSignals(False)
        elif key == "adaptive_opacity":
            self.adaptive_opacity_toggle.blockSignals(True)
            self.adaptive_opacity_toggle.setChecked(bool(value))
            self.adaptive_opacity_toggle.blockSignals(False)
        elif key == "streamer_mode":
            self.streamer_toggle.blockSignals(True)
            self.streamer_toggle.setChecked(bool(value))
            self.streamer_toggle.blockSignals(False)
        elif key == "inplace_mouse_actions":
            self.inplace_mouse_toggle.blockSignals(True)
            self.inplace_mouse_toggle.setChecked(bool(value))
            self.inplace_mouse_toggle.blockSignals(False)
        elif key == "overlay_mode":
            self.mode_seg.set_value(value)

    # ---------------- служебное ----------------
    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.toast.reposition()

    def closeEvent(self, event):
        if self._hide_on_close:
            event.ignore()
            self.hide()
        else:
            event.accept()

    def _show_game_picker_menu(self):
        """Открывает меню запущенных окон для привязки (как в Discord)."""
        menu = QMenu(self)
        windows = get_running_games()
        icon_provider = QFileIconProvider()

        # 1. Сброс привязки
        act_reset = menu.addAction(
            t("sidebar.pin_reset", "Работать по всему экрану (Сброс)")
        )
        act_reset.triggered.connect(lambda: self._select_game_target(None))
        menu.addSeparator()

        menu.addSection(t("sidebar.running_games", "Запущенные игры и окна:"))

        if not windows:
            act_empty = menu.addAction(
                t("sidebar.no_windows", "  (Нет доступных окон)")
            )
            act_empty.setEnabled(False)
        else:
            for w in windows:
                short_title = w.title if len(w.title) <= 28 else w.title[:25] + "..."
                label = f"{short_title} ({w.exe_name})"

                # Извлекаем иконку напрямую из .exe файла!
                try:
                    icon = icon_provider.icon(QFileInfo(w.exe_path))
                except Exception:
                    icon = QIcon()  # Если иконки нет, будет просто пустое место

                act = menu.addAction(icon, label)
                act.triggered.connect(
                    lambda _=False, win=w: self._select_game_target(win)
                )

        pos = self.btn_game_profile.mapToGlobal(QPoint(0, 0))
        menu.exec(pos + QPoint(0, -menu.sizeHint().height() - 4))

    def _show_ui_lang_menu(self):
        """Открывает меню доступных языков интерфейса (сканирует папку locales/)."""
        menu = QMenu(self)
        available_langs = get_available_ui_languages()
        cur_lang = self.settings.get("ui_lang", "auto")

        # 1. Автоматический системный язык
        is_auto = cur_lang == "auto"
        act_auto = menu.addAction(
            f"{'✓ ' if is_auto else '   '}Авто (Системный) / Auto"
        )
        act_auto.triggered.connect(lambda: self._select_ui_lang("auto"))
        menu.addSeparator()

        menu.addSection("Доступные локализации:")

        # 2. Список найденных языков из locales/
        for code, name in available_langs:
            is_active = cur_lang == code
            prefix = "✓ " if is_active else "   "
            act = menu.addAction(f"{prefix}{name}")
            if is_active:
                act.setEnabled(False)
            else:
                act.triggered.connect(lambda _=False, c=code: self._select_ui_lang(c))

        # Выравниваем меню над кнопкой
        pos = self.btn_ui_lang.mapToGlobal(QPoint(0, 0))
        menu.exec(pos + QPoint(0, -menu.sizeHint().height() - 4))

    def _select_ui_lang(self, code: str):
        self.settings.set("ui_lang", code)
        self._saved_timer.start()

        effective_code = detect_system_ui_lang() if code == "auto" else code
        load_locale(effective_code)

        # 1. Обновляем текст на кнопке языка
        self._update_ui_lang_button_text()

        # 2. Обновляем названия языков в выпадающих списках прямо сейчас!
        if hasattr(self, "combo_src_lang") and hasattr(self, "combo_dst_lang"):
            self._populate_lang_combos()

        # 3. Если игра не привязана — обновляем надпись кнопки привязки
        if not self.settings.get("pinned_exe"):
            self.btn_game_profile.setText(t("sidebar.pin_game", "Привязать к игре ▾"))

        self.toast.show_toast(
            "Language changed! Restart the app for full translation."
            if effective_code == "en"
            else "Язык интерфейса изменён! Для полного применения перезапустите программу.",
            ms=3500,
        )

    def _update_ui_lang_button_text(self):
        """Обновляет подпись кнопки в сайдбаре."""
        cur = self.settings.get("ui_lang", "auto")
        if cur == "auto":
            self.btn_ui_lang.setText("Авто (Язык) ▾")
        else:
            langs = dict(get_available_ui_languages())
            label = langs.get(cur, cur.upper())
            self.btn_ui_lang.setText(f"{label} ▾")

    def _select_game_target(self, win: WindowInfo | None):
        """Сохраняет выбранную игру и уведомляет контроллер."""
        if win:
            self.btn_game_profile.setText(f"🟢 {win.exe_name[:12]} ▾")
            self.btn_game_profile.setToolTip(
                f"{t('toast.pinned_to', 'Привязано к окну:')}\n{win.title} ({win.exe_name})"
            )
            self.btn_game_profile.set_pinned(True)
            self.btn_game_profile.setStyleSheet("""
                QPushButton {
                    border: 1px solid #4ade80;
                    color: #4ade80;
                    background: rgba(74, 222, 128, 0.08);
                    font-weight: 600;
                    border-radius: 8px;
                    padding: 6px 12px;
                }
                QPushButton:hover {
                    background: rgba(74, 222, 128, 0.16);
                }
            """)
            # C1+C2: ранее писали pinned_exe/pinned_hwnd в SettingsManager
            # через set(save=False) — это создавало фантомные ключи вне схемы
            # (DEFAULTS их не объявляет, _load их не читает). Теперь контроллер
            # ловит window_pinned и сам обновляет self._pinned_hwnd/exe.
            self.settings.changed.emit("window_pinned", win)
            self.toast.show_toast(
                t("toast.pinned_to", "Привязано к окну: {exe}").replace(
                    "{exe}", win.exe_name
                )
            )
        else:
            self.btn_game_profile.setText(t("sidebar.pin_game", "Привязать к игре ▾"))
            self.btn_game_profile.setToolTip(
                t(
                    "sidebar.pin_game_tip",
                    "Привязать оверлей к окну игры (авто-скрытие при Alt+Tab)",
                )
            )
            self.btn_game_profile.setStyleSheet("")
            self.btn_game_profile.set_pinned(False)

            self.settings.changed.emit("window_pinned", None)
            self.toast.show_toast(
                t("toast.pin_reset", "Привязка сброшена (режим всего экрана)")
            )

    def _handle_exit(self):
        # force_save() — синхронная запись на диск. save() взводит debounced-
        # таймер 500 мс, но приложение закрывается сразу — настройки теряются.
        # Регрессия: см. tests/test_config.py::test_handle_exit_persists_synchronously.
        self.settings.force_save()
        if self.on_exit:
            self.on_exit()
        else:
            QApplication.instance().quit()

    # ---------------- Плавная анимация сворачивания / разворачивания ----------------
    def _animate_minimize(self):
        """Плавный уход в панель задач (Fade-Out + Slide-Down)."""
        if getattr(self, "_is_animating", False):
            return
        self._is_animating = True

        self._anim_group = QParallelAnimationGroup(self)

        # 1. Растворение прозрачности
        anim_fade = QPropertyAnimation(self, b"windowOpacity")
        anim_fade.setDuration(130)
        anim_fade.setStartValue(self.windowOpacity())
        anim_fade.setEndValue(0.0)
        anim_fade.setEasingCurve(QEasingCurve.Type.InQuad)

        # 2. Лёгкое смещение вниз на 15 px
        anim_pos = QPropertyAnimation(self, b"pos")
        anim_pos.setDuration(130)
        start_p = self.pos()
        anim_pos.setStartValue(start_p)
        anim_pos.setEndValue(start_p + QPoint(0, 15))
        anim_pos.setEasingCurve(QEasingCurve.Type.InQuad)

        self._anim_group.addAnimation(anim_fade)
        self._anim_group.addAnimation(anim_pos)

        def _on_finish():
            self.showMinimized()
            # Возвращаем координаты на место
            self.move(start_p)
            self.setWindowOpacity(1.0)
            self._is_animating = False

        self._anim_group.finished.connect(_on_finish)
        self._anim_group.start()

    def _play_restore_animation(self):
        """Плавное появление из панели задач (Fade-In + Slide-Up)."""
        if getattr(self, "_is_animating", False):
            return
        self._is_animating = True

        target_pos = self.pos()
        target_opacity = 1.0

        # Стартуем чуть ниже и невидимыми
        self.setWindowOpacity(0.0)
        self.move(target_pos + QPoint(0, 15))

        self._restore_anim = QParallelAnimationGroup(self)

        # 1. Нарастание прозрачности
        anim_fade = QPropertyAnimation(self, b"windowOpacity")
        anim_fade.setDuration(160)
        anim_fade.setStartValue(0.0)
        anim_fade.setEndValue(target_opacity)
        anim_fade.setEasingCurve(QEasingCurve.Type.OutCubic)

        # 2. Выплывание наверх в исходную позицию
        anim_pos = QPropertyAnimation(self, b"pos")
        anim_pos.setDuration(160)
        anim_pos.setStartValue(self.pos())
        anim_pos.setEndValue(target_pos)
        anim_pos.setEasingCurve(QEasingCurve.Type.OutCubic)

        self._restore_anim.addAnimation(anim_fade)
        self._restore_anim.addAnimation(anim_pos)

        def _on_restore_done():
            self.setWindowOpacity(target_opacity)
            self.move(target_pos)
            self._is_animating = False

        self._restore_anim.finished.connect(_on_restore_done)
        self._restore_anim.start()

    def changeEvent(self, event):
        """Ловим восстановление окна из свернутого состояния."""
        if (
            event.type() == QEvent.Type.WindowStateChange
            and not self.isMinimized()
            and (event.oldState() & Qt.WindowState.WindowMinimized)
        ):
            self._play_restore_animation()
        super().changeEvent(event)

    def nativeEvent(self, eventType, message):
        """Перехватываем клик по Панели Задач Windows, чтобы запустить анимацию."""
        if eventType == b"windows_generic_MSG" and sys.platform == "win32":
            msg = wintypes.MSG.from_address(int(message))
            # 0x0112 = WM_SYSCOMMAND, 0xF020 = SC_MINIMIZE
            if msg.message == 0x0112 and (msg.wParam & 0xFFF0) == 0xF020:
                self._animate_minimize()
                return True, 0  # Мы сами обработали команду сворачивания
        return super().nativeEvent(eventType, message)

    # ---------------- перетаскивание окна (Drag) ----------------
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.pos()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_pos and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event):
        self._drag_pos = None
        event.accept()

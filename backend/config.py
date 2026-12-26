"""Настройки приложения"""

import copy
import json
import os
import sys

from PySide6.QtCore import QObject, QTimer, Signal

APP_VERSION = "0.7-beta"


def get_app_dir() -> str:
    """Каталог приложения.
    frozen: папка с .exe.
    dev: корень проекта (папка с main.py), а не backend/, где лежит config.py.
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    # __file__ = <проект>/backend/config.py -> два dirname = корень проекта
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_data_dir() -> str:
    """Папка для всех пользовательских данных (кэш, логи, настройки)."""
    d = os.path.join(get_app_dir(), "data")
    os.makedirs(d, exist_ok=True)
    return d


CONFIG_PATH = os.path.join(get_data_dir(), "config.json")

DEFAULTS = {
    "font_size": 14,
    "theme": "dark",
    "frame_opacity": 0.78,  # прозрачность подложки окна перевода (0.0..1.0)
    "text_opacity": 1.0,  # прозрачность самого текста (0.0..1.0)
    "adaptive_opacity": False,  # авто-подстройка прозрачности подложки под фон (chat-режим)
    "src_lang": "en",  # Исходный язык текста на экране
    "dst_lang": "ru",  # Целевой язык перевода
    "recent_pairs": [["en", "ru"], ["ja", "ru"], ["zh", "ru"], ["ko", "ru"]],
    "ocr_engine": "windows",  # windows | rapidocr | easyocr
    "ocr_direction": "horizontal",  # horizontal | vertical (Tategaki)
    "translator": "google",  # google | mymemory | opus | nllb | qwen
    "selected_gguf": "",  # имя выбранного .gguf файла в data/models
    "gpu": True,
    "auto_copy": True,
    "auto_delay_ms": 800,
    "cpu_threads": 0,
    "verbose_log": False,
    "update_snooze_until": "",
    "overlay_mode": "chat",
    # welcome_completed удалён — нигде не читался. main.py:291 использует
    # is_first_run (по факту существования config.json), что делает этот ключ
    # мёртвой схемой.
    "streamer_mode": False,
    "inplace_mouse_actions": True,  # глобальный ПКМ/СКМ в In-Place, пока видны плашки
    "ui_lang": "auto",  # auto | en | ru (или любой код из locales/)
    "hotkeys": {
        # mods — флаги RegisterHotKey, vk — виртуальный код Windows
        "single": {"label": "Alt+Q", "mods": 0x0001, "vk": 0x51},
        "auto": {"label": "Alt+W", "mods": 0x0001, "vk": 0x57},
        "pause": {"label": "Alt+P", "mods": 0x0001, "vk": 0x50},
        "toggle_window": {"label": "Ctrl+`", "mods": 0x0002, "vk": 0xC0},
        "stop": {"label": "Alt+C", "mods": 0x0001, "vk": 0x43},
        "clear": {"label": "Alt+X", "mods": 0x0001, "vk": 0x58},
        "ghost": {"label": "Alt+G", "mods": 0x0001, "vk": 0x47},
    },
}

# миграция имён из v0.3.2
_OLD_TRANSLATOR_MAP = {
    "Google": "google",
    "MyMemory": "mymemory",
    "Локально (Быстро - 300МБ)": "opus",
    "Локально (Качественно - 2.5ГБ)": "nllb",
}
_VALID_TRANSLATORS = {"google", "mymemory", "opus", "nllb", "qwen"}


class SettingsManager(QObject):
    """Любой подписчик (UI, OCR-воркер, движок перевода) реагирует через changed."""

    changed = Signal(str, object)  # (ключ, новое значение)

    def __init__(self):
        super().__init__()
        self._values = copy.deepcopy(DEFAULTS)
        self._first_run = not os.path.exists(CONFIG_PATH)

        # ДОБАВЛЕНО: Таймер отложенного сохранения (debounce)
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(500)  # Сохраняем не чаще, чем раз в полсекунды
        self._save_timer.timeout.connect(self._do_save)

        self._load()

    @property
    def is_first_run(self) -> bool:
        return self._first_run

    def get(self, key, default=None):
        return self._values.get(key, default)

    def set(self, key, value, save=True):
        if self._values.get(key) == value:
            return
        self._values[key] = value
        if save:
            self.save()
        self.changed.emit(key, value)

    def set_hotkey(self, action, label, mods, vk):
        hotkeys = self._values.setdefault("hotkeys", {})
        cur = hotkeys.get(action, {})
        if cur.get("mods") == mods and cur.get("vk") == vk:
            return
        hotkeys[action] = {"label": label, "mods": mods, "vk": vk}
        self.save()
        self.changed.emit(f"hotkeys.{action}", hotkeys[action])

    def reset_defaults(self, keys=None):
        # Всегда эмитим changed, даже если значение совпало — иначе UI не
        # обновится при нажатии "Вернуть стандартные" (set() с тем же значением no-op).
        target_keys = list(DEFAULTS.keys()) if keys is None else list(keys)
        if not target_keys:
            return
        for key in target_keys:
            self._values[key] = copy.deepcopy(DEFAULTS[key])
        self.save()
        for key in target_keys:
            self.changed.emit(key, self._values[key])

    def save(self):
        # Теперь метод save() просто взводит таймер, а не пишет на диск сразу
        self._save_timer.start()

    def force_save(self):
        # Экстренное сохранение (для вызова при закрытии программы)
        self._save_timer.stop()
        self._do_save()

    def _do_save(self):
        # старый код из метода save() переезжает сюда
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self._values, f, indent=4, ensure_ascii=False)
        except OSError as _e:
            print(f"[warn] не удалось сохранить настройки: {_e}")

    def _load(self):
        if not os.path.exists(CONFIG_PATH):
            return
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return

        # Обратная совместимость со старым ключом "opacity" (v0.7): если в
        # config.json остался "opacity" без "frame_opacity", используем его
        # как frame_opacity (старый ползунок управлял всей прозрачностью окна).
        if "opacity" in data and "frame_opacity" not in data:
            data["frame_opacity"] = data["opacity"]

        # NOTE: update_snooze_until должен быть в этом списке, иначе snooze
        # пишется в config.json (main.py:1210), но не читается обратно и баннер
        # обновления возвращается после каждого перезапуска.
        # welcome_completed убран из allowlist — ключ удалён из DEFAULTS (C3),
        # а старые config.json с этим ключом просто игнорируются.
        for key in (
            "theme",
            "font_size",
            "frame_opacity",
            "text_opacity",
            "adaptive_opacity",
            "gpu",
            "auto_copy",
            "auto_delay_ms",
            "verbose_log",
            "ocr_engine",
            "ocr_direction",
            "selected_gguf",
            "src_lang",
            "dst_lang",
            "recent_pairs",
            "cpu_threads",
            "streamer_mode",
            "inplace_mouse_actions",
            "ui_lang",
            "overlay_mode",
            "update_snooze_until",
        ):
            if key in data:
                self._values[key] = data[key]

        tr = data.get("translator")
        if isinstance(tr, str):
            tr = _OLD_TRANSLATOR_MAP.get(tr, tr)
            if tr in _VALID_TRANSLATORS:
                self._values["translator"] = tr

        saved_hotkeys = data.get("hotkeys")
        if isinstance(saved_hotkeys, dict):
            for action, hk in saved_hotkeys.items():
                if action in self._values["hotkeys"] and isinstance(hk, dict):
                    self._values["hotkeys"][action].update(hk)

    def set_language_pair(self, src: str, dst: str):
        """Устанавливает языковую пару и обновляет историю недавних (MRU)."""
        if not src or not dst:
            return

        # Обновляем словарь без триггера индивидуальных сигналов
        self._values["src_lang"] = src
        self._values["dst_lang"] = dst

        # Обновляем список недавних: поднимаем наверх без дубликатов
        recents = [list(p) for p in self.get("recent_pairs", [])]
        pair = [src, dst]
        if pair in recents:
            recents.remove(pair)
        recents.insert(0, pair)

        self._values["recent_pairs"] = recents[:5]

        # Сохраняем и испускаем ОДИН общий сигнал
        self.save()
        self.changed.emit("language_pair", (src, dst))

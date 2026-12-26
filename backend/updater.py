"""Модуль бесшовного автообновления ScreenTale по manifest.json."""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

from PySide6.QtCore import QRunnable, QThread, Signal

from backend.config import APP_VERSION, get_app_dir, get_data_dir

MANIFEST_URL = (
    "https://github.com/Xilleet/ScreenTale/releases/latest/download/manifest.json"
)

_PRE_RELEASE_RANK = {
    "dev": 0,
    "alpha": 1,
    "a": 1,
    "beta": 2,
    "b": 2,
    "pre": 3,
    "rc": 3,
}
_FINAL_RANK = 4


def _parse_version(v_str: str) -> tuple:
    """Преобразует строку версии в сравнимый кортеж ((major, minor, patch, ...), stage, pre_num).

    Порядок стадий: dev < alpha < beta < pre/rc < финальный релиз.

    Примеры:
        '0.4.4'      -> ((0, 4, 4), 4, 0)
        'v0.5.0'     -> ((0, 5, 0), 4, 0)
        '0.7-beta'   -> ((0, 7, 0), 2, 0)
        '0.7-beta-1' -> ((0, 7, 0), 2, 1)
        '0.7-beta-2' -> ((0, 7, 0), 2, 2)
        '0.7'        -> ((0, 7, 0), 4, 0)
    """
    cleaned = str(v_str).strip().lower().lstrip("v")
    if not cleaned:
        return ((0, 0, 0), 0, 0)

    # Убираем build metadata (+...), если встретится
    cleaned = cleaned.split("+", 1)[0]

    match = re.match(r"^(\d+(?:\.\d+)*)(?:[-._]?([a-z]+)[-._]?(\d*))?$", cleaned)
    if not match:
        return ((0, 0, 0), 0, 0)

    core_str, stage_str, pre_num_str = match.groups()
    core = [int(x) for x in core_str.split(".")]
    while len(core) < 3:
        core.append(0)

    if not stage_str:
        return (tuple(core), _FINAL_RANK, 0)

    stage = _PRE_RELEASE_RANK.get(stage_str, 0)
    pre_num = int(pre_num_str) if pre_num_str else 0
    return (tuple(core), stage, pre_num)


def calculate_sha256(file_path: str) -> str:
    """Вычисляет хэш SHA-256 файла."""
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


class UpdateCheckTask(QRunnable):
    """Фоновая проверка наличия свежего manifest.json на GitHub."""

    def __init__(self, on_update_found, cancel_event=None):
        super().__init__()
        self._on_update_found = on_update_found
        self._cancel_event = cancel_event

    def run(self):
        for attempt in range(2):
            if self._cancel_event is not None and self._cancel_event.is_set():
                return
            try:
                if attempt > 0:
                    print(
                        f"[updater] Повторная попытка запроса манифеста ({attempt + 1}/2)..."
                    )
                else:
                    print("[updater] Запрос манифеста с GitHub...")

                req = urllib.request.Request(
                    MANIFEST_URL, headers={"User-Agent": "ScreenTale-App"}
                )

                with urllib.request.urlopen(req, timeout=8) as response:
                    status = response.status
                    if status != 200:
                        print(f"[updater] Сервер вернул код {status} вместо 200 OK")
                        return

                    raw_data = response.read().decode("utf-8")
                    data = json.loads(raw_data)

                if self._cancel_event is not None and self._cancel_event.is_set():
                    return

                remote_ver = data.get("version", "").strip()
                if not remote_ver:
                    print(
                        "[updater] Ответ получен, но в manifest.json нет поля 'version'"
                    )
                    return

                is_newer = _parse_version(remote_ver) > _parse_version(APP_VERSION)
                print(f"[updater] У вас: v{APP_VERSION} | На GitHub: v{remote_ver}")

                if is_newer:
                    print(f"[updater] Доступно обновление до v{remote_ver}!")
                    try:
                        self._on_update_found(data)
                    except RuntimeError:
                        pass
                else:
                    print("[updater] У вас установлена самая свежая версия.")

                return

            except Exception as e:
                if attempt == 0:
                    print(f"[updater] Сеть ещё не готова ({e}), повтор через 2 сек...")
                    if self._cancel_event is not None:
                        if self._cancel_event.wait(2):
                            return
                    else:
                        time.sleep(2)
                    continue
                print(f"[updater] Не удалось получить манифест: {e}")


class UpdateDownloadWorker(QThread):
    """Фоновое скачивание обновления с передачей процентов, проверка SHA-256 и запуск установки.

    F3: ранее использовала threading.Thread и эмитила Qt-сигналы из не-Qt-потока.
    Это работало только за счёт AutoConnection→QueuedConnection fallback, но
    fragile: если ресивер уничтожен mid-download или main event loop stopped,
    posted events dangle. Теперь — QThread как у AutoModeWorker/OcrWorker.
    """

    progress = Signal(int, str)  # percent, label
    finished = Signal()
    failed = Signal(str)

    def __init__(self, manifest_data: dict):
        super().__init__()
        self.manifest_data = manifest_data

    def run(self):
        try:
            download_url = self.manifest_data.get("download_url")
            expected_sha = self.manifest_data.get("sha256", "").strip().lower()

            if not download_url:
                self.failed.emit("В манифесте отсутствует ссылка download_url")
                return

            temp_dir = os.path.join(get_data_dir(), "temp")
            os.makedirs(temp_dir, exist_ok=True)
            zip_path = os.path.join(temp_dir, "update.zip")

            self.progress.emit(0, "Подключение к репозиторию…")

            # Скачиваем с отслеживанием прогресса через urllib
            req = urllib.request.Request(
                download_url, headers={"User-Agent": "ScreenTale-App"}
            )

            with urllib.request.urlopen(req, timeout=60) as response:
                total_size = int(response.headers.get("Content-Length", 0))
                block_size = 65536
                downloaded = 0

                with open(zip_path, "wb") as out_f:
                    while True:
                        buffer = response.read(block_size)
                        if not buffer:
                            break
                        downloaded += len(buffer)
                        out_f.write(buffer)

                        if total_size > 0:
                            pct = int(downloaded * 100 / total_size)
                            mb_cur = downloaded / (1024 * 1024)
                            mb_tot = total_size / (1024 * 1024)
                            self.progress.emit(
                                pct,
                                f"Скачивание: {mb_cur:.1f} / {mb_tot:.1f} МБ ({pct}%)",
                            )
                        else:
                            mb_cur = downloaded / (1024 * 1024)
                            self.progress.emit(-1, f"Скачивание: {mb_cur:.1f} МБ…")

            self.progress.emit(100, "Проверка контрольной суммы (SHA-256)…")

            # Сверяем SHA-256
            if expected_sha:
                actual_sha = calculate_sha256(zip_path).lower()
                if actual_sha != expected_sha:
                    try:
                        os.remove(zip_path)
                    except OSError:
                        pass
                    self.failed.emit(
                        "Контрольная сумма SHA-256 не совпала! Файл повреждён."
                    )
                    return

            self.progress.emit(100, "Подготовка к обновлению…")

            # Создаем updater.bat
            app_dir = get_app_dir()
            updater_bat = os.path.join(temp_dir, "updater.bat")
            extracted_dir = os.path.join(temp_dir, "extracted")

            # Имя текущего процесса: в dev-режиме — python.exe, в prod-сборке
            # (PyInstaller) — ScreenTale.exe. Ждём завершения именно этого процесса,
            # иначе в dev-режиме wait-loop мгновенно выходит и архив распаковывается
            # поверх работающего приложения (см. AUDIT.md #3).
            # Регрессия: см. tests/test_updater.py::test_bat_waits_for_actual_process_name.
            current_exe_name = os.path.basename(sys.executable)

            with open(updater_bat, "w", encoding="utf-8") as f:
                f.write(f"""@echo off
chcp 65001 > nul
:wait_process
timeout /t 1 /nobreak > nul
tasklist /FI "IMAGENAME eq {current_exe_name}" 2>NUL | find /I /N "{current_exe_name}">NUL
if "%ERRORLEVEL%"=="0" goto wait_process

powershell -Command "Expand-Archive -Path '{zip_path}' -DestinationPath '{extracted_dir}' -Force"
if exist "{extracted_dir}\\ScreenTale" (
    xcopy "{extracted_dir}\\ScreenTale\\*" "{app_dir}\\" /s /e /y /q > nul
) else (
    xcopy "{extracted_dir}\\*" "{app_dir}\\" /s /e /y /q > nul
)
rmdir /s /q "{extracted_dir}" > nul 2>&1
del /f /q "{zip_path}" > nul 2>&1
start "" "{os.path.join(app_dir, "ScreenTale.exe")}"
del /f /q "%~f0" > nul 2>&1
exit
""")

            creation_flag = 0x08000000 if sys.platform == "win32" else 0
            subprocess.Popen(
                ["cmd.exe", "/c", updater_bat],
                creationflags=creation_flag,
                close_fds=True,
            )

            self.finished.emit()
        except Exception as e:
            self.failed.emit(str(e))

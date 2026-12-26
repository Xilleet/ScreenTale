"""Общие утилиты потокового скачивания файлов и расчёта EMA-скорости."""

import os
import time
import urllib.request
from collections.abc import Callable


class DownloadCancelled(Exception):
    """Загрузка отменена через should_stop."""


class SpeedMeter:
    """Сглаженный (EMA) расчёт скорости скачивания в байт/сек."""

    def __init__(self, interval_sec: float = 0.25, alpha: float = 0.3):
        self._interval = float(interval_sec)
        self._alpha = float(alpha)
        self._last_time = time.monotonic()
        self._last_bytes = 0
        self.speed_bps = 0.0

    def update(self, current_bytes: int, force: bool = False) -> bool:
        """Обновляет скорость. Возвращает True, если прошёл интервал отчёта."""
        now = time.monotonic()
        dt = now - self._last_time
        if not force and dt < self._interval:
            return False

        delta = current_bytes - self._last_bytes
        if delta >= 0 and dt > 0:
            inst_speed = delta / dt
            if self.speed_bps <= 0.0:
                self.speed_bps = inst_speed
            else:
                self.speed_bps = (
                    1.0 - self._alpha
                ) * self.speed_bps + self._alpha * inst_speed

        self._last_time = now
        self._last_bytes = current_bytes
        return True


def download_file(
    url: str,
    dest_path: str,
    *,
    user_agent: str = "ScreenTale-Downloader",
    timeout: int = 30,
    chunk_size: int = 256 * 1024,
    should_stop: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
    atomic_part: bool = True,
) -> None:
    """Скачивает url в dest_path с опциональным .part-файлом и прогрессом."""
    target = dest_path + ".part" if atomic_part else dest_path
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})

    try:
        with (
            urllib.request.urlopen(req, timeout=timeout) as resp,
            open(target, "wb") as out,
        ):
            total_size = int(resp.headers.get("Content-Length", 0))
            downloaded = 0
            meter = SpeedMeter(interval_sec=0.25)

            while True:
                if should_stop is not None and should_stop():
                    raise DownloadCancelled()

                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)

                if on_progress is not None and meter.update(downloaded):
                    on_progress(downloaded, total_size, meter.speed_bps)

        if should_stop is not None and should_stop():
            raise DownloadCancelled()

        if atomic_part:
            os.replace(target, dest_path)

    except Exception:
        if os.path.exists(target):
            try:
                os.remove(target)
            except OSError:
                pass
        raise

"""Движки перевода и менеджер локальных моделей (QThread)."""

import gc
import os
import queue
import re
import shutil
import sys
import threading
import time

from PySide6.QtCore import QThread, Signal
from tqdm import tqdm as tqdm_base

from backend.config import get_data_dir
from backend.languages import get_google_code, get_nllb_code

ENGINE_GOOGLE = "google"
ENGINE_MYMEMORY = "mymemory"
ENGINE_OPUS = "opus"
ENGINE_NLLB = "nllb"
ENGINE_QWEN = "qwen"  # GGUF через llama-server.exe (см. backend/llama_server.py)
LOCAL_ENGINES = (ENGINE_OPUS, ENGINE_NLLB, ENGINE_QWEN)

ENGINE_LABELS = {
    ENGINE_GOOGLE: "Google",
    ENGINE_MYMEMORY: "MyMemory",
    ENGINE_OPUS: "Opus-MT",
    ENGINE_NLLB: "NLLB-200",
    ENGINE_QWEN: "Qwen (llama.cpp)",
}

_MODEL_SPECS = {
    ENGINE_OPUS: {"repo": "Helsinki-NLP/opus-mt-en-ru", "approx_size": "~300 МБ"},
    ENGINE_NLLB: {"repo": "facebook/nllb-200-distilled-600M", "approx_size": "~2.5 ГБ"},
    ENGINE_QWEN: {"repo": None, "approx_size": "~1 ГБ, .gguf в data\\models"},
}

_DEVNULL = open(os.devnull, "w")


# ============================================================
# Утилиты работы с кэшем и размерами
# ============================================================
def get_folder_size(path: str) -> int:
    """Быстрый подсчет размера папки в байтах через os.scandir."""
    total = 0
    if not os.path.exists(path):
        return 0
    try:
        for entry in os.scandir(path):
            if entry.is_file(follow_symlinks=False):
                total += entry.stat().st_size
            elif entry.is_dir(follow_symlinks=False):
                total += get_folder_size(entry.path)
    except (PermissionError, FileNotFoundError, OSError):
        pass
    return total


_nvml_lock = threading.Lock()
_nvml_init_attempted = False
_nvml_lib = None
_nvml_handle = None
_nvml_gpu_name = ""


def get_vram_info() -> tuple[int, int, str] | None:
    """Возвращает (used_bytes, total_bytes, gpu_name) через системный драйвер NVIDIA или torch.

    Потокобезопасна: инициализирует NVML ровно один раз за сессию (даже при
    частичной или неудачной инициализации повторных вызовов nvmlInit_v2 не будет).
    """
    global _nvml_init_attempted, _nvml_lib, _nvml_handle, _nvml_gpu_name

    # 1. Нативный замер через nvml.dll (0 зависимостей, точный замер VRAM всей системы)
    if sys.platform == "win32":
        try:
            import ctypes

            with _nvml_lock:
                if not _nvml_init_attempted:
                    _nvml_init_attempted = True
                    nvml = ctypes.WinDLL("nvml.dll")
                    if nvml.nvmlInit_v2() == 0:
                        _nvml_lib = nvml
                        handle = ctypes.c_void_p()
                        if (
                            nvml.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(handle))
                            == 0
                        ):
                            _nvml_handle = handle
                            name_buf = ctypes.create_string_buffer(64)
                            if nvml.nvmlDeviceGetName(_nvml_handle, name_buf, 64) == 0:
                                _nvml_gpu_name = name_buf.value.decode(
                                    "utf-8", errors="ignore"
                                )
                        else:
                            print(
                                "[vram][warn] NVML инициализирован, но GPU #0 недоступен"
                            )

                if _nvml_lib and _nvml_handle:

                    class _NvmlMem(ctypes.Structure):
                        _fields_ = [
                            ("total", ctypes.c_ulonglong),
                            ("free", ctypes.c_ulonglong),
                            ("used", ctypes.c_ulonglong),
                        ]

                    mem = _NvmlMem()
                    if (
                        _nvml_lib.nvmlDeviceGetMemoryInfo(
                            _nvml_handle, ctypes.byref(mem)
                        )
                        == 0
                    ):
                        return int(mem.used), int(mem.total), _nvml_gpu_name
        except Exception:
            pass

    # 2. Запасной замер через torch (если уже загружен в память)
    try:
        # Проверяем, загружен ли torch, чтобы не фризить UI при старте
        if "torch" in sys.modules:
            import torch

            if torch.cuda.is_available():
                free, total = torch.cuda.mem_get_info()
                name = torch.cuda.get_device_name(0)
                return int(total - free), int(total), name
    except Exception:
        pass

    return None


def format_size(bytes_val: int) -> str:
    """Форматирование байтов в читаемый вид (ГБ / МБ)."""
    if bytes_val <= 0:
        return "0 МБ"
    mb = bytes_val / (1024 * 1024)
    if mb >= 1000:
        return f"{mb / 1024:.1f} ГБ"
    return f"{int(mb)} МБ"


def format_speed(bps: float) -> str:
    """Форматирование скорости загрузки (МБ/с или КБ/с)."""
    if bps <= 0:
        return "0 КБ/с"
    mbps = bps / (1024 * 1024)
    if mbps >= 1.0:
        return f"{mbps:.1f} МБ/с"
    kbps = bps / 1024
    return f"{int(kbps)} КБ/с"


def get_model_cache_dir(engine_id: str) -> str | None:
    """Возвращает путь к папке кэша конкретной модели в hf_cache."""
    spec = _MODEL_SPECS.get(engine_id)
    if not spec or not spec.get("repo"):
        return None
    repo_id = spec["repo"]
    folder_name = "models--" + repo_id.replace("/", "--")
    base_hf = os.path.join(get_data_dir(), "hf_cache")
    path_hub = os.path.join(base_hf, "hub", folder_name)
    path_direct = os.path.join(base_hf, folder_name)
    if os.path.exists(path_hub):
        return path_hub
    if os.path.exists(path_direct):
        return path_direct
    return path_hub


def is_model_cached(engine_id: str, filename: str = "") -> tuple[bool, int]:
    """Проверяет, скачана ли модель. Возвращает (is_cached, size_bytes)."""
    if engine_id == ENGINE_QWEN:
        from backend.llama_server import is_available

        return is_available(filename)
    path = get_model_cache_dir(engine_id)
    if not path or not os.path.exists(path):
        return False, 0
    size = get_folder_size(path)
    return (size > 50 * 1024 * 1024), size


def get_total_cache_size() -> int:
    """Общий размер всей папки hf_cache."""
    base_hf = os.path.join(get_data_dir(), "hf_cache")
    return get_folder_size(base_hf)


def delete_model_cache(engine_id: str) -> bool:
    """Удаляет кэш конкретной выбранной модели."""
    path = get_model_cache_dir(engine_id)
    if path and os.path.exists(path):
        try:
            shutil.rmtree(path)
            return True
        except OSError as e:
            print(f"[warn] не удалось удалить модель {engine_id}: {e}")
    return False


def clear_all_cache() -> bool:
    """Полностью очищает всю папку hf_cache."""
    base_hf = os.path.join(get_data_dir(), "hf_cache")
    if os.path.exists(base_hf):
        try:
            shutil.rmtree(base_hf)
            os.makedirs(base_hf, exist_ok=True)
            return True
        except OSError as e:
            print(f"[warn] не удалось очистить кэш: {e}")
    return False


def get_available_offline_engine(
    src_lang: str = "en", dst_lang: str = "ru", preferred: str = "opus"
) -> str | None:
    """Умный выбор офлайн-модели с учетом поддерживаемых языков."""
    is_en_ru = src_lang == "en" and dst_lang == "ru"

    # 1. Если направление EN -> RU, проверяем preferred (Opus)
    if is_en_ru:
        is_pref, _ = is_model_cached(preferred)
        if is_pref:
            return preferred

    # 2. Если другие языки (JA, ZH и др.) — Opus бесполезен, ищем Qwen/Sakura или NLLB
    engines_to_check = (ENGINE_QWEN, ENGINE_NLLB) if not is_en_ru else LOCAL_ENGINES
    for eng in engines_to_check:
        is_c, _ = is_model_cached(eng)
        if is_c:
            return eng

    return None


def is_network_error(text: str) -> bool:
    """Сетевые проблемы И троттлинг (429) — всё, что лечится офлайн-моделью."""
    t = (text or "").lower()
    markers = (
        "connection",
        "timed out",
        "timeout",
        "getaddrinfo",
        "network",
        "internet",
        "unreachable",
        "max retries",
        "failed to establish",
        "temporary failure",
        "proxy",
        "ssl",
        "too many requests",
        "server error",
        "429",
        "rate limit",
    )
    return any(m in t for m in markers)


# backend/translators.py -> функция translate_online


def translate_online(
    engine: str,
    text: str,
    src_lang: str = "auto",
    dst_lang: str = "ru",
    cancel_event: threading.Event | None = None,
) -> str:
    """Блокирующий онлайн-перевод с поддержкой Any-to-Any."""
    if engine not in (ENGINE_GOOGLE, ENGINE_MYMEMORY):
        raise ValueError(
            f"Неизвестный онлайн-движок перевода: {engine!r} "
            f"(ожидалось {ENGINE_GOOGLE!r} или {ENGINE_MYMEMORY!r})"
        )

    import deep_translator

    src = get_google_code(src_lang) if src_lang != "auto" else "auto"
    dst = get_google_code(dst_lang)

    last_error = None
    for attempt in range(2):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Перевод отменён при выходе")
        try:
            if engine == ENGINE_MYMEMORY:
                # MyMemory требует явные языковые коды (auto не поддерживается)
                my_src = "en" if src == "auto" else src
                return deep_translator.MyMemoryTranslator(
                    source=my_src, target=dst
                ).translate(text)
            return deep_translator.GoogleTranslator(source=src, target=dst).translate(
                text
            )
        except Exception as e:
            last_error = e
            if attempt == 0:
                if cancel_event is not None:
                    # Мгновенно просыпаемся при завершении приложения вместо sleep(1.5).
                    if cancel_event.wait(1.5):
                        raise last_error
                else:
                    time.sleep(1.5)
    raise last_error


def _split_into_sentences(text: str) -> list:
    """Разбивает длинный текст на отдельные предложения по знакам . ! ? …"""
    text = text.strip()
    if not text:
        return []
    # Режем по пробелам ПОСЛЕ знаков завершения предложений
    parts = re.split(r"(?<=[.!?…])\s+", text)
    return [p.strip() for p in parts if p.strip()]


# ============================================================
# Локальные модели-обёртки
# ============================================================
class _OpusTranslator:
    def __init__(self, model, tokenizer, device):
        self.model = model
        self.tokenizer = tokenizer
        self.device = device

    def to_device(self, device):
        self.device = device
        self.model = self.model.to(device)

    def _translate_single(self, text: str) -> str:
        """Перевод одного короткого предложения."""
        inputs = self.tokenizer(
            text, return_tensors="pt", padding=True, truncation=True, max_length=512
        )
        inputs = inputs.to(self.device)
        out = self.model.generate(**inputs, max_length=512)
        return self.tokenizer.batch_decode(out, skip_special_tokens=True)[0]

    # backend/translators.py -> класс _OpusTranslator

    def translate(self, text: str, src_lang: str = "en", dst_lang: str = "ru") -> str:
        import html

        if src_lang != "en" or dst_lang != "ru":
            return f"[Opus-MT поддерживает только EN ➔ RU. Выбрано: {src_lang.upper()} ➔ {dst_lang.upper()}]"

        sentences = _split_into_sentences(text)
        if not sentences:
            return ""
        if len(sentences) == 1:
            return html.unescape(self._translate_single(sentences[0]))
        results = [self._translate_single(s) for s in sentences]
        return html.unescape(" ".join(results))


# backend/translators.py -> класс _NllbTranslator


class _NllbTranslator(_OpusTranslator):
    def translate(self, text: str, src_lang: str = "en", dst_lang: str = "ru") -> str:
        import html

        # Динамически получаем flores-200 коды для выбранной пары языков
        src_nllb = get_nllb_code(src_lang)
        dst_nllb = get_nllb_code(dst_lang)

        self.tokenizer.src_lang = src_nllb
        inputs = self.tokenizer(
            text, return_tensors="pt", padding=True, truncation=True, max_length=512
        )
        inputs = inputs.to(self.device)

        if hasattr(self.tokenizer, "lang_code_to_id"):
            bos = self.tokenizer.lang_code_to_id[dst_nllb]
        else:
            bos = self.tokenizer.convert_tokens_to_ids(dst_nllb)

        out = self.model.generate(
            **inputs, forced_bos_token_id=bos, max_length=512, no_repeat_ngram_size=3
        )
        res = self.tokenizer.batch_decode(out, skip_special_tokens=True)[0]
        return html.unescape(res)


def _clean_download_name(name: str) -> str:
    """Очищает технические сообщения Hugging Face (например, 'Fetching 11 files')."""
    name = name.strip().rstrip(":")
    if not name or name.lower().startswith("fetching"):
        return "файлы модели"
    return name


# ============================================================
# Прогресс скачивания: tqdm -> сигнал (агрегат по всем файлам)
# ============================================================
class _DownloadTracker:
    """Суммирует байты по всем файлам репозитория, замеряет скорость и статус выделения места."""

    def __init__(self, on_update):
        self._lock = threading.Lock()
        self._on_update = on_update
        self._done = 0
        self._files = {}  # id(tqdm) -> [имя, total, n]
        self._last_time = time.monotonic()
        self._last_bytes = 0
        self._smoothed_speed = 0.0

    def _report(self):
        now = time.monotonic()
        total = self._done + sum(f[1] for f in self._files.values())
        cur = self._done + sum(f[2] for f in self._files.values())

        # Очищаем имя от служебного 'Fetching...'
        raw_name = list(self._files.values())[-1][0] if self._files else ""
        name = _clean_download_name(raw_name)

        # Замер скорости каждые 200 мс со сглаживанием
        dt = now - self._last_time
        if dt >= 0.2:
            delta_b = cur - self._last_bytes
            if delta_b >= 0 and dt > 0:
                inst_speed = delta_b / dt
                if self._smoothed_speed <= 0.0:
                    self._smoothed_speed = inst_speed
                else:
                    self._smoothed_speed = 0.7 * self._smoothed_speed + 0.3 * inst_speed
            self._last_time = now
            self._last_bytes = cur

        speed_str = format_speed(self._smoothed_speed)

        if total <= 0:
            self._on_update(-1, f"Скачивание {name}")
            return

        pct = min(int(cur * 100 / total), 99)

        # Фаза выделения места на диске (первые секунды для больших файлов > 50 МБ)
        if (
            total > 50 * 1024 * 1024
            and cur < 2 * 1024 * 1024
            and self._smoothed_speed < 300 * 1024
        ):
            self._on_update(0, f"Выделение места на диске ({format_size(total)})…")
            return

        self._on_update(pct, f"Скачивание {name} — ~{pct}% · {speed_str}")

    def add(self, tid, name, total, n):
        with self._lock:
            self._files[tid] = [name, total or 0, n or 0]
            self._report()

    def update(self, tid, n):
        with self._lock:
            if tid in self._files:
                self._files[tid][2] = n or 0
                self._report()

    def close(self, tid):
        with self._lock:
            f = self._files.pop(tid, None)
            if f:
                self._done += f[1] or f[2]
            self._report()


class _ProgressTqdm(tqdm_base):
    """tqdm, репортящий прогресс в трекер. Вывод глушим (у нас stdout = лог-файл)."""

    tracker = None

    def __init__(self, *args, **kwargs):
        kwargs["disable"] = False
        kwargs.setdefault("file", _DEVNULL)
        super().__init__(*args, **kwargs)
        t = type(self).tracker
        if t is not None:
            t.add(id(self), str(self.desc or ""), self.total, self.n)

    def update(self, n=1):
        super().update(n)
        t = type(self).tracker
        if t is not None:
            t.update(id(self), self.n)

    def close(self):
        t = type(self).tracker
        if t is not None:
            t.close(id(self))
        super().close()


def _make_progress_tqdm(tracker):
    """Создаёт изолированный подкласс _ProgressTqdm для конкретной загрузки
    (исключает гонку на общем class-атрибуте tracker)."""

    class _BoundProgressTqdm(_ProgressTqdm):
        pass

    _BoundProgressTqdm.tracker = tracker
    return _BoundProgressTqdm


# ============================================================
# ModelManager: владеет локальными моделями (один поток)
# ============================================================
class ModelManager(QThread):
    progress_started = Signal()
    progress = Signal(int, str)  # percent (-1 = indeterminate), label
    ready = Signal(str)  # engine_id
    failed = Signal(str, str)  # engine_id, error
    translation_result = Signal(int, str)  # seq, text

    def __init__(self, initial_gpu: bool = False):
        super().__init__()
        self._use_gpu = bool(initial_gpu)
        self._n_threads = 0
        self._tasks = queue.Queue()
        self._stop_flag = False
        self._current_id = None
        self._translator = None
        self._torch = None
        self._state_lock = threading.Lock()
        self._load_gen = 0
        self._downloading_engine = None
        self._downloading_gen = None

    # ---- публичный API (потокобезопасно) ----
    def load(self, engine_id, use_gpu=None, model_filename="", n_threads=0):
        self._tasks.put(("load", engine_id, use_gpu, model_filename, n_threads))

    def unload(self):
        self._tasks.put(("unload",))

    def translate(self, text, seq, src_lang="en", dst_lang="ru"):
        self._tasks.put(("translate", text, seq, src_lang, dst_lang))

    def set_device(self, use_gpu):
        self._tasks.put(("set_device", bool(use_gpu)))

    def stop(self, timeout_ms: int = 5000) -> bool:
        self._stop_flag = True
        self._tasks.put(("stop",))
        if not self.wait(timeout_ms):
            print(
                f"[model][warn] ModelManager не завершился за {timeout_ms} мс — "
                "terminate() не вызывается, чтобы не повредить нативное состояние"
            )
            return False
        return True

    # ---- внутренности (поток воркера) ----
    def run(self):
        try:
            import torch

            self._torch = torch
        except Exception:
            self._torch = None

        try:
            while not self._stop_flag:
                try:
                    task = self._tasks.get(timeout=0.3)
                except queue.Empty:
                    continue
                kind = task[0]
                if kind == "stop":
                    break
                if kind == "load":
                    m_file = task[3] if len(task) > 3 else ""
                    threads = task[4] if len(task) > 4 else 0
                    self._load(task[1], task[2], m_file, threads)
                elif kind == "load_weights":
                    gen = task[4] if len(task) > 4 else None
                    self._load_weights(task[1], task[2], task[3], gen)
                elif kind == "download_failed":
                    self._handle_download_failed(task[1], task[2], task[3])
                elif kind == "unload":
                    self._unload()
                elif kind == "translate":
                    s_lang = task[3] if len(task) > 3 else "en"
                    d_lang = task[4] if len(task) > 4 else "ru"
                    self._translate(task[1], task[2], s_lang, d_lang)
                elif kind == "set_device":
                    self._apply_device(task[1])
        finally:
            self._drop_model()

    def _drop_model(self):
        tr, self._translator = self._translator, None
        if tr is not None and hasattr(tr, "close"):
            try:
                tr.close()  # моментально закрывает llama-server.exe
            except Exception:
                pass
        self._current_id = None
        gc.collect()
        if self._torch is not None and self._torch.cuda.is_available():
            self._torch.cuda.empty_cache()

        # Безопасная очистка кэша без жесткого импорта
        if "torch" in sys.modules:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()

    def _load(self, engine_id, use_gpu_override, model_filename="", n_threads=0):
        use_gpu = self._use_gpu if use_gpu_override is None else bool(use_gpu_override)
        self._n_threads = int(n_threads)

        if (
            self._current_id == engine_id
            and self._translator is not None
            and (
                engine_id != ENGINE_QWEN
                or (
                    getattr(self._translator, "_model_filename", "") == model_filename
                    and getattr(self._translator, "_n_threads", 0) == self._n_threads
                )
            )
        ):
            with self._state_lock:
                self._load_gen += 1
                self._downloading_engine = None
                self._downloading_gen = None
            self.ready.emit(engine_id)
            return

        spec = _MODEL_SPECS.get(engine_id)
        if spec is None:
            self.failed.emit(engine_id, "Неизвестный идентификатор модели")
            return

        with self._state_lock:
            if (
                engine_id != ENGINE_QWEN
                and self._downloading_engine == engine_id
                and self._downloading_gen == self._load_gen
            ):
                # Эта модель уже качается для актуального запроса — не дублируем поток.
                return
            self._load_gen += 1
            gen = self._load_gen
            if engine_id != ENGINE_QWEN:
                self._downloading_engine = engine_id
                self._downloading_gen = gen
            else:
                self._downloading_engine = None
                self._downloading_gen = None

        self.progress_started.emit()
        if engine_id == ENGINE_QWEN:
            self._load_llama(use_gpu, model_filename, self._n_threads)
            return

        # Светофор. Запускаем скачивание в фоне,
        # чтобы не блокировать инференс и UI.
        threading.Thread(
            target=self._download_bg,
            args=(engine_id, use_gpu, spec, gen),
            daemon=True,
        ).start()

    def _download_bg(self, engine_id, use_gpu, spec, gen):
        """Фоновый поток для скачивания (не блокирует очередь)."""

        def _on_progress(pct, label):
            with self._state_lock:
                is_current = gen == self._load_gen
            if is_current:
                self.progress.emit(pct, label)

        try:
            from huggingface_hub import snapshot_download

            tracker = _DownloadTracker(_on_progress)
            tqdm_cls = _make_progress_tqdm(tracker)
            # Скачивание может занять 10 минут
            path = snapshot_download(repo_id=spec["repo"], tqdm_class=tqdm_cls)

            with self._state_lock:
                is_current = gen == self._load_gen
            if not is_current:
                return

            # СВЕТОФОР: Скачивание завершено. Кладём задачу на загрузку в память
            # обратно в безопасную главную очередь ModelManager (защита PyTorch от крашей).
            self._tasks.put(("load_weights", engine_id, use_gpu, path, gen))
        except Exception as e:
            with self._state_lock:
                is_current = gen == self._load_gen
            if not is_current:
                return
            # _drop_model() и failed.emit() выполняются только в потоке ModelManager.
            self._tasks.put(("download_failed", engine_id, str(e), gen))
        finally:
            with self._state_lock:
                if self._downloading_gen == gen:
                    self._downloading_engine = None
                    self._downloading_gen = None

    def _handle_download_failed(self, engine_id, error, gen):
        with self._state_lock:
            if gen != self._load_gen:
                return
        self._drop_model()
        self.failed.emit(engine_id, error)

    def _load_weights(self, engine_id, use_gpu, path, gen=None):
        """Выполняется в безопасном потоке ModelManager."""
        if gen is not None:
            with self._state_lock:
                if gen != self._load_gen:
                    return
        try:
            self.progress.emit(-1, "Загрузка весов в память VRAM/RAM…")

            import torch
            from transformers import AutoModelForSeq2SeqLM, AutoTokenizer

            self._drop_model()
            tokenizer = AutoTokenizer.from_pretrained(path)
            model = AutoModelForSeq2SeqLM.from_pretrained(path)

            device = "cuda" if (use_gpu and torch.cuda.is_available()) else "cpu"
            model = model.to(device)

            if engine_id == ENGINE_NLLB:
                # _NllbTranslator.SRC никогда не был определён (атрибут отсутствует
                # в классе), что молча валило загрузку NLLB AttributeError'ом.
                # Берём начальный src_lang из реестра языков: eng_Latn по умолчанию.
                # На каждом translate() значение всё равно пересчитывается через
                # get_nllb_code(src_lang), поэтому достаточно валидного старта.
                tokenizer.src_lang = get_nllb_code("en")
                self._translator = _NllbTranslator(model, tokenizer, device)
            else:
                self._translator = _OpusTranslator(model, tokenizer, device)

            self._current_id = engine_id
            self.ready.emit(engine_id)
        except Exception as e:
            self._drop_model()
            self.failed.emit(engine_id, str(e))

    def _load_llama(self, use_gpu, model_filename="", n_threads=0):
        try:
            from backend.llama_server import LlamaServerTranslator, is_available

            ok, _ = is_available(model_filename)
            if not ok:
                self._drop_model()
                self.failed.emit(
                    ENGINE_QWEN, "Файл .gguf или llama-server.exe не найдены"
                )
                return

            # A4: Smoke Test перед каждым start(), не только после свежего
            # скачивания. ARCHITECTURE.md обещает «mandatory Smoke Test before
            # use». Если llama-server.exe уже стоит (маркер .backend есть) и
            # бинарник позже сломался (антивирус, частичная запись, замена DLL),
            # без smoke test пользователь ждал бы до 180с и видел RuntimeError.
            # Теперь — человеческая диагностика AVX2/VC++ из run_smoke_test().
            from backend.runtime_manager import run_smoke_test

            smoke_ok, smoke_msg = run_smoke_test()
            if not smoke_ok:
                self._drop_model()
                self.failed.emit(ENGINE_QWEN, f"Smoke test: {smoke_msg}")
                return

            self.progress.emit(-1, "Запуск llama-server…")
            self._drop_model()
            # Передаем n_threads в транслятор:
            tr = LlamaServerTranslator(
                use_gpu=use_gpu, model_filename=model_filename, n_threads=n_threads
            )
            tr.start()
            self._translator = tr
            self._current_id = ENGINE_QWEN
            self.ready.emit(ENGINE_QWEN)
        except Exception as e:
            self._drop_model()
            self.failed.emit(ENGINE_QWEN, str(e))

    def _unload(self):
        with self._state_lock:
            self._load_gen += 1
            self._downloading_engine = None
            self._downloading_gen = None
        if self._translator is not None:
            self._drop_model()

    def _translate(self, text, seq, src_lang="en", dst_lang="ru"):
        if self._translator is None:
            self.translation_result.emit(
                seq,
                "[Локальная модель ещё не готова — попробуйте через несколько секунд]",
            )
            return
        try:
            self.translation_result.emit(
                seq, self._translator.translate(text, src_lang, dst_lang)
            )
        except Exception as e:
            self.translation_result.emit(seq, f"[Ошибка локального перевода: {e}]")

    def _apply_device(self, use_gpu):
        self._use_gpu = use_gpu

        # Если активен Qwen / llama-server — выгружаем из VRAM и перезапускаем
        if self._current_id == ENGINE_QWEN and self._translator is not None:
            m_file = getattr(self._translator, "_model_filename", "")
            n_threads = getattr(self._translator, "_n_threads", 0)
            self.progress_started.emit()
            self.progress.emit(
                -1,
                "Освобождение VRAM и перезапуск на CPU…"
                if not use_gpu
                else "Перенос модели в GPU (VRAM)…",
            )
            self._drop_model()
            self._load_llama(use_gpu, m_file, n_threads)
            return

        if self._translator is None:
            return

        cuda_ok = False
        if "torch" in sys.modules:
            import torch

            cuda_ok = torch.cuda.is_available()

        device = "cuda" if (use_gpu and cuda_ok) else "cpu"
        try:
            self._translator.to_device(device)
        except Exception as e:
            self.failed.emit(
                self._current_id or "", f"Не удалось перенести модель: {e}"
            )

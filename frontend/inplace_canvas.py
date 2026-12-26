"""Полноэкранный прозрачный сквозной холст (AR-Canvas) для замещения текста."""

import ctypes
import math
import sys
import unicodedata
from ctypes import wintypes
from dataclasses import dataclass

from PIL import ImageGrab
from PySide6.QtCore import (
    QEasingCurve,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRunnable,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget


@dataclass
class InPlaceBlock:
    rect: QRect
    text: str
    bg_color: QColor
    font_size: int
    angle: float = 0.0
    text_opacity: float = 1.0  # 0.0..1.0, применяется к цвету текста в paintEvent


def _is_cjk_single(ch: str) -> bool:
    """True, если одиночный символ — CJK (kana/hangul/han), валидная реплика.

    Одиночные Latin-буквы — обычно OCR-артефакты (осколки 'i', 'e', 'o', '\').
    Одиночные CJK-символы — валидные: японские кана (ね, は), корейские слоги (아),
    китайские иероглифы. Раньше cluster_lines отбрасывала ВСЕ одиночные символы
    кроме !,?,—,- — это ломало японский/корейский/китайский текст.
    """
    if not ch:
        return False
    try:
        name = unicodedata.name(ch, "")
        upper = name.upper()
        return any(
            s in upper
            for s in (
                "HIRAGANA",
                "KATAKANA",
                "HANGUL",
                "CJK",
                "IDEOGRAPHIC",
                "BOPOMOFO",
                "YI",
            )
        )
    except ValueError:
        return False


def cluster_lines(blocks: list[dict], max_v_gap_ratio: float = 1.15) -> list[dict]:
    """Усовершенствованная кластеризация для сложных интерфейсов и бабблов.
    Отсеивает одиночный мусор OCR и предотвращает слипание независимых блоков.
    """
    if not blocks:
        return []

    # 1. Отсеиваем очевидный шум OCR (одиночные символы, кроме знаков препинания диалогов)
    valid_blocks = []
    for b in blocks:
        txt = b.get("text", "").strip()
        if not txt:
            continue
        # Пропускаем одиночные буквы-артефакты (i, e, o, \) если это не знаки диалога
        # или CJK-символ (кана/хангыль/хань — валидная одиночная реплика).
        if len(txt) == 1 and txt not in ("!", "?", "—", "-"):  # noqa: SIM102
            if not _is_cjk_single(txt):
                continue
        valid_blocks.append(b)

    if not valid_blocks:
        return []

    # Динамический лимит высоты кластера: раньше был hardcoded 140px, что ломало
    # большие VN-диалоговые окна (8+ строк по 20px = 160px > 140). Берём median
    # высоту блоков × 12 как верхнюю границу, но не меньше 140 (для manga).
    # Множитель 12: VN-диалог 8 строк × 22px = 176px, max(140, 20*12)=240 —
    # проходит. Manga с 15px строками: max(140, 15*12)=180 — 12 строк, достаточно.
    heights = [b["rect"][3] for b in valid_blocks if b["rect"][3] > 0]
    median_h = sorted(heights)[len(heights) // 2] if heights else 20
    max_cluster_h = max(140, median_h * 12)

    # Сортируем: сверху вниз по Y, затем слева направо по X
    sorted_blocks = sorted(valid_blocks, key=lambda b: (b["rect"][1], b["rect"][0]))
    clusters = []

    for b in sorted_blocks:
        bx, by, bw, bh = b["rect"]
        placed = False

        for c in clusters:
            cx, cy, cw, ch = c["rect"]
            c_bottom = cy + ch
            v_gap = by - c_bottom
            avg_h = (ch + bh) / 2

            # А. Проверяем слова на одной горизонтальной строке
            v_overlap = max(0, min(cy + ch, by + bh) - max(cy, by))
            h_gap = bx - (cx + cw)
            same_line = (v_overlap >= 0.6 * min(ch, bh)) and (
                -5 <= h_gap <= 2.0 * avg_h
            )

            # Б. Проверяем следующую строку того же абзаца/баббла
            h_left = max(cx, bx)
            h_right = min(cx + cw, bx + bw)
            h_overlap = max(0, h_right - h_left)
            min_w = min(cw, bw)

            horizontal_aligned = (h_overlap / max(min_w, 15)) >= 0.45
            current_cluster_height = (c_bottom - cy) + bh
            not_too_tall = current_cluster_height <= max_cluster_h

            next_line = (
                -avg_h * 0.2 <= v_gap <= avg_h * max_v_gap_ratio
                and horizontal_aligned
                and not_too_tall
            )

            if same_line or next_line:
                c["texts"].append(b["text"])
                c["blocks"].append(b)
                nx = min(cx, bx)
                ny = min(cy, by)
                nw = max(cx + cw, bx + bw) - nx
                nh = max(cy + ch, by + bh) - ny
                c["rect"] = [nx, ny, nw, nh]
                placed = True
                break

        if not placed:
            clusters.append(
                {"texts": [b["text"]], "blocks": [b], "rect": list(b["rect"])}
            )

    # Ограничиваем максимальное количество одновременных плашек до разумных 12
    # (отсекая мелкие паразитные кнопки по краям)
    if len(clusters) > 12:
        clusters.sort(key=lambda c: len(" ".join(c["texts"])), reverse=True)
        clusters = clusters[:12]
        # Возвращаем естественный порядок чтения (сверху-вниз)
        clusters.sort(key=lambda c: c["rect"][1])

    return [
        {
            "text": " ".join(c["texts"]),
            "rect": QRect(c["rect"][0], c["rect"][1], c["rect"][2], c["rect"][3]),
            "blocks": c["blocks"],
        }
        for c in clusters
    ]


def _get_rect_scale(rect: QRect) -> float:
    """Возвращает devicePixelRatio монитора под логическим rect."""
    try:
        app = QApplication.instance()
        if not app:
            return 1.0
        screen = app.screenAt(rect.center()) or app.primaryScreen()
        if screen is not None:
            return float(screen.devicePixelRatio())
    except Exception:
        pass
    return 1.0


def sample_background_color(rect: QRect) -> QColor:
    """Замеряет цвет фона по 4 углам с отступом 3 логических px."""
    try:
        x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
        if w < 10 or h < 10:
            return QColor(20, 20, 24, 235)

        # ImageGrab работает в физических пикселях — масштабируем bbox и отступ.
        scale = _get_rect_scale(rect)
        px = int(x * scale)
        py = int(y * scale)
        px2 = int((x + w) * scale)
        py2 = int((y + h) * scale)
        if px2 - px < 2 or py2 - py < 2:
            return QColor(20, 20, 24, 235)

        crop = ImageGrab.grab(bbox=(px, py, px2, py2), all_screens=True)
        cw, ch = crop.size
        inset = max(1, round(3 * scale))

        # 4 точки с отступом внутрь (масштабированным под DPI)
        c_pts = [
            (min(inset, cw - 1), min(inset, ch - 1)),
            (max(0, cw - 1 - inset), min(inset, ch - 1)),
            (min(inset, cw - 1), max(0, ch - 1 - inset)),
            (max(0, cw - 1 - inset), max(0, ch - 1 - inset)),
        ]
        r = sum(crop.getpixel(p)[0] for p in c_pts) // 4
        g = sum(crop.getpixel(p)[1] for p in c_pts) // 4
        b = sum(crop.getpixel(p)[2] for p in c_pts) // 4
        return QColor(r, g, b, 240)  # Матовая непрозрачность 240/255
    except Exception:
        return QColor(20, 20, 24, 240)


def find_optimal_font_size(
    text: str, max_w: int, max_h: int, min_sz: int = 9, max_sz: int = 40
) -> int:
    """Бинарный поиск идеального кегля шрифта под рамку за O(log N)."""
    best = min_sz
    low, high = min_sz, max_sz

    while low <= high:
        mid = (low + high) // 2
        metrics = QFontMetrics(QFont("Segoe UI", mid, QFont.Weight.Bold))
        # Считаем высоту с учетом переноса слов
        rect = metrics.boundingRect(
            QRect(0, 0, max_w, 0), Qt.TextFlag.TextWordWrap, text
        )

        if rect.height() <= max_h and rect.width() <= max_w:
            best = mid
            low = mid + 1
        else:
            high = mid - 1

    return best


class _BgSampleTask(QRunnable):
    """Фоновый «Хамелеон»: один общий ImageGrab.grab() на все плашки."""

    DEFAULT_RGBA = (20, 20, 24, 245)

    def __init__(self, seq: int, rect_specs: list, report_ready):
        super().__init__()
        self._seq = seq
        self._rect_specs = rect_specs  # [(px, py, px2, py2, inset) | None, ...]
        self._report_ready = report_ready

    def run(self):
        colors = [self.DEFAULT_RGBA] * len(self._rect_specs)
        valid = [s for s in self._rect_specs if s is not None]
        if valid:
            try:
                ux0 = min(s[0] for s in valid)
                uy0 = min(s[1] for s in valid)
                ux1 = max(s[2] for s in valid)
                uy1 = max(s[3] for s in valid)
                if ux1 - ux0 >= 2 and uy1 - uy0 >= 2:
                    crop = ImageGrab.grab(bbox=(ux0, uy0, ux1, uy1), all_screens=True)
                    cw, ch = crop.size
                    for idx, spec in enumerate(self._rect_specs):
                        if spec is None:
                            continue
                        px, py, px2, py2, inset = spec
                        rx0, ry0 = px - ux0, py - uy0
                        rx1, ry1 = px2 - ux0, py2 - uy0
                        pts = [
                            (
                                max(0, min(cw - 1, rx0 + inset)),
                                max(0, min(ch - 1, ry0 + inset)),
                            ),
                            (
                                max(0, min(cw - 1, rx1 - 1 - inset)),
                                max(0, min(ch - 1, ry0 + inset)),
                            ),
                            (
                                max(0, min(cw - 1, rx0 + inset)),
                                max(0, min(ch - 1, ry1 - 1 - inset)),
                            ),
                            (
                                max(0, min(cw - 1, rx1 - 1 - inset)),
                                max(0, min(ch - 1, ry1 - 1 - inset)),
                            ),
                        ]
                        r = sum(crop.getpixel(p)[0] for p in pts) // 4
                        g = sum(crop.getpixel(p)[1] for p in pts) // 4
                        b = sum(crop.getpixel(p)[2] for p in pts) // 4
                        colors[idx] = (r, g, b, 245)
            except Exception:
                pass
        try:
            self._report_ready(self._seq, colors)
        except RuntimeError:
            pass


class InPlaceCanvas(QWidget):
    """Невидимый полноэкранный слой поверх рабочего стола и игр."""

    # Сигнал точечного клика с координатами мыши (X, Y)
    point_translate_requested = Signal(QPoint)
    _bg_colors_ready = Signal(int, object)

    def __init__(self):
        super().__init__()

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        screen = QApplication.primaryScreen()
        if screen:
            self.setGeometry(screen.virtualGeometry())

        self.active_blocks: list[InPlaceBlock] = []
        self._bg_seq = 0
        self._pending_blocks: list[InPlaceBlock] = []
        self._bg_colors_ready.connect(self._on_bg_colors_ready)

        # Таймер автоматического скрытия перевода через 10 секунд бездействия
        self._fade_timer = QTimer(self)
        self._fade_timer.setSingleShot(True)
        self._fade_timer.timeout.connect(self.fade_out_and_clear)

        # закрытие по правой кнопке мыши
        # F5: ранее таймер крутился каждые 25мс бесконечно, даже когда холст
        # скрыт и active_blocks пуст. Теперь стартуем по требованию из
        # display_structured_translation и останавливаем в clear() /
        # fade_out_and_clear — экономим CPU в простое.
        self._mouse_actions_enabled = True
        self._was_m_down = False
        self._mouse_timer = QTimer(self)
        self._mouse_timer.setInterval(25)
        self._mouse_timer.timeout.connect(self._check_mouse_actions)
        # НЕ стартуем здесь — запустится при первой показанной плашке (если включено).

        self._current_capture_visibility = False
        self._affinity_applied_hwnd = None
        self._affinity_applied_value = None
        self._styles_applied_hwnd = None
        # Окно видно глазам, но для захвата экрана (OCR / ImageGrab) оно невидимо!
        # Сам SetWindowDisplayAffinity применится в showEvent (без раннего winId()).
        self.set_capture_visibility(False)

    def set_mouse_actions_enabled(self, enabled: bool):
        """Включает/выключает глобальный поллинг ПКМ/СКМ через GetAsyncKeyState."""
        self._mouse_actions_enabled = bool(enabled)
        if not self._mouse_actions_enabled:
            if self._mouse_timer.isActive():
                self._mouse_timer.stop()
            self._was_m_down = False
        elif self.active_blocks and not self._mouse_timer.isActive():
            self._mouse_timer.start()

    def _check_mouse_actions(self):
        """ГЛОБАЛЬНО опрашивает клики мыши (Win32 GetAsyncKeyState, 25 мс),
        пока холст видим и на нём есть активные плашки:
        - ПКМ (0x02): мгновенно убирает перевод с экрана.
        - СКМ / Колёсико (0x04): запрашивает точечный перевод под курсором.

        Не срабатывает при скрытом холсте (например, Alt+Tab из игры) и может
        быть полностью отключён настройкой inplace_mouse_actions.
        """
        if sys.platform != "win32" or not self._mouse_actions_enabled:
            return
        if not self.isVisible() or not self.active_blocks:
            self._was_m_down = False
            return

        user32 = ctypes.windll.user32

        # 0x02 = VK_RBUTTON (ПКМ)
        is_r_down = bool(user32.GetAsyncKeyState(0x02) & 0x8000)
        # 0x04 = VK_MBUTTON (Клик на Колесико / СКМ)
        is_m_down = bool(user32.GetAsyncKeyState(0x04) & 0x8000)

        # 1. ПКМ закрывает активный перевод
        if is_r_down and self.active_blocks:
            self.fade_out_and_clear()

        # 2. Клик на СКМ (Колесико) триггерит точечный перевод под курсором
        # Защита от спама (срабатывает ровно один раз на нажатие, пока не отпустишь)
        if is_m_down and not self._was_m_down:
            pos = QCursor.pos()
            print(f"[inplace] Сработал СКМ (Колесико) в точке ({pos.x()}, {pos.y()})")
            self.point_translate_requested.emit(pos)

        self._was_m_down = is_m_down

    def display_structured_translation(
        self,
        clusters: list[dict],
        translated_texts: list[str],
        text_opacity: float = 1.0,
    ):
        """Готовит плашки и запускает фоновый замер цвета фона (1 общий ImageGrab).

        text_opacity (0.0..1.0) применяется только к цвету текста, не к подложке —
        позволяет опускать фон, сохраняя читаемость перевода.
        """
        if not clusters or not translated_texts:
            return

        text_alpha = max(0.0, min(1.0, float(text_opacity)))
        new_blocks = []
        rect_specs = []

        for i, c in enumerate(clusters):
            txt = translated_texts[i].strip() if i < len(translated_texts) else ""
            if not txt or txt == "[skip]":
                continue

            target_rect = c["rect"]
            padded_rect = target_rect.adjusted(-6, -4, 6, 4)

            # Вычисляем угол наклона (atan2)
            angle = 0.0
            if c.get("blocks") and "polygon" in c["blocks"][0]:
                poly = c["blocks"][0]["polygon"]
                if len(poly) >= 2:
                    dx = poly[1][0] - poly[0][0]
                    dy = poly[1][1] - poly[0][1]
                    calc_angle = math.degrees(math.atan2(dy, dx))
                    if abs(calc_angle) >= 1.5:
                        angle = calc_angle

            # Автоподбор шрифта
            font_size = find_optimal_font_size(
                txt, padded_rect.width() - 12, padded_rect.height() - 8
            )

            # Адаптивный рост плашки вниз
            metrics = QFontMetrics(QFont("Segoe UI", font_size, QFont.Weight.Bold))
            calc_rect = metrics.boundingRect(
                QRect(0, 0, padded_rect.width() - 12, 0),
                Qt.TextFlag.TextWordWrap,
                txt,
            )
            if calc_rect.height() + 10 > padded_rect.height():
                padded_rect.setHeight(calc_rect.height() + 10)

            # Переводим rect в физические px на GUI-потоке; сам grab уходит в фон.
            x, y, w, h = (
                padded_rect.x(),
                padded_rect.y(),
                padded_rect.width(),
                padded_rect.height(),
            )
            if w >= 10 and h >= 10:
                scale = _get_rect_scale(padded_rect)
                px, py = int(x * scale), int(y * scale)
                px2, py2 = int((x + w) * scale), int((y + h) * scale)
                inset = max(1, round(3 * scale))
                rect_specs.append(
                    (px, py, px2, py2, inset)
                    if (px2 - px >= 2 and py2 - py >= 2)
                    else None
                )
            else:
                rect_specs.append(None)

            new_blocks.append(
                InPlaceBlock(
                    rect=padded_rect,
                    text=txt,
                    bg_color=QColor(20, 20, 24, 245),
                    font_size=font_size,
                    angle=angle,
                    text_opacity=text_alpha,
                )
            )

        if not new_blocks:
            return

        # Останавливаем затухание, если оно шло в этот момент
        if (
            hasattr(self, "_anim_out")
            and self._anim_out.state() == QPropertyAnimation.State.Running
        ):
            self._anim_out.stop()
        self._is_fading_out = False

        self._bg_seq += 1
        self._pending_blocks = new_blocks
        task = _BgSampleTask(self._bg_seq, rect_specs, self._bg_colors_ready.emit)
        QThreadPool.globalInstance().start(task)

    def _on_bg_colors_ready(self, seq: int, colors: list):
        """Слот GUI-потока: подставляет цвета фона и показывает плашки."""
        if seq != self._bg_seq:
            return
        blocks = self._pending_blocks
        self._pending_blocks = []
        if not blocks:
            return
        for block, rgba in zip(blocks, colors):
            block.bg_color = QColor(*rgba)
        self._present_blocks(blocks)

    def _present_blocks(self, new_blocks: list[InPlaceBlock]):
        print(f"[inplace] Отрисовано независимых плашек: {len(new_blocks)}")
        self.active_blocks = new_blocks

        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self.update()

        # F4: ранее каждый display_structured_translation создавал новый
        # QPropertyAnimation(self, ...) и присваивал self._anim_in. Старый
        # экземпляр оставался жив как Qt-child self и с dangling
        # finished.connect(...) closure. Явно deleteLater() старую анимацию.
        old_anim = getattr(self, "_anim_in", None)
        if old_anim is not None:
            try:
                old_anim.finished.disconnect()
            except (TypeError, RuntimeError):
                pass
            old_anim.deleteLater()
        self._anim_in = QPropertyAnimation(self, b"windowOpacity")
        self._anim_in.setDuration(180)
        self._anim_in.setStartValue(0.0)
        self._anim_in.setEndValue(1.0)
        self._anim_in.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim_in.start()

        # F5: запускаем mouse_timer только когда есть что слушать и функция включена.
        if self._mouse_actions_enabled and not self._mouse_timer.isActive():
            self._mouse_timer.start()

        self._fade_timer.start(12000)

    def display_translation(self, raw_blocks: list[dict], translated_text: str):
        """Интеллектуальный роутер: делит текст на кластеры и раскладывает по плашкам."""
        clusters = cluster_lines(raw_blocks)
        if not clusters:
            return

        # Если кластер один — отдаем весь перевод ему
        if len(clusters) == 1:
            self.display_structured_translation(clusters, [translated_text])
            return

        # Если строк несколько, пробуем разбить по переносам строк
        lines = [ln.strip() for ln in translated_text.split("\n") if ln.strip()]
        if len(lines) < len(clusters):
            # Добиваем пустыми или оригиналом
            lines += [""] * (len(clusters) - len(lines))

        self.display_structured_translation(clusters, lines)

    def clear(self):
        """Очистить холст."""
        self._bg_seq += 1
        self._pending_blocks.clear()
        self.active_blocks.clear()
        # F5: останавливаем mouse_timer в простое — некого слушать.
        # _fade_timer останавливаем тоже, иначе он мог бы стрельнуть
        # fade_out_and_clear через 12с после явного clear() и создать
        # лишний _anim_out.
        if self._mouse_timer.isActive():
            self._mouse_timer.stop()
        if self._fade_timer.isActive():
            self._fade_timer.stop()
        self.update()

    def set_capture_visibility(self, visible_to_capture: bool):
        """Переключает видимость для сторонних программ (ShareX, OBS) на лету со строгой типизацией x64."""
        self._current_capture_visibility = bool(visible_to_capture)

        if sys.platform != "win32":
            return
        # Не форсируем создание нативного HWND до showEvent: иначе при смене
        # флагов или пересоздании окна affinity потеряется.
        if not self.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            return
        self._apply_capture_affinity()

    def _apply_capture_affinity(self):
        """Применяет SetWindowDisplayAffinity к текущему HWND (идемпотентно для пары hwnd+state)."""
        if sys.platform != "win32":
            return
        desired = bool(getattr(self, "_current_capture_visibility", False))
        try:
            hwnd = int(self.winId())
            if not hwnd:
                return
            if (
                getattr(self, "_affinity_applied_hwnd", None) == hwnd
                and getattr(self, "_affinity_applied_value", None) == desired
            ):
                return

            user32 = ctypes.windll.user32
            user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
            user32.SetWindowDisplayAffinity.restype = wintypes.BOOL

            # 0x00000000 = WDA_NONE (видно ShareX и OBS)
            # 0x00000011 = WDA_EXCLUDEFROMCAPTURE (скрыто от скриншотов)
            affinity = 0x00000000 if desired else 0x00000011
            ok = bool(user32.SetWindowDisplayAffinity(hwnd, affinity))

            if ok:
                self._affinity_applied_hwnd = hwnd
                self._affinity_applied_value = desired
            else:
                # Не кэшируем неудачу — повторим при следующем showEvent/переключении.
                self._affinity_applied_hwnd = None
                self._affinity_applied_value = None

            status_text = (
                "ВЫКЛЮЧЕНА (ShareX ВИДИТ плашку)"
                if desired
                else "ВКЛЮЧЕНА (Плашка СКРЫТА от ShareX/OBS)"
            )
            print(
                f"[inplace] Защита от захвата: {status_text} | результат Windows API: {ok}"
            )
        except Exception as e:
            print(f"[inplace] Ошибка переключения защиты захвата: {e}")

    def _apply_win32_overlay_styles(self):
        """Добавляет WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_NOACTIVATE к текущему HWND."""
        if sys.platform != "win32":
            return
        try:
            hwnd = int(self.winId())
            if not hwnd or getattr(self, "_styles_applied_hwnd", None) == hwnd:
                return

            user32 = ctypes.windll.user32
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_NOACTIVATE = 0x08000000
            # WS_EX_TOOLWINDOW уже установлен Qt.WindowType.Tool, но OR'им для надёжности
            WS_EX_TOOLWINDOW = 0x00000080

            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            new_style = (
                ex_style
                | WS_EX_LAYERED
                | WS_EX_TRANSPARENT
                | WS_EX_NOACTIVATE
                | WS_EX_TOOLWINDOW
            )
            if new_style != ex_style:
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
                print(
                    "[inplace] Win32 overlay styles применены: "
                    "WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_NOACTIVATE"
                )
            self._styles_applied_hwnd = hwnd
        except Exception as e:
            print(f"[inplace] Ошибка применения Win32 overlay styles: {e}")

    def showEvent(self, event):
        """Применяем Win32 styles и capture affinity к актуальному HWND."""
        super().showEvent(event)
        self._apply_win32_overlay_styles()
        self._apply_capture_affinity()

    def paintEvent(self, event):
        """Отрисовка плашек перевода на холсте с поддержкой пространственного наклона."""
        if not self.active_blocks:
            return

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        for b in self.active_blocks:
            rect = b.rect

            p.save()  # 1. Сохраняем состояние холста

            # 2. Переносим центр координат в центр нашей плашки
            cx = rect.center().x()
            cy = rect.center().y()
            p.translate(cx, cy)

            # 3. Поворачиваем холст на угол наклона текста в игре
            if abs(b.angle) >= 1.5:
                p.rotate(b.angle)

            # 4. Локальные координаты прямоугольника относительно центра (0, 0)
            w = rect.width()
            h = rect.height()
            local_rect = QRect(-w // 2, -h // 2, w, h)

            # 5. Рисуем матовую подложку «Хамелеон»
            p.setBrush(b.bg_color)
            p.setPen(QPen(QColor(255, 255, 255, 40), 1))
            p.drawRoundedRect(local_rect, 6, 6)

            # 6. Рисуем текст перевода (он автоматически повернётся вместе с холстом!)
            # text_opacity применяется только к цвету текста — не к подложке.
            text_alpha_byte = max(
                0, min(255, int(255 * getattr(b, "text_opacity", 1.0)))
            )
            p.setPen(QColor(245, 240, 235, text_alpha_byte))
            p.setFont(QFont("Segoe UI", b.font_size, QFont.Weight.Bold))
            p.drawText(
                local_rect.adjusted(8, 6, -8, -6),
                Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignCenter,
                b.text,
            )

            p.restore()  # 7. Возвращаем холст в исходное положение

    def nativeEvent(self, eventType, message):
        """Сквозной клик (HTTRANSPARENT)."""
        if eventType == b"windows_generic_MSG" and sys.platform == "win32":
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0084:  # WM_NCHITTEST
                return True, -1
        return super().nativeEvent(eventType, message)

    def fade_out_and_clear(self):
        """Плавное растворение плашек перед очисткой (вызывается по ПКМ)."""
        if not self.active_blocks or getattr(self, "_is_fading_out", False):
            return

        self._is_fading_out = True
        self._fade_timer.stop()

        # F4: deleteLater() старую _anim_out, иначе накапливаются Qt-children
        # с неотвязанными finished.connect(_on_hidden) closures.
        old_anim = getattr(self, "_anim_out", None)
        if old_anim is not None:
            try:
                old_anim.finished.disconnect()
            except (TypeError, RuntimeError):
                pass
            old_anim.deleteLater()

        self._anim_out = QPropertyAnimation(self, b"windowOpacity")
        self._anim_out.setDuration(120)  # Быстрое и мягкое затухание
        self._anim_out.setStartValue(self.windowOpacity())
        self._anim_out.setEndValue(0.0)

        def _on_hidden():
            self.clear()
            self._is_fading_out = False

        self._anim_out.finished.connect(_on_hidden)
        self._anim_out.start()

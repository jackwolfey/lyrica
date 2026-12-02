"""歌词面板（自绘）。

为什么不用 QListWidget / 每行一个 QLabel：
v1.1.2 的实测结论 —— 208 行 QLabel + 207 个独立定时器会让事件循环长期
50% 饱和。这里只在**一个** QWidget 的 paintEvent 里画可视的 5~7 行，
滚动用单一 QTimer 做补间，静止时零定时器、零子控件。

同步精度说明：播放器每 300ms 发一次 position_changed，所以「行切换」
本身有最多 0.3s 的延迟。因此这里**不对位置信号做逐帧动画**，只在行号
变化时启动一次短补间；否则 300ms 只有 3 帧，滚动会一顿一顿。

滚轮浏览：滚轮一旦介入就进入「手动浏览」态，播放位置信号只更新高亮、
不再抢滚动位置；**鼠标移出歌词区域即自动回位**（点击某行则 seek 到该行）。
纯文本歌词（无时间轴）同样可以用滚轮通读。
"""

from __future__ import annotations

import math
from typing import Optional

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .lyrics import LyricsDocument

STATE_EMPTY = "empty"
STATE_LOADING = "loading"
STATE_NOT_FOUND = "not_found"
STATE_INSTRUMENTAL = "instrumental"
STATE_DISABLED = "disabled"
STATE_READY = "ready"


class LyricsView(QWidget):
    """滚动歌词显示区。点击某行可 seek 到该行时间。"""

    seek_requested = Signal(float)

    _ANIM_INTERVAL = 55      # ms，约 18 fps，仅在补间过程中运行
    _ANIM_FACTOR = 0.34      # 每帧向目标靠拢的比例
    _LINE_EXTRA = 14         # 行高额外留白
    _CENTER_RATIO = 0.42     # 当前行落在高度的 42% 处（略偏上，看着舒服）
    _FADE_SPAN = 3.2         # 超出当前行多少行后完全淡出
    _WHEEL_LINES = 2.0       # 滚轮一格滚几行
    _WHEEL_UNIT = 120.0      # 一格滚轮的角度增量

    COLOR_CURRENT = "#89b4fa"   # Catppuccin blue
    COLOR_NEAR = "#cdd6f4"
    COLOR_FAR = "#6c7086"
    COLOR_HINT = "#7f849c"      # overlay1：比 overlay0 亮一档，深色底上才看得清
    COLOR_BADGE_EDGE = "#313244"  # surface0：浏览提示的描边

    def __init__(self, parent=None):
        super().__init__(parent)
        self._doc: Optional[LyricsDocument] = None
        self._state: str = STATE_EMPTY
        self._placeholder: str = "暂无歌词"
        self._hint: str = ""
        self._current: int = -1
        self._target: int = 0
        self._scroll: float = 0.0
        # 跟随播放 vs 手动浏览。滚轮一旦介入就停跟随，鼠标移出歌词区即恢复
        self._following: bool = True
        self._wheel_residual: float = 0.0

        self._anim = QTimer(self)
        self._anim.setInterval(self._ANIM_INTERVAL)
        self._anim.timeout.connect(self._on_anim_tick)

    # ==================== 对外接口 ====================

    @property
    def state(self) -> str:
        return self._state

    @property
    def current_index(self) -> int:
        return self._current

    @property
    def document(self) -> Optional[LyricsDocument]:
        return self._doc

    @property
    def following(self) -> bool:
        """是否仍在跟随播放位置（滚轮浏览后为 False）。"""
        return self._following

    def set_state(self, state: str, text: str, hint: str = "") -> None:
        """无歌词时的占位状态。会清掉当前文档，停掉补间。"""
        self._anim.stop()
        self._doc = None
        self._state = state
        self._placeholder = text
        self._hint = hint
        self._current = -1
        self._target = 0
        self._scroll = 0.0
        self._following = True
        self._wheel_residual = 0.0
        self.update()

    def set_document(self, doc: Optional[LyricsDocument], hint: str = "") -> None:
        if doc is None or doc.is_empty():
            self.set_state(STATE_EMPTY, "暂无歌词", hint)
            return
        self._anim.stop()
        self._doc = doc
        self._state = STATE_READY
        self._hint = hint
        self._current = -1
        self._target = 0
        self._scroll = 0.0
        self._following = True
        self._wheel_residual = 0.0
        if doc.plain_only:
            self._hint = hint or "纯文本歌词 · 无时间轴"
        self.update()

    def set_offset_ms(self, offset_ms: int) -> None:
        if self._doc is not None:
            self._doc.offset_ms = int(offset_ms)
            self.update()

    def resync(self, position: float) -> None:
        """偏移改变后立即按新偏移重算当前行，不必等下一次 position_changed。"""
        self._current = -2  # 哨兵值，保证 set_position 不会因为"行号没变"而早退
        self.set_position(position)

    def clear(self) -> None:
        self.set_state(STATE_EMPTY, "暂无歌词")

    def set_position(self, position: float) -> None:
        """由 position_changed 驱动。只在「行号变化」时启动补间。"""
        if self._doc is None or not self._doc.has_timeline:
            return
        index = self._doc.index_at(position)
        if index == self._current:
            return

        # 前奏阶段 index = -1：把视图停在第一行，但不点亮（避免提前高亮）
        jump = self._current < 0 or abs(index - self._current) > 2
        self._current = index

        if not self._following:
            # 手动浏览中：只同步高亮行，绝不抢滚动位置
            self.update()
            return

        self._target = max(0, index)

        if jump:
            # seek 或首句：直接跳，不做跨越几十行的补间（否则会像老虎机）
            self._anim.stop()
            self._scroll = float(self._target)
            self.update()
        elif not self._anim.isActive():
            self._anim.start()

    def resume_follow(self) -> None:
        """回到跟随播放（滚轮浏览后调用）。"""
        if self._following:
            return
        self._following = True
        self._wheel_residual = 0.0

        target = 0
        if self._doc is not None and self._doc.has_timeline:
            target = max(0, self._current)
        self._target = target

        if abs(target - self._scroll) > 6:
            # 从很远的地方回来直接跳，别滚几十行
            self._anim.stop()
            self._scroll = float(target)
            self.update()
        elif abs(target - self._scroll) < 0.02:
            self._anim.stop()
            self._scroll = float(target)
            self.update()
        elif not self._anim.isActive():
            self._anim.start()
        else:
            self.update()

    # ==================== 补间 ====================

    def _on_anim_tick(self) -> None:
        delta = self._target - self._scroll
        if abs(delta) < 0.02:
            self._scroll = float(self._target)
            self._anim.stop()
        else:
            self._scroll += delta * self._ANIM_FACTOR
        self.update()

    # ==================== 几何 ====================

    def _base_point_size(self) -> float:
        """字号来源兜底：QSS 可能把 font 设成 px，此时 pointSizeF() 返回 -1。"""
        font = self.font()
        if font.pointSizeF() > 0:
            return font.pointSizeF()
        pixel = font.pixelSize()
        if pixel > 0:
            return pixel * 0.75
        return 9.0

    def _fonts(self):
        base = QFont(self.font())
        base.setPointSizeF(max(8.0, self._base_point_size() + 1.5))
        current = QFont(base)
        current.setPointSizeF(base.pointSizeF() + 1.5)
        current.setBold(True)
        return base, current

    def _line_height(self) -> int:
        base, _ = self._fonts()
        return QFontMetrics(base).height() + self._LINE_EXTRA

    def _center_y(self) -> float:
        if self._doc is not None and self._doc.plain_only:
            return self._line_height() / 2 + 6
        return self.height() * self._CENTER_RATIO

    def _scroll_value(self) -> float:
        return self._scroll

    def _max_scroll(self) -> float:
        """可滚动上限（单位=行）。纯文本按「最后一行刚好露在底部」算。"""
        doc = self._doc
        if doc is None or not doc.texts:
            return 0.0
        if not doc.plain_only:
            return float(max(0, len(doc.texts) - 1))
        line_h = float(self._line_height())
        if line_h <= 0:
            return 0.0
        # plain 的 _center_y 是第一行的中线，据此推算底部还能露出几行
        visible = max(1.0, (self.height() - self._center_y()) / line_h + 0.5)
        return max(0.0, len(doc.texts) - visible)

    def _row_at(self, y: float) -> int:
        line_h = self._line_height()
        if line_h <= 0:
            return -1
        raw = self._scroll_value() + (y - self._center_y()) / line_h
        return int(round(raw))

    # ==================== 绘制 ====================

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)

        if self._doc is None or self._state != STATE_READY:
            self._paint_placeholder(painter)
            return

        doc = self._doc
        base_font, current_font = self._fonts()
        fm_base = QFontMetrics(base_font)
        line_h = fm_base.height() + self._LINE_EXTRA
        center_y = self._center_y()
        scroll = self._scroll_value()

        if doc.plain_only:
            first, last = 0, len(doc.texts) - 1
        else:
            span = self.height() / max(1, line_h) / 2 + 1
            first = max(0, int(math.floor(scroll - span)))
            last = min(len(doc.texts) - 1, int(math.ceil(scroll + span)))
            if first > last:
                return

        width = self.width()
        inner = QRectF(10.0, 0.0, max(1.0, width - 20.0), line_h)

        for index in range(first, last + 1):
            text = doc.texts[index]
            if not text:
                continue  # 空行 = 间奏占位，不画

            y = center_y + (index - scroll) * line_h
            if y < -line_h or y > self.height() + line_h:
                continue

            is_current = (index == self._current) and not doc.plain_only
            if is_current:
                font = current_font
                color = QColor(self.COLOR_CURRENT)
                color.setAlpha(255)
            else:
                font = base_font
                distance = abs(index - scroll)
                fade = max(0.0, 1.0 - distance / self._FADE_SPAN)
                color = QColor(self.COLOR_NEAR if fade > 0.55 else self.COLOR_FAR)
                color.setAlpha(int(70 + 150 * fade))

            painter.setFont(font)
            painter.setPen(color)
            rect = QRectF(inner)
            rect.moveTop(y - line_h / 2)
            metrics = QFontMetrics(font)
            elided = metrics.elidedText(
                text, Qt.ElideRight, int(max(1.0, rect.width()))
            )
            painter.drawText(rect, int(Qt.AlignHCenter | Qt.AlignVCenter), elided)

        self._paint_browse_hint(painter)

    def _paint_browse_hint(self, painter: QPainter) -> None:
        """浏览态角标。没有它，用户会以为歌词卡住了。"""
        if self._following:
            return
        text = "浏览中 · 移开回位"
        font = QFont(self.font())
        font.setPointSizeF(max(7.0, self._base_point_size() - 0.5))
        fm = QFontMetrics(font)

        # 面板很窄时退化成短文案，避免角标横穿整个面板或文字被裁掉
        if fm.horizontalAdvance(text) + 18 > self.width() - 12:
            text = "浏览中"
        width = fm.horizontalAdvance(text) + 18
        height = fm.height() + 6
        x = max(6.0, self.width() - width - 8.0)
        rect = QRectF(x, 6.0, width, height)

        painter.setPen(QPen(QColor(self.COLOR_BADGE_EDGE), 1))
        painter.setBrush(QColor(30, 30, 46, 238))
        painter.drawRoundedRect(rect, height / 2, height / 2)
        painter.setFont(font)
        painter.setPen(QColor(self.COLOR_HINT))
        painter.drawText(rect, int(Qt.AlignCenter), text)

    def _paint_placeholder(self, painter: QPainter) -> None:
        width = self.width()
        height = self.height()

        base_font, _ = self._fonts()
        title_font = QFont(base_font)
        title_font.setPointSizeF(base_font.pointSizeF() + 0.5)
        fm_title = QFontMetrics(title_font)

        hint_font = QFont(self.font())
        hint_font.setPointSizeF(max(7.5, self._base_point_size()))
        fm_hint = QFontMetrics(hint_font)

        hint_lines = []
        if self._hint:
            hint_lines = self._wrap(self._hint, fm_hint, max(40.0, width - 40.0))

        gap = 8
        hint_step = fm_hint.height() + 3
        block_height = fm_title.height()
        if hint_lines:
            block_height += gap + hint_step * len(hint_lines)
        top = max(6.0, (height - block_height) / 2)

        painter.setFont(title_font)
        painter.setPen(QColor(self.COLOR_NEAR))
        painter.drawText(
            QRectF(10.0, top, width - 20.0, fm_title.height()),
            int(Qt.AlignHCenter | Qt.AlignVCenter),
            self._placeholder,
        )

        if hint_lines:
            painter.setFont(hint_font)
            painter.setPen(QColor(self.COLOR_HINT))
            y = top + fm_title.height() + gap
            for line in hint_lines:
                painter.drawText(
                    QRectF(10.0, y, width - 20.0, fm_hint.height()),
                    int(Qt.AlignHCenter | Qt.AlignVCenter),
                    line,
                )
                y += hint_step

    @staticmethod
    def _wrap(text: str, metrics: QFontMetrics, max_width: float):
        """粗粒度折行：先按显式换行分段，再按字符累加。

        注意必须先切 `\\n` —— 否则 `drawText` 会在 QRectF 内自己再换一次行，
        超出 rect 高度后与下一行重叠（提示文字糊成一团）。
        """
        lines = []
        for paragraph in text.split("\n"):
            if not paragraph:
                lines.append("")
                continue
            current = ""
            for ch in paragraph:
                if metrics.horizontalAdvance(current + ch) > max_width and current:
                    lines.append(current)
                    current = ch
                else:
                    current += ch
            if current:
                lines.append(current)
        return lines

    # ==================== 交互 ====================

    def wheelEvent(self, event):
        """滚轮手动浏览。一旦滚动就脱离播放跟随，鼠标移出歌词区自动恢复。"""
        doc = self._doc
        if self._state != STATE_READY or doc is None or not doc.texts:
            super().wheelEvent(event)
            return

        delta = event.angleDelta().y()
        if delta == 0:
            # 触控板给的是小像素增量，折算成等效角度
            delta = event.pixelDelta().y() * 8
        if delta == 0:
            event.ignore()
            return

        self._wheel_residual += -delta / self._WHEEL_UNIT * self._WHEEL_LINES
        steps = int(self._wheel_residual)   # 截断取整，余量留到下一次
        if steps:
            self._wheel_residual -= steps
            self._scroll_by(steps)
        event.accept()

    def _scroll_by(self, steps: float) -> None:
        target = max(0.0, min(self._max_scroll(), self._scroll + steps))
        if abs(target - self._scroll) < 1e-6:
            return
        self._following = False
        self._anim.stop()
        self._scroll = target
        self.update()

    def mousePressEvent(self, event):
        doc = self._doc
        if (
            doc is None
            or not doc.has_timeline
            or event.button() != Qt.LeftButton
        ):
            super().mousePressEvent(event)
            return
        index = self._row_at(event.position().y())
        moment = doc.time_at(index)
        if moment is not None:
            # 点哪行就停哪行：先乐观对齐，再让 seek 的 position_changed 确认
            self._following = True
            self._wheel_residual = 0.0
            self._anim.stop()
            self._current = index
            self._target = max(0, index)
            self._scroll = float(self._target)
            self.update()
            self.seek_requested.emit(moment)
        event.accept()

    def leaveEvent(self, event):
        """光标移出歌词区域 = 浏览结束，自动回到当前播放行。

        浏览是"顺手看一眼"，不该要求用户再做一次回位动作：滚完把鼠标挪开就走。
        """
        self.resume_follow()
        super().leaveEvent(event)

    def hideEvent(self, event):
        """面板被切走 / 窗口最小化：别留着浏览位置，否则再打开会停在一个旧位置。"""
        self.resume_follow()
        super().hideEvent(event)

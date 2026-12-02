"""歌词面板（自绘 widget）测试。"""

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from src.lyrics import parse_lrc
from src.lyrics_widget import (
    STATE_LOADING,
    STATE_NOT_FOUND,
    STATE_READY,
    LyricsView,
)


def _doc(*lines):
    """每行间隔 5 秒，从第 5 秒开始（留出前奏，便于测 index == -1）。"""
    text = "\n".join(f"[00:{(i + 1) * 5:02d}.00]{line}" for i, line in enumerate(lines))
    return parse_lrc(text)


def test_set_document_enters_ready_state(qapp):
    view = LyricsView()
    view.set_document(_doc("a", "b"))
    assert view.state == STATE_READY
    assert view.current_index == -1      # 还没播放，不高亮任何一行
    assert view.document is not None


def test_position_advances_line(qapp):
    view = LyricsView()
    view.set_document(_doc("a", "b", "c"))

    view.set_position(0.1)
    assert view.current_index == -1      # 前奏

    view.set_position(5.2)
    assert view.current_index == 0

    view.set_position(10.2)
    assert view.current_index == 1

    view.set_position(15.2)
    assert view.current_index == 2


def test_adjacent_line_starts_short_animation(qapp):
    view = LyricsView()
    view.set_document(_doc("a", "b", "c"))
    view.set_position(5.1)               # 第 0 行
    view.set_position(10.1)              # 第 1 行：相邻，走补间
    assert view._anim.isActive()


def test_big_jump_does_not_animate(qapp):
    """seek 跨越多行时直接跳 —— 否则会像老虎机一样滚几十行。"""
    view = LyricsView()
    view.set_document(_doc(*[f"line{i}" for i in range(8)]))
    view.set_position(5.1)
    view.set_position(40.1)
    assert view.current_index == 7
    assert not view._anim.isActive()


def test_same_position_does_not_touch_state(qapp):
    view = LyricsView()
    view.set_document(_doc("a", "b"))
    view.set_position(5.1)
    scroll = view._scroll
    view.set_position(5.9)               # 仍是同一行
    assert view._scroll == scroll


def test_click_emits_seek(qapp):
    view = LyricsView()
    view.resize(320, 240)
    view.set_document(_doc("a", "b", "c"))
    view.set_position(5.1)

    received = []
    view.seek_requested.connect(received.append)
    QTest.mousePress(
        view, Qt.LeftButton, pos=QPoint(view.width() // 2, int(view._center_y()))
    )
    assert received == [5.0]


def test_click_ignored_for_plain_text(qapp):
    view = LyricsView()
    view.resize(320, 240)
    view.set_document(parse_lrc("纯文本\n第二行"))

    received = []
    view.seek_requested.connect(received.append)
    QTest.mousePress(view, Qt.LeftButton, pos=QPoint(10, 10))
    assert received == []


def test_offset_resyncs_immediately(qapp):
    """调偏移后不能等下一次 300ms 位置信号，必须立刻重算行号。"""
    view = LyricsView()
    view.set_document(parse_lrc("[00:10.00]a\n[00:20.00]b"))
    view.set_position(21.0)
    assert view.current_index == 1

    view.set_offset_ms(5000)             # 歌词延后 5 秒
    view.resync(21.0)
    assert view.current_index == 0


def test_set_state_clears_document(qapp):
    view = LyricsView()
    view.set_document(_doc("a"))
    view.set_state(STATE_NOT_FOUND, "未找到歌词", "提示")
    assert view.state == STATE_NOT_FOUND
    assert view.document is None
    assert view.current_index == -1


def test_loading_state_is_not_ready(qapp):
    view = LyricsView()
    view.set_state(STATE_LOADING, "正在获取歌词…")
    assert view.state == STATE_LOADING
    assert view.document is None


@pytest.mark.parametrize("size", [(200, 120), (640, 400)])
def test_render_does_not_crash(qapp, size):
    view = LyricsView()
    view.resize(*size)
    view.set_document(_doc("第一句歌词", "第二句歌词", "第三句"))
    view.set_position(5.1)
    pixmap = view.grab()
    assert not pixmap.isNull()


def test_render_placeholder_does_not_crash(qapp):
    view = LyricsView()
    view.resize(300, 200)
    view.set_state(STATE_NOT_FOUND, "未找到歌词", "右键「重新获取歌词」可再试一次")
    assert not view.grab().isNull()


# ==================== 滚轮浏览 ====================

def _wheel(view, notches: int, dy: int = 0):
    """构造真实 QWheelEvent：正 notches = 向上滚（内容上移）。"""
    pos = QPointF(view.width() / 2, view.height() / 2)
    event = QWheelEvent(
        pos,
        QPointF(view.mapToGlobal(pos.toPoint())),
        QPoint(0, dy),
        QPoint(0, 120 * notches),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(view, event)


def test_wheel_scrolls_and_leaves_follow_mode(qapp):
    view = LyricsView()
    view.resize(320, 240)
    view.set_document(_doc(*[f"line{i}" for i in range(30)]))
    view.set_position(5.1)
    assert view.following is True

    _wheel(view, -1)                     # 向下一格 = 2 行
    assert view.following is False
    assert view._scroll == pytest.approx(2.0)


def test_wheel_does_not_fight_playback_position(qapp):
    """浏览中播放继续推进，滚动位置必须钉住不动。"""
    view = LyricsView()
    view.resize(320, 240)
    view.set_document(_doc(*[f"line{i}" for i in range(30)]))
    view.set_position(5.1)

    _wheel(view, -1)
    scroll = view._scroll
    view.set_position(20.1)              # 播到第 3 行
    assert view._scroll == scroll
    assert view.current_index == 3       # 高亮仍跟随播放
    assert view.following is False


def test_click_line_resumes_follow_and_seeks(qapp):
    view = LyricsView()
    view.resize(320, 240)
    view.set_document(_doc(*[f"line{i}" for i in range(30)]))
    view.set_position(5.1)
    _wheel(view, -1)

    received = []
    view.seek_requested.connect(received.append)
    QTest.mousePress(
        view, Qt.LeftButton, pos=QPoint(view.width() // 2, int(view._center_y()))
    )
    assert view.following is True
    assert received == [view.document.time_at(view.current_index)]


def test_mouse_leave_returns_to_playback_line(qapp):
    """光标移出歌词区域即回位。"""
    view = LyricsView()
    view.resize(320, 240)
    view.set_document(_doc(*[f"line{i}" for i in range(40)]))
    view.set_position(25.1)              # 第 4 行
    _wheel(view, -6)                     # 往下翻 12 行
    assert view.following is False

    QApplication.sendEvent(view, QEvent(QEvent.Leave))
    assert view.following is True
    # 距离太远直接跳，不做几十行的补间
    assert view._scroll == pytest.approx(float(view.current_index))
    assert not view._anim.isActive()


def test_hide_resets_browse_state(qapp):
    """面板被切走时不能留着浏览位置，否则再打开会停在一个旧位置。"""
    view = LyricsView()
    view.resize(320, 240)
    view.set_document(_doc(*[f"line{i}" for i in range(40)]))
    view.set_position(5.1)
    _wheel(view, -3)
    assert view.following is False

    QApplication.sendEvent(view, QEvent(QEvent.Hide))
    assert view.following is True


def test_leave_without_browsing_is_noop(qapp):
    view = LyricsView()
    view.resize(320, 240)
    view.set_document(_doc("a", "b", "c"))
    view.set_position(5.1)
    scroll = view._scroll

    QApplication.sendEvent(view, QEvent(QEvent.Leave))
    assert view.following is True
    assert view._scroll == scroll


def test_wheel_on_plain_text_is_clamped(qapp):
    """纯文本歌词没有时间轴，滚轮是唯一的阅读方式，且不能滚过头。"""
    view = LyricsView()
    view.resize(320, 160)
    view.set_document(parse_lrc("\n".join(f"第{i}行" for i in range(60))))

    for _ in range(100):
        _wheel(view, -1)
    assert view.following is False
    assert view._scroll == pytest.approx(view._max_scroll())
    assert view._scroll > 0

    for _ in range(100):
        _wheel(view, 1)
    assert view._scroll == pytest.approx(0.0)


def test_wheel_small_trackpad_delta_accumulates(qapp):
    """触控板一次只给 15~30 的增量，不能每帧取整成 0 而完全滚不动。"""
    view = LyricsView()
    view.resize(320, 240)
    view.set_document(_doc(*[f"line{i}" for i in range(30)]))
    view.set_position(0.1)

    pos = QPointF(160, 120)
    for _ in range(8):                   # 8 × 15 = 120 ≈ 1 格（向下）
        QApplication.sendEvent(view, QWheelEvent(
            pos, QPointF(160, 120), QPoint(0, 0), QPoint(0, -15),
            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
        ))
    assert view._scroll == pytest.approx(2.0)


def test_wheel_ignored_without_document(qapp):
    view = LyricsView()
    view.resize(320, 240)
    view.set_state(STATE_NOT_FOUND, "未找到歌词")
    _wheel(view, -3)
    assert view._scroll == 0.0
    assert view.following is True


def test_browse_badge_renders(qapp):
    view = LyricsView()
    view.resize(300, 200)
    view.set_document(_doc(*[f"line{i}" for i in range(30)]))
    view.set_position(5.1)
    _wheel(view, -2)
    assert not view.grab().isNull()

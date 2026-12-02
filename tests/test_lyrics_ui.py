"""歌词功能在 MainWindow 里的接线测试。

网络层全部替换成假 worker，测试过程中不会发出任何真实请求。
"""

import json

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QAction

import src.main_window as mw
from src.lyrics import parse_lrc
from src.lyrics_source import (
    STATUS_INSTRUMENTAL, STATUS_NOT_FOUND, STATUS_OK, LyricsOutcome,
)
from src.lyrics_widget import STATE_DISABLED, STATE_INSTRUMENTAL, STATE_READY


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in self.slots:
            slot(*args)


class _FakeWorker:
    """LyricsFetchWorker 替身：只记录参数，不真的起线程。"""

    created = []

    def __init__(self, repo, path, title, artist, album, duration, parent=None):
        self.path = path
        self.title = title
        self.artist = artist
        self.duration = duration
        self.fetched = _Signal()
        self.finished = _Signal()
        _FakeWorker.created.append(self)

    def start(self):
        pass

    def isRunning(self):
        return False

    def isInterruptionRequested(self):
        return False

    def deleteLater(self):
        pass


@pytest.fixture(autouse=True)
def _reset_workers():
    _FakeWorker.created.clear()
    yield
    _FakeWorker.created.clear()


@pytest.fixture
def fake_worker(monkeypatch):
    monkeypatch.setattr(mw, "LyricsFetchWorker", _FakeWorker)
    return _FakeWorker


def _add_track(window, tmp_path, name="a.mp3", lrc=None):
    audio = tmp_path / name
    audio.write_bytes(b"")
    if lrc is not None:
        (tmp_path / (name.rsplit(".", 1)[0] + ".lrc")).write_text(lrc, encoding="utf-8")
    window.player.add_files([str(audio)])
    return str(audio)


# ==================== 默认行为 ====================

def test_online_is_disabled_by_default(window):
    assert window._lyrics_online_enabled is False
    assert window._lyrics_offsets == {}


def test_panel_starts_on_tracks(window):
    assert window.tracks_stack.currentWidget() is window.tracks_list
    assert window.btn_lyrics.text() == "歌词"


def test_toggle_panel(window):
    window._toggle_lyrics_panel()
    assert window.tracks_stack.currentWidget() is window.lyrics_view
    assert window.btn_lyrics.text() == "曲目"

    window._toggle_lyrics_panel()
    assert window.tracks_stack.currentWidget() is window.tracks_list
    assert window.btn_lyrics.text() == "歌词"


# ==================== 本地歌词 ====================

def test_sidecar_lyrics_shown(window, tmp_path):
    _add_track(window, tmp_path, lrc="[00:01.00]第一句\n[00:05.00]第二句")
    window._set_lyrics_visible(True)
    window.player.play_track_at(0)

    doc = window.lyrics_view.document
    assert doc is not None
    assert doc.texts == ["第一句", "第二句"]
    assert window.lyrics_view.state == STATE_READY


def test_hidden_panel_defers_local_read(window, tmp_path):
    """面板收起时切歌不该读盘，打开时再加载。"""
    _add_track(window, tmp_path, lrc="[00:01.00]x")
    window.player.play_track_at(0)

    assert window.lyrics_view.document is None
    assert window._lyrics_dirty is True

    window._set_lyrics_visible(True)
    assert window.lyrics_view.document is not None


def test_switching_track_reloads_lyrics(window, tmp_path):
    _add_track(window, tmp_path, "a.mp3", "[00:01.00]A 的歌词")
    _add_track(window, tmp_path, "b.mp3", "[00:01.00]B 的歌词")
    window._set_lyrics_visible(True)

    window.player.play_track_at(0)
    assert window.lyrics_view.document.texts == ["A 的歌词"]

    window.player.play_track_at(1)
    assert window.lyrics_view.document.texts == ["B 的歌词"]


# ==================== 联网开关 ====================

def test_no_worker_when_online_disabled(window, tmp_path, fake_worker):
    _add_track(window, tmp_path)
    window._set_lyrics_visible(True)
    window.player.play_track_at(0)

    assert _FakeWorker.created == []
    assert window.lyrics_view.state == STATE_DISABLED


def test_worker_started_when_online_enabled(window, tmp_path, fake_worker):
    _add_track(window, tmp_path)
    window._set_lyrics_visible(True)
    window._lyrics_online_enabled = True
    window.player.play_track_at(0)

    assert len(_FakeWorker.created) == 1
    worker = _FakeWorker.created[0]
    assert worker.title == "a"          # 无 tag 时回退到文件名（去扩展名）
    assert worker.duration == pytest.approx(180.0)  # FakePlayback 固定时长


def test_no_worker_when_duration_unknown(window, tmp_path, fake_worker):
    """时长还没就绪时不能发请求：LRCLIB 的 /api/get 要求 ±2 秒。"""
    _add_track(window, tmp_path)
    window._set_lyrics_visible(True)
    window._lyrics_online_enabled = True
    window.player.play_track_at(0)

    _FakeWorker.created.clear()
    window._lyrics_pending_online = True
    window.player.get_duration = lambda: 0.0
    window._maybe_fetch_lyrics_online()

    assert _FakeWorker.created == []
    assert window._lyrics_pending_online is True   # 保持 pending 等时长


def test_turning_online_on_fetches_current_track(window, tmp_path, fake_worker):
    _add_track(window, tmp_path)
    window._set_lyrics_visible(True)
    window.player.play_track_at(0)
    assert _FakeWorker.created == []

    window._set_lyrics_online_enabled(True)
    assert len(_FakeWorker.created) == 1


# ==================== 结果处理 ====================

def test_stale_result_is_discarded(window):
    window._lyrics_token = 7
    window._lyrics_path = "/music/b.mp3"
    stale = LyricsOutcome(
        path="/music/a.mp3",
        document=parse_lrc("[00:01.00]A 的歌词"),
        status=STATUS_OK,
    )

    window._on_lyrics_fetched(stale, token=6)   # 旧 token
    assert window.lyrics_view.document is None

    window._on_lyrics_fetched(stale, token=7)   # token 对但路径不对
    assert window.lyrics_view.document is None


def test_result_applied_for_current_track(window):
    window._lyrics_token = 3
    window._lyrics_path = "/music/a.mp3"
    outcome = LyricsOutcome(
        path="/music/a.mp3",
        document=parse_lrc("[00:01.00]在线歌词"),
        status=STATUS_OK,
    )

    window._on_lyrics_fetched(outcome, token=3)
    assert window.lyrics_view.document.texts == ["在线歌词"]
    assert window.lyrics_view.state == STATE_READY


def test_instrumental_result_shows_placeholder(window):
    window._lyrics_token = 1
    window._lyrics_path = "/music/a.mp3"
    window._on_lyrics_fetched(
        LyricsOutcome(path="/music/a.mp3", status=STATUS_INSTRUMENTAL), token=1
    )
    assert window.lyrics_view.state == STATE_INSTRUMENTAL
    assert window.lyrics_view.document is None


def test_not_found_result_shows_placeholder(window):
    window._lyrics_token = 1
    window._lyrics_path = "/music/a.mp3"
    window._on_lyrics_fetched(
        LyricsOutcome(path="/music/a.mp3", status=STATUS_NOT_FOUND), token=1
    )
    assert window.lyrics_view.state == "not_found"


# ==================== 偏移 ====================

def test_offset_adjust_and_reset(window):
    window._lyrics_path = "/music/a.mp3"

    window._adjust_lyrics_offset(-500)
    assert window._lyrics_offsets["/music/a.mp3"] == -500
    assert window._current_offset_ms() == -500

    window._adjust_lyrics_offset(500)
    assert "/music/a.mp3" not in window._lyrics_offsets

    window._adjust_lyrics_offset(500)
    window._reset_lyrics_offset()
    assert "/music/a.mp3" not in window._lyrics_offsets


def test_offset_clamped(window):
    window._lyrics_path = "/music/a.mp3"
    for _ in range(30):
        window._adjust_lyrics_offset(1000)
    assert window._lyrics_offsets["/music/a.mp3"] == 10000


# ==================== 持久化 ====================

def test_settings_persist_lyrics_options(window, window_factory, settings_file):
    window._lyrics_online_enabled = True
    window._lyrics_panel_visible = True
    window._lyrics_offsets = {"/music/a.mp3": 700}
    window._save_settings()

    second = window_factory()
    assert second._lyrics_online_enabled is True
    assert second._lyrics_offsets == {"/music/a.mp3": 700}
    assert second.tracks_stack.currentWidget() is second.lyrics_view


def test_settings_absent_keeps_online_off(window_factory, settings_file):
    settings_file.write_text(json.dumps({"volume": 0.4}), encoding="utf-8")
    window = window_factory()
    assert window._lyrics_online_enabled is False
    assert window.tracks_stack.currentWidget() is window.tracks_list


def test_settings_enable_online_explicitly(window_factory, settings_file):
    settings_file.write_text(
        json.dumps({"lyrics_online_enabled": True}), encoding="utf-8"
    )
    window = window_factory()
    assert window._lyrics_online_enabled is True


def test_lyrics_body_never_written_to_settings(window, tmp_path, settings_file):
    """歌词正文只能进 lyrics_cache/，不能进 settings（全量重写会膨胀）。"""
    _add_track(window, tmp_path, lrc="[00:01.00]不应出现在配置里的歌词")
    window._set_lyrics_visible(True)
    window.player.play_track_at(0)
    window._save_settings()

    text = settings_file.read_text(encoding="utf-8")
    assert "不应出现在配置里的歌词" not in text


# ==================== 右键菜单 ====================

class _MenuStub:
    def __init__(self, *_args, **_kwargs):
        self.items = []

    def addAction(self, action):
        self.items.append(action)

    def addSeparator(self):
        self.items.append(None)

    def addMenu(self, title):
        submenu = _MenuStub()
        self.items.append((title, submenu))
        return submenu

    def exec(self, *_args):
        pass


def test_tracks_menu_exposes_lyrics_actions(window, monkeypatch):
    captured = {}

    def factory(*_args, **_kwargs):
        menu = _MenuStub()
        captured["menu"] = menu
        return menu

    monkeypatch.setattr(mw, "QMenu", factory)
    window._show_tracks_menu(QPoint(0, 0))

    lyrics_menu = next(
        sub for title, sub in (item for item in captured["menu"].items if isinstance(item, tuple))
        if "歌词" in title
    )
    actions = {a.text(): a for a in lyrics_menu.items if isinstance(a, QAction)}
    assert "显示歌词面板" in actions
    assert "允许联网获取歌词" in actions
    assert actions["允许联网获取歌词"].isChecked() is False
    assert actions["允许联网获取歌词"].isCheckable()


def test_lyrics_view_also_opens_context_menu(window, monkeypatch):
    """切到歌词面板后右键也要能操作（否则只能先点回曲目）。"""
    captured = {}

    def factory(*_args, **_kwargs):
        menu = _MenuStub()
        captured["menu"] = menu
        return menu

    monkeypatch.setattr(mw, "QMenu", factory)
    assert window.lyrics_view.contextMenuPolicy() == Qt.CustomContextMenu

    window.lyrics_view.customContextMenuRequested.emit(QPoint(5, 5))
    assert "menu" in captured


def test_token_increments_on_track_change(window, tmp_path):
    """切歌必须推进 token，否则上一首的网络结果会覆盖当前曲目。"""
    _add_track(window, tmp_path, "a.mp3", "[00:01.00]A")
    _add_track(window, tmp_path, "b.mp3", "[00:01.00]B")
    window._set_lyrics_visible(True)

    window.player.play_track_at(0)
    token = window._lyrics_token
    window.player.play_track_at(1)
    assert window._lyrics_token == token + 1

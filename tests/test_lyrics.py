"""LRC 解析与本地歌词来源测试（纯逻辑，无 Qt）。"""

import sys
import types
from pathlib import Path

import pytest

from src.lyrics import (
    LyricsDocument,
    decode_lyrics_bytes,
    find_sidecar_lrc,
    load_local_lyrics,
    parse_lrc,
    read_embedded_lyrics,
    read_sidecar_lyrics,
)


# ==================== 解析 ====================

def test_parse_basic():
    doc = parse_lrc("[ti:标题]\n[ar:歌手]\n[00:01.00]第一句\n[00:05.50]第二句")
    assert doc.times == [1.0, 5.5]
    assert doc.texts == ["第一句", "第二句"]
    assert doc.has_timeline
    assert doc.meta["title"] == "标题"
    assert doc.meta["artist"] == "歌手"


def test_parse_multiple_tags_on_one_line():
    """副歌复用同一句的常见写法：一行多个时间标签。"""
    doc = parse_lrc("[00:10.00][00:30.00][01:00.00]副歌")
    assert doc.times == [10.0, 30.0, 60.0]
    assert doc.texts == ["副歌", "副歌", "副歌"]


def test_parse_fraction_digits_scale():
    """两位小数是厘秒，三位是毫秒。"""
    doc = parse_lrc("[00:01.5]a\n[00:02.50]b\n[00:03.500]c")
    assert doc.times == [1.5, 2.5, 3.5]


def test_parse_file_offset_applies_to_all_lines():
    # [offset:500] 表示整体提前 500ms
    doc = parse_lrc("[offset:500]\n[00:10.00]词")
    assert doc.times == [9.5]


def test_parse_enhanced_format_stripped():
    doc = parse_lrc("[00:01.00]<00:01.00>逐<00:01.50>字")
    assert doc.texts == ["逐字"]


def test_parse_word_level_sylt_line():
    """ID3 SYLT 转出来的逐字 LRC：一行内有多个标签，只有**行首**标签算行时间。

    行尾那个「本行结束时间」标签也必须忽略，否则一首歌会被切成几百条
    （实测某首 658 行 → 正解 58 行）。
    """
    doc = parse_lrc(
        "[00:00.42]君[00:01.16]ら[00:01.26]し[00:01.53]い[00:02.03]ペ[00:02.61]"
    )
    assert doc.times == [0.42]
    assert doc.texts == ["君らしいペ"]


def test_parse_keeps_instrumental_blank_line():
    """[00:30.00] 后面没字的空行表示间奏，要保留占位以免后面整体错位。"""
    doc = parse_lrc("[00:01.00]a\n[00:30.00]\n[00:40.00]b")
    assert doc.texts == ["a", "", "b"]
    assert doc.times == [1.0, 30.0, 40.0]


def test_parse_plain_text_fallback():
    doc = parse_lrc("没有时间戳的歌词\n第二行\n\n第三行")
    assert doc.plain_only
    assert not doc.has_timeline
    assert doc.texts == ["没有时间戳的歌词", "第二行", "第三行"]
    assert doc.index_at(100.0) == -1


def test_parse_empty_and_garbage_never_raises():
    assert parse_lrc("").is_empty()
    assert parse_lrc("[ti:only meta]").is_empty()
    assert parse_lrc("[99:99.999]weird").texts == ["weird"]


def test_parse_sorts_unordered_input():
    doc = parse_lrc("[00:05.00]b\n[00:01.00]a")
    assert doc.texts == ["a", "b"]


# ==================== 位置定位 ====================

def test_index_at_boundaries():
    doc = parse_lrc("[00:05.00]a\n[00:10.00]b")
    assert doc.index_at(0.0) == -1      # 前奏
    assert doc.index_at(4.99) == -1
    assert doc.index_at(5.0) == 0
    assert doc.index_at(9.99) == 0
    assert doc.index_at(10.0) == 1
    assert doc.index_at(999.0) == 1     # 最后一句之后一直停在最后


def test_user_offset_shifts_lookup():
    doc = parse_lrc("[00:10.00]a")
    doc.offset_ms = 2000       # 歌词整体延后 2 秒
    assert doc.index_at(11.0) == -1
    assert doc.index_at(12.0) == 0
    doc.offset_ms = -2000      # 提前 2 秒
    assert doc.index_at(8.0) == 0


# ==================== 编码 ====================

def test_decode_utf8_bom():
    raw = "\ufeff[00:01.00]你好".encode("utf-8")
    assert "你好" in decode_lyrics_bytes(raw)
    assert not decode_lyrics_bytes(raw).startswith("\ufeff")


def test_decode_gbk():
    """中文 LRC 的主流编码：utf-8 严格解码必然失败，必须能落到 gb18030。"""
    raw = "[00:01.00]中文歌词".encode("gb18030")
    assert decode_lyrics_bytes(raw) == "[00:01.00]中文歌词"


def test_decode_utf16_bom():
    raw = "[00:01.00]宽字符".encode("utf-16")
    assert decode_lyrics_bytes(raw) == "[00:01.00]宽字符"


def test_decode_empty_and_broken():
    assert decode_lyrics_bytes(b"") == ""
    # 截断的 BOM + 奇数长度：不能抛，最差退化成替换字符
    assert isinstance(decode_lyrics_bytes(b"\xff\xfe\xff"), str)


# ==================== 同名 .lrc ====================

def test_find_sidecar_exact_and_case_insensitive(tmp_path):
    audio = tmp_path / "song.mp3"
    audio.write_bytes(b"")
    assert find_sidecar_lrc(str(audio)) is None

    lrc = tmp_path / "SONG.LRC"
    lrc.write_text("[00:01.00]x", encoding="utf-8")
    found = find_sidecar_lrc(str(audio))
    # Windows 文件系统大小写不敏感，返回的可能是 base + ".lrc" 这个别名，
    # 只要指向同一个文件即可
    assert found is not None
    assert Path(found).name.lower() == "song.lrc"
    assert Path(found).exists()


def test_find_sidecar_lrc_txt(tmp_path):
    audio = tmp_path / "song.mp3"
    audio.write_bytes(b"")
    extra = tmp_path / "song.lrc.txt"
    extra.write_text("[00:01.00]x", encoding="utf-8")
    assert find_sidecar_lrc(str(audio)) == str(extra)


def test_read_sidecar_gbk(tmp_path):
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"")
    (tmp_path / "a.lrc").write_bytes("[00:02.00]夜に駆ける".encode("gb18030"))
    doc = read_sidecar_lyrics(str(audio))
    assert doc is not None
    assert doc.source == "sidecar"
    assert doc.texts == ["夜に駆ける"]


def test_read_sidecar_empty_file_is_miss(tmp_path):
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"")
    (tmp_path / "a.lrc").write_text("", encoding="utf-8")
    assert read_sidecar_lyrics(str(audio)) is None


# ==================== 内嵌标签 ====================

class _FakeOther:
    def __init__(self, data):
        self._data = data

    def __getattr__(self, name):
        try:
            return self._data[name]
        except KeyError:
            raise AttributeError(name)


class _FakeTag:
    def __init__(self, lyrics):
        self.other = _FakeOther({"lyrics": lyrics})


def _install_fake_tinytag(monkeypatch, lyrics):
    class _FakeTinyTag:
        @staticmethod
        def get(path, duration=False):
            return _FakeTag(lyrics)

    module = types.SimpleNamespace(TinyTag=_FakeTinyTag)
    monkeypatch.setitem(sys.modules, "tinytag", module)


def test_read_embedded_lyrics(monkeypatch, tmp_path):
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"")
    _install_fake_tinytag(monkeypatch, "[00:01.00]内嵌\n[00:03.00]第二句")
    doc = read_embedded_lyrics(str(audio))
    assert doc is not None
    assert doc.source == "embedded"
    assert doc.texts == ["内嵌", "第二句"]


def test_read_embedded_missing_returns_none(monkeypatch, tmp_path):
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"")
    _install_fake_tinytag(monkeypatch, None)
    assert read_embedded_lyrics(str(audio)) is None


def test_read_embedded_accepts_list(monkeypatch, tmp_path):
    """tinytag 对多语言/多段歌词帧返回 list，要拼起来而不是崩。"""
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"")
    _install_fake_tinytag(monkeypatch, ["[00:01.00]第一段", "[00:05.00]第二段"])
    doc = read_embedded_lyrics(str(audio))
    assert doc is not None
    assert doc.texts == ["第一段", "第二段"]


def test_read_embedded_blank_lyrics_is_miss(monkeypatch, tmp_path):
    """纯音乐常见：内嵌歌词只有一条空行，应视为没有歌词。"""
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"")
    _install_fake_tinytag(monkeypatch, "[00:00.00]")
    assert read_embedded_lyrics(str(audio)) is None


def test_read_embedded_tinytag_failure_is_silent(monkeypatch, tmp_path):
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"")

    class _Boom:
        @staticmethod
        def get(path, duration=False):
            raise RuntimeError("bad tag")

    monkeypatch.setitem(sys.modules, "tinytag", types.SimpleNamespace(TinyTag=_Boom))
    assert read_embedded_lyrics(str(audio)) is None


def test_load_local_prefers_sidecar(monkeypatch, tmp_path):
    """同名 .lrc 是用户可编辑/可纠正的，优先于标签内嵌版本。"""
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"")
    (tmp_path / "a.lrc").write_text("[00:01.00]来自 lrc", encoding="utf-8")
    _install_fake_tinytag(monkeypatch, "[00:01.00]来自标签")
    doc = load_local_lyrics(str(audio))
    assert doc.source == "sidecar"
    assert doc.texts == ["来自 lrc"]

"""LRC 歌词解析 + 本地歌词来源。

设计约束：
- 本模块**不依赖 Qt**，只有纯函数与数据类 —— 可以直接单测，不需要 QApplication。
- 解析器对"脏" LRC 必须宽容：一行多时间标签、`[offset:]`、增强格式
  `<mm:ss.xx>`、元信息行、完全没有时间轴的纯文本、BOM / GBK 编码，
  任何一种都不能抛异常，最差也要降级成纯文本。

本地来源有两条：
  - sidecar：同名 `.lrc` 文件（用户可自行编辑/纠正，优先）
  - embedded：音频标签内嵌歌词（tinytag 2.x 的 `tag.other.lyrics`，
    它连 ID3 SYLT 同步歌词都会自动转成 LRC 文本）
"""

from __future__ import annotations

import bisect
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# `[mm:ss.xx]` / `[mm:ss:xx]` / `[mm:ss]`，宽容到 mm 三位、ss 两位
_TIME_TAG = re.compile(r"\[\s*(\d{1,3})\s*:\s*(\d{1,2})(?:[.:](\d{1,3}))?\s*\]")
# `[offset:+500]`：文件级整体偏移，单位毫秒
_OFFSET_TAG = re.compile(r"\[\s*offset\s*:\s*([+-]?\d+)\s*\]", re.IGNORECASE)
# `[ti:][ar:][al:][by:][length:]` 等元信息行，不参与时间轴
_META_TAG = re.compile(
    r"^\s*\[\s*(ti|ar|al|au|by|re|ve|length|offset|tool)\s*:.*\]\s*$",
    re.IGNORECASE,
)
# 增强格式的逐字标签 `<mm:ss.xx>`：不用于行级同步，直接剥掉
_ENHANCED_TAG = re.compile(r"<\s*\d{1,3}\s*:\s*\d{1,2}(?:[.:]\d{1,3})?\s*>")

_META_KEYS = {
    "ti": "title",
    "ar": "artist",
    "al": "album",
    "au": "author",
    "by": "by",
    "re": "player",
    "ve": "version",
    "length": "length",
    "tool": "tool",
}


def _tag_seconds(minutes: str, seconds: str, frac: Optional[str]) -> float:
    """把 [mm:ss.xx] 的三段转成秒。小数位长度决定量纲：1→0.1s, 2→0.01s, 3→0.001s。"""
    total = int(minutes) * 60 + int(seconds)
    if frac:
        total += int(frac) / (10 ** len(frac))
    return float(total)


@dataclass
class LyricsDocument:
    """一首歌的歌词。

    times 为空 + plain_only=True 表示「有歌词但没有时间轴」，此时 index_at
    恒返回 -1，UI 只做静态展示，不跟随播放进度。

    offset_ms 是**用户手动偏移**（正数 = 歌词整体延后），与文件内的
    `[offset:]` 无关 —— 后者在解析时已经并入 times。
    """

    times: List[float] = field(default_factory=list)
    texts: List[str] = field(default_factory=list)
    source: str = ""            # sidecar / embedded / lrclib
    source_path: str = ""       # sidecar 文件路径（用于展示来源）
    plain_only: bool = False
    offset_ms: int = 0
    meta: Dict[str, str] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.texts)

    def is_empty(self) -> bool:
        return not self.texts

    @property
    def has_timeline(self) -> bool:
        return bool(self.times) and not self.plain_only

    def index_at(self, position: float) -> int:
        """播放位置 → 当前应高亮的行号。前奏阶段（还没到第一句）返回 -1。"""
        if not self.has_timeline:
            return -1
        t = float(position) - self.offset_ms / 1000.0
        idx = bisect.bisect_right(self.times, t) - 1
        return idx if idx >= 0 else -1

    def text_at(self, index: int) -> str:
        if 0 <= index < len(self.texts):
            return self.texts[index]
        return ""

    def time_at(self, index: int) -> Optional[float]:
        if 0 <= index < len(self.times):
            return self.times[index]
        return None

    @classmethod
    def from_plain(cls, text: str, source: str = "") -> "LyricsDocument":
        return cls(
            times=[],
            texts=_normalize_plain_lines(text),
            source=source,
            plain_only=True,
        )


def _normalize_plain_lines(text: str) -> List[str]:
    """纯文本歌词：统一换行、去首尾空行、连续空行压成一个。"""
    raw = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines: List[str] = []
    for line in raw:
        line = line.strip()
        if not line and (not lines or not lines[-1]):
            continue
        lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    return lines


def parse_lrc(text: str, source: str = "") -> LyricsDocument:
    """解析 LRC 文本。任何异常输入都降级为纯文本文档，不抛。"""
    if not text:
        return LyricsDocument(source=source)

    body = text.replace("\r\n", "\n").replace("\r", "\n")

    # 文件级 offset：`[offset:500]` 表示歌词整体提前 500ms
    file_offset = 0.0
    m = _OFFSET_TAG.search(body)
    if m:
        try:
            file_offset = int(m.group(1)) / 1000.0
        except ValueError:
            file_offset = 0.0

    timed: List[Tuple[float, str]] = []
    loose: List[str] = []
    meta: Dict[str, str] = {}

    for raw_line in body.split("\n"):
        line = raw_line.strip()
        if not line:
            continue

        if _META_TAG.match(line):
            key, _, value = line.strip("[]").partition(":")
            name = _META_KEYS.get(key.strip().lower(), key.strip().lower())
            meta[name] = value.strip()
            continue

        # 只认**行首连续**的时间标签，这是区分两种写法的关键：
        #   `[00:10.00][00:30.00]副歌`      → 2 个（副歌复用同一句，都要）
        #   `[00:00.42]君[00:01.16]ら[00:01.26]し` → 1 个（行内是逐字时间轴）
        # 逐字歌词（ID3 SYLT，tinytag 会自动转成这种 LRC）的行尾还有一个
        # 「本行结束时间」标签，也属于行内标签，一并忽略。
        leading: List["re.Match[str]"] = []
        cursor = 0
        while True:
            tag = _TIME_TAG.match(line, cursor)
            if tag is None:
                break
            leading.append(tag)
            cursor = tag.end()

        if not leading:
            # 没有行首时间标签的普通行：若整篇都没有时间轴则作为纯文本歌词
            loose.append(_ENHANCED_TAG.sub("", line).strip())
            continue

        # 正文 = 去掉行首标签后剩下的部分，再剥掉残余的逐字标签
        lyric = _TIME_TAG.sub("", line[cursor:])
        lyric = _ENHANCED_TAG.sub("", lyric).strip()
        for tag in leading:
            try:
                seconds = _tag_seconds(tag.group(1), tag.group(2), tag.group(3))
            except (TypeError, ValueError):
                continue
            if file_offset:
                seconds = max(0.0, seconds - file_offset)
            timed.append((seconds, lyric))

    if not timed:
        doc = LyricsDocument.from_plain("\n".join(loose), source=source)
        doc.meta = meta
        return doc

    timed.sort(key=lambda item: item[0])

    times: List[float] = [item[0] for item in timed]
    texts: List[str] = [item[1] for item in timed]

    # 整篇都是空文本（部分纯音乐的内嵌歌词只有一条空行）→ 视为没有歌词，
    # 让上层继续尝试同名 .lrc / 在线来源，而不是显示一张空白面板
    if not any(text.strip() for text in texts):
        return LyricsDocument(source=source, meta=meta)

    return LyricsDocument(times=times, texts=texts, source=source, meta=meta)


# ==================== 编码探测 ====================

_BOMS = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe\x00\x00", "utf-32"),
    (b"\x00\x00\xfe\xff", "utf-32"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)


def decode_lyrics_bytes(raw: bytes) -> str:
    """按 BOM → utf-8 → gb18030 → big5 的顺序解码。

    顺序不能反：GBK 编码的中文用 utf-8 严格解码必然失败，而 gb18030 几乎
    能"成功"解出任何字节（解出的是乱码），所以 utf-8 必须排在 gb18030 之前。
    """
    if not raw:
        return ""
    for bom, encoding in _BOMS:
        if raw.startswith(bom):
            try:
                return raw.decode(encoding)
            except (UnicodeDecodeError, LookupError):
                break
    for encoding in ("utf-8", "gb18030", "big5"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


# ==================== 本地来源 ====================

def find_sidecar_lrc(audio_path: str) -> Optional[str]:
    """找同名 .lrc。Windows 上大小写不敏感，但跨平台要自己比对一次。"""
    base = os.path.splitext(audio_path)[0]

    for suffix in (".lrc", ".LRC", ".lrc.txt"):
        candidate = base + suffix
        if os.path.isfile(candidate):
            return candidate

    # 大小写混写 / 同名不同扩展大小写：扫一次目录（只比对文件名，成本一次 scandir）
    folder, name = os.path.split(base)
    target = (name + ".lrc").lower()
    try:
        with os.scandir(folder or ".") as it:
            for entry in it:
                if entry.name.lower() == target:
                    try:
                        if entry.is_file():
                            return entry.path
                    except OSError:
                        continue
    except OSError:
        pass
    return None


def read_sidecar_lyrics(audio_path: str) -> Optional[LyricsDocument]:
    """读取同名 .lrc。文件不存在 / 读失败 / 内容为空 都返回 None。"""
    path = find_sidecar_lrc(audio_path)
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return None

    doc = parse_lrc(decode_lyrics_bytes(raw), source="sidecar")
    if doc.is_empty():
        return None
    doc.source_path = path
    return doc


def _get_other_field(tag, key: str):
    """tinytag 2.x 的 `other` 既支持属性访问也支持 dict 语义，两条路都试。"""
    other = getattr(tag, "other", None)
    if other is None:
        return None
    try:
        value = getattr(other, key)
        if value:
            return value
    except Exception:
        pass
    try:
        return dict(other).get(key)
    except Exception:
        return None


def read_embedded_lyrics(audio_path: str) -> Optional[LyricsDocument]:
    """读音频标签内嵌歌词（ID3 USLT / MP4 ©lyr / WMA WM/Lyrics）。

    tinytag 2.x 把 SYLT（同步歌词）也转成了 LRC 文本，所以这里统一按 LRC 解析，
    失败再降级纯文本。注意 `tag.extra` 已废弃，必须用 `tag.other`。
    """
    try:
        from tinytag import TinyTag

        tag = TinyTag.get(audio_path, duration=False)
    except Exception:
        return None

    lyrics = _get_other_field(tag, "lyrics")
    if not lyrics:
        return None
    if isinstance(lyrics, (list, tuple)):
        lyrics = "\n".join(str(x) for x in lyrics)

    doc = parse_lrc(str(lyrics), source="embedded")
    if doc.is_empty():
        return None
    return doc


def load_local_lyrics(audio_path: str) -> Optional[LyricsDocument]:
    """本地歌词：同名 .lrc 优先（用户可编辑、可纠正），其次内嵌标签。"""
    doc = read_sidecar_lyrics(audio_path)
    if doc is not None:
        return doc
    return read_embedded_lyrics(audio_path)

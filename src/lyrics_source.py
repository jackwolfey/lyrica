"""歌词来源：本地（sidecar / 内嵌）+ 在线（LRCLIB）+ 磁盘缓存。

本模块同样**不依赖 Qt**：网络与缓存都是阻塞式纯 Python，由调用方
（MainWindow 的 QThread）放到后台线程里跑。这样测试可以直接调用，
不需要事件循环。

缓存策略：
- 按**音频文件绝对路径**做 sha1 得到文件名，落在 `lyrics_cache/` 下。
- 命中（包括 not_found）就不再请求网络 —— 否则切来切去会反复打接口。
- 用户点「重新获取歌词」时删掉该条缓存即可重试。
- 绝不写进 `lyrica_settings.json`：那个文件每次退出都会全量重写，
  塞歌词正文会让它从 479 KB 涨到几 MB。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional

from .lyrics import LyricsDocument, load_local_lyrics, parse_lrc

LRCLIB_BASE = "https://lrclib.net"
# LRCLIB 要求客户端自我标识（带 UA 的额度约为裸请求的两倍）
USER_AGENT = "Lyrica/1.2.0 (https://github.com/jackwolfey/lyrica)"
DEFAULT_TIMEOUT = 6.0

# 状态常量
STATUS_OK = "ok"
STATUS_INSTRUMENTAL = "instrumental"
STATUS_NOT_FOUND = "not_found"
STATUS_ERROR = "error"
STATUS_DISABLED = "disabled"


@dataclass
class LyricsOutcome:
    """一次歌词加载的结果。document 为 None 时用 status 说明原因。"""

    path: str = ""
    document: Optional[LyricsDocument] = None
    status: str = STATUS_NOT_FOUND
    source: str = ""
    matched: Dict[str, str] = field(default_factory=dict)
    from_cache: bool = False

    @property
    def ok(self) -> bool:
        return self.document is not None and not self.document.is_empty()


def _cache_key(audio_path: str) -> str:
    normalized = os.path.abspath(audio_path).lower()
    return hashlib.sha1(normalized.encode("utf-8", errors="replace")).hexdigest()


def _normalize_for_match(text: Optional[str]) -> str:
    if not text:
        return ""
    return "".join(ch for ch in str(text).lower() if ch.isalnum())


def _http_json(url: str, timeout: float = DEFAULT_TIMEOUT, retry_on_429: bool = True):
    """GET 一个 JSON 接口。404 返回 None；429 按 Retry-After 重试一次。"""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Lrclib-Client": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read()
        return json.loads(payload.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code == 429 and retry_on_429:
            # 遵守 Retry-After，但最多等 2 秒，避免后台线程被长时间挂住
            delay = 1.0
            try:
                delay = min(2.0, float(exc.headers.get("Retry-After", "1")))
            except (TypeError, ValueError):
                pass
            time.sleep(delay)
            return _http_json(url, timeout=timeout, retry_on_429=False)
        raise
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        raise


def _score_record(record: dict, title: str, artist: str, duration: Optional[float]) -> float:
    """给 /api/search 的结果打分，挑最像的一条。"""
    score = 0.0
    rec_title = _normalize_for_match(record.get("trackName"))
    rec_artist = _normalize_for_match(record.get("artistName"))
    want_title = _normalize_for_match(title)
    want_artist = _normalize_for_match(artist)

    if want_title and rec_title == want_title:
        score += 100.0
    elif want_title and want_title in rec_title:
        score += 55.0
    elif rec_title and rec_title in want_title:
        score += 35.0

    if want_artist and rec_artist == want_artist:
        score += 50.0
    elif want_artist and (want_artist in rec_artist or rec_artist in want_artist):
        score += 25.0

    rec_duration = record.get("duration")
    if duration and isinstance(rec_duration, (int, float)) and rec_duration > 0:
        delta = abs(float(rec_duration) - float(duration))
        if delta <= 2.0:
            score += 30.0
        elif delta <= 5.0:
            score += 12.0
        elif delta > 15.0:
            score -= 25.0

    # 有同步歌词的优先于只有纯文本的
    if record.get("syncedLyrics"):
        score += 8.0
    return score


def _document_from_record(record: dict) -> LyricsOutcome:
    if not isinstance(record, dict):
        return LyricsOutcome(status=STATUS_NOT_FOUND)

    if record.get("instrumental"):
        return LyricsOutcome(status=STATUS_INSTRUMENTAL)

    synced = record.get("syncedLyrics")
    plain = record.get("plainLyrics")

    if synced:
        doc = parse_lrc(str(synced), source="lrclib")
        if not doc.is_empty():
            return LyricsOutcome(
                document=doc,
                status=STATUS_OK,
                source="lrclib",
                matched={
                    "title": str(record.get("trackName") or ""),
                    "artist": str(record.get("artistName") or ""),
                    "album": str(record.get("albumName") or ""),
                },
            )
    if plain:
        doc = LyricsDocument.from_plain(str(plain), source="lrclib")
        if not doc.is_empty():
            return LyricsOutcome(
                document=doc,
                status=STATUS_OK,
                source="lrclib",
                matched={
                    "title": str(record.get("trackName") or ""),
                    "artist": str(record.get("artistName") or ""),
                    "album": str(record.get("albumName") or ""),
                },
            )
    return LyricsOutcome(status=STATUS_NOT_FOUND)


def fetch_from_lrclib(
    track_name: Optional[str],
    artist_name: Optional[str],
    album_name: Optional[str] = None,
    duration: Optional[float] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> LyricsOutcome:
    """按元数据从 LRCLIB 取歌词。

    先走 `/api/get`（要求时长误差 ≤2 秒，命中率高但苛刻），
    404 再退到 `/api/search`（不校验时长，返回 20 条，本地打分挑一条）。
    """
    title = (track_name or "").strip()
    artist = (artist_name or "").strip()
    if not title:
        return LyricsOutcome(status=STATUS_NOT_FOUND)

    record = None
    # /api/get 要求 artist_name 必填，缺艺术家就直接走 search
    if artist:
        params = {"track_name": title, "artist_name": artist}
        if album_name:
            params["album_name"] = album_name.strip()
        if duration and 1.0 <= float(duration) <= 3600.0:
            params["duration"] = int(round(float(duration)))
        try:
            record = _http_json(
                f"{LRCLIB_BASE}/api/get?{urllib.parse.urlencode(params)}", timeout
            )
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, OSError):
            record = None

    if record:
        outcome = _document_from_record(record)
        if outcome.status != STATUS_NOT_FOUND:
            return outcome

    # search 的 artist_name 是可选模糊条件，只给 track_name 也能搜
    search_params = {"track_name": title}
    if artist:
        search_params["artist_name"] = artist
    try:
        results = _http_json(
            f"{LRCLIB_BASE}/api/search?{urllib.parse.urlencode(search_params)}", timeout
        )
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, OSError) as exc:
        return LyricsOutcome(status=STATUS_ERROR, matched={"error": str(exc)})

    if not isinstance(results, list) or not results:
        return LyricsOutcome(status=STATUS_NOT_FOUND)

    best = max(results, key=lambda rec: _score_record(rec, title, artist, duration))
    if _score_record(best, title, artist, duration) < 40.0:
        return LyricsOutcome(status=STATUS_NOT_FOUND)
    return _document_from_record(best)


class LyricsRepository:
    """本地优先 + 在线兜底 + 磁盘缓存。所有方法都是阻塞的。

    `cache_dir_provider` 是个 callable（延迟求值），方便测试用 tmp_path 重定向，
    也避免模块级依赖 main_window.settings_path 造成循环导入。
    `fetcher` 可注入，测试里替换成假网络，永不真连。
    """

    def __init__(
        self,
        cache_dir_provider: Callable[[], str],
        fetcher: Callable[..., LyricsOutcome] = fetch_from_lrclib,
    ):
        self._cache_dir_provider = cache_dir_provider
        self._fetcher = fetcher
        self._cache_dir_ready = False

    # ---------- 缓存 ----------

    def _cache_dir(self) -> str:
        return self._cache_dir_provider()

    def _cache_file(self, audio_path: str) -> str:
        return os.path.join(self._cache_dir(), _cache_key(audio_path) + ".json")

    def _ensure_cache_dir(self) -> bool:
        if self._cache_dir_ready:
            return True
        try:
            os.makedirs(self._cache_dir(), exist_ok=True)
            self._cache_dir_ready = True
            return True
        except OSError:
            return False

    def load_from_cache(self, audio_path: str) -> Optional[LyricsOutcome]:
        try:
            with open(self._cache_file(audio_path), "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None

        status = str(data.get("status") or STATUS_NOT_FOUND)
        document = None
        if data.get("synced"):
            document = parse_lrc(str(data["synced"]), source="lrclib-cache")
        elif data.get("plain"):
            document = LyricsDocument.from_plain(str(data["plain"]), source="lrclib-cache")

        if document is None and status == STATUS_OK:
            # 缓存损坏：当作未命中，允许重新请求
            return None
        if document is not None:
            document.source = "lrclib"
        return LyricsOutcome(
            path=audio_path,
            document=document,
            status=status,
            source=str(data.get("source") or "lrclib"),
            matched=data.get("matched") or {},
            from_cache=True,
        )

    def save_to_cache(self, audio_path: str, outcome: LyricsOutcome) -> None:
        if not self._ensure_cache_dir():
            return
        payload = {
            "status": outcome.status,
            "source": outcome.source,
            "matched": outcome.matched,
            "ts": int(time.time()),
        }
        doc = outcome.document
        if doc is not None and not doc.is_empty():
            if doc.has_timeline:
                payload["synced"] = "\n".join(
                    f"[{_format_tag(t)}]{text}".rstrip()
                    for t, text in zip(doc.times, doc.texts)
                )
            else:
                payload["plain"] = "\n".join(doc.texts)

        target = self._cache_file(audio_path)
        tmp = target + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            os.replace(tmp, target)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def invalidate(self, audio_path: str) -> None:
        try:
            os.remove(self._cache_file(audio_path))
        except OSError:
            pass

    # ---------- 加载 ----------

    def load_local(self, audio_path: str) -> Optional[LyricsDocument]:
        return load_local_lyrics(audio_path)

    def fetch_online(
        self,
        audio_path: str,
        title: Optional[str],
        artist: Optional[str],
        album: Optional[str] = None,
        duration: Optional[float] = None,
    ) -> LyricsOutcome:
        """在线取歌词（阻塞）。先查缓存，命中直接把缓存结果返回。"""
        cached = self.load_from_cache(audio_path)
        if cached is not None:
            cached.path = audio_path
            return cached

        outcome = self._fetcher(title, artist, album, duration)
        outcome.path = audio_path
        if outcome.status in (STATUS_OK, STATUS_NOT_FOUND, STATUS_INSTRUMENTAL):
            self.save_to_cache(audio_path, outcome)
        return outcome


def _format_tag(seconds: float) -> str:
    if seconds < 0 or seconds != seconds:
        seconds = 0.0
    minutes = int(seconds // 60)
    rest = seconds - minutes * 60
    return f"{minutes:02d}:{rest:05.2f}"

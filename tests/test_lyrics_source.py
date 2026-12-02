"""在线歌词来源与缓存测试（网络全部用假实现，永不真连）。"""

import json

import pytest

import src.lyrics_source as ls
from src.lyrics import parse_lrc
from src.lyrics_source import (
    STATUS_ERROR,
    STATUS_INSTRUMENTAL,
    STATUS_NOT_FOUND,
    STATUS_OK,
    LyricsOutcome,
    LyricsRepository,
    fetch_from_lrclib,
)


# ==================== LRCLIB 请求 ====================

def test_fetch_get_hit(monkeypatch):
    calls = []

    def fake_http(url, timeout=6.0, retry_on_429=True):
        calls.append(url)
        return {
            "trackName": "夜に駆ける",
            "artistName": "YOASOBI",
            "duration": 261,
            "syncedLyrics": "[00:01.00]闇の中で\n[00:05.00]第二句",
            "plainLyrics": None,
        }

    monkeypatch.setattr(ls, "_http_json", fake_http)
    outcome = fetch_from_lrclib("夜に駆ける", "YOASOBI", None, 261.4)
    assert outcome.status == STATUS_OK
    assert outcome.document.texts == ["闇の中で", "第二句"]
    assert len(calls) == 1
    assert "/api/get" in calls[0]
    assert "duration=261" in calls[0]


def test_fetch_falls_back_to_search_and_picks_best(monkeypatch):
    def fake_http(url, timeout=6.0, retry_on_429=True):
        if "/api/get" in url:
            return None  # 404：时长不匹配
        return [
            # 同名不同歌手、时长差 100 秒
            {"trackName": "Song", "artistName": "Other", "duration": 100,
             "syncedLyrics": "[00:01.00]错的"},
            # 艺术家与时长都对上
            {"trackName": "Song", "artistName": "Right Artist", "duration": 200,
             "syncedLyrics": "[00:01.00]对的"},
        ]

    monkeypatch.setattr(ls, "_http_json", fake_http)
    outcome = fetch_from_lrclib("Song", "Right Artist", None, 200.0)
    assert outcome.status == STATUS_OK
    assert outcome.document.texts == ["对的"]


def test_fetch_search_below_threshold_is_not_found(monkeypatch):
    def fake_http(url, timeout=6.0, retry_on_429=True):
        if "/api/get" in url:
            return None
        return [{"trackName": "Completely Different", "artistName": "Nobody",
                 "duration": 30, "syncedLyrics": "[00:01.00]x"}]

    monkeypatch.setattr(ls, "_http_json", fake_http)
    assert fetch_from_lrclib("Song", "Artist", None, 200.0).status == STATUS_NOT_FOUND


def test_fetch_instrumental(monkeypatch):
    monkeypatch.setattr(
        ls, "_http_json",
        lambda url, timeout=6.0, retry_on_429=True: {
            "trackName": "Prelude", "artistName": "A", "duration": 60,
            "instrumental": True, "syncedLyrics": None, "plainLyrics": None,
        },
    )
    assert fetch_from_lrclib("Prelude", "A", None, 60.0).status == STATUS_INSTRUMENTAL


def test_fetch_plain_only(monkeypatch):
    monkeypatch.setattr(
        ls, "_http_json",
        lambda url, timeout=6.0, retry_on_429=True: {
            "trackName": "T", "artistName": "A", "duration": 100,
            "syncedLyrics": None, "plainLyrics": "第一行\n第二行",
        },
    )
    outcome = fetch_from_lrclib("T", "A", None, 100.0)
    assert outcome.status == STATUS_OK
    assert outcome.document.plain_only
    assert outcome.document.texts == ["第一行", "第二行"]


def test_fetch_without_title_never_hits_network(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("不应该发起请求")

    monkeypatch.setattr(ls, "_http_json", boom)
    assert fetch_from_lrclib("", "Artist", None, 100.0).status == STATUS_NOT_FOUND


def test_fetch_without_artist_skips_get(monkeypatch):
    """只有曲名时 /api/get 无 artist_name，直接走 search。"""
    urls = []

    def fake_http(url, timeout=6.0, retry_on_429=True):
        urls.append(url)
        return [{"trackName": "T", "artistName": "A", "duration": 100,
                 "syncedLyrics": "[00:01.00]x"}]

    monkeypatch.setattr(ls, "_http_json", fake_http)
    outcome = fetch_from_lrclib("T", "", None, 100.0)
    assert outcome.status == STATUS_OK
    assert all("/api/get" not in url for url in urls)


def test_fetch_network_error_reports_error(monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("no route")

    monkeypatch.setattr(ls, "_http_json", boom)
    assert fetch_from_lrclib("T", "A", None, 100.0).status == STATUS_ERROR


# ==================== 缓存 ====================

def _make_repo(tmp_path, factory):
    calls = []

    def fetcher(title, artist, album, duration):
        calls.append((title, artist, album, duration))
        return factory()

    repo = LyricsRepository(lambda: str(tmp_path / "lyrics_cache"), fetcher)
    return repo, calls


def _ok_outcome(path="/music/a.mp3"):
    doc = parse_lrc("[01:23.45]词")
    return LyricsOutcome(path=path, document=doc, status=STATUS_OK, source="lrclib")


def test_cache_roundtrip_keeps_timing(tmp_path):
    repo, _ = _make_repo(tmp_path, _ok_outcome)
    audio = "/music/a.mp3"
    repo.save_to_cache(audio, _ok_outcome(audio))

    loaded = repo.load_from_cache(audio)
    assert loaded is not None
    assert loaded.from_cache
    assert loaded.ok
    assert loaded.document.times[0] == pytest.approx(83.45, abs=0.01)
    assert loaded.document.texts == ["词"]


def test_cache_file_is_json_and_outside_settings(tmp_path):
    repo, _ = _make_repo(tmp_path, _ok_outcome)
    audio = "/music/a.mp3"
    repo.save_to_cache(audio, _ok_outcome(audio))

    files = list((tmp_path / "lyrics_cache").glob("*.json"))
    assert len(files) == 1
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    assert payload["status"] == STATUS_OK
    assert "[01:23.45]词" in payload["synced"]


def test_not_found_is_cached_and_not_retried(tmp_path):
    repo, calls = _make_repo(tmp_path, lambda: LyricsOutcome(status=STATUS_NOT_FOUND))
    audio = "/music/a.mp3"

    first = repo.fetch_online(audio, "T", "A")
    second = repo.fetch_online(audio, "T", "A")

    assert first.status == STATUS_NOT_FOUND
    assert second.status == STATUS_NOT_FOUND
    assert second.from_cache
    assert len(calls) == 1  # 第二次命中缓存，没有再请求


def test_error_is_not_cached(tmp_path):
    repo, calls = _make_repo(tmp_path, lambda: LyricsOutcome(status=STATUS_ERROR))
    audio = "/music/a.mp3"
    repo.fetch_online(audio, "T", "A")
    repo.fetch_online(audio, "T", "A")
    assert len(calls) == 2  # 网络错误不落盘，下次仍会重试


def test_invalidate_forces_refetch(tmp_path):
    repo, calls = _make_repo(tmp_path, lambda: LyricsOutcome(status=STATUS_NOT_FOUND))
    audio = "/music/a.mp3"
    repo.fetch_online(audio, "T", "A")
    repo.invalidate(audio)
    repo.fetch_online(audio, "T", "A")
    assert len(calls) == 2


def test_corrupted_cache_is_ignored(tmp_path):
    repo, _ = _make_repo(tmp_path, _ok_outcome)
    audio = "/music/a.mp3"
    repo.save_to_cache(audio, _ok_outcome(audio))
    for path in (tmp_path / "lyrics_cache").glob("*.json"):
        path.write_text("{not json", encoding="utf-8")
    assert repo.load_from_cache(audio) is None


def test_cache_key_case_insensitive(tmp_path):
    """Windows 路径大小写不敏感，同一文件不该产生两条缓存。"""
    repo, _ = _make_repo(tmp_path, _ok_outcome)
    repo.save_to_cache("C:/Music/A.mp3", _ok_outcome())
    assert repo.load_from_cache("c:/music/a.mp3") is not None

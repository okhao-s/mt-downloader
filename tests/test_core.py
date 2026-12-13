"""core.py 单测：AES IV 序号（bug#2）、header 注入（bug#3）、.tmp 残留清理（bug#4）。"""
from pathlib import Path

import core


# ── bug#2：AES-128 无 IV 时序号差一 ────────────────────────────────
def test_segment_iv_no_iv_uses_media_sequence():
    # 首个媒体分片 index=1 → 规范要求 media sequence 0
    assert core._compute_segment_iv({}, 1) == (0).to_bytes(16, "big")
    assert core._compute_segment_iv({}, 2) == (1).to_bytes(16, "big")
    assert core._compute_segment_iv({"iv": None}, 3) == (2).to_bytes(16, "big")
    assert core._compute_segment_iv(None, 4) == (3).to_bytes(16, "big")


def test_segment_iv_init_segment_zero():
    # init 段 index=0，max(0, -1) 兜底保持 0
    assert core._compute_segment_iv({}, 0) == (0).to_bytes(16, "big")


def test_segment_iv_explicit_iv_wins():
    iv = bytes.fromhex("00112233445566778899aabbccddeeff")
    assert core._compute_segment_iv({"iv": iv}, 5) == iv


# ── bug#3：referer/user_agent 头注入 ───────────────────────────────
def test_sanitize_header_value_strips_crlf_nul():
    assert core._sanitize_header_value("a\r\nX-Evil: 1") == "aX-Evil: 1"
    assert core._sanitize_header_value("a\rb\nc\x00d") == "abcd"


def test_sanitize_header_value_passthrough():
    assert core._sanitize_header_value("https://example.com/") == "https://example.com/"
    assert core._sanitize_header_value(None) == ""
    assert core._sanitize_header_value("") == ""


# ── bug#4：.tmp 残留不清理 ────────────────────────────────────────
def test_cleanup_leftover_tmp_removes_only_tmp(tmp_path: Path):
    (tmp_path / "000001.ts.tmp").write_bytes(b"half")
    (tmp_path / "000002.m4s.tmp").write_bytes(b"half2")
    (tmp_path / "000001.ts").write_bytes(b"full")
    (tmp_path / "concat.txt").write_bytes(b"list")
    removed = core._cleanup_leftover_tmp(tmp_path)
    assert removed == 2
    assert not (tmp_path / "000001.ts.tmp").exists()
    assert not (tmp_path / "000002.m4s.tmp").exists()
    # 完整分片与 concat.txt 不受影响
    assert (tmp_path / "000001.ts").read_bytes() == b"full"
    assert (tmp_path / "concat.txt").read_bytes() == b"list"


def test_cleanup_leftover_tmp_empty_dir(tmp_path: Path):
    assert core._cleanup_leftover_tmp(tmp_path) == 0


def test_xchina_hls_fallback_uses_video_id(monkeypatch):
    """xchina 详情页被 CF 挡死时的兜底：用 video id 直拼 master.m3u8，非该站一律不插手。"""
    import core

    class Resp:
        status_code = 200
        text = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=900000\nindex.m3u8?n=abc\n"

    monkeypatch.setattr(core.requests, "get", lambda *a, **k: Resp())
    assert core._xchina_hls_fallback("https://xchina.co/video/abc123", "https://xchina.co/") == \
        "https://xchina.co/hls/abc123/master.m3u8"
    assert core._xchina_hls_fallback("https://example.com/video/abc123") is None

    class NotManifest:
        status_code = 200
        text = "<html>Just a moment...</html>"

    monkeypatch.setattr(core.requests, "get", lambda *a, **k: NotManifest())
    assert core._xchina_hls_fallback("https://xchina.co/video/abc123") is None


def test_xchina_fallback_drops_cf_challenge_title(monkeypatch):
    """走兜底时不能把 CF 挑战页标题当文件名（曾生成「Just a moment.mp4」）。"""
    import core

    class Resp:
        status_code = 403
        text = "<html><title>Just a moment...</title></html>"

    monkeypatch.setattr(core.requests, "get", lambda *a, **k: Resp())
    info = core._discover_stream_uncached("https://xchina.co/video/abc123")
    assert info["streams"] == []          # 403 的页面探不出清单
    assert "Just a moment" not in (info.get("title") or "")

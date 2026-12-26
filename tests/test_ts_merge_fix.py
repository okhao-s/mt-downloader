"""TS 合片修复回归：糖心式分段（audio 比 video 早 0.2s）应走字节拼接，而非 concat demuxer。

背景：糖心 CDN 的 HLS TS 分片带全局连续 PTS，但每个分片 audio 比 video 早约 0.2s，
单片的 ffprobe format duration 因此比 EXTINF 长约 0.2s（4.0s 声明 → 4.2s 实测）。
旧实现用 ffmpeg concat demuxer + -c copy，会按每个文件的 format duration 给下一片加偏移，
在每个 4s 分片边界留下约 0.2s 的 video/audio PTS 空洞，成片比期望长 ~5%。

本测试构造 3 个连续 TS 分片（video 全局连续 PTS，audio 整体提前 0.2s），经本地 HTTP
服务喂给 aggressive_hls_download，断言字节拼接产物：format duration≈各片 EXTINF 之和、
video/audio 包排序后最大 PTS gap 很小、avg_frame_rate 正常、.parts 临时目录已清理。
旧实现下成片 format duration 会比期望长 ~5%（12.0 → ~12.67），边界 gap > 0.1s，四条断言都会失败。
"""
import http.server
import json
import shutil
import socketserver
import subprocess
import threading
from pathlib import Path

import pytest

import core


def _have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


pytestmark = pytest.mark.skipif(not _have_ffmpeg(), reason="需要 ffmpeg/ffprobe")

SEGMENT_COUNT = 3
SEGMENT_DURATION = 4.0
AUDIO_LEAD = 0.2  # 每个分片 audio 比 video 早 0.2s（糖心式错位）
BASE_TS = 10.0    # 全局正偏移，避免 TS muxer 钳制负 PTS


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def _generate_ts_segment(out_path: Path, index: int) -> None:
    """生成一个 4s 的 TS 分片：video PTS 全局连续，audio PTS 整体提前 0.2s。"""
    video_start = BASE_TS + index * SEGMENT_DURATION
    audio_start = BASE_TS + index * SEGMENT_DURATION - AUDIO_LEAD
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc=size=160x120:rate=24:duration={SEGMENT_DURATION}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={SEGMENT_DURATION}",
        "-vf", f"setpts=PTS+{video_start}/TB",
        "-af", f"asetpts=PTS+{audio_start}/TB",
        "-c:v", "mpeg2video", "-q:v", "3",
        "-c:a", "aac", "-b:a", "64k",
        "-muxdelay", "0",
        "-f", "mpegts",
        str(out_path),
    ]
    proc = _run(cmd)
    assert proc.returncode == 0, f"ffmpeg 生成分片失败：{proc.stderr}"


class _ManifestHandler(http.server.BaseHTTPRequestHandler):
    segments: dict[str, bytes] = {}

    def do_GET(self):  # noqa: N802
        name = self.path.lstrip("/")
        if name == "index.m3u8":
            lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:4", "#EXT-X-MEDIA-SEQUENCE:0"]
            for i in range(SEGMENT_COUNT):
                lines += [f"#EXTINF:{SEGMENT_DURATION:.1f},", f"seg{i}.ts"]
            lines.append("#EXT-X-ENDLIST")
            body = ("\n".join(lines) + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if name in self.segments:
            body = self.segments[name]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):  # 静默
        pass


def _format_duration(path: Path) -> float:
    proc = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    return float((proc.stdout or "").strip() or 0)


def _video_stream_info(path: Path) -> dict:
    proc = _run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=duration,avg_frame_rate,nb_frames",
        "-of", "json", str(path),
    ])
    return json.loads(proc.stdout)["streams"][0]


def _parse_fraction(value: str) -> float:
    if "/" in value:
        num, _, den = value.partition("/")
        try:
            return float(num) / float(den)
        except (ValueError, ZeroDivisionError):
            return 0.0
    try:
        return float(value)
    except ValueError:
        return 0.0


def _max_pts_gap(path: Path, stream: str) -> float:
    proc = _run([
        "ffprobe", "-v", "error", "-select_streams", stream,
        "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path),
    ])
    pts = [float(line.strip()) for line in proc.stdout.splitlines() if line.strip()]
    pts.sort()
    gaps = [pts[i + 1] - pts[i] for i in range(len(pts) - 1) if pts[i + 1] - pts[i] > 0.0005]
    return max(gaps) if gaps else 0.0


def test_ts_segments_merged_by_byte_concat(tmp_path: Path):
    seg_dir = tmp_path / "segs"
    seg_dir.mkdir()
    for i in range(SEGMENT_COUNT):
        _generate_ts_segment(seg_dir / f"seg{i}.ts", i)
    _ManifestHandler.segments = {
        f"seg{i}.ts": (seg_dir / f"seg{i}.ts").read_bytes() for i in range(SEGMENT_COUNT)
    }

    out = tmp_path / "out.mp4"
    with socketserver.TCPServer(("127.0.0.1", 0), _ManifestHandler) as srv:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            core.aggressive_hls_download(f"{base}/index.m3u8", out, segment_workers=2)
        finally:
            srv.shutdown()

    assert out.exists() and out.stat().st_size > 0

    expected = SEGMENT_COUNT * SEGMENT_DURATION  # 12.0s

    # 1) format duration ≈ 各片 EXTINF 之和。旧实现 +~0.67s，修复后 +~0.22s（含 audio 前导）。
    duration = _format_duration(out)
    assert abs(duration - expected) < 0.5, f"format duration {duration:.3f}s 偏离期望 {expected}s"

    # 2) video avg_frame_rate 正常（24fps）且帧数完整（288 = 12s * 24fps）。
    video = _video_stream_info(out)
    frame_rate = _parse_fraction(video.get("avg_frame_rate") or "")
    assert abs(frame_rate - 24.0) < 0.5, f"video avg_frame_rate {frame_rate} 异常"
    assert int(video.get("nb_frames") or 0) == int(expected * 24), f"video 帧数 {video.get('nb_frames')} 异常"

    # 3) 排序后最大 PTS gap：video < 0.06s、audio < 0.05s。旧实现边界 gap > 0.1s。
    video_gap = _max_pts_gap(out, "v:0")
    audio_gap = _max_pts_gap(out, "a:0")
    assert video_gap < 0.06, f"video PTS 最大 gap {video_gap:.3f}s ≥ 0.06s"
    assert audio_gap < 0.05, f"audio PTS 最大 gap {audio_gap:.3f}s ≥ 0.05s"

    # 4) .parts 临时目录（含拼接的 merged_cat.ts、分片）已清理。
    parts_dir = tmp_path / ".out.parts"
    assert not parts_dir.exists(), "下载成功后 .parts 临时目录未清理"

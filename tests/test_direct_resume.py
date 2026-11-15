"""direct_download 断点续传单测：服务器中途断流 → 带 Range 续传直到完成。"""
import http.server
import socketserver
import threading
from typing import ClassVar

import pytest

from app import direct_download

PAYLOAD = bytes(range(256)) * 1400  # 358400 字节
FAKE_MP4 = b"\x00\x00\x00 ftypisom" + PAYLOAD  # 358416 字节
TOTAL = len(FAKE_MP4)
BREAK_AT = 300_000  # 发这么多字节后硬断连接（> chunk_size 256KB，保证至少落一个完整 chunk）


class ResumeHandler(http.server.BaseHTTPRequestHandler):
    served: ClassVar[dict] = {"plain": 0, "range": 0}

    def do_GET(self):
        rng = self.headers.get("Range")
        if not rng:
            ResumeHandler.served["plain"] += 1
            # 第一次：只发 1024 字节就硬断连接，模拟读超时/断流
            self.send_response(200)
            self.send_header("Content-Length", str(TOTAL))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(FAKE_MP4[:BREAK_AT])
            self.wfile.flush()
            self.connection.close()
            return
        start = int(rng.split("=")[1].split("-")[0])
        ResumeHandler.served["range"] += 1
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{TOTAL - 1}/{TOTAL}")
        self.send_header("Content-Length", str(TOTAL - start))
        self.end_headers()
        self.wfile.write(FAKE_MP4[start:])
        self.wfile.flush()

    def log_message(self, *args):  # 静默
        pass


@pytest.fixture()
def resume_server():
    ResumeHandler.served = {"plain": 0, "range": 0}
    with socketserver.TCPServer(("127.0.0.1", 0), ResumeHandler) as srv:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        yield f"http://127.0.0.1:{srv.server_address[1]}/video.mp4"
        srv.shutdown()


def test_direct_download_resumes_after_disconnect(resume_server, tmp_path):
    out = tmp_path / "video.mp4"
    seen: list[tuple[int, str]] = []
    direct_download(
        resume_server,
        out,
        progress_callback=lambda p, s: seen.append((p, s)),
    )
    assert out.read_bytes() == FAKE_MP4
    # 一次断流 + 一次 Range 续传
    assert ResumeHandler.served["plain"] == 1
    assert ResumeHandler.served["range"] >= 1
    # 进度回调出现过续传标记
    assert any("续传" in s for _, s in seen)


def test_direct_download_cancel_raises(resume_server, tmp_path):
    out = tmp_path / "cancel.mp4"
    with pytest.raises(RuntimeError, match="取消"):
        direct_download(resume_server, out, should_cancel=lambda: True)


def test_direct_download_all_fail(resume_server, tmp_path, monkeypatch):
    # Range 请求也断流 → 5 次尝试全失败，报明确错误
    def always_die(self):
        self.send_response(200)
        self.send_header("Content-Length", str(TOTAL))
        self.end_headers()
        self.wfile.write(FAKE_MP4[:BREAK_AT])
        self.wfile.flush()
        self.connection.close()

    ResumeHandler.do_GET = always_die
    monkeypatch.setenv("DIRECT_DOWNLOAD_RETRIES", "2")
    out = tmp_path / "fail.mp4"
    # 重试带退避 sleep，压短测试时间
    import app as app_mod
    monkeypatch.setattr(app_mod.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="直链下载失败"):
        direct_download(resume_server, out)

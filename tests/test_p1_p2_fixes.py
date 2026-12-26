"""P1/P2 高价值缺陷回归测试（对应 /tmp/audit/mt.md）。

覆盖：
- P1-1 yt-dlp 子进程静默卡死可超时/可取消（读线程 + queue + 滑动超时）
- P1-2 删除已完成多图任务真删掉全部 saved_files
- P1-3 多图并发中途失败时清理本次全部已落盘图片（3 张中第 2 张失败）
- P2-4 yt-dlp 派生名（name.f137.mp4.part 等）残留清理，不误删同名前缀任务
- P2-6 direct-* 流地址脏 URL 校验（_is_clean_stream_url / _is_clean_http_url）
- P2-7 /api/jobs 与 /api/download 响应剔敏 + dedupe 不泄漏旧 callback_token
- P2-9 历史裁剪 O(n) + add_job/update_job 触发、活跃任务保留
"""
import subprocess
import time

import pytest

import app
import core


@pytest.fixture(autouse=True)
def _reset_jobs_state():
    with app.jobs_lock:
        app.jobs.clear()
        app._reserved_output_names.clear()
    yield
    with app.jobs_lock:
        app.jobs.clear()
        app._reserved_output_names.clear()


# ── P1-1：yt-dlp 子进程 stdout 静默卡死 ─────────────────────────────

class _BlockingPipe:
    """模拟 yt-dlp stdout：产出 lines 后（block=True 时）永久阻塞，模拟静默卡死。"""

    def __init__(self, lines=(), block=True):
        self._it = iter(lines)
        self._block = block

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self._it)
        except StopIteration:
            if self._block:
                time.sleep(3600)
            raise StopIteration


class _FakeProcess:
    def __init__(self, lines=(), block=True, wait_large_timeout=False):
        self.stdout = _BlockingPipe(lines, block)
        self.terminated = False
        self.killed = False
        self._wait_large = wait_large_timeout

    def poll(self):
        return None

    def wait(self, timeout=None):
        if self._wait_large and timeout and timeout >= 100:
            raise subprocess.TimeoutExpired(cmd="yt-dlp", timeout=timeout)
        return 0

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


def test_ytdlp_silent_hang_times_out_and_exits(tmp_path, monkeypatch):
    """只 sleep 不输出的假进程：N 秒后必须超时退出，且进程被回收（槽位释放）。"""
    fake = _FakeProcess(lines=(), block=True)
    monkeypatch.setattr(core.subprocess, "Popen", lambda *a, **k: fake)
    monkeypatch.setenv("YTDLP_SLIDING_TIMEOUT", "1")
    with pytest.raises(RuntimeError, match="yt-dlp 下载超时"):
        core.download_with_ytdlp("https://example.com/video", tmp_path / "video.mp4")
    assert fake.terminated or fake.killed


def test_ytdlp_cancel_raises_quickly(tmp_path, monkeypatch):
    """下载中用户取消：即使不再产出，取消也要能立刻生效。"""
    fake = _FakeProcess(lines=["[download]  10.0% of 10.00MiB at 1.00MiB/s ETA 00:05"], block=False)
    monkeypatch.setattr(core.subprocess, "Popen", lambda *a, **k: fake)
    with pytest.raises(RuntimeError, match="下载已取消"):
        core.download_with_ytdlp(
            "https://example.com/video", tmp_path / "video.mp4", should_cancel=lambda: True)


def test_ytdlp_normal_completion_progress(tmp_path, monkeypatch):
    """正常下载路径不受重构影响：进度回调仍按行解析。"""
    fake = _FakeProcess(
        lines=["[download]  50.0% of 10.00MiB at 1.00MiB/s ETA 00:05", "[download] 100%"],
        block=False)
    monkeypatch.setattr(core.subprocess, "Popen", lambda *a, **k: fake)
    seen = []
    core.download_with_ytdlp(
        "https://example.com/video", tmp_path / "video.mp4",
        progress_callback=lambda p, s: seen.append((p, s)))
    assert any(p >= 50 for p, _ in seen)


def test_ytdlp_overall_timeout_preserved(tmp_path, monkeypatch):
    """stdout EOF 后进程仍不退出：整体 YTDLP_DOWNLOAD_TIMEOUT 兜底语义保留。"""
    fake = _FakeProcess(lines=(), block=False, wait_large_timeout=True)
    monkeypatch.setattr(core.subprocess, "Popen", lambda *a, **k: fake)
    with pytest.raises(RuntimeError, match="yt-dlp 下载超时"):
        core.download_with_ytdlp("https://example.com/video", tmp_path / "video.mp4")


# ── P1-2：删除已完成多图任务要真删掉所有图片 ────────────────────────

def test_delete_job_removes_all_saved_image_files(tmp_path):
    d = tmp_path
    (d / "套图 - 1.jpg").write_bytes(b"1")
    (d / "套图 - 2.jpg").write_bytes(b"2")
    (d / "套图 - 3.jpg").write_bytes(b"3")
    job = {
        "id": "img1",
        "status": "done",
        "output": "套图 - 1.jpg 等 3 张",
        "download_dir": str(d),
        "saved_files": ["套图 - 1.jpg", "套图 - 2.jpg", "套图 - 3.jpg"],
        "deleted": False,
    }
    with app.jobs_lock:
        app.jobs.append(job)

    result = app.delete_job("img1")
    assert result["deleted_file"] is True
    assert list(d.iterdir()) == []  # 3 张图全部被删，目录无残留


# ── P1-3：多图并发中途失败，清理本次全部已落盘图片 ─────────────────

def test_download_images_failure_cleans_all_downloaded(tmp_path, monkeypatch):
    def fake_direct(url, path, **kw):
        if "b.jpg" in url:
            raise RuntimeError("boom")
        path.write_bytes(b"x")

    monkeypatch.setattr(app, "direct_download", fake_direct)
    monkeypatch.setattr(
        app, "build_image_output_name",
        lambda base, idx, total, url: f"{base}-{idx:02d}.jpg")

    urls = [f"https://tu.example/{n}.jpg" for n in ("a", "b", "c")]
    with pytest.raises(RuntimeError, match="boom"):
        app.download_images(urls, tmp_path, "套图", max_workers=2)
    # 第 1、3 张已落盘也必须被清掉，不留孤儿
    assert list(tmp_path.iterdir()) == []


def test_download_images_failure_does_not_delete_pre_existing_files(tmp_path, monkeypatch):
    """目录里已有的旧文件不能被误删。"""
    old = tmp_path / "old.jpg"
    old.write_bytes(b"old")

    def fake_direct(url, path, **kw):
        if "b.jpg" in url:
            raise RuntimeError("boom")
        path.write_bytes(b"x")

    monkeypatch.setattr(app, "direct_download", fake_direct)
    monkeypatch.setattr(
        app, "build_image_output_name",
        lambda base, idx, total, url: f"{base}-{idx:02d}.jpg")

    urls = [f"https://tu.example/{n}.jpg" for n in ("a", "b", "c")]
    with pytest.raises(RuntimeError, match="boom"):
        app.download_images(urls, tmp_path, "套图", max_workers=2)
    assert old.read_bytes() == b"old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["old.jpg"]


# ── P2-4：yt-dlp 派生名残留清理 ────────────────────────────────────

def test_cleanup_ytdlp_residuals_removes_derived_names(tmp_path):
    out = tmp_path / "video.mp4"
    (tmp_path / "video.f137.mp4.part").write_bytes(b"p")
    (tmp_path / "video.f140.m4a").write_bytes(b"a")
    (tmp_path / "video.f137.mp4").write_bytes(b"v")
    (tmp_path / "video.mp4.part").write_bytes(b"x")
    (tmp_path / "video.mp4.ytdl").write_bytes(b"y")
    # 别的任务同名前缀 + 主输出本身，绝不能删
    other = tmp_path / "video (1).mp4"
    other.write_bytes(b"keep")
    main = tmp_path / "video.mp4"
    main.write_bytes(b"main")

    app._cleanup_ytdlp_residuals(out)

    assert not (tmp_path / "video.f137.mp4.part").exists()
    assert not (tmp_path / "video.f140.m4a").exists()
    assert not (tmp_path / "video.f137.mp4").exists()
    assert not (tmp_path / "video.mp4.part").exists()
    assert not (tmp_path / "video.mp4.ytdl").exists()
    assert other.read_bytes() == b"keep"
    assert main.read_bytes() == b"main"  # 主输出由调用方单独删，这里不碰


# ── P2-6：direct-* 流地址脏 URL 校验 ───────────────────────────────

def test_is_clean_stream_url_rejects_dirty():
    assert core._is_clean_stream_url("https://x.com/a.m3u8?x=1") is True
    assert core._is_clean_stream_url("https://x.com/a.m3u8?x=<script>alert(1)</script>") is False
    assert core._is_clean_http_url("https://x.com/a.mp4?x=1") is True
    assert core._is_clean_http_url("javascript:alert(1)") is False
    assert core._is_clean_http_url("https://x.com/a.mp4?x='\"") is False


def test_direct_media_clean_url_accepted():
    info = core._discover_stream_uncached("https://example.com/video.mp4?token=abc")
    assert info["streams"] == ["https://example.com/video.mp4?token=abc"]
    assert info["extractor"] == "direct-media"


def test_direct_m3u8_dirty_url_rejected(monkeypatch):
    monkeypatch.setattr(core, "probe_webpage", lambda *a, **k: {})
    monkeypatch.setattr(core, "extract_info_with_ytdlp_flare", lambda *a, **k: None)
    url = "https://example.com/a.m3u8?x=<script>alert(1)</script>"
    info = core._discover_stream_uncached(url)
    assert info["streams"] == []
    assert any("不合法" in str(e) for e in info.get("errors") or [])


# ── P2-7：/api/jobs 与 /api/download 剔敏 ──────────────────────────

_SENSITIVE = ("callback_token", "callback_url", "proxy", "request_payload",
              "wecom_to_user", "stream_url", "image_urls")


def _full_active_job(job_id="job1", source_url="https://example.com/v/1"):
    return {
        "id": job_id, "status": "queued", "progress": 0, "status_text": "排队中",
        "output": "out.mp4", "source_url": source_url, "title": "t",
        "download_dir": str(app.DOWNLOAD_DIR), "image_count": 0, "saved_files": [],
        "error": "", "retry_count": 0, "created_at": "2021-01-01T00:00:00Z",
        "updated_at": "2021-01-01T00:00:00Z", "started_at": None, "finished_at": None,
        "retry_of": "", "retried_by": "", "media_type": "video", "stream_index": None,
        "callback_token": "tok-secret", "proxy": "http://127.0.0.1:7890",
        "request_payload": {"secret": "x"}, "wecom_to_user": "someone",
        "callback_url": "http://cb", "stream_url": "https://cdn.example/secret.m3u8",
        "image_urls": ["https://cdn.example/1.jpg"], "deleted": False,
    }


def test_list_jobs_strips_sensitive_fields():
    with app.jobs_lock:
        app.jobs.append(_full_active_job())
    result = app.list_recent_jobs(50)
    assert result, "活跃任务应返回"
    for job in result:
        for forbidden in _SENSITIVE:
            assert forbidden not in job
    # 保留前端/影匣字段
    job = result[0]
    assert job["id"] == "job1"
    assert job["status"] == "queued"
    assert job["download_dir"] == str(app.DOWNLOAD_DIR)
    assert "saved_files" in job and "image_count" in job


def test_dedupe_does_not_leak_existing_callback_token(monkeypatch):
    monkeypatch.setattr(app.download_executor, "submit", lambda *a, **k: None)
    with app.jobs_lock:
        app.jobs.append(_full_active_job(job_id="existing1"))
    payload = app.DownloadPayload(url="https://example.com/v/1", dedupe=True, callback_token="newtok")
    result = app.create_download_job(payload)
    assert result["deduped"] is True
    assert result["id"] == "existing1"
    for forbidden in _SENSITIVE:
        assert forbidden not in result


def test_create_download_job_return_is_sanitized(monkeypatch):
    monkeypatch.setattr(app.download_executor, "submit", lambda *a, **k: None)
    monkeypatch.setattr(app, "discover_stream", lambda *a, **k: {
        "media_type": "video", "media_entries": [], "images": [],
        "streams": ["https://cdn.example/a.m3u8?x=1"], "stream_options": [],
        "title": "视频标题", "author": None, "extractor": "html", "errors": [],
    })
    payload = app.DownloadPayload(
        url="https://example.com/v/1", callback_token="tok", proxy="http://p",
        wecom_to_user="u", callback_url="http://cb")
    job = app.create_download_job(payload)
    assert job["status"] == "queued"
    assert job["title"] == "视频标题"
    for forbidden in _SENSITIVE:
        assert forbidden not in job


# ── P2-9：历史裁剪 O(n) + add_job/update_job 触发 ───────────────────

def test_trim_jobs_history_keeps_active_and_trims_oldest_terminal():
    with app.jobs_lock:
        for i in range(20):
            app.jobs.append({
                "id": f"done{i:02d}", "status": "done",
                "created_at": f"2021-01-01T00:{i:02d}:00Z", "deleted": False})
        app.jobs.append({"id": "q1", "status": "queued",
                         "created_at": "2021-01-02T00:00:00Z", "deleted": False})
        app.jobs.append({"id": "d1", "status": "downloading",
                         "created_at": "2021-01-03T00:00:00Z", "deleted": False})
        app.jobs.append({"id": "r1", "status": "retried",
                         "created_at": "2020-01-01T00:00:00Z", "deleted": False})

    app._trim_jobs_history(limit=10)
    with app.jobs_lock:
        ids = [j["id"] for j in app.jobs]
    assert "q1" in ids and "d1" in ids and "r1" in ids
    assert len(ids) == 10
    assert "done00" not in ids   # 最老的 done 被裁
    assert "done19" in ids       # 最新的 done 保留


def test_trim_triggers_on_add_job_without_list_access(monkeypatch):
    monkeypatch.setenv("MAX_JOBS_HISTORY", "20")
    old_every, old_counter = app._TRIM_EVERY, app._trim_counter
    app._TRIM_EVERY = 1
    try:
        for i in range(30):
            app.add_job({
                "id": f"j{i:03d}", "status": "done", "output": f"j{i:03d}.mp4",
                "download_dir": str(app.DOWNLOAD_DIR),
                "created_at": f"2021-01-01T00:{i:02d}:00Z", "deleted": False})
        with app.jobs_lock:
            assert len(app.jobs) <= 20  # 只靠 add_job 就触发了裁剪，未访问 /api/jobs
    finally:
        app._TRIM_EVERY = old_every
        app._trim_counter = old_counter

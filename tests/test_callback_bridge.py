"""回调桥接 + 单任务查询 + 同 URL 去重 单测（不联网）。

打桩策略：
- app.threading.Thread → 同步执行 target，让回调 worker 在测试线程内跑完；
- app.requests.post → 记录调用，绝不真发网络。
"""
import asyncio
import time

import pytest

import app


class _SyncThread:
    """把 threading.Thread 替换成同步执行：构造后立即跑 target。"""

    def __init__(self, target=None, name=None, daemon=None, **kwargs):
        self.target = target
        self.name = name

    def start(self):
        self.target()


class _PostRecorder:
    def __init__(self):
        self.calls: list[dict] = []

    def post(self, url, json=None, headers=None, timeout=None, **kwargs):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})


@pytest.fixture(autouse=True)
def _reset_jobs_state():
    with app.jobs_lock:
        app.jobs.clear()
        app._reserved_output_names.clear()
    yield
    with app.jobs_lock:
        app.jobs.clear()
        app._reserved_output_names.clear()


@pytest.fixture
def recorder(monkeypatch):
    rec = _PostRecorder()
    monkeypatch.setattr(app.requests, "post", rec.post)
    monkeypatch.setattr(app.threading, "Thread", _SyncThread)
    return rec


def _mk_job(job_id="job1", status="queued", progress=0,
            callback_url="http://example.com/cb", callback_token="tok"):
    return {
        "id": job_id,
        "status": status,
        "progress": progress,
        "title": "测试标题",
        "output": "out.mp4",
        "error": "",
        "finished_at": None,
        "deleted": False,
        "callback_url": callback_url,
        "callback_token": callback_token,
        "callback_inflight": False,
        "callback_pending": False,
        "callback_last_progress": None,
        "callback_last_sent_at": 0.0,
    }


# ── 1) 状态变化必发 ────────────────────────────────────────────
def test_status_change_triggers_callback_once(recorder):
    with app.jobs_lock:
        app.jobs.append(_mk_job(status="queued"))

    app.update_job("job1", status="downloading", progress=8)

    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["json"]["job_id"] == "job1"
    assert call["json"]["status"] == "downloading"
    assert call["json"]["progress"] == 8
    assert call["headers"]["X-MT-Callback-Token"] == "tok"
    assert call["timeout"] == 5


# ── 2) 进度 <5% 不发 ──────────────────────────────────────────
def test_progress_small_change_no_callback(recorder):
    job = _mk_job(status="downloading", progress=0)
    job["callback_last_progress"] = 0
    job["callback_last_sent_at"] = 0.0
    with app.jobs_lock:
        app.jobs.append(job)

    app.update_job("job1", progress=3)  # 差 3 < 5

    assert recorder.calls == []


# ── 3) ≥5% 且 ≥5s 才发 ────────────────────────────────────────
def test_progress_big_change_and_elapsed_sends(recorder):
    job = _mk_job(status="downloading", progress=0)
    job["callback_last_progress"] = 0
    job["callback_last_sent_at"] = 0.0  # 距上次远超 5s
    with app.jobs_lock:
        app.jobs.append(job)

    app.update_job("job1", progress=10)  # 差 10 ≥ 5

    assert len(recorder.calls) == 1
    assert recorder.calls[0]["json"]["progress"] == 10


def test_progress_big_change_but_under_5s_no_send(recorder):
    job = _mk_job(status="downloading", progress=0)
    job["callback_last_progress"] = 0
    job["callback_last_sent_at"] = time.monotonic()  # 刚刚才发过
    with app.jobs_lock:
        app.jobs.append(job)

    app.update_job("job1", progress=10)  # 差 10 达标但间隔 <5s

    assert recorder.calls == []


# ── 4) 非 http/https 的 callback_url 不触发 ───────────────────
def test_non_http_callback_url_skipped(recorder):
    with app.jobs_lock:
        app.jobs.append(_mk_job(status="queued", callback_url="file:///etc/passwd"))

    app.update_job("job1", status="downloading", progress=8)

    assert recorder.calls == []


def test_empty_callback_url_skipped(recorder):
    with app.jobs_lock:
        app.jobs.append(_mk_job(status="queued", callback_url=""))

    app.update_job("job1", status="downloading", progress=8)

    assert recorder.calls == []


# ── 5) dedupe 命中返回既有任务 ─────────────────────────────────
def test_dedupe_returns_existing_active_job(monkeypatch):
    # 兜底：万一未命中去重，阻断建单路径上的下载提交，避免误起线程/网络
    monkeypatch.setattr(app.download_executor, "submit", lambda *a, **k: None)
    with app.jobs_lock:
        existing = _mk_job(job_id="existing1", status="queued", callback_url="")
        existing["source_url"] = "https://example.com/v/123"
        app.jobs.append(existing)

    payload = app.DownloadPayload(url="https://example.com/v/123", dedupe=True)
    result = app.create_download_job(payload)

    assert result["id"] == "existing1"
    assert result["deduped"] is True
    with app.jobs_lock:
        assert len(app.jobs) == 1  # 未新建任务


def test_dedupe_off_does_not_return_existing(monkeypatch):
    monkeypatch.setattr(app.download_executor, "submit", lambda *a, **k: None)
    with app.jobs_lock:
        existing = _mk_job(job_id="existing1", status="queued", callback_url="")
        existing["source_url"] = "https://example.com/v/123"
        app.jobs.append(existing)

    # dedupe 缺省 False：会继续走解析流程，此处无 stream_url → 404，证明没走复用分支
    payload = app.DownloadPayload(url="https://example.com/v/123")
    with pytest.raises(app.HTTPException) as exc:
        app.create_download_job(payload)
    assert exc.value.status_code == 404


# ── 6) GET /api/jobs/{id} ─────────────────────────────────────
def test_get_job_returns_existing():
    with app.jobs_lock:
        app.jobs.append(_mk_job(job_id="job1", status="queued", callback_url=""))

    result = asyncio.run(app.get_job("job1"))
    assert result["id"] == "job1"
    assert result["status"] == "queued"


def test_progress_burst_is_throttled_but_status_still_sent(recorder):
    """进度连刷只发一次：5 秒窗口内的后续进度直接丢掉，但状态变化必须照发。"""
    job = _mk_job(status="downloading", progress=0)
    job["callback_last_progress"] = 0
    job["callback_last_sent_at"] = 0.0
    with app.jobs_lock:
        app.jobs.append(job)

    app.update_job("job1", progress=10)      # 首次：发
    app.update_job("job1", progress=20)      # 窗口内：丢
    app.update_job("job1", progress=30)      # 窗口内：丢
    assert len(recorder.calls) == 1

    app.update_job("job1", status="done", progress=100)   # 终态：必发
    assert len(recorder.calls) == 2
    assert recorder.calls[-1]["json"]["status"] == "done"
    assert recorder.calls[-1]["json"]["progress"] == 100


def test_get_job_404():
    with app.jobs_lock:
        app.jobs.clear()

    with pytest.raises(app.HTTPException) as exc:
        asyncio.run(app.get_job("nope"))
    assert exc.value.status_code == 404
    assert exc.value.detail == "任务不存在"

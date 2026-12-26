"""任务持久化：SQLite 写入/恢复、重启中断语义、节流与删除同步。"""
import json
import sqlite3
import stat

import pytest

import app


@pytest.fixture(autouse=True)
def _reset_jobs():
    with app.jobs_lock:
        app.jobs.clear()
        app._reserved_output_names.clear()
    app._jobs_persist_last_at.clear()
    app._jobs_persist_dirty_ids.clear()
    yield
    with app.jobs_lock:
        app.jobs.clear()
        app._reserved_output_names.clear()
    app._jobs_persist_last_at.clear()
    app._jobs_persist_dirty_ids.clear()


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "jobs.db"
    monkeypatch.setenv("MT_JOBS_DB", str(path))
    return path


def _job(job_id: str, status: str = "done", **extra) -> dict:
    job = {
        "id": job_id,
        "status": status,
        "progress": 100 if status == "done" else 0,
        "status_text": f"{status} 状态",
        "title": f"标题 {job_id}",
        "output": f"{job_id}.mp4",
        "download_dir": "/downloads/m3u8",
        "source_url": f"https://example.com/{job_id}",
        "error": "",
        "retry_count": 0,
        "created_at": f"2026-12-26T00:00:{job_id[-2:] if job_id[-2:].isdigit() else '00'}Z",
        "updated_at": "2026-12-26T00:00:00Z",
        "started_at": None,
        "finished_at": "2026-12-26T00:01:00Z" if status in {"done", "failed", "cancelled"} else None,
        "retry_of": "",
        "retried_by": "",
        "deleted": False,
        "retry_scheduled": False,
        "cancel_requested": False,
        "request_payload": {"url": f"https://example.com/{job_id}", "proxy": ""},
        "callback_url": "",
        "callback_token": "",
        "callback_inflight": False,
        "callback_pending": False,
        "callback_pending_status": "",
        "wecom_started_notifying": False,
        "wecom_done_notifying": False,
        "wecom_failed_notifying": False,
    }
    job.update(extra)
    return job


def _stored(path, job_id: str):
    con = sqlite3.connect(str(path))
    try:
        row = con.execute("SELECT data FROM jobs WHERE id = ?", (job_id,)).fetchone()
    finally:
        con.close()
    return json.loads(row[0]) if row else None


def test_add_job_persists_and_reloads(store):
    app.add_job(_job("persist-01", status="done", title="持久化标题"))
    assert store.exists()
    assert stat.S_IMODE(store.stat().st_mode) == 0o600

    with app.jobs_lock:
        app.jobs.clear()
    assert app.load_persisted_jobs() == 1
    with app.jobs_lock:
        loaded = app.jobs[0]
    assert loaded["id"] == "persist-01"
    assert loaded["status"] == "done"
    assert loaded["title"] == "持久化标题"
    # 重试依赖的原始请求必须保留在持久化数据里
    assert loaded["request_payload"]["url"] == "https://example.com/persist-01"
    # 恢复后的 /api/jobs/history 也能正常分页看到
    hist = app.list_jobs_history("all", 0, 50)
    assert hist["total"] == 1 and hist["jobs"][0]["id"] == "persist-01"


def test_progress_throttled_but_terminal_and_flush_persist(store, monkeypatch):
    monkeypatch.setattr(app, "JOBS_PERSIST_MIN_INTERVAL", 3600.0)
    app.add_job(_job("thr-01", status="queued", created_at="2026-12-26T00:00:00Z"))
    # 状态变化立即落盘
    app.update_job("thr-01", status="downloading", progress=8, status_text="开始下载")
    assert _stored(store, "thr-01")["status"] == "downloading"
    assert _stored(store, "thr-01")["progress"] == 8
    # 相同状态下的纯进度更新落在节流窗口内：不写盘，但记脏
    app.update_job("thr-01", progress=30, status_text="已下载 30%")
    app.update_job("thr-01", progress=60, status_text="已下载 60%")
    assert _stored(store, "thr-01")["progress"] == 8
    assert "thr-01" in app._jobs_persist_dirty_ids
    # 退出时补写脏任务
    assert app.flush_persisted_jobs() == 1
    assert _stored(store, "thr-01")["progress"] == 60
    assert "thr-01" not in app._jobs_persist_dirty_ids
    # 终态即使在节流窗口内也强制落盘
    app.update_job("thr-01", status="done", progress=100, status_text="下载完成", finished_at="2026-12-26T00:05:00Z")
    row = _stored(store, "thr-01")
    assert row["status"] == "done" and row["progress"] == 100


def test_load_marks_interrupted_active_jobs_failed(store):
    app.add_job(_job("run-01", status="downloading", progress=42, callback_inflight=True,
                     callback_pending=True, callback_pending_status="downloading"))
    app.add_job(_job("q-01", status="queued", progress=0))
    app.add_job(_job("wait-01", status="failed", retry_scheduled=True,
                     status_text="下载失败，将在 30s 后自动重试…"))
    with app.jobs_lock:
        app.jobs.clear()

    assert app.load_persisted_jobs() == 3
    with app.jobs_lock:
        by_id = {job["id"]: job for job in app.jobs}

    for jid in ("run-01", "q-01"):
        row = by_id[jid]
        assert row["status"] == "failed"
        assert "服务重启" in row["status_text"] and "重试" in row["status_text"]
        assert row["finished_at"]
        assert row["retry_scheduled"] is False
        assert row["cancel_requested"] is False
    assert by_id["run-01"]["callback_inflight"] is False
    assert by_id["run-01"]["callback_pending"] is False
    assert by_id["run-01"]["callback_pending_status"] == ""

    wait = by_id["wait-01"]
    assert wait["status"] == "failed"
    assert wait["retry_scheduled"] is False
    assert "自动重试已中断" in wait["status_text"]

    # 恢复后的修正状态本身也要写回，下一次重启不会重新当作 active
    with app.jobs_lock:
        app.jobs.clear()
    assert app.load_persisted_jobs() == 3
    with app.jobs_lock:
        again = {job["id"]: job for job in app.jobs}
    assert again["run-01"]["status"] == "failed"
    assert again["run-01"]["retry_scheduled"] is False


def test_remove_and_clear_history_delete_persisted_rows(store):
    app.add_job(_job("d-01", status="done"))
    app.add_job(_job("d-02", status="done"))
    app.add_job(_job("q-02", status="queued"))
    app.remove_job("d-01")
    assert _stored(store, "d-01") is None
    assert _stored(store, "d-02") is not None

    removed = app.clear_history_jobs()
    assert removed == 1
    assert _stored(store, "d-02") is None
    assert _stored(store, "q-02") is not None

    with app.jobs_lock:
        app.jobs.clear()
    assert app.load_persisted_jobs() == 1
    with app.jobs_lock:
        assert [j["id"] for j in app.jobs] == ["q-02"]


def test_trim_history_persists_deleted_rows(store):
    for i in range(4):
        app.add_job(_job(f"t-{i:02d}", status="done",
                         created_at=f"2026-12-26T00:00:0{i}Z"))
    with app.jobs_lock:
        app._trim_jobs_history(limit=2)
        remaining = sorted(j["id"] for j in app.jobs)
    assert remaining == ["t-02", "t-03"]
    assert _stored(store, "t-00") is None and _stored(store, "t-01") is None
    assert _stored(store, "t-02") is not None and _stored(store, "t-03") is not None


def test_corrupt_rows_are_skipped(store):
    app.add_job(_job("good-01", status="done"))
    con = sqlite3.connect(str(store))
    try:
        with con:
            con.execute("INSERT INTO jobs (id, data, created_at, updated_at) VALUES (?, ?, ?, ?)",
                        ("bad-json", "{not json", "", ""))
            con.execute("INSERT INTO jobs (id, data, created_at, updated_at) VALUES (?, ?, ?, ?)",
                        ("bad-empty", json.dumps({"status": "done"}), "", ""))
    finally:
        con.close()
    with app.jobs_lock:
        app.jobs.clear()
    assert app.load_persisted_jobs() == 1
    with app.jobs_lock:
        assert [j["id"] for j in app.jobs] == ["good-01"]


def test_disabled_when_mt_jobs_db_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("MT_JOBS_DB", "")
    app.add_job(_job("off-01", status="done"))
    app.update_job("off-01", progress=99)
    assert not (tmp_path / "jobs.db").exists()
    assert app.flush_persisted_jobs() == 0
    with app.jobs_lock:
        app.jobs.clear()
    assert app.load_persisted_jobs() == 0

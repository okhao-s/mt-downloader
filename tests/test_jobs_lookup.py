"""影匣联动：批量任务查询接口 /api/jobs/lookup + 回调携带重试关系。"""
import pytest
from fastapi.testclient import TestClient

import app


@pytest.fixture(autouse=True)
def _reset_jobs_state():
    with app.jobs_lock:
        app.jobs.clear()
    yield
    with app.jobs_lock:
        app.jobs.clear()


def _mk_job(job_id: str, status: str, *, deleted: bool = False, **extra) -> dict:
    job = {
        "id": job_id,
        "status": status,
        "progress": 100 if status == "done" else 0,
        "status_text": f"{status} 状态",
        "title": f"标题 {job_id}",
        "output": f"{job_id}.mp4",
        "source_url": f"https://example.com/{job_id}",
        "error": "",
        "retry_count": 0,
        "created_at": "2026-12-26T00:00:00Z",
        "updated_at": "2026-12-26T00:00:00Z",
        "started_at": None,
        "finished_at": "2026-12-26T00:01:00Z" if status == "done" else None,
        "retry_of": "",
        "retried_by": "",
        "deleted": deleted,
        # 敏感字段不应出现在 lookup 返回里
        "request_payload": {"url": "https://secret.example/x", "proxy": "http://127.0.0.1:7890"},
        "callback_url": "http://callback.example/hook",
        "callback_token": "secret-token",
        "proxy": "http://127.0.0.1:7890",
        "wecom_to_user": "user",
        "stream_url": "https://cdn.example/secret.m3u8",
    }
    job.update(extra)
    return job


def test_lookup_finds_old_job_beyond_recent_50_window():
    with app.jobs_lock:
        app.jobs.append(_mk_job("old-done", "done"))
        for i in range(80):
            app.jobs.append(_mk_job(f"new-{i:02d}", "done"))
    # /api/jobs 窗口确实看不到 old-done
    recent_ids = {j["id"] for j in app.list_recent_jobs(50)}
    assert "old-done" not in recent_ids

    resp = TestClient(app.app).post("/api/jobs/lookup", json={"ids": ["old-done", "ghost"]})
    assert resp.status_code == 200
    data = resp.json()
    assert [j["id"] for j in data["jobs"]] == ["old-done"]
    assert data["jobs"][0]["status"] == "done"
    assert data["jobs"][0]["title"] == "标题 old-done"
    assert data["missing"] == ["ghost"]


def test_lookup_dedupes_preserves_order_and_hides_deleted():
    with app.jobs_lock:
        app.jobs.append(_mk_job("a", "queued"))
        app.jobs.append(_mk_job("b", "retried", retried_by="c"))
        app.jobs.append(_mk_job("c", "queued", retry_of="b"))
        app.jobs.append(_mk_job("hidden", "done", deleted=True))

    data = TestClient(app.app).post(
        "/api/jobs/lookup", json={"ids": ["c", "a", "c", "hidden", " ", "b"]}
    ).json()
    assert [j["id"] for j in data["jobs"]] == ["c", "a", "b"]
    assert data["missing"] == ["hidden"]
    by_id = {j["id"]: j for j in data["jobs"]}
    assert by_id["b"]["retried_by"] == "c"
    assert by_id["c"]["retry_of"] == "b"


def test_lookup_only_returns_safe_fields():
    with app.jobs_lock:
        app.jobs.append(_mk_job("safe-1", "done"))
    data = TestClient(app.app).post("/api/jobs/lookup", json={"ids": ["safe-1"]}).json()
    job = data["jobs"][0]
    assert set(job.keys()) == set(app.LOOKUP_SAFE_FIELDS)
    for forbidden in (
        "request_payload", "callback_url", "callback_token", "proxy",
        "wecom_to_user", "stream_url",
    ):
        assert forbidden not in job


def test_lookup_rejects_too_many_ids():
    ids = [f"j{i}" for i in range(app.LOOKUP_MAX_IDS + 1)]
    resp = TestClient(app.app).post("/api/jobs/lookup", json={"ids": ids})
    assert resp.status_code == 400
    assert "最多查询" in resp.json()["detail"]


def test_lookup_empty_ids():
    resp = TestClient(app.app).post("/api/jobs/lookup", json={"ids": []})
    assert resp.status_code == 200
    assert resp.json() == {"jobs": [], "missing": []}


def test_callback_body_carries_retry_links(monkeypatch):
    seen = {}

    class Resp:
        status_code = 200

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update({"url": url, "json": json, "headers": headers})
        return Resp()

    monkeypatch.setattr(app.requests, "post", fake_post)
    snapshot = _mk_job("new-job", "queued", retry_of="old-job")
    app._post_job_callback("new-job", snapshot)
    assert seen["json"]["job_id"] == "new-job"
    assert seen["json"]["retry_of"] == "old-job"
    assert seen["json"]["retried_by"] == ""

    snapshot = _mk_job("old-job", "retried", retried_by="new-job")
    app._post_job_callback("old-job", snapshot)
    assert seen["json"]["status"] == "retried"
    assert seen["json"]["retried_by"] == "new-job"

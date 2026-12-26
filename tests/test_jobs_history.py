"""历史分页 / 汇总 单测（修复「下载记录只显示 50 条」）。

覆盖：
- 超过 50 条历史可按页拿全（130 条 done + 活跃）；
- offset/limit/total/has_more 正确；
- filter 过滤与计数正确；
- GET /api/jobs 默认仍只回 50 条非活跃、活跃全量（兼容外部调用）；
- /api/jobs/history 的 jobs 不含敏感/大字段；
- 非法 filter 返回 400 中文 detail；
- /api/jobs/summary 计数准确。
"""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import app


@pytest.fixture(autouse=True)
def _reset_jobs_state():
    with app.jobs_lock:
        app.jobs.clear()
        app._reserved_output_names.clear()
    yield
    with app.jobs_lock:
        app.jobs.clear()
        app._reserved_output_names.clear()


_BASE = datetime(2021, 1, 1, 0, 0, 0)


def _iso(offset_minutes: int) -> str:
    return (_BASE + timedelta(minutes=offset_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mk_job(job_id: str, status: str, offset_minutes: int, *, hidden: bool = False) -> dict:
    """构造一个带完整展示字段 + 敏感字段的任务，便于验证过滤与脱敏。"""
    created = _iso(offset_minutes)
    finished = _iso(offset_minutes + 1) if status not in app.ACTIVE_JOB_STATUSES else None
    return {
        "id": job_id,
        "status": status,
        "progress": 100 if status == "done" else 0,
        "status_text": f"{status} 状态",
        "output": f"{job_id}.mp4",
        "source_url": f"https://example.com/{job_id}",
        "error": "" if status != "failed" else "boom",
        "retry_count": 0,
        "created_at": created,
        "updated_at": finished or created,
        "started_at": created if status == "downloading" else None,
        "finished_at": finished,
        "deleted": hidden,
        "deleted_at": None,
        # 敏感/大字段：绝不能出现在 /api/jobs/history 的返回里
        "request_payload": {"url": f"https://example.com/{job_id}", "secret": "x" * 1024},
        "callback_url": "http://callback.example/hook",
        "callback_token": "tok-secret",
        "proxy": "http://127.0.0.1:7890",
        "wecom_to_user": "somebody",
        "stream_url": "https://cdn.example/secret.m3u8",
    }


def _seed_done(n: int, start_minute: int = 0) -> None:
    with app.jobs_lock:
        for i in range(n):
            app.jobs.append(_mk_job(f"done{i:03d}", "done", start_minute + i))


# ── 1) 分页：130 条 done + 活跃，可按页拿全 ─────────────────────────
def test_history_pagination_returns_all_pages():
    _seed_done(130, 0)
    with app.jobs_lock:
        app.jobs.append(_mk_job("queued1", "queued", 1000))
        app.jobs.append(_mk_job("downloading1", "downloading", 1001))

    page1 = app.list_jobs_history(filter="all", offset=0, limit=50)
    assert page1["total"] == 132
    assert len(page1["jobs"]) == 50
    assert page1["has_more"] is True

    page2 = app.list_jobs_history(filter="all", offset=50, limit=50)
    assert len(page2["jobs"]) == 50
    assert page2["has_more"] is True

    page3 = app.list_jobs_history(filter="all", offset=100, limit=50)
    assert len(page3["jobs"]) == 32
    assert page3["has_more"] is False

    all_ids = [j["id"] for page in (page1, page2, page3) for j in page["jobs"]]
    assert len(all_ids) == 132
    assert len(set(all_ids)) == 132  # 无重复、无遗漏


# ── 2) 排序：最近更新在前，活跃任务排最前 ──────────────────────────
def test_history_sorted_recent_first():
    _seed_done(5, 0)
    with app.jobs_lock:
        app.jobs.append(_mk_job("queued1", "queued", 1000))
        app.jobs.append(_mk_job("downloading1", "downloading", 1001))

    result = app.list_jobs_history(filter="all", offset=0, limit=200)
    ids = [j["id"] for j in result["jobs"]]
    # 活跃任务 updated_at 最新 → 排最前；done 里 done004 最新
    assert ids[:2] == ["downloading1", "queued1"]
    assert ids[2] == "done004"


# ── 3) filter 过滤与计数 ─────────────────────────────────────────
def test_history_filter_and_counts():
    _seed_done(3, 0)
    with app.jobs_lock:
        app.jobs.append(_mk_job("q1", "queued", 100))
        app.jobs.append(_mk_job("d1", "downloading", 101))
        app.jobs.append(_mk_job("f1", "failed", 102))
        app.jobs.append(_mk_job("c1", "cancelled", 103))
        app.jobs.append(_mk_job("r1", "retried", 104))

    result = app.list_jobs_history(filter="done", offset=0, limit=50)
    assert result["total"] == 3
    assert all(j["status"] == "done" for j in result["jobs"])

    result = app.list_jobs_history(filter="active", offset=0, limit=50)
    assert result["total"] == 2
    assert {j["status"] for j in result["jobs"]} == {"queued", "downloading"}

    result = app.list_jobs_history(filter="failed", offset=0, limit=50)
    assert result["total"] == 1
    assert result["jobs"][0]["id"] == "f1"

    # counts 是全量统计，与 filter 无关
    counts = result["counts"]
    assert counts["all"] == 8
    assert counts["active"] == 2
    assert counts["downloading"] == 1
    assert counts["queued"] == 1
    assert counts["done"] == 3
    assert counts["failed"] == 1
    assert counts["cancelled"] == 1
    assert counts["retried"] == 1


# ── 4) 隐藏（deleted）任务不出现在历史里 ──────────────────────────
def test_history_excludes_hidden_jobs():
    with app.jobs_lock:
        app.jobs.append(_mk_job("visible", "done", 0))
        app.jobs.append(_mk_job("hidden", "done", 1, hidden=True))
    result = app.list_jobs_history(filter="all", offset=0, limit=50)
    assert result["total"] == 1
    assert [j["id"] for j in result["jobs"]] == ["visible"]
    assert result["counts"]["all"] == 1


# ── 5) 敏感字段脱敏 ──────────────────────────────────────────────
def test_history_jobs_contain_only_safe_fields():
    _seed_done(2, 0)
    result = app.list_jobs_history(filter="all", offset=0, limit=50)
    for job in result["jobs"]:
        assert set(job.keys()) == set(app.HISTORY_SAFE_FIELDS)
        for forbidden in ("request_payload", "callback_url", "callback_token", "proxy", "wecom_to_user", "stream_url", "image_urls", "saved_files"):
            assert forbidden not in job


# ── 6) GET /api/jobs 默认行为不变（兼容外部调用）───────────────────
def test_list_jobs_default_still_50_inactive_plus_all_active():
    _seed_done(130, 0)
    with app.jobs_lock:
        app.jobs.append(_mk_job("active-a", "queued", 5000))
        app.jobs.append(_mk_job("active-b", "downloading", 5001))

    result = app.list_recent_jobs(50)
    inactive = [j for j in result if j["status"] not in app.ACTIVE_JOB_STATUSES]
    active = [j for j in result if j["status"] in app.ACTIVE_JOB_STATUSES]
    assert len(inactive) == 50
    assert {j["id"] for j in active} == {"active-a", "active-b"}
    assert isinstance(result, list)


# ── 7) 非法 filter → 400 中文 detail（HTTP 层 + 注册顺序）─────────────
def test_history_bad_filter_returns_400_chinese():
    client = TestClient(app.app)
    resp = client.get("/api/jobs/history", params={"filter": "bogus"})
    assert resp.status_code == 400
    assert "未知" in resp.json()["detail"]


def test_history_and_summary_routes_registered_before_job_id():
    client = TestClient(app.app)
    # 若被 /api/jobs/{job_id} 抢注，"history"/"summary" 会返回 404「任务不存在」
    resp = client.get("/api/jobs/history")
    assert resp.status_code == 200
    assert set(resp.json().keys()) == {"jobs", "total", "offset", "limit", "has_more", "counts"}

    resp = client.get("/api/jobs/summary")
    assert resp.status_code == 200
    assert "counts" in resp.json()


# ── 8) summary 计数准确（历史 > 50 时不受截断影响）──────────────────
def test_summary_counts_accurate_over_50_history():
    _seed_done(130, 0)
    with app.jobs_lock:
        app.jobs.append(_mk_job("q1", "queued", 900))
        app.jobs.append(_mk_job("d1", "downloading", 901))
        app.jobs.append(_mk_job("f1", "failed", 902))
        app.jobs.append(_mk_job("c1", "cancelled", 903))
        app.jobs.append(_mk_job("r1", "retried", 904))
        app.jobs.append(_mk_job("hidden1", "done", 905, hidden=True))

    counts = app.get_jobs_summary()["counts"]
    assert counts == {
        "all": 135,
        "active": 2,
        "downloading": 1,
        "queued": 1,
        "failed": 1,
        "done": 130,
        "cancelled": 1,
        "retried": 1,
    }


# ── 9) offset/limit 边界 ────────────────────────────────────────
def test_history_limit_clamped_and_offset_negative_clamped():
    _seed_done(10, 0)
    result = app.list_jobs_history(filter="all", offset=-5, limit=1000)
    assert result["offset"] == 0
    assert result["limit"] == 200  # 上限 200
    assert result["total"] == 10

    result = app.list_jobs_history(filter="all", offset=0, limit=0)
    assert result["limit"] == 1  # 下限 1
    assert len(result["jobs"]) == 1

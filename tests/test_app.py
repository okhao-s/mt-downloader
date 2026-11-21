"""app.py 单测：/api/jobs 截断（bug#1）、文件名分配竞态（bug#5）。"""
import tempfile
from pathlib import Path

import pytest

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


def _mk_job(job_id: str, status: str, created_at: str, output: str | None = None,
            download_dir: str | None = None) -> dict:
    return {
        "id": job_id,
        "status": status,
        "created_at": created_at,
        "output": output or f"{job_id}.mp4",
        "download_dir": download_dir or str(app.DOWNLOAD_DIR),
        "deleted": False,
    }


# ── bug#1：/api/jobs 活跃任务全量返回 ─────────────────────────────
def test_list_recent_jobs_returns_all_active():
    with app.jobs_lock:
        # 3 个活跃任务（最老，放在列表最前）+ 60 个非活跃任务
        app.jobs.append(_mk_job("active1", "queued", "2020-01-01T00:00:00Z"))
        app.jobs.append(_mk_job("active2", "downloading", "2020-01-02T00:00:00Z"))
        app.jobs.append(_mk_job("active3", "queued", "2020-01-03T00:00:00Z"))
        for i in range(60):
            app.jobs.append(_mk_job(f"done{i}", "done", f"2021-01-01T00:{i:02d}:00Z"))

    result = app.list_recent_jobs(50)
    ids = {j["id"] for j in result}

    # 3 个活跃任务即使最老也全量返回（旧实现只回最近 50 条会漏掉它们）
    assert {"active1", "active2", "active3"} <= ids
    # 非活跃只回最近 50 条
    inactive_returned = [j for j in result if j["status"] not in app.ACTIVE_JOB_STATUSES]
    assert len(inactive_returned) == 50
    # 响应仍是 list
    assert isinstance(result, list)


def test_list_recent_jobs_keeps_newest_first_order():
    with app.jobs_lock:
        app.jobs.append(_mk_job("a", "done", "2021-01-01T00:00:00Z"))
        app.jobs.append(_mk_job("b", "done", "2021-01-02T00:00:00Z"))
        app.jobs.append(_mk_job("c", "downloading", "2021-01-03T00:00:00Z"))

    result = app.list_recent_jobs(50)
    assert [j["id"] for j in result] == ["c", "b", "a"]


# ── bug#5：文件名分配竞态 ─────────────────────────────────────────
def test_allocate_output_name_reserves_against_race():
    d = Path(tempfile.mkdtemp())
    key = str(d.resolve())

    name1 = app.allocate_output_name("video.mp4", download_dir=d, reserve=True)
    assert (key, name1) in app._reserved_output_names

    # 尚未 add_job 时再次分配同标题 → 应得到不同名字（旧实现会拿到同名互相覆盖）
    name2 = app.allocate_output_name("video.mp4", download_dir=d, reserve=True)
    assert name2 != name1
    assert " (1)" in name2

    # add_job 后释放占位
    app.add_job({"id": "1", "output": name1, "download_dir": str(d)})
    assert (key, name1) not in app._reserved_output_names


def test_release_output_name():
    d = Path(tempfile.mkdtemp())
    name = app.allocate_output_name("video.mp4", download_dir=d, reserve=True)
    assert (str(d.resolve()), name) in app._reserved_output_names

    app.release_output_name(name, d)
    assert (str(d.resolve()), name) not in app._reserved_output_names


def test_reservation_scoped_to_directory():
    d1 = Path(tempfile.mkdtemp())
    d2 = Path(tempfile.mkdtemp())
    # 不同目录的同名分配互不影响
    n1 = app.allocate_output_name("video.mp4", download_dir=d1, reserve=True)
    n2 = app.allocate_output_name("video.mp4", download_dir=d2, reserve=True)
    assert n1 == n2 == "video.mp4"


def test_download_images_runs_in_parallel_and_keeps_order(tmp_path, monkeypatch):
    """套图必须并发下载：一张 400KB 的图单线程要 4 秒，51 张串行就是 3 分半。"""
    import time as _t

    def fake_direct(url, path, **kw):
        _t.sleep(0.2)
        path.write_bytes(b"x")

    monkeypatch.setattr(app, "direct_download", fake_direct)
    monkeypatch.setattr(app, "build_image_output_name",
                        lambda base, idx, total, url: f"{base}-{idx:02d}.jpg")

    urls = [f"https://tu.example/{i}.jpg" for i in range(12)]
    start = _t.time()
    names = app.download_images(urls, tmp_path, "套图", max_workers=4)
    cost = _t.time() - start

    assert len(names) == 12
    assert names == [f"套图-{i:02d}.jpg" for i in range(12)], "文件名顺序必须和原图序一致"
    assert cost < 12 * 0.2 * 0.6, f"没有真正并发：耗时 {cost:.2f}s"
    assert len(list(tmp_path.iterdir())) == 12

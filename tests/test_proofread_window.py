"""校对/比对期间领词的并发回归测试。

复现并锁定以下业务约定（见任务描述）：

* 新稿的漫长比对不得阻塞两台提词器，比对未结束时即可从**现役稿**领词并落库进度；
* 新稿生效前会按最新进度复核，因此"校对中刚领的行"也受保护：
  - 与新稿相符 -> 换稿通过、version+1；
  - 与新稿不符 -> 报首处不符行号，现役稿、version、两台进度（含校对期间推进）全保留；
* 两台交错/接连领词不影响上述结论；
* 状态仍全部落在 SQLite，重启后沿用。

测试通过包装 ``app.main.compare_taken_lines`` 制造一个确定的"比对进行中"栅栏，
不依赖睡眠时间或机器速度。
"""

from __future__ import annotations

import importlib
import os
import tempfile
import threading

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = os.path.join(tmpdir, "prompter.db")
    monkeypatch.setenv("PROMPTER_DB", db_path)

    import app.main as main

    importlib.reload(main)
    main.init_db()
    with TestClient(main.app) as c:
        c.db_path = db_path  # type: ignore[attr-defined]
        c.main = main  # type: ignore[attr-defined]
        yield c


def script(texts):
    return {"lines": [{"line_no": i, "text": t} for i, t in enumerate(texts, start=1)]}


def fetch(client, pid, last):
    return client.post(f"/api/prompters/{pid}/lines", json={"last_line_no": last})


class CompareGate:
    """包装比对函数：阶段一进入后阻塞，直到测试放行，从而得到确定的比对时间窗。"""

    def __init__(self, main, monkeypatch):
        self.main = main
        self.entered = threading.Event()
        self.release = threading.Event()
        self._orig = main.compare_taken_lines

        def gated(new_lines, active_lines, upto, start=1):
            # 只在阶段一（从头开始的全量比对）设卡。
            if start == 1 and not self.entered.is_set():
                self.entered.set()
                assert self.release.wait(10), "等待放行比对超时"
            return self._orig(new_lines, active_lines, upto, start)

        monkeypatch.setattr(main, "compare_taken_lines", gated)

    def wait_entered(self):
        assert self.entered.wait(5), "比对未在 5s 内开始"

    def open(self):
        self.release.set()


def submit_in_thread(client, draft):
    result: dict = {}

    def run():
        r = client.post("/api/script", json=draft)
        result["status_code"] = r.status_code
        result["json"] = r.json()

    t = threading.Thread(target=run)
    t.start()
    return t, result


def test_fetch_during_comparison_accepts_compatible_new_script(client, monkeypatch):
    main = client.main  # type: ignore[attr-defined]
    client.post("/api/script", json=script(["L1", "L2", "L3", "L4"]))
    fetch(client, 1, 0)  # p1 -> 1，故 base_max=1

    gate = CompareGate(main, monkeypatch)
    t, result = submit_in_thread(client, script(["L1", "L2", "L3", "L4", "L5"]))
    gate.wait_entered()

    # ---- 比对尚未结束：两台仍可从现役稿领词，且立即返回不被比对拖住 ----
    r = fetch(client, 2, 0)
    assert r.status_code == 200
    assert r.json()["line"] == {"line_no": 1, "text": "L1"}

    r = fetch(client, 1, 1)
    assert r.json()["line"] == {"line_no": 2, "text": "L2"}
    r = fetch(client, 1, 2)
    assert r.json()["line"] == {"line_no": 3, "text": "L3"}
    r = fetch(client, 2, 1)
    assert r.json()["line"] == {"line_no": 2, "text": "L2"}

    progress = {
        p["prompter_id"]: p["last_line_no"] for p in client.get("/api/progress").json()
    }
    assert progress == {1: 3, 2: 2}

    # ---- 放行比对：校对期间刚领的 2、3 行也与新稿相符 -> 换稿通过 ----
    gate.open()
    t.join(10)
    assert not t.is_alive()
    assert result["status_code"] == 200
    assert result["json"]["version"] == 2

    # 换稿后按行号延续。
    assert fetch(client, 1, 3).json()["line"] == {"line_no": 4, "text": "L4"}
    assert fetch(client, 2, 2).json()["line"] == {"line_no": 3, "text": "L3"}


def test_fetch_during_comparison_then_reject_keeps_everything(client, monkeypatch):
    main = client.main  # type: ignore[attr-defined]
    client.post("/api/script", json=script(["L1", "L2", "L3", "L4"]))
    fetch(client, 1, 0)  # p1 -> 1

    gate = CompareGate(main, monkeypatch)
    # 新稿篡改第 2 行（接下来校对期间会被 p1 领到）。
    t, result = submit_in_thread(
        client, script(["L1", "L2-CHANGED", "L3", "L4", "L5"])
    )
    gate.wait_entered()

    # 比对尚未结束：现役稿与 version 原封不动。
    assert client.get("/api/script").json() == {"total_lines": 4, "version": 1}

    # 校对期间两台接连把第 2 行领走（拿到的必须是现役稿原文 L2）。
    r1 = fetch(client, 1, 1)
    assert r1.json()["line"] == {"line_no": 2, "text": "L2"}
    r2 = fetch(client, 2, 0)
    assert r2.json()["line"] == {"line_no": 1, "text": "L1"}
    r2 = fetch(client, 2, 1)
    assert r2.json()["line"] == {"line_no": 2, "text": "L2"}

    gate.open()
    t.join(10)
    assert not t.is_alive()

    # ---- 首处不符报行号 2，整份退回 ----
    assert result["status_code"] == 409
    detail = result["json"]["detail"]
    assert detail["reason"] == "line_mismatch"
    assert detail["line_no"] == 2
    assert detail["existing_text"] == "L2"
    assert detail["submitted_text"] == "L2-CHANGED"

    # 现役稿与版号保留。
    info = client.get("/api/script").json()
    assert info == {"total_lines": 4, "version": 1}

    # 两台在校对期间推进的进度保留：p1=2、p2=2。
    progress = {
        p["prompter_id"]: p["last_line_no"] for p in client.get("/api/progress").json()
    }
    assert progress == {1: 2, 2: 2}

    # 现役稿继续供词：第 3 行仍是原文。
    nxt = fetch(client, 1, 2)
    assert nxt.json()["line"] == {"line_no": 3, "text": "L3"}


def test_first_mismatch_line_is_reported_for_window_claims(client, monkeypatch):
    """base_max=0 时在比对窗口内连领 1..3；新稿第 2 行不符，必须报行号 2。"""
    main = client.main  # type: ignore[attr-defined]
    client.post("/api/script", json=script(["A1", "A2", "A3", "A4"]))

    gate = CompareGate(main, monkeypatch)
    t, result = submit_in_thread(
        client, script(["A1", "A2-TAMPER", "A3", "A4", "A5"])
    )
    gate.wait_entered()

    for last in range(3):  # p1: 0->1->2->3
        r = fetch(client, 1, last)
        assert r.status_code == 200

    gate.open()
    t.join(10)

    assert result["status_code"] == 409
    assert result["json"]["detail"]["line_no"] == 2
    info = client.get("/api/script").json()
    assert info == {"total_lines": 4, "version": 1}
    assert client.get("/api/prompters/1/progress").json()["last_line_no"] == 3


def test_window_progress_survives_restart(client, monkeypatch):
    main = client.main  # type: ignore[attr-defined]
    db_path = client.db_path  # type: ignore[attr-defined]
    client.post("/api/script", json=script(["R1", "R2", "R3"]))

    gate = CompareGate(main, monkeypatch)
    t, result = submit_in_thread(client, script(["R1", "R2", "R3", "R4"]))
    gate.wait_entered()
    fetch(client, 1, 0)
    fetch(client, 2, 0)
    fetch(client, 1, 1)  # p1=2, p2=1
    gate.open()
    t.join(10)
    assert result["status_code"] == 200

    del client
    importlib.reload(main)
    assert main.DB_PATH == db_path
    main.init_db()
    with TestClient(main.app) as restarted:
        assert restarted.get("/api/script").json()["version"] == 2
        progress = {
            p["prompter_id"]: p["last_line_no"]
            for p in restarted.get("/api/progress").json()
        }
        assert progress == {1: 2, 2: 1}
        r = restarted.post("/api/prompters/1/lines", json={"last_line_no": 2})
        assert r.json()["line"] == {"line_no": 3, "text": "R3"}

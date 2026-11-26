#!/usr/bin/env python3
"""真实 HTTP 并发自测：校对/比对时间窗内两台提词器领词，随后换稿通过/退回。

用法：
    # 终端 1：用测试专用延迟启动服务，稳定撑开"比对尚未结束"的 2 秒窗口
    PROMPTER_COMPARE_DELAY_SECONDS=2 \
        PROMPTER_DB=/tmp/prompter-window.db \
        uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1

    # 终端 2：
    python3 scripts/proofread_window_check.py http://127.0.0.1:8000

仅用标准库；退出码 0 表示全部检查通过。
"""
import json
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
fails: list[str] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    print(("PASS" if ok else "FAIL"), "-", name, extra)
    if not ok:
        fails.append(name)


def call(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


for _ in range(30):
    try:
        if call("GET", "/health")[0] == 200:
            break
    except Exception:
        time.sleep(0.5)
else:
    print("server not healthy:", BASE)
    sys.exit(2)


def script(texts):
    return {"lines": [{"line_no": i, "text": t} for i, t in enumerate(texts, 1)]}


# ---------- 准备：6 行稿，1 号机先领第 1 行（base_max=1） ----------
s, b = call("POST", "/api/script", script([f"W{i}" for i in range(1, 7)]))
check("提交 6 行稿 -> version=1", (s, b.get("version")) == (200, 1), str(b))
s, b = call("POST", "/api/prompters/1/lines", {"last_line_no": 0})
check("1 号机领到 W1", b.get("line") == {"line_no": 1, "text": "W1"}, str(b)[:200])

# ---------- 情形一：校对期间领词，新稿兼容 -> 换稿通过 ----------
res: dict = {}


def submit(draft):
    res["s"], res["b"] = call("POST", "/api/script", draft)


t = threading.Thread(target=submit, args=(script([f"W{i}" for i in range(1, 8)]),))
t.start()
time.sleep(0.5)  # 等导演请求进入比对延迟窗（默认 2s）

t0 = time.perf_counter()
s, b = call("POST", "/api/prompters/2/lines", {"last_line_no": 0})
dt = time.perf_counter() - t0
check("通过：2 号机校对期间快速领到词(<1.5s)", dt < 1.5, f"{dt*1000:.0f}ms")
check("通过：2 号机领到现役稿 W1", b.get("line") == {"line_no": 1, "text": "W1"})

t0 = time.perf_counter()
s, b = call("POST", "/api/prompters/1/lines", {"last_line_no": 1})
dt = time.perf_counter() - t0
check("通过：1 号机校对期间快速领到词(<1.5s)", dt < 1.5, f"{dt*1000:.0f}ms")
check("通过：1 号机领到现役稿 W2", b.get("line") == {"line_no": 2, "text": "W2"})

s, b = call("POST", "/api/prompters/2/lines", {"last_line_no": 1})
check("通过：2 号机再领到 W2", b.get("line") == {"line_no": 2, "text": "W2"})

t.join(15)
check("通过：换稿 200 且 version=2",
      res.get("s") == 200 and res["b"].get("version") == 2, str(res))

pmap = {p["prompter_id"]: p["last_line_no"] for p in call("GET", "/api/progress")[1]}
check("通过：两台进度 p1=2 p2=2", pmap == {1: 2, 2: 2}, str(pmap))

# ---------- 情形二：校对期间领了被改的行 -> 报首处行号并退回 ----------
draft = script(["W1", "W2", "W3-被改", "W4", "W5", "W6", "W7"])
t = threading.Thread(target=submit, args=(draft,))
t.start()
time.sleep(0.5)

t0 = time.perf_counter()
s, b1 = call("POST", "/api/prompters/1/lines", {"last_line_no": 2})
dt1 = time.perf_counter() - t0
check("退回：1 号机校对期间领词不被阻塞", dt1 < 1.5, f"{dt1*1000:.0f}ms")
check("退回：1 号机领到现役稿原文 W3",
      b1.get("line") == {"line_no": 3, "text": "W3"}, str(b1)[:200])

t0 = time.perf_counter()
s, b2 = call("POST", "/api/prompters/2/lines", {"last_line_no": 2})
dt2 = time.perf_counter() - t0
check("退回：2 号机校对期间领词不被阻塞", dt2 < 1.5, f"{dt2*1000:.0f}ms")
check("退回：2 号机也领到原文 W3",
      b2.get("line") == {"line_no": 3, "text": "W3"}, str(b2)[:200])

t.join(15)
check("退回：HTTP 409", res.get("s") == 409, str(res.get("s")))
d = res["b"].get("detail", {})
check("退回：首处不符行号 line_no=3", d.get("line_no") == 3, str(d))
check("退回：reason=line_mismatch", d.get("reason") == "line_mismatch", str(d))
check("退回：保留原文/新文对照",
      d.get("existing_text") == "W3" and d.get("submitted_text") == "W3-被改", str(d))

check("退回：现役稿仍是 7 行 version=2",
      call("GET", "/api/script")[1] == {"total_lines": 7, "version": 2})

pmap = {p["prompter_id"]: p["last_line_no"] for p in call("GET", "/api/progress")[1]}
check("退回：两台校对中推进的进度保留 p1=3 p2=3", pmap == {1: 3, 2: 3}, str(pmap))

s, b = call("POST", "/api/prompters/1/lines", {"last_line_no": 3})
check("退回：现役稿继续供 W4",
      b.get("line") == {"line_no": 4, "text": "W4"} and b.get("last_line_no") == 4,
      str(b)[:200])

print()
if fails:
    print(f"结果: FAIL={len(fails)} -> {fails}")
    sys.exit(1)
print("结果: 全部检查通过")

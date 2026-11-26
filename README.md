# 演出提词器服务（FastAPI + SQLite）

演出中途，导演可以随时提交一份**完整提词稿**；两台提词器各自凭"上次领到的行号"
顺序取下一行。已领成功的请求重发幂等返回原行，跳号请求拒绝；到稿尾先报"暂无"，
续稿后可用原请求继续领词。所有状态落在 SQLite，重启后沿用当前稿件与各台进度。

> **并发修复**：导演的长稿在"比对/校对"期间，两台提词器**不必再等待比对结束**，
> 可直接从**现役稿**领词并落库进度。新稿生效前会按两台**最新进度**再复核一次，
> 因此"校对中刚领的行"同样受保护：与现役稿行号、原文不符就报首处行号并整份退回，
> 现役稿、`version` 与两台已推进的进度（含校对期间推进的部分）全部保留。
> 详见下文 **“本次修复内容（校对期间可领词、不阻塞）”**。

## 目录结构

```
.
├── app/
│   ├── __init__.py
│   └── main.py                       # FastAPI 应用、SQLite 持久化、全部业务规则
├── tests/
│   ├── test_api.py                   # 14 个 pytest 用例（TestClient，含重启模拟）
│   └── test_proofread_window.py      # 4 个并发回归：比对时间窗内领词 + 通过/退回 + 重启
├── scripts/
│   ├── e2e.sh                        # 对运行中服务的端到端 HTTP 自测（23 项检查）
│   └── proofread_window_check.py     # 真实 HTTP"校对期间领词→换稿通过/退回"自测
├── conftest.py                       # 让 `import app` 在任意 pytest 调用方式下可用
├── pytest.ini                        # 固定 testpaths=tests，跳过 .pyhome 等目录
├── Dockerfile
├── .dockerignore
├── docker-compose.yml     # 单服务 + 命名卷 prompter-data 持久化 /data/prompter.db
├── requirements.txt
└── README.md
```

## 快速开始（Docker Compose）

```bash
docker compose up -d --build
# 打开交互文档（可直接在页面上试领词、换稿）
open http://localhost:8000/docs      # Linux: xdg-open http://localhost:8000/docs
curl http://localhost:8000/health    # {"status":"ok"}
```

数据库存放在命名卷 `prompter-data`（容器内 `/data/prompter.db`），
`docker compose down` 后数据仍在；要彻底清空：`docker compose down -v`。

### 不用 Docker 的本地运行方式

```bash
pip install -r requirements.txt
export PROMPTER_DB=./prompter.db          # 默认为 /data/prompter.db
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

> 注意：必须单 worker 运行。进程内 `threading.RLock` 与 SQLite 写事务配合，
> 保证领词/换稿的"读-改-写"原子性；多 worker 进程各持一把锁会破坏该保证。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/api/script` | 当前稿件行数与版本号 |
| POST | `/api/script` | 提交完整提词稿（首稿 / 校对新稿 / 稿尾续写同一接口） |
| POST | `/api/prompters/{1\|2}/lines` | 领词（body 带 `last_line_no`，开场传 0） |
| GET | `/api/prompters/{1\|2}/progress` | 查单台进度 |
| GET | `/api/progress` | 查两台进度 |

### 领词语义（核心规则）

设某台服务端进度为 `current`（已领到的最大行号，开场为 0），请求带 `last_line_no`：

| 条件 | 行为 |
| --- | --- |
| `last_line_no > current` | **409 跳号拒绝**（`reason=gap`），进度不变 |
| `last_line_no < current` | **重发已成功的请求**：幂等返回当前已领到的原行，不推进 |
| `last_line_no == current` 且下一行存在 | 领下一行，进度 +1，返回 `status=ok` |
| `last_line_no == current` 且已到稿尾 | 返回 `status=no_line`，**不推进**；续稿后同一请求即可领到新行 |

领词响应示例：

```json
{ "status": "ok", "prompter_id": 1, "last_line_no": 2,
  "line": { "line_no": 2, "text": "第二句" } }
```

稿尾响应：`{"status":"no_line","prompter_id":1,"last_line_no":2,"line":null}`

### 换稿/续稿规则

`POST /api/script` 的 body 是整份稿件，行号必须从 1 起连续、无重复无缺号。
服务端先做结构校验，再把新稿与**两台提词器已领行**（取两台进度最大值）逐行比对：

* 任一台领过的行，新稿中必须存在且**行号、文字完全一致**；
* 首处不符即返回 **409**，`detail.line_no` 指出第一个不符的行号，整份新稿退回，
  现役稿继续供词、`version` 与各台进度不变；
* 全部通过后在一个 SQLite 事务内原子替换稿件并递增 `version`。

### 比对期间的并发语义（本次修复重点）

旧实现把"逐行比对 + 换稿"整体放在进程内全局 `_state_lock` 临界区里，且比对是
**每行一次 `SELECT`**。导演提交长稿（或已领行数很多）时，两台提词器的领词请求会
全程阻塞到比对+换稿结束；更微妙的是，等待锁的领词在换稿提交后才读到**新稿**，
可能领到未纳入比对的边界行，不符合"校对中刚领的行仍按现役稿保护"的要求。

现在 `submit_script` 分两阶段（`app/main.py`）：

1. **阶段一（锁外）**：取两台最大进度 `base_max`，用一条区间查询载入现役稿
   `1..base_max` 行并完成重型比对。此阶段不持有 `_state_lock`，领词接口照常
   短临界区读现役稿、推进度并 `commit` 落库。
2. **阶段二（短临界区）**：进入 `_state_lock` 后重读两台最新进度 `current_max`，
   只补查 `base_max+1 .. current_max`（即比对窗口内"刚领的行"），确认新稿与
   现役稿原文一致；不符则按首处行号 409 退回。通过后在同一事务内
   `DELETE + INSERT` 原子换稿、递增 `version` 并提交。

另有 `_submit_lock` 把两位导演的提交/换稿串行化（不阻塞领词）。锁序只有
`_submit_lock → _state_lock` 单向，领词只取 `_state_lock`，无死锁环。

> 测试/演练旋钮：设置环境变量 `PROMPTER_COMPARE_DELAY_SECONDS=2` 可在阶段一
> 开始前固定等待 2 秒，稳定复现"比对尚未结束"的时间窗；生产不设置（默认 0）。

因此"续稿"= 提交一份前缀与现稿完全相同、尾部追加新行的完整稿件；
"校对改词"若触及任何一台已领的行（**包括比对期间刚刚领走的行**），必然被拒绝。

## 数据模型（SQLite）

```sql
CREATE TABLE script_lines ( line_no INTEGER PRIMARY KEY, text TEXT NOT NULL );
CREATE TABLE prompters    ( prompter_id INTEGER PRIMARY KEY, last_line_no INTEGER NOT NULL DEFAULT 0 );
CREATE TABLE meta         ( key TEXT PRIMARY KEY, value TEXT NOT NULL );  -- version
```

WAL 模式；每次请求独立连接、短事务。写操作（领词推进、换稿）由进程内
`RLock` 串行化，读操作不加锁。

## 在 /docs 上的试用流程

1. `POST /api/script` 提交 3 行稿件；
2. `POST /api/prompters/1/lines`，body `{"last_line_no": 0}` 领第 1 行；
   再发一次同样的请求，观察幂等返回同一行；
3. 把 `last_line_no` 改成 5 发送，观察 409 跳号拒绝；
4. 领到稿尾后观察 `status=no_line`，再 `POST /api/script` 提交追加行的完整稿，
   用原来的 `last_line_no` 再领一次，即可拿到续稿的新行；
5. 提交一份改动了已领行文字的稿件，观察 409 与 `detail.line_no`。
6. 想手测"校对期间领词"的并发时间窗，可用
   `PROMPTER_COMPARE_DELAY_SECONDS=2` 启动（见上），导演发稿后的 2 秒内仍可在
   `/docs` 连续给两台领词；或直接运行
   `python3 scripts/proofread_window_check.py`。

## 本次修复内容（校对期间可领词、不阻塞）

**问题复现**：旧实现把"逐行比对（每行一条 `SELECT`）+ 换稿"整体放在全局
`_state_lock` 内。用 4 万已领行的长稿实测，一次换稿耗时约 1.5s，期间并发领词
请求被阻塞约 **1395ms**（基本等于整个比对+换稿时长）；且等待锁的领词会在换稿
提交后读到新稿，边界行可能绕过"已领行保护"。

**改动**（仅 `app/main.py` 业务代码 + 新增测试/脚本，API 路径与响应结构不变）：

1. 比对拆两阶段：重型 `1..base_max` 比对移到 `_state_lock` **之外**，并把逐行
   `SELECT` 合并为一条区间查询（`_load_active_lines`），比对逻辑抽成纯函数
   `compare_taken_lines`（首处不符返回与旧版同构的 `detail`）。
2. 生效前在短 `_state_lock` 临界区内按最新进度复核 `base_max+1..current_max`，
   保护"校对中刚领的行"；不符即 409，现役稿/`version`/两台进度均不动。
3. 新增 `_submit_lock` 串行化导演提交；领词临界区仍是短的读-改-写 + commit，
   幂等、跳号、`no_line` 等既有语义与响应字段完全不变。
4. 新增 `PROMPTER_COMPARE_DELAY_SECONDS`（默认 0）测试旋钮、
   `tests/test_proofread_window.py`（4 个确定性并发回归）、
   `scripts/proofread_window_check.py`（真实 HTTP 自测）和 `.dockerignore`。

## 实测结果（2026-11-26 本次修复后实跑）

环境：Python 3.11.2 / FastAPI 0.165.0 / Uvicorn 0.54.0 / Pytest 9.2.0 /
httpx 0.28.1 / 系统 SQLite；依赖使用沙箱内 `/workspace/.pyhome` 预置包。

### 1. 单元/接口 + 并发回归：`pytest tests/` —— 18 passed（连跑 3 轮稳定）

原 `tests/test_api.py` **14 passed** 全部保持通过；新增
`tests/test_proofread_window.py` **4 passed**，用栅栏确定性地制造"比对进行中"：

* 比对未结束时两台领词立即返回现役稿原行、进度落库（p1=3/p2=2），兼容稿随后
  `version=2` 生效，行号正确延续；
* 比对期间刚领走被改的第 2 行 -> 放行后 409 且 `line_no=2`，现役稿 4 行
  `version=1` 不变，两台进度 p1=p2=2 保留，现役稿继续供第 3 行；
* `base_max=0` 窗口内连领 1..3 行、新稿第 2 行被改 -> 首处行号仍准确报 2；
* 窗口内推进的进度在"重启"（重建模块 + 同一 SQLite 文件）后沿用。

### 2. 真实 HTTP 端到端：`bash scripts/e2e.sh http://127.0.0.1:8011` —— PASS=23 FAIL=0

对真实 uvicorn 进程跑完整业务流（交错换稿、稿尾续写、结构校验等），无回归。

### 3. 真实 HTTP"校对期间领词→通过/退回"：`python3 scripts/proofread_window_check.py`

以 `PROMPTER_COMPARE_DELAY_SECONDS=2` 启动 uvicorn 撑开 2 秒比对窗，脚本
**20 项检查全部 PASS**：窗口内两台多次领词耗时 **5–7ms**（远小于 2s）且拿到的
都是现役稿原文；兼容稿 `version=2` 通过；篡改第 3 行的稿子返回 409
`line_no=3 / line_mismatch`，现役稿仍 7 行 `version=2`，两台窗口内推进的
p1=p2=3 完整保留，随后仍能从现役稿领到 W4。

### 4. 阻塞修复前后对比（4 万行长稿，并发同一领词请求）

* 修复前（`git show HEAD:app/main.py` 同脚本实测）：submit ≈ **1514ms**，
  首个并发领词 ≈ **1395ms**（全程等全局锁）；
* 修复后：比对阶段不持锁，时间窗内领词采样 ≈ **6–7ms**；4 万行规模下有一个
  ~231ms 采样落在最后的 `DELETE+INSERT` 原子换稿临界区（正常演出稿数百行内
  该临界区为毫秒级）。另用 2 万行 + 栅栏实测，比对窗内领词 **8ms**（旧版 811ms）。

### 5. 交错压力与幂等并发

* 60 轮导演操作（兼容追加 / 篡改已领行 / 同稿重提）与两个领词线程并发，连跑
  3 次：无 5xx、无跳号/重复，每一条曾返回的 `(行号,原文)` 最终都与现役稿一致，
  终态两台均为 80 行进度；
* 20 线程栅栏同步、对同一台发相同 `last_line_no=0`：恰好推进一次，20 个响应
  全部 `(200, last=1, line_no=1)`，进度保持 1。

### 6. 真实进程重启

杀掉 uvicorn 后用同一命名/文件库重启：稿件 7 行、`version=2`（被退回的稿子
没有涨版号）与进度 p1=4、p2=3 均保留；p1 重发 `last=3` 幂等返回 W4，
`last=4` 续领 W5，p2 重发 `last=2` 幂等返回 W3、`last=3` 领到 W4。

### 7. `/docs`

按容器等价命令 `uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1`
实启，`GET /docs` 与 `/openapi.json` 均 200，5 个业务路径齐全，可直接在
Swagger 页面交稿、领词。

## 未完成事项 / 设计约束

1. **Docker Compose 未能在当前沙箱实跑**：环境内没有 `docker`/`podman` 二进制、
   没有 `/var/run/docker.sock`，进程 `CapEff=0` 且 `unshare -U` 返回
   `Operation not permitted`（无法起 rootless dockerd）。因此
   `docker compose up -d --build` 的真实构建/启动**尚未在本机验证**；已做的替代
   核对：PyYAML 解析 `docker-compose.yml` 通过且端口/命名卷/服务名正确，
   Dockerfile 的启动命令已用等价 uvicorn 命令实测通过，并新增 `.dockerignore`
   避免把 81MB `.pyhome` + 41MB `.git` 送入构建上下文。需在装有 Docker
   Engine + Compose 插件的主机上补跑 `docker compose up -d --build` 并开
   `http://localhost:8000/docs` 验收。
2. **单 worker 约束**：原子性依赖进程内锁，水平扩容需改为多进程方案
   （如 PostgreSQL 行锁 `SELECT ... FOR UPDATE`，或为每台提词器建唯一进度行做原子 UPDATE）。
3. **重发与重复请求在协议上同形**：服务端只能凭 `last_line_no` 与当前进度的关系判断，
   无法区分网络重试与客户端重复点击；两者都按幂等返回当前行处理。客户端要领下一行时，
   应使用上次响应中返回的 `last_line_no` 作为新请求参数。
4. **无鉴权**：按题意假设内网可信环境，导演接口与提词器接口均未加认证；
   上生产前需补 API Key / 网络隔离。
5. **换稿为全量替换**：不支持 diff 式补丁，导演每次须提交整份稿件（题意如此）。
6. 测试依赖（pytest/httpx）未写入 `requirements.txt`，运行时镜像只含生产依赖；
   本沙箱通过预置的 `.pyhome` 运行测试。
7. `PROMPTER_COMPARE_DELAY_SECONDS` 仅为并发自测旋钮，生产保持默认 0；
   4 万行极端长稿的最后原子换稿仍会短暂持锁（数百行的真实提词稿无感知）。

"""演出提词器服务 (FastAPI + SQLite)。

业务规则
--------
* 导演通过 POST /api/script 提交完整提词稿，行号从 1 起连续。
* 两台提词器 (id=1,2) 各自凭"上次领到的行号"调用 POST /api/prompters/{id}/lines
  领取下一行；开场时 last_line_no 传 0。
* 已成功领取的请求若重发 (last_line_no 小于该台当前进度)，幂等返回当前已领到的原行，
  不重复推进。
* 跳号请求 (last_line_no 大于该台当前进度) 一律 409 拒绝。
* 已到稿尾时返回 status=no_line（不推进进度）；导演续稿后，用原请求即可领到新行。
* 校对/比对新稿期间，两台提词器无需等待，仍可从**现役稿**领词并把进度落库；
  重型比对在状态锁之外完成。新稿生效前会在短事务内按两台**最新进度**复核一遍，
  因此"校对中刚领的行"也会按现役稿的行号与原文接受校验。
* 换稿只在全部已领行的"行号+文字"一致时原子生效，
  首处不符即返回该行号并退回整份新稿，现役稿、version 与各台进度（含校对期间
  刚推进的进度）原样保留。
* 全部状态保存在 SQLite，重启后沿用当前稿与各台进度。
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Iterator, Literal

from fastapi import Depends, FastAPI, HTTPException, Path
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

DB_PATH = os.environ.get("PROMPTER_DB", "/data/prompter.db")
PROMPTER_IDS = (1, 2)

# 校对比对开始前的额外等待（秒），仅用于并发/端到端测试中稳定复现
# "比对尚未结束、提词器正在领词"的时间窗；生产环境保持 0。
COMPARE_DELAY_SECONDS = float(os.environ.get("PROMPTER_COMPARE_DELAY_SECONDS", "0") or "0")

# _state_lock 只把"领词读-改-写"与"换稿最后复核+原子替换"这两类短临界区串行化，
# 不覆盖漫长的整稿比对，因此校对长稿不会阻塞提词器领词。
_state_lock = threading.RLock()
# 同一时刻只允许一份新稿走"比对 -> 生效"流程（导演侧串行），不阻塞领词。
_submit_lock = threading.Lock()


# --------------------------------------------------------------------------- #
# 模型
# --------------------------------------------------------------------------- #
class ScriptLineIn(BaseModel):
    line_no: int = Field(..., description="行号，从 1 开始且必须连续")
    text: str = Field(..., description="提词文字（允许空字符串）")

    @field_validator("line_no")
    @classmethod
    def _check_line_no(cls, v: int) -> int:
        if v < 1:
            raise ValueError("line_no 必须从 1 开始")
        return v


class ScriptSubmit(BaseModel):
    lines: list[ScriptLineIn] = Field(..., description="完整提词稿（校对/续稿同样提交整份）")


class ScriptLineOut(BaseModel):
    line_no: int
    text: str


class FetchRequest(BaseModel):
    last_line_no: int = Field(
        ..., ge=0, description="本台上次领到的行号，开场传 0；重发已成功的请求时传同一值"
    )


class LineResponse(BaseModel):
    status: Literal["ok", "no_line"]
    prompter_id: int
    last_line_no: int = Field(..., description="处理后该台的当前进度（已领到的最大行号）")
    line: ScriptLineOut | None = None


class ProgressOut(BaseModel):
    prompter_id: int
    last_line_no: int


class ScriptInfoOut(BaseModel):
    total_lines: int
    version: int


# --------------------------------------------------------------------------- #
# 数据库
# --------------------------------------------------------------------------- #
def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS script_lines (
                line_no INTEGER PRIMARY KEY,
                text    TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS prompters (
                prompter_id  INTEGER PRIMARY KEY,
                last_line_no INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        for pid in PROMPTER_IDS:
            conn.execute(
                "INSERT OR IGNORE INTO prompters(prompter_id, last_line_no) VALUES (?, 0)",
                (pid,),
            )
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('version', '0')")
        conn.commit()


# --------------------------------------------------------------------------- #
# 依赖
# --------------------------------------------------------------------------- #
def validate_prompter(
    prompter_id: int = Path(..., description="提词器编号，仅 1 或 2"),
) -> int:
    if prompter_id not in PROMPTER_IDS:
        raise HTTPException(status_code=404, detail="提词器不存在，仅允许 id=1 或 2")
    return prompter_id


# --------------------------------------------------------------------------- #
# 应用
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(_app: FastAPI) -> Iterator[None]:
    init_db()
    yield


app = FastAPI(
    title="演出提词器 API",
    description=(
        "两台提词器凭上次领到的行号顺序领词；导演可中途提交完整新稿，"
        "已领行的行号与文字保持一致才允许换稿。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health", tags=["运维"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/progress", response_model=list[ProgressOut], tags=["提词器"])
def list_progress() -> list[ProgressOut]:
    """查看两台提词器当前进度（已领到的最大行号）。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT prompter_id, last_line_no FROM prompters ORDER BY prompter_id"
        ).fetchall()
    return [ProgressOut(**dict(r)) for r in rows]


@app.get("/api/prompters/{prompter_id}/progress", response_model=ProgressOut, tags=["提词器"])
def get_progress(prompter_id: int = Depends(validate_prompter)) -> ProgressOut:
    with db() as conn:
        row = conn.execute(
            "SELECT prompter_id, last_line_no FROM prompters WHERE prompter_id=?",
            (prompter_id,),
        ).fetchone()
    return ProgressOut(**dict(row))


@app.post(
    "/api/prompters/{prompter_id}/lines",
    response_model=LineResponse,
    tags=["提词器"],
    responses={
        409: {
            "description": "跳号拒绝：last_line_no 与该台当前进度不连续",
            "content": {
                "application/json": {
                    "example": {
                        "detail": {
                            "reason": "gap",
                            "prompter_id": 1,
                            "submitted_last_line_no": 5,
                            "current_last_line_no": 3,
                        }
                    }
                }
            },
        }
    },
)
def fetch_line(
    payload: FetchRequest,
    prompter_id: int = Depends(validate_prompter),
) -> LineResponse:
    """领取下一行；重发已成功的请求时幂等返回原行。"""
    last_line_no = payload.last_line_no

    with _state_lock, db() as conn:
        row = conn.execute(
            "SELECT last_line_no FROM prompters WHERE prompter_id=?", (prompter_id,)
        ).fetchone()
        current = row["last_line_no"]

        # 跳号：提交的"上次行号"超过本台真实进度（含凭空跳过若干行的请求）。
        if last_line_no > current:
            raise HTTPException(
                status_code=409,
                detail={
                    "reason": "gap",
                    "prompter_id": prompter_id,
                    "submitted_last_line_no": last_line_no,
                    "current_last_line_no": current,
                },
            )

        # 重发已成功的请求：幂等返回原来那一行，不重复推进。
        if last_line_no < current:
            line_row = conn.execute(
                "SELECT line_no, text FROM script_lines WHERE line_no=?", (current,)
            ).fetchone()
            if line_row is None:
                # 理论上不会发生：进度指向的行必然存在于当前稿。
                raise HTTPException(status_code=500, detail="内部错误：进度指向的行缺失")
            return LineResponse(
                status="ok",
                prompter_id=prompter_id,
                last_line_no=current,
                line=ScriptLineOut(**dict(line_row)),
            )

        # last_line_no == current：正常请求下一行。
        next_no = current + 1
        line_row = conn.execute(
            "SELECT line_no, text FROM script_lines WHERE line_no=?", (next_no,)
        ).fetchone()
        if line_row is None:
            # 已到稿尾：报暂无，不推进进度。续稿后用同一请求即可领到新行。
            return LineResponse(
                status="no_line",
                prompter_id=prompter_id,
                last_line_no=current,
                line=None,
            )

        conn.execute(
            "UPDATE prompters SET last_line_no=? WHERE prompter_id=?",
            (next_no, prompter_id),
        )
        conn.commit()
        return LineResponse(
            status="ok",
            prompter_id=prompter_id,
            last_line_no=next_no,
            line=ScriptLineOut(**dict(line_row)),
        )


@app.get("/api/script", response_model=ScriptInfoOut, tags=["稿件"])
def get_script_info() -> ScriptInfoOut:
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM script_lines").fetchone()["c"]
        version = int(conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()["value"])
    return ScriptInfoOut(total_lines=total, version=version)


def _max_progress(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COALESCE(MAX(last_line_no), 0) AS m FROM prompters").fetchone()["m"])


def _load_active_lines(
    conn: sqlite3.Connection, upto: int, start: int = 1
) -> dict[int, str | None]:
    """读取现役稿在 [start, upto] 区间内的行文字（一次查询，避免长稿逐行 SELECT）。"""
    if upto < start:
        return {}
    rows = conn.execute(
        "SELECT line_no, text FROM script_lines WHERE line_no BETWEEN ? AND ?",
        (start, upto),
    ).fetchall()
    return {int(r["line_no"]): r["text"] for r in rows}


def compare_taken_lines(
    new_lines: dict[int, str],
    active_lines: dict[int, str | None],
    upto: int,
    start: int = 1,
) -> dict[str, Any] | None:
    """把新稿与第 start..upto 行"已领行"比对。

    返回 None 表示全部相符；否则返回可直接展开给 ``_reject`` 的 detail 参数，
    其中 ``line_no`` 是区间内（也是全局）第一处不符的行号。
    """
    for line_no in range(start, upto + 1):
        if line_no not in new_lines:
            return {
                "reason": "missing_taken_line",
                "line_no": line_no,
                "message": f"新稿缺少已被领取的行 {line_no}，整份新稿退回",
            }
        existing_text = active_lines.get(line_no)
        if new_lines[line_no] != existing_text:
            return {
                "reason": "line_mismatch",
                "line_no": line_no,
                "message": f"第 {line_no} 行文字与已领取的原文不符，整份新稿退回",
                "submitted_text": new_lines[line_no],
                "existing_text": existing_text,
            }
    return None


@app.post(
    "/api/script",
    status_code=200,
    tags=["稿件"],
    responses={
        409: {
            "description": "新稿被退回：结构不连续，或与已领行首处不符",
            "content": {
                "application/json": {
                    "example": {
                        "detail": {
                            "reason": "line_mismatch",
                            "line_no": 3,
                            "submitted_text": "新文字",
                            "existing_text": "原文字",
                        }
                    }
                }
            },
        }
    },
)
def submit_script(payload: ScriptSubmit) -> JSONResponse:
    """提交完整提词稿（首稿 / 校对新稿 / 稿尾续写均走此接口）。

    校验顺序：先结构（行号连续无重复），再与所有提词器已领行逐行比对；
    首处不符即退回整份新稿，现役稿继续供词。

    并发设计（修复"长稿校对期间提词器干等"）：

    1. 结构校验后先取两台最大进度 ``base_max``，在 ``_state_lock`` **之外**
       完成 1..base_max 的重型比对。这段时间领词接口照常从现役稿读行、落库。
    2. 全部相符后进入很短的 ``_state_lock`` 临界区，按两台**最新进度**
       ``current_max`` 复核 base_max+1..current_max —— 这些正是比对期间
       "校对中刚领的行"。若有不符，报首处行号并退回，不换稿、不涨 version。
    3. 复核通过后在同一 SQLite 事务内原子替换稿件并递增 ``version``。
    """
    submitted = payload.lines

    # ---- 结构校验：1..N 连续，无重复，无缺号（纯 CPU，无需加锁） ----
    seen: set[int] = set()
    for expected, item in enumerate(submitted, start=1):
        if item.line_no in seen:
            return _reject(
                reason="duplicate_line_no",
                line_no=item.line_no,
                message=f"行号重复：第 {expected} 条数据的 line_no={item.line_no} 已出现过",
            )
        seen.add(item.line_no)
        if item.line_no != expected:
            return _reject(
                reason="non_consecutive_line_no",
                line_no=item.line_no,
                message=(
                    f"行号不连续：第 {expected} 条数据应为 line_no={expected}，"
                    f"实际为 {item.line_no}"
                ),
            )

    new_lines = {item.line_no: item.text for item in submitted}

    # 导演侧串行：同一时刻只有一份稿子在比对/生效；不阻塞提词器领词。
    with _submit_lock:
        # ---- 阶段一：锁外完成耗时的整稿比对（1..base_max） ----
        with db() as conn:
            base_max = _max_progress(conn)
            active_lines = _load_active_lines(conn, base_max)

        if COMPARE_DELAY_SECONDS > 0:
            # 测试/演练用：稳定留出"比对尚未结束"的时间窗。
            time.sleep(COMPARE_DELAY_SECONDS)

        problem = compare_taken_lines(new_lines, active_lines, base_max)
        if problem is not None:
            # 首处不符：直接退回。校对期间各台已推进的进度一律保留。
            return _reject(**problem)

        # ---- 阶段二：短临界区复核"校对中刚领的行"并原子换稿 ----
        with _state_lock, db() as conn:
            current_max = _max_progress(conn)

            # _submit_lock 保证没有第二份稿子换过稿，1..base_max 的结论仍成立；
            # 只需补查比对窗口内新推进到的行。整段通常只有寥寥数行。
            if current_max > base_max:
                fresh_lines = _load_active_lines(conn, current_max, start=base_max + 1)
                problem = compare_taken_lines(
                    new_lines, fresh_lines, current_max, start=base_max + 1
                )
                if problem is not None:
                    return _reject(**problem)

            # ---- 全部通过：原子替换稿件并提升版本号 ----
            version_row = conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()
            new_version = int(version_row["value"]) + 1
            conn.execute("DELETE FROM script_lines")
            conn.executemany(
                "INSERT INTO script_lines(line_no, text) VALUES (?, ?)",
                [(no, new_lines[no]) for no in sorted(new_lines)],
            )
            conn.execute("UPDATE meta SET value=? WHERE key='version'", (str(new_version),))
            conn.commit()

    return JSONResponse(
        status_code=200,
        content={
            "status": "accepted",
            "total_lines": len(new_lines),
            "version": new_version,
            "message": "新稿已生效，已领行的行号与文字保持不变",
        },
    )


def _reject(reason: str, line_no: int, message: str, **extra: object) -> JSONResponse:
    detail: dict[str, object] = {"reason": reason, "line_no": line_no, "message": message}
    detail.update(extra)
    return JSONResponse(status_code=409, content={"detail": detail})

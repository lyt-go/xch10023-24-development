"""Durable handoff queue. Each acquisition and acknowledgement is a single transaction."""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/dispatch", tags=["投递"])


def current_time() -> float:
    """统一时钟，测试可单点替换以模拟租约到期与迟到回执。"""
    return time.time()


def lease_seconds() -> float:
    return float(os.environ.get("DISPATCH_LEASE_SECONDS", "60"))


class Delivery(BaseModel):
    reference: str = Field(min_length=1, max_length=100, pattern=r"\S")
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")


class Lease(BaseModel):
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")


class Receipt(BaseModel):
    token: str = Field(min_length=1, max_length=100)


class Visibility(BaseModel):
    """提醒端能否查到办结消息：用于模拟办结消息迟到/恢复可读。"""
    visible: bool


@contextmanager
def database():
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS deliveries (id INTEGER PRIMARY KEY, reference TEXT UNIQUE NOT NULL, message TEXT NOT NULL, worker TEXT, token TEXT, expires REAL, done INTEGER NOT NULL DEFAULT 0)"
            )
            # 既有库的轻量迁移：异常标记、提醒端办结可见性、办结时刻、租约世代。
            existing = {row[1] for row in conn.execute("PRAGMA table_info(deliveries)")}
            migrations = {
                "abnormal": "ALTER TABLE deliveries ADD COLUMN abnormal INTEGER NOT NULL DEFAULT 0",
                "completion_visible": "ALTER TABLE deliveries ADD COLUMN completion_visible INTEGER NOT NULL DEFAULT 1",
                "completed_at": "ALTER TABLE deliveries ADD COLUMN completed_at REAL",
                "lease_epoch": "ALTER TABLE deliveries ADD COLUMN lease_epoch INTEGER NOT NULL DEFAULT 0",
            }
            for column, statement in migrations.items():
                if column not in existing:
                    conn.execute(statement)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY,
                    delivery_id INTEGER NOT NULL,
                    lease_epoch INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    deadline REAL NOT NULL,
                    poll_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    resolution TEXT,
                    worker TEXT,
                    claimed_at REAL,
                    eligible_at REAL,
                    receipt_seen_at REAL,
                    created_at REAL NOT NULL,
                    handled_at REAL,
                    UNIQUE(delivery_id, lease_epoch)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS retries (
                    id INTEGER PRIMARY KEY,
                    delivery_id INTEGER NOT NULL,
                    reminder_id INTEGER NOT NULL UNIQUE,
                    worker TEXT NOT NULL,
                    accepted_at REAL NOT NULL,
                    eligible_at REAL NOT NULL,
                    status TEXT NOT NULL,
                    result TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reminder_polls (
                    delivery_id INTEGER NOT NULL,
                    lease_epoch INTEGER NOT NULL,
                    at REAL NOT NULL
                )
                """
            )
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def public(row):
    state = (
        "已完成"
        if row["done"]
        else "执行中"
        if (row["expires"] or 0) > current_time()
        else "待领取"
    )
    return dict(
        id=row["id"],
        reference=row["reference"],
        message=row["message"],
        state=state,
        worker=row["worker"],
        abnormal=bool(row["abnormal"]),
        completion_visible=bool(row["completion_visible"]),
        lease_epoch=row["lease_epoch"],
    )


@router.post("/jobs")
def enqueue(item: Delivery):
    with database() as conn:
        conn.execute(
            "INSERT INTO deliveries(reference,message) VALUES (?,?) ON CONFLICT(reference) DO NOTHING",
            (item.reference, item.message),
        )
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (item.reference,)
        ).fetchone()
        if row["message"] != item.message:
            raise HTTPException(409, "该业务编号已用于另一条消息")
        return public(row)


@router.get("/jobs")
def jobs():
    with database() as conn:
        return [
            public(row)
            for row in conn.execute(
                "SELECT * FROM deliveries ORDER BY id DESC LIMIT 100"
            )
        ]


@router.post("/claim")
def claim(item: Lease):
    with database() as conn:
        now = current_time()
        row = conn.execute(
            "SELECT id FROM deliveries WHERE done=0 AND COALESCE(expires,0)<=? ORDER BY id LIMIT 1",
            (now,),
        ).fetchone()
        if row is None:
            raise HTTPException(409, "暂时没有可领取的投递")
        token = uuid4().hex
        expires = now + lease_seconds()
        # 每次有效领取进入新的租约世代，异常提醒按世代绑定，重启也不会串岗。
        conn.execute(
            "UPDATE deliveries SET worker=?,token=?,expires=?,lease_epoch=lease_epoch+1 WHERE id=?",
            (item.worker, token, expires, row["id"]),
        )
        return dict(id=row["id"], token=token, expires=expires, worker=item.worker)


@router.post("/jobs/{job_id}/ack")
def acknowledge(job_id: int, receipt: Receipt):
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        if row["token"] != receipt.token or (
            not row["done"] and row["expires"] <= current_time()
        ):
            raise HTTPException(409, "租约已失效，重新领取后确认")
        # 重复回执幂等办结，不覆盖首次办结时刻。
        if not row["done"]:
            conn.execute(
                "UPDATE deliveries SET done=1, completed_at=? WHERE id=?",
                (current_time(), job_id),
            )
        return dict(id=job_id, state="已完成")


@router.post("/jobs/{job_id}/completion-visibility")
def set_completion_visibility(job_id: int, item: Visibility):
    """控制提醒端能否读到办结消息：隐藏制造迟到，恢复时调和在途提醒。"""
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        conn.execute(
            "UPDATE deliveries SET completion_visible=? WHERE id=?",
            (1 if item.visible else 0, job_id),
        )
        fresh = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if item.visible:
            reconcile_late_receipt(conn, fresh, current_time())
        return public(fresh)


def reconcile_late_receipt(conn, delivery_row, now: float) -> None:
    """办结恢复可读时调和提醒：未认领的记为「回执已办」，已认领的保留承办记录。

    迟到状态只能补记，绝不能覆盖值班员已经签收的岗位与时刻。
    """
    if not delivery_row["done"] or not delivery_row["completion_visible"]:
        return
    reminders = conn.execute(
        "SELECT * FROM reminders WHERE delivery_id=? AND status!='已撤回'",
        (delivery_row["id"],),
    ).fetchall()
    for reminder in reminders:
        if reminder["receipt_seen_at"] is None:
            conn.execute(
                "UPDATE reminders SET receipt_seen_at=? WHERE id=?",
                (now, reminder["id"]),
            )
        if reminder["status"] != "已认领":
            # 尚无人签收：提醒因回执已办而消失，离开确认箱。
            conn.execute(
                "UPDATE reminders SET status='已撤回', resolution='回执已办', handled_at=? WHERE id=?",
                (now, reminder["id"]),
            )
        # 已认领：resolution 维持「岗位已认领」，承办记录原样保留。

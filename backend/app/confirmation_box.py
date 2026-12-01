"""确认箱：超时投递的异常提醒、异常认领回执与重投计划受理。

流转约束：
- 两次轮询确认逾期才派出可办提醒，同一租约世代的异常只派给一个有效岗位；
- 值班员用异常认领回执签收，重复轮询或服务重启后不会改派给另一个人；
- 重投计划只认真实有效的认领，已办结的投递不会产生新的投递编号；
- 办结消息迟到只补记「回执已办」，不能覆盖已签收的承办记录。
"""
from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.dispatch_feature import (
    current_time,
    database,
    reconcile_late_receipt,
)

router = APIRouter(prefix="/api/dispatch", tags=["确认箱"])

# 提醒状态：待签收 / 已认领（在确认箱内可办）→ 已撤回（离开确认箱）。
STATUS_PENDING = "待签收"
STATUS_CLAIMED = "已认领"
STATUS_WITHDRAWN = "已撤回"
RESOLUTION_RECEIPT = "回执已办"
RESOLUTION_CLAIM = "岗位已认领"
RETRY_CONFIRMED = "已受理"


def retry_delay_seconds() -> float:
    return float(os.environ.get("DISPATCH_RETRY_DELAY_SECONDS", "30"))


class ClaimBox(BaseModel):
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")


class RetryRequest(BaseModel):
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")


class RetryContinue(BaseModel):
    """重投确认失败后接续原动作：携带原认领回执编号重试。"""
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")


def _reminder_public(row) -> dict:
    return dict(
        id=row["id"],
        delivery_id=row["delivery_id"],
        lease_epoch=row["lease_epoch"],
        category=row["category"],
        deadline=row["deadline"],
        poll_count=row["poll_count"],
        status=row["status"],
        resolution=row["resolution"],
        worker=row["worker"],
        claimed_at=row["claimed_at"],
        eligible_at=row["eligible_at"],
        receipt_seen_at=row["receipt_seen_at"],
        created_at=row["created_at"],
        handled_at=row["handled_at"],
    )


def _retry_public(row) -> dict:
    return dict(
        id=row["id"],
        delivery_id=row["delivery_id"],
        reminder_id=row["reminder_id"],
        worker=row["worker"],
        accepted_at=row["accepted_at"],
        eligible_at=row["eligible_at"],
        status=row["status"],
        result=row["result"],
    )


@router.post("/reminders/poll")
def poll_reminders():
    """轮询全部投递：两次轮询确认逾期后派出异常提醒，幂等可重复调用。"""
    now = current_time()
    produced: list[dict] = []
    with database() as conn:
        deliveries = conn.execute("SELECT * FROM deliveries").fetchall()
        for delivery in deliveries:
            if delivery["done"] and delivery["completion_visible"]:
                # 办结对提醒端可见：若提醒尚未处理，按迟到回执调和。
                reconcile_late_receipt(conn, delivery, now)
                continue

            existing = conn.execute(
                "SELECT * FROM reminders WHERE delivery_id=? AND lease_epoch=?",
                (delivery["id"], delivery["lease_epoch"]),
            ).fetchone()
            if existing is not None:
                # 重复轮询：只累计次数，绝不重新派给另一个岗位。
                conn.execute(
                    "UPDATE reminders SET poll_count=poll_count+1 WHERE id=?",
                    (existing["id"],),
                )
                continue

            # 没有有效租约（从未领取）的投递不算超时异常。
            if not delivery["expires"]:
                continue
            if delivery["expires"] > now:
                continue

            # 第一次轮询只登记观察；第二次轮询仍逾期才派出可办提醒。
            # poll_count 从 0 起步：首刷记为 1，第二刷达到 2 即派出。
            observed = _observation_count(conn, delivery["id"], delivery["lease_epoch"])
            if observed + 1 < 2:
                _record_observation(
                    conn, delivery["id"], delivery["lease_epoch"], now
                )
                continue

            conn.execute(
                "UPDATE deliveries SET abnormal=1 WHERE id=?", (delivery["id"],)
            )
            cursor = conn.execute(
                """
                INSERT INTO reminders(
                    delivery_id, lease_epoch, category, deadline, poll_count,
                    status, created_at
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    delivery["id"],
                    delivery["lease_epoch"],
                    "租约超时未办结",
                    delivery["expires"],
                    observed + 1,
                    STATUS_PENDING,
                    now,
                ),
            )
            reminder = conn.execute(
                "SELECT * FROM reminders WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
            produced.append(_reminder_public(reminder))
        return dict(polled_at=now, opened=produced)


# 观察计数用独立小表，按租约世代隔离，首次/二次轮询在重启后仍然可辨。
def _observation_count(conn, delivery_id: int, epoch: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM reminder_polls WHERE delivery_id=? AND lease_epoch=?",
        (delivery_id, epoch),
    ).fetchone()
    return row["n"]


def _record_observation(conn, delivery_id: int, epoch: int, now: float) -> None:
    conn.execute(
        "INSERT INTO reminder_polls(delivery_id, lease_epoch, at) VALUES (?,?,?)",
        (delivery_id, epoch, now),
    )


@router.get("/reminders")
def list_reminders(include_handled: bool = False):
    """确认箱清单：默认只看在箱提醒，可附参查看已办提醒及消失原因。"""
    with database() as conn:
        if include_handled:
            rows = conn.execute(
                "SELECT * FROM reminders ORDER BY id DESC LIMIT 200"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM reminders WHERE status!=? ORDER BY id DESC LIMIT 200",
                (STATUS_WITHDRAWN,),
            ).fetchall()
        return [_reminder_public(row) for row in rows]


@router.get("/reminders/{reminder_id}")
def get_reminder(reminder_id: int):
    """提醒详情：消失的提醒可据此看出是回执已办还是岗位已认领。"""
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM reminders WHERE id=?", (reminder_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "提醒不存在")
        detail = _reminder_public(row)
        detail["retries"] = [
            _retry_public(item)
            for item in conn.execute(
                "SELECT * FROM retries WHERE reminder_id=? ORDER BY id", (reminder_id,)
            ).fetchall()
        ]
        return detail


@router.post("/reminders/{reminder_id}/claim")
def claim_reminder(reminder_id: int, item: ClaimBox):
    """值班员签收异常认领回执；幂等绑定到同一岗位，重复签收不换岗。"""
    now = current_time()
    with database() as conn:
        reminder = conn.execute(
            "SELECT * FROM reminders WHERE id=?", (reminder_id,)
        ).fetchone()
        if reminder is None:
            raise HTTPException(404, "提醒不存在")
        if reminder["status"] == STATUS_WITHDRAWN:
            raise HTTPException(409, f"提醒已离开确认箱：{reminder['resolution']}")
        if reminder["status"] == STATUS_CLAIMED:
            # 重复签收：原岗位可重复拿到同一份回执；其他岗位一律拒绝。
            if reminder["worker"] != item.worker:
                raise HTTPException(409, f"该异常已由岗位 {reminder['worker']} 承办")
            return _receipt(conn, reminder)

        eligible_at = now + retry_delay_seconds()
        conn.execute(
            """
            UPDATE reminders
            SET status=?, resolution=?, worker=?, claimed_at=?, eligible_at=?
            WHERE id=?
            """,
            (
                STATUS_CLAIMED,
                RESOLUTION_CLAIM,
                item.worker,
                now,
                eligible_at,
                reminder_id,
            ),
        )
        fresh = conn.execute(
            "SELECT * FROM reminders WHERE id=?", (reminder_id,)
        ).fetchone()
        return _receipt(conn, fresh)


def _receipt(conn, reminder) -> dict:
    detail = _reminder_public(reminder)
    detail["receipt_no"] = f"RCV-{reminder['delivery_id']}-{reminder['lease_epoch']}"
    return detail


@router.post("/reminders/{reminder_id}/retry")
def request_retry(reminder_id: int, item: RetryRequest):
    """重投计划读取异常认领回执：只有有效认领方可以按该提醒确认重投。"""
    now = current_time()
    with database() as conn:
        reminder = conn.execute(
            "SELECT * FROM reminders WHERE id=?", (reminder_id,)
        ).fetchone()
        if reminder is None:
            raise HTTPException(404, "提醒不存在")
        if reminder["status"] != STATUS_CLAIMED or reminder["worker"] is None:
            raise HTTPException(409, "没有有效异常认领，重投计划不予受理")
        if reminder["worker"] != item.worker:
            raise HTTPException(409, "只有签收该异常的岗位可以确认重投")

        delivery = conn.execute(
            "SELECT * FROM deliveries WHERE id=?", (reminder["delivery_id"],)
        ).fetchone()
        if delivery is None:
            raise HTTPException(404, "原始投递不存在")
        if delivery["done"] and delivery["completion_visible"]:
            # 节点的有效确认已对提醒端可见：不生成新投递，返回原编号核对。
            raise HTTPException(409, "投递已完成确认，不能再发新投递")
        # 已办结但提醒端尚不可见（迟到回执）：值班员无从核对，按流程受理重投。

        existing = conn.execute(
            "SELECT * FROM retries WHERE reminder_id=?", (reminder_id,)
        ).fetchone()
        if existing is not None:
            # 重复请求幂等返回同一份重投计划，绝不产生新的 J24。
            return dict(
                accepted=_retry_public(existing),
                duplicate=True,
                delivery_reference=delivery["reference"],
            )

        if now < reminder["eligible_at"]:
            raise HTTPException(
                409,
                f"尚未到继续办理时刻，可于 {reminder['eligible_at']} 后确认重投",
            )

        cursor = conn.execute(
            """
            INSERT INTO retries(
                delivery_id, reminder_id, worker, accepted_at, eligible_at, status, result
            ) VALUES (?,?,?,?,?,?,?)
            """,
            (
                delivery["id"],
                reminder_id,
                item.worker,
                now,
                reminder["eligible_at"],
                RETRY_CONFIRMED,
                "按原编号继续投递",
            ),
        )
        plan = conn.execute(
            "SELECT * FROM retries WHERE id=?", (cursor.lastrowid,)
        ).fetchone()
        return dict(
            accepted=_retry_public(plan),
            duplicate=False,
            delivery_reference=delivery["reference"],
        )


@router.post("/retries/{retry_id}/continue")
def continue_retry(retry_id: int, item: RetryContinue):
    """确认失败后接续原动作：校验原认领回执仍属同一岗位后重新受理。"""
    with database() as conn:
        plan = conn.execute("SELECT * FROM retries WHERE id=?", (retry_id,)).fetchone()
        if plan is None:
            raise HTTPException(404, "重投计划不存在")
        reminder = conn.execute(
            "SELECT * FROM reminders WHERE id=?", (plan["reminder_id"],)
        ).fetchone()
        if reminder is None or reminder["status"] != STATUS_CLAIMED:
            raise HTTPException(409, "原异常认领已失效，无法接续")
        if reminder["worker"] != item.worker:
            raise HTTPException(409, "接续岗位与原签收岗位不一致")
        delivery = conn.execute(
            "SELECT * FROM deliveries WHERE id=?", (plan["delivery_id"],)
        ).fetchone()
        if delivery["done"] and delivery["completion_visible"]:
            raise HTTPException(409, "投递已完成确认，不能再发新投递")
        conn.execute(
            "UPDATE retries SET status=?, result=? WHERE id=?",
            (RETRY_CONFIRMED, "失败后接续原动作重新受理", retry_id),
        )
        fresh = conn.execute("SELECT * FROM retries WHERE id=?", (retry_id,)).fetchone()
        return dict(continued=_retry_public(fresh), delivery_reference=delivery["reference"])


@router.get("/retries")
def list_retries(delivery_id: int | None = None):
    with database() as conn:
        if delivery_id is None:
            rows = conn.execute("SELECT * FROM retries ORDER BY id DESC LIMIT 200").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM retries WHERE delivery_id=? ORDER BY id", (delivery_id,)
            ).fetchall()
        return [_retry_public(row) for row in rows]


@router.get("/jobs/{job_id}/trace")
def job_trace(job_id: int):
    """同一编号的完整链路：谁承办、何时有资格继续、重投与办结结果。"""
    with database() as conn:
        delivery = conn.execute(
            "SELECT * FROM deliveries WHERE id=?", (job_id,)
        ).fetchone()
        if delivery is None:
            raise HTTPException(404, "投递不存在")
        reminders = conn.execute(
            "SELECT * FROM reminders WHERE delivery_id=? ORDER BY lease_epoch, id",
            (job_id,),
        ).fetchall()
        retries = conn.execute(
            "SELECT * FROM retries WHERE delivery_id=? ORDER BY id", (job_id,)
        ).fetchall()
        return dict(
            delivery=dict(
                id=delivery["id"],
                reference=delivery["reference"],
                worker=delivery["worker"],
                lease_epoch=delivery["lease_epoch"],
                done=bool(delivery["done"]),
                abnormal=bool(delivery["abnormal"]),
                completion_visible=bool(delivery["completion_visible"]),
                completed_at=delivery["completed_at"],
            ),
            reminders=[_reminder_public(row) for row in reminders],
            retries=[_retry_public(row) for row in retries],
        )

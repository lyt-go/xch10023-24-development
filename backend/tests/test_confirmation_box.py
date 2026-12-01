"""确认箱契约：异常提醒、异常认领回执、重投计划与迟到回执调和。

用可替换时钟模拟租约到期、两次轮询、重启与办结消息迟到，全程不依赖网络。
"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import confirmation_box as box
from app import dispatch_feature as dispatch
from app.confirmation_box import ClaimBox, RetryContinue, RetryRequest
from app.dispatch_feature import Delivery, Lease, Receipt, Visibility


class FakeClock:
    def __init__(self, start: float = 1_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ConfirmationBoxTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = str(Path(temp) / "deliveries.db")
        self.enterContext(patch.dict(os.environ, {"DISPATCH_DB": self.db_path}))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "DISPATCH_LEASE_SECONDS": "60",
                    "DISPATCH_RETRY_DELAY_SECONDS": "30",
                },
            )
        )
        self.clock = FakeClock()
        self.enterContext(patch.object(dispatch, "current_time", self.clock))
        self.enterContext(patch.object(box, "current_time", self.clock))

    # -- 工具 -------------------------------------------------------------
    def enqueue_j24(self) -> dict:
        return dispatch.enqueue(Delivery(reference="J24", message="排期确认报文"))

    def claim(self, worker: str) -> dict:
        return dispatch.claim(Lease(worker=worker))

    def expire_lease(self) -> None:
        # 越过 60 秒租约与 30 秒继续等待，便于直接走到重投受理。
        self.clock.advance(91)

    def poll_twice(self) -> list[dict]:
        first = box.poll_reminders()
        self.assertEqual(first["opened"], [])
        second = box.poll_reminders()
        self.assertEqual(len(second["opened"]), 1)
        return second["opened"]

    # -- J24 完整场景 -----------------------------------------------------
    def test_j24_hidden_completion_then_retry_after_restart(self):
        """节点按时有效确认，提醒端暂不可见；两次轮询、签收、重投受理后恢复可读。"""
        job = self.enqueue_j24()
        lease = self.claim("node-01")

        # 节点在租约到期前提交有效确认，并推迟向提醒端传达办结。
        self.clock.advance(10)
        dispatch.acknowledge(job["id"], Receipt(token=lease["token"]))
        dispatch.set_completion_visibility(job["id"], Visibility(visible=False))
        hidden = next(row for row in dispatch.jobs() if row["id"] == job["id"])
        self.assertEqual(hidden["state"], "已完成")
        self.assertFalse(hidden["completion_visible"])

        # 提醒端一时查不到回执，两次轮询都判定逾期并派出异常提醒。
        self.expire_lease()
        reminders = self.poll_twice()
        reminder = reminders[0]
        self.assertEqual(reminder["delivery_id"], job["id"])
        self.assertEqual(reminder["lease_epoch"], 1)
        self.assertEqual(reminder["status"], box.STATUS_PENDING)

        # 值班员签收异常认领回执，拿到继续办理时刻。
        receipt = box.claim_reminder(reminder["id"], ClaimBox(worker="onduty-甲"))
        self.assertEqual(receipt["worker"], "onduty-甲")
        self.assertEqual(receipt["resolution"], box.RESOLUTION_CLAIM)
        self.assertIsNotNone(receipt["eligible_at"])

        # 到达继续办理时刻后，重投计划受理确认请求（同一编号，不新增投递）。
        self.clock.advance(31)
        plan = box.request_retry(reminder["id"], RetryRequest(worker="onduty-甲"))
        self.assertFalse(plan["duplicate"])
        self.assertEqual(plan["delivery_reference"], "J24")

        # 模拟服务重启：重新打开同一份持久化库，状态必须原样可核对。
        self._simulate_restart()

        # 恢复提醒端可读：迟到办结只补记，不能覆盖已签收的承办记录。
        restored = dispatch.set_completion_visibility(
            job["id"], Visibility(visible=True)
        )
        self.assertTrue(restored["completion_visible"])

        detail = box.get_reminder(reminder["id"])
        self.assertEqual(detail["worker"], "onduty-甲")  # 承办岗位未被覆盖
        self.assertEqual(detail["resolution"], box.RESOLUTION_CLAIM)
        self.assertIsNotNone(detail["receipt_seen_at"])  # 迟到回执已补记
        self.assertEqual(detail["status"], box.STATUS_CLAIMED)

        # 已完成后不能再发新投递，重复重投请求返回既有计划而非新 J24。
        with self.assertRaises(HTTPException) as error:
            box.request_retry(reminder["id"], RetryRequest(worker="onduty-甲"))
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(len(dispatch.jobs()), 1)

        # 链路追溯：谁承办、何时有资格继续、结果如何，全部可按相同编号核对。
        trace = box.job_trace(job["id"])
        self.assertEqual(trace["delivery"]["reference"], "J24")
        self.assertEqual(trace["reminders"][0]["worker"], "onduty-甲")
        self.assertEqual(len(trace["retries"]), 1)

    def test_restart_keeps_single_claim_and_no_new_delivery(self):
        """重启前后重复轮询都不会把同一租约的异常改派给另一个岗位。"""
        job = self.enqueue_j24()
        self.claim("node-02")
        self.expire_lease()
        reminder = self.poll_twice()[0]

        box.claim_reminder(reminder["id"], ClaimBox(worker="值班-甲"))
        self._simulate_restart()

        # 重启后继续轮询：不再产生第二条提醒。
        again = box.poll_reminders()
        self.assertEqual(again["opened"], [])
        self.assertEqual(len(box.list_reminders(include_handled=True)), 1)

        # 另一个岗位不能接管。
        with self.assertRaises(HTTPException) as error:
            box.claim_reminder(reminder["id"], ClaimBox(worker="值班-乙"))
        self.assertEqual(error.exception.status_code, 409)

        # 原岗位重复签收幂等，仍是同一份回执。
        repeat = box.claim_reminder(reminder["id"], ClaimBox(worker="值班-甲"))
        self.assertEqual(repeat["id"], reminder["id"])
        self.assertEqual(repeat["worker"], "值班-甲")

    def test_late_receipt_withdraws_unclaimed_reminder(self):
        """无人签收时办结恢复可读：提醒因「回执已办」离开确认箱。"""
        job = self.enqueue_j24()
        lease = self.claim("node-03")
        dispatch.acknowledge(job["id"], Receipt(token=lease["token"]))
        dispatch.set_completion_visibility(job["id"], Visibility(visible=False))

        self.expire_lease()
        reminder = self.poll_twice()[0]
        # 派出即在确认箱可见。
        self.assertEqual(len(box.list_reminders()), 1)

        # 恢复可读，未认领提醒被调和为回执已办并离开确认箱。
        dispatch.set_completion_visibility(job["id"], Visibility(visible=True))
        box.poll_reminders()
        self.assertEqual(box.list_reminders(), [])
        handled = box.list_reminders(include_handled=True)[0]
        self.assertEqual(handled["status"], box.STATUS_WITHDRAWN)
        self.assertEqual(handled["resolution"], box.RESOLUTION_RECEIPT)

    def test_retry_requires_valid_claim_and_waits_until_eligible(self):
        """重投计划只认真实有效的认领，且未到继续办理时刻不能受理。"""
        job = self.enqueue_j24()
        self.claim("node-04")
        self.expire_lease()
        reminder = self.poll_twice()[0]

        # 未签收先请求重投：拒绝。
        with self.assertRaises(HTTPException) as error:
            box.request_retry(reminder["id"], RetryRequest(worker="陌生人"))
        self.assertEqual(error.exception.status_code, 409)

        receipt = box.claim_reminder(reminder["id"], ClaimBox(worker="值班-丙"))
        # 未到 eligible_at：拒绝并给出时限。
        with self.assertRaises(HTTPException) as error:
            box.request_retry(reminder["id"], RetryRequest(worker="值班-丙"))
        self.assertEqual(error.exception.status_code, 409)

        self.clock.advance(31)
        plan = box.request_retry(reminder["id"], RetryRequest(worker="值班-丙"))
        self.assertEqual(plan["accepted"]["status"], box.RETRY_CONFIRMED)

        # 非签收岗位不能重投；重复请求幂等，不产生第二条计划。
        with self.assertRaises(HTTPException) as error:
            box.request_retry(reminder["id"], RetryRequest(worker="值班-丁"))
        self.assertEqual(error.exception.status_code, 409)
        duplicate = box.request_retry(reminder["id"], RetryRequest(worker="值班-丙"))
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(len(box.list_retries()), 1)

    def test_continue_after_failed_confirmation_keeps_original_action(self):
        """确认失败后接续原动作：同一岗位可接续，串岗被拒绝，且不新建投递。"""
        job = self.enqueue_j24()
        self.claim("node-05")
        self.expire_lease()
        reminder = self.poll_twice()[0]
        box.claim_reminder(reminder["id"], ClaimBox(worker="值班-戊"))
        self.clock.advance(31)
        plan = box.request_retry(reminder["id"], RetryRequest(worker="值班-戊"))

        with self.assertRaises(HTTPException) as error:
            box.continue_retry(
                plan["accepted"]["id"], RetryContinue(worker="值班-己")
            )
        self.assertEqual(error.exception.status_code, 409)

        continued = box.continue_retry(
            plan["accepted"]["id"], RetryContinue(worker="值班-戊")
        )
        self.assertEqual(continued["delivery_reference"], "J24")
        self.assertEqual(len(dispatch.jobs()), 1)

    def test_new_lease_epoch_gets_its_own_reminder(self):
        """重新领取进入新租约世代：旧异常不复活，新异常独立派出且只派一次。"""
        job = self.enqueue_j24()
        first_lease = self.claim("node-06")
        self.expire_lease()
        first = self.poll_twice()[0]
        box.claim_reminder(first["id"], ClaimBox(worker="值班-庚"))

        # 再次领取同一投递：租约世代 +1。
        second_lease = self.claim("node-07")
        self.assertEqual(second_lease["id"], job["id"])
        self.clock.advance(91)
        second = self.poll_twice()[0]
        self.assertEqual(second["lease_epoch"], 2)
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(second["status"], box.STATUS_PENDING)

        # 第三轮轮询不会重复派单。
        self.assertEqual(box.poll_reminders()["opened"], [])
        self.assertEqual(len(box.list_reminders(include_handled=True)), 2)

    def test_unclaimed_or_fresh_delivery_does_not_open_reminder(self):
        """从未领取的投递与租约未到期的投递，轮询不派异常。"""
        self.enqueue_j24()
        self.assertEqual(box.poll_reminders()["opened"], [])
        self.clock.advance(200)
        self.assertEqual(box.poll_reminders()["opened"], [])

        job = dispatch.enqueue(Delivery(reference="J25", message="另一条"))
        self.claim("node-08")
        self.clock.advance(10)  # 租约仍有效
        self.assertEqual(box.poll_reminders()["opened"], [])
        self.assertEqual(box.poll_reminders()["opened"], [])

    def test_claiming_handled_reminder_is_rejected(self):
        """已因回执办结而离开确认箱的提醒，不能再被签收。"""
        job = self.enqueue_j24()
        lease = self.claim("node-09")
        dispatch.acknowledge(job["id"], Receipt(token=lease["token"]))
        dispatch.set_completion_visibility(job["id"], Visibility(visible=False))
        self.expire_lease()
        reminder = self.poll_twice()[0]
        dispatch.set_completion_visibility(job["id"], Visibility(visible=True))
        with self.assertRaises(HTTPException) as error:
            box.claim_reminder(reminder["id"], ClaimBox(worker="值班-辛"))
        self.assertEqual(error.exception.status_code, 409)

    def _simulate_restart(self) -> None:
        """重启即丢弃全部连接，仅靠磁盘上的 SQLite 库恢复状态。"""
        # database() 每次调用都新建连接，这里通过一次只读查询验证库可重新打开。
        with dispatch.database() as conn:
            conn.execute("SELECT 1")

"""UTC 日批发布、批次不可变与月度对账的测试。

覆盖：
- 日明细纯计算：跨日裁剪、路径多单区间合并去重、按该版户数乘户·分钟；
- 发布服务：批号/序号/落库、乐观版本校验（台账已变即退回、不产生批次）；
- 同日新版与旧批原明细不可变（台账更正后旧下载仍是原口径）；
- 对账：缺日不列差额、精确匹配零差额、同批重复计数、新旧批混填、
  旧批入账的补扣差额、非法输入、对账状态钉住；
- Web 路由全流程与 CSV/JSON 下载；
- 演示种子脚本可复现。
"""

from __future__ import annotations

import io
import os
import tempfile
import unittest

from app import db, daily_batches as dbatch
from app.daily_batches import StalePublishError, compute_day_rows, parse_batch_refs
from app.outage_logic import DataError, Outage, Tree
from app.web import create_app, import_outages, import_tree


def fixture_nodes():
    # S(根) -> A -> L1(100户)；S -> B -> L2(40户)
    return [
        {"node": "S", "parent": None, "households": 0},
        {"node": "A", "parent": "S", "households": 0},
        {"node": "L1", "parent": "A", "households": 100},
        {"node": "B", "parent": "S", "households": 0},
        {"node": "L2", "parent": "B", "households": 40},
    ]


def fixture_outages():
    # X 在 A：[0,100)，只覆盖 L1 路径；Y 在根 S：[50,200)，覆盖全部末端。
    return [
        {"outage_id": "X", "node": "A", "start_min": 0, "end_min": 100},
        {"outage_id": "Y", "node": "S", "start_min": 50, "end_min": 200},
    ]


class DayComputationTests(unittest.TestCase):
    def test_merge_dedup_and_households(self):
        tree = Tree(
            parent={"S": None, "A": "S", "L1": "A", "B": "S", "L2": "B"},
            households={"S": 0, "A": 0, "L1": 100, "B": 0, "L2": 40},
        )
        from datetime import date
        rows = compute_day_rows(tree, [Outage("X", "A", 0, 100),
                                       Outage("Y", "S", 50, 200)],
                                date(1970, 1, 1))
        by_leaf = {r["leaf"]: r for r in rows}
        # L1：X[0,100) 与 Y[50,200) 重叠 [50,100)，合并为 [0,200) 共 200 分钟
        self.assertEqual(by_leaf["L1"]["intervals"], [[0, 200]])
        self.assertEqual(by_leaf["L1"]["outage_minutes"], 200)
        self.assertEqual(by_leaf["L1"]["household_minutes"], 20_000)
        # L2：仅根单 Y 的 [50,200) 150 分钟
        self.assertEqual(by_leaf["L2"]["intervals"], [[50, 200]])
        self.assertEqual(by_leaf["L2"]["outage_minutes"], 150)
        self.assertEqual(by_leaf["L2"]["household_minutes"], 6_000)
        # 两张单都作为贡献留痕
        self.assertEqual(
            sorted(c["outage_id"] for c in by_leaf["L1"]["contributions"]),
            ["X", "Y"],
        )

    def test_day_window_clips_cross_midnight_outage(self):
        from datetime import date
        tree = Tree(parent={"S": None, "L": "S"},
                    households={"S": 0, "L": 10})
        # 1970-01-01 00:00 = 0；区间 [-60, 60) 跨当天边界，当天只算 [0,60)
        rows = compute_day_rows(tree, [Outage("Z", "S", -60, 60)],
                                date(1970, 1, 1))
        self.assertEqual(rows[0]["intervals"], [[0, 60]])
        self.assertEqual(rows[0]["outage_minutes"], 60)
        self.assertEqual(rows[0]["household_minutes"], 600)

    def test_parse_refs_keeps_duplicates(self):
        refs = parse_batch_refs("D19700101-001\n d20250603-002, D20250603-002；x")
        self.assertEqual(refs, ["D19700101-001", "D20250603-002",
                                "D20250603-002", "X"])
        self.assertEqual(parse_batch_refs("  \n "), [])


class BatchServiceTests(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.conn = db.connect(self.path)
        import_tree(self.conn, fixture_nodes(), "tree.csv")
        import_outages(self.conn, fixture_outages(), "out.csv")
        self.version = db.current_version(self.conn)  # 2

    def tearDown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass

    def _publish(self, day="1970-01-01", base=None, note=None):
        return dbatch.publish_day(
            self.conn, day, self.version if base is None else base, note=note)

    def test_publish_creates_numbered_batch_and_rows(self):
        batch = self._publish(note="首版")
        self.assertEqual(batch["batch_no"], "D19700101-001")
        self.assertEqual(batch["utc_date"], "1970-01-01")
        self.assertEqual(batch["seq"], 1)
        self.assertEqual(batch["ledger_version"], 2)
        self.assertEqual(batch["note"], "首版")
        self.assertEqual(batch["total_household_minutes"], 26_000)
        self.assertEqual(batch["leaf_count"], 2)
        rows = dbatch.get_batch_rows(self.conn, batch["batch_no"])
        self.assertEqual({r["leaf"] for r in rows}, {"L1", "L2"})
        self.assertEqual(dbatch.count_batches(self.conn), 1)
        # 发布不递增台账版本
        self.assertEqual(db.current_version(self.conn), 2)

    def test_stale_base_rejects_publish_without_batch(self):
        with self.assertRaises(StalePublishError):
            dbatch.publish_day(self.conn, "1970-01-01", base_version=1)
        self.assertEqual(dbatch.count_batches(self.conn), 0)
        with self.assertRaises(DataError):
            dbatch.publish_day(self.conn, "bad-date", self.version)
        with self.assertRaises(DataError):
            dbatch.publish_day(self.conn, "1970-01-01", "not-a-version")

    def test_same_day_new_version_and_old_batch_immutable(self):
        b1 = self._publish()
        self.assertEqual(b1["batch_no"], "D19700101-001")
        # 台账更正 X：[0,100) -> [0,30)，版本 3
        from app.web import correct_outage
        v3 = correct_outage(self.conn, "X", "A", 0, 30)
        self.assertEqual(v3, 3)
        # 旧批原明细不变
        old_rows = dbatch.get_batch_rows(self.conn, b1["batch_no"])
        old_l1 = next(r for r in old_rows if r["leaf"] == "L1")
        self.assertEqual((old_l1["outage_minutes"], old_l1["household_minutes"]),
                         (200, 20_000))
        # 用旧版本号提交 -> 退回
        with self.assertRaises(StalePublishError):
            dbatch.publish_day(self.conn, "1970-01-01", base_version=2)
        # 用新版本发布同日第二版
        b2 = dbatch.publish_day(self.conn, "1970-01-01", base_version=3)
        self.assertEqual(b2["batch_no"], "D19700101-002")
        self.assertEqual(b2["seq"], 2)
        self.assertEqual(b2["ledger_version"], 3)
        self.assertNotEqual(b1["ledger_fingerprint"], b2["ledger_fingerprint"])
        new_rows = dbatch.get_batch_rows(self.conn, b2["batch_no"])
        new_l1 = next(r for r in new_rows if r["leaf"] == "L1")
        # X[0,30) 与 Y[50,200) 之间 [30,50) 恢复：并集 30+150=180
        self.assertEqual((new_l1["outage_minutes"], new_l1["household_minutes"]),
                         (180, 18_000))
        # 旧批依旧是原口径
        old_rows_again = dbatch.get_batch_rows(self.conn, b1["batch_no"])
        old_l1_again = next(r for r in old_rows_again if r["leaf"] == "L1")
        self.assertEqual(old_l1_again["household_minutes"], 20_000)
        # 序号在日期内递增；另一天从 001 开始
        b_other = dbatch.publish_day(self.conn, "1970-01-02", base_version=3)
        self.assertEqual(b_other["batch_no"], "D19700102-001")

    def _recon(self, start, end, refs):
        return dbatch.create_reconciliation(self.conn, start, end, refs)

    def test_reconcile_missing_days_withholds_diff(self):
        b1 = self._publish()
        recon = self._recon("1970-01-01", "1970-01-03", [b1["batch_no"]])
        self.assertEqual(recon["status"], "missing_days")
        self.assertEqual(recon["missing_days"],
                         ["1970-01-02", "1970-01-03"])
        self.assertIsNone(recon["result"])
        # 钉住状态仍记录了 01-01 的最新批
        day1 = recon["state"]["days"][0]
        self.assertEqual(day1["latest_batch_no"], "D19700101-001")
        self.assertIsNone(recon["state"]["days"][1]["latest_batch_no"])

    def test_reconcile_exact_match_zero_diff(self):
        b1 = self._publish()
        recon = self._recon("1970-01-01", "1970-01-01", [b1["batch_no"]])
        self.assertEqual(recon["status"], "complete")
        self.assertEqual(recon["result"]["totals"],
                         {"latest_household_minutes": 26_000,
                          "booked_household_minutes": 26_000,
                          "adjust_household_minutes": 0})
        self.assertTrue(all(r["adjust_household_minutes"] == 0
                           for r in recon["result"]["rows"]))

    def test_reconcile_duplicate_batch_counts_twice(self):
        b1 = self._publish()
        recon = self._recon("1970-01-01", "1970-01-01",
                            [b1["batch_no"], b1["batch_no"]])
        totals = recon["result"]["totals"]
        self.assertEqual(totals["latest_household_minutes"], 26_000)
        self.assertEqual(totals["booked_household_minutes"], 52_000)
        self.assertEqual(totals["adjust_household_minutes"], -26_000)
        self.assertEqual(
            recon["result"]["diagnostics"]["duplicate_entries"],
            {"D19700101-001": 2})

    def test_reconcile_old_and_new_versions_mixed(self):
        b1 = self._publish()
        from app.web import correct_outage
        correct_outage(self.conn, "X", "A", 0, 30)
        b2 = dbatch.publish_day(self.conn, "1970-01-01", base_version=3)
        # 同一天新旧两批都入账：最新只取 b2，入账为 b1+b2
        recon = self._recon("1970-01-01", "1970-01-01",
                            [b1["batch_no"], b2["batch_no"]])
        totals = recon["result"]["totals"]
        self.assertEqual(totals["latest_household_minutes"], 24_000)
        self.assertEqual(totals["booked_household_minutes"], 50_000)
        self.assertEqual(totals["adjust_household_minutes"], -26_000)
        non_latest = recon["result"]["diagnostics"]["non_latest_entries"]
        self.assertEqual([e["batch_no"] for e in non_latest],
                         ["D19700101-001"])

    def test_reconcile_old_batch_only_shows_adjustment(self):
        b1 = self._publish()
        from app.web import correct_outage
        correct_outage(self.conn, "X", "A", 0, 30)
        b2 = dbatch.publish_day(self.conn, "1970-01-01", base_version=3)
        # 账上只入了旧批 b1，最新是 b2
        recon = self._recon("1970-01-01", "1970-01-01", [b1["batch_no"]])
        by_leaf = {r["leaf"]: r for r in recon["result"]["rows"]}
        self.assertEqual(by_leaf["L1"]["latest_household_minutes"], 18_000)
        self.assertEqual(by_leaf["L1"]["booked_household_minutes"], 20_000)
        self.assertEqual(by_leaf["L1"]["adjust_household_minutes"], -2_000)
        self.assertEqual(by_leaf["L2"]["adjust_household_minutes"], 0)
        # b2 发布后再建对账则零差额
        recon2 = self._recon("1970-01-01", "1970-01-01", [b2["batch_no"]])
        self.assertEqual(recon2["result"]["totals"]["adjust_household_minutes"], 0)

    def test_reconcile_pins_state_against_later_publish(self):
        b1 = self._publish()
        recon = self._recon("1970-01-01", "1970-01-01", [b1["batch_no"]])
        rid = recon["recon_id"]
        # 之后同日又发一版（台账未变，内容相同）
        b3 = dbatch.publish_day(self.conn, "1970-01-01", base_version=self.version)
        self.assertEqual(b3["batch_no"], "D19700101-002")
        saved = dbatch.get_reconciliation(self.conn, rid)
        self.assertEqual(saved["state"]["days"][0]["latest_batch_no"],
                         "D19700101-001")
        self.assertEqual(saved["result"]["totals"]["adjust_household_minutes"], 0)
        # 当前实时最新已是 b3
        latest = dbatch.batches_for_day(self.conn, "1970-01-01")[-1]
        self.assertEqual(latest["batch_no"], "D19700101-002")

    def test_reconcile_validation_errors(self):
        b1 = self._publish()
        with self.assertRaises(DataError):
            self._recon("2025-06-10", "2025-06-01", [b1["batch_no"]])
        with self.assertRaises(DataError):
            self._recon("2025-06-01", "2025-06-02", ["NO-SUCH-BATCH"])
        with self.assertRaises(DataError):
            self._recon("1970-01-02", "1970-01-02", [b1["batch_no"]])  # 批号日期越界
        with self.assertRaises(DataError):
            self._recon("not-a-date", "1970-01-01", [b1["batch_no"]])
        with self.assertRaises(DataError):
            self._recon("1970-01-01", "1970-01-01", [])


class DailyWebTests(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.app = create_app({"TESTING": True, "DATABASE_PATH": self.path,
                               "SECRET_KEY": "test"})
        self.client = self.app.test_client()
        self.conn = db.connect(self.path)
        import_tree(self.conn, fixture_nodes(), "tree.csv")
        import_outages(self.conn, fixture_outages(), "out.csv")

    def tearDown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass

    def test_pages_render(self):
        for path in ["/batches", "/reconcile", "/days/1970-01-01",
                     "/days/2025-06-01", "/"]:
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
        bad = self.client.get("/days/not-a-date")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.client.get("/batches/NOPE").status_code, 404)
        self.assertEqual(self.client.get("/download/batch/NOPE.csv").status_code, 404)
        self.assertEqual(self.client.get("/reconcile/4242").status_code, 404)

    def test_publish_stale_then_fresh_and_downloads_immutable(self):
        # 首次发布（base v2）
        resp = self.client.post("/days/1970-01-01/publish",
                                data={"base_version": "2", "note": "web 首版"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/batches/D19700101-001", resp.headers["Location"])
        # 过期基线（v1）提交 -> 400 退回，且无 D...-002
        stale = self.client.post("/days/1970-01-01/publish",
                                 data={"base_version": "1"})
        self.assertEqual(stale.status_code, 400)
        self.assertIn("台账已变更", stale.get_data(as_text=True))
        self.assertEqual(self.client.get("/batches/D19700101-002").status_code, 404)
        # 页面隐藏域带当前版本 2
        workbench = self.client.get("/days/1970-01-01").get_data(as_text=True)
        self.assertIn('name="base_version" value="2"', workbench)
        # 台账变更：更正 X -> v3
        from app.web import correct_outage
        self.assertEqual(correct_outage(self.conn, "X", "A", 0, 30), 3)
        # 仍用 v2 基线 -> 退回
        stale2 = self.client.post("/days/1970-01-01/publish",
                                  data={"base_version": "2"})
        self.assertEqual(stale2.status_code, 400)
        self.assertIn("当前已提交台账为 v3", stale2.get_data(as_text=True))
        # 旧批 CSV/JSON 仍是原口径
        csv1 = self.client.get("/download/batch/D19700101-001.csv")
        self.assertEqual(csv1.status_code, 200)
        self.assertIn("text/csv", csv1.mimetype)
        self.assertIn(b"L1,100,200,20000", csv1.data)
        js1 = self.client.get("/download/batch/D19700101-001.json")
        self.assertEqual(js1.status_code, 200)
        import json
        payload = json.loads(js1.data)
        self.assertEqual(payload["batch"]["ledger_version"], 2)
        # 用 v3 发布新版
        ok = self.client.post("/days/1970-01-01/publish",
                              data={"base_version": "3", "note": "更正后新版"})
        self.assertEqual(ok.status_code, 302)
        self.assertIn("D19700101-002", ok.headers["Location"])
        csv2 = self.client.get("/download/batch/D19700101-002.csv")
        self.assertIn(b"L1,100,180,18000", csv2.data)
        # 旧批下载未被改写
        csv1_again = self.client.get("/download/batch/D19700101-001.csv")
        self.assertIn(b"L1,100,200,20000", csv1_again.data)
        # 批次详情页可打开
        detail = self.client.get("/batches/D19700101-002")
        self.assertEqual(detail.status_code, 200)
        self.assertIn("D19700101-002", detail.get_data(as_text=True))

    def test_reconcile_web_flow(self):
        self.client.post("/days/1970-01-01/publish", data={"base_version": "2"})
        # 缺日范围
        resp = self.client.post("/reconcile", data={
            "start_date": "1970-01-01", "end_date": "1970-01-03",
            "batch_refs": "D19700101-001"})
        self.assertEqual(resp.status_code, 302)
        rid = resp.headers["Location"].rsplit("/", 1)[-1]
        page = self.client.get(f"/reconcile/{rid}").get_data(as_text=True)
        self.assertIn("1970-01-02", page)
        self.assertIn("暂不给出差额", page)
        self.assertNotIn("应补扣户·分钟", page)  # 缺日时不渲染差额表
        # 完整对账（重复两次）
        resp2 = self.client.post("/reconcile", data={
            "start_date": "1970-01-01", "end_date": "1970-01-01",
            "batch_refs": "D19700101-001\nD19700101-001"})
        self.assertEqual(resp2.status_code, 302)
        rid2 = resp2.headers["Location"].rsplit("/", 1)[-1]
        page2 = self.client.get(f"/reconcile/{rid2}").get_data(as_text=True)
        self.assertIn("-26,000", page2)
        self.assertIn("填写 2 次", page2)
        # 非法批号 -> 400 表单保留输入
        bad = self.client.post("/reconcile", data={
            "start_date": "1970-01-01", "end_date": "1970-01-01",
            "batch_refs": "GHOST"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("批号不存在", bad.get_data(as_text=True))
        self.assertIn("GHOST", bad.get_data(as_text=True))
        # 列表页出现两条记录
        listing = self.client.get("/reconcile").get_data(as_text=True)
        self.assertIn("#1", listing)
        self.assertIn("#2", listing)
        # 日批总览
        batches_page = self.client.get("/batches").get_data(as_text=True)
        self.assertIn("D19700101-001", batches_page)


class SeedDemoTests(unittest.TestCase):
    def test_seed_builds_reproducible_demo_batches(self):
        from app import seed as seed_module
        path = tempfile.mktemp(suffix=".db")
        old_env = os.environ.get("DATABASE_PATH")
        os.environ["DATABASE_PATH"] = path
        try:
            seed_module.seed(force=True)
            conn = db.connect(path)
            try:
                self.assertEqual(dbatch.count_batches(conn), 10)
                b1 = dbatch.get_batch(conn, "D20250603-001")
                b2 = dbatch.get_batch(conn, "D20250603-002")
                self.assertEqual((b1["ledger_version"], b1["total_household_minutes"]),
                                 (1, 417_600))
                self.assertEqual((b2["ledger_version"], b2["total_household_minutes"]),
                                 (2, 561_600))
                refs = [f"D2025060{d}-001" for d in range(1, 3)] + [
                    "D20250603-002"] + [f"D2025060{d}-001" for d in range(4, 10)]
                recon = dbatch.create_reconciliation(
                    conn, "2025-06-01", "2025-06-09", refs)
                self.assertEqual(recon["status"], "complete")
                self.assertEqual(
                    recon["result"]["totals"]["adjust_household_minutes"], 0)
                missing = dbatch.create_reconciliation(
                    conn, "2025-06-01", "2025-06-10", refs)
                self.assertEqual(missing["status"], "missing_days")
                self.assertEqual(missing["missing_days"], ["2025-06-10"])
            finally:
                conn.close()
        finally:
            if old_env is None:
                os.environ.pop("DATABASE_PATH", None)
            else:
                os.environ["DATABASE_PATH"] = old_env
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(path + suffix)
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()

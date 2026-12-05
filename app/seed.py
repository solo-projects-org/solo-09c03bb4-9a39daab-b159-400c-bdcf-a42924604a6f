"""初始化演示数据库（可选）：导入 samples/ 样例台账，并发布一套 UTC 日批。

用法：
  python -m app.seed               # 台账为空才导入样例；尚无日批才补演示批次
  python -m app.seed --force       # 清空台账/日批/对账后完整重建演示数据
  python -m app.seed --no-batches  # 只导入样例台账，不发布日批

演示数据（DATABASE_PATH 指向的 SQLite）：
- 导入 samples/combined.csv：单电源馈线树（9 个末端、1140 户）与 9 张停运单，
  时间覆盖 2025-06-01 ~ 2025-06-25 UTC，含嵌套/跨日/根节点单。
- 发布 2025-06-01 ~ 2025-06-09 每天的首版批次 D2025060D-NNN（依据台账 v1）。
- 若台账仍为初始样例 v1，把 O-2603（A1 分支）起始更正为 2025-06-03 00:00 UTC
  （台账升至 v2），并发布 2025-06-03 的同日新版 D20250603-002；
  旧批 D20250603-001 保留更正前原明细。
- 2025-06-10 故意不发布（当天恰有根节点单 O-2606 全天影响全部 1140 户），
  供“漏导/缺日”对账演示：对账范围 2025-06-01 ~ 2025-06-10 会列出缺日 06-10。

Docker Compose 的容器启动命令会先执行本脚本（幂等），再启动 gunicorn。
"""

from __future__ import annotations

import argparse
import os
from datetime import date

from . import db, daily_batches as dbatch, importer
from .web import apply_combined, correct_outage

SAMPLES_COMBINED = "combined.csv"
DEMO_START = date(2025, 6, 1)
DEMO_END = date(2025, 6, 9)
DEMO_REVISION_DAY = "2025-06-03"
DEMO_REVISE_OUTAGE = "O-2603"
# O-2603 原样例：A1 节点 [29149200=2025-06-03 10:00, 29150640=2025-06-04 10:00)
DEMO_REVISE_ORIG_START = 29149200
DEMO_REVISE_END = 29150640
# 修订后起始 = 2025-06-03 00:00 UTC（当天窗口起点），当天覆盖由 720 分钟变为 1440 分钟
DEMO_REVISE_NEW_START = 29148480


def _samples_dir() -> str:
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples"
    )


def _demo_days():
    count = (DEMO_END - DEMO_START).days + 1
    return [DEMO_START.fromordinal(DEMO_START.toordinal() + i) for i in range(count)]


def seed_demo_batches(conn) -> None:
    """发布演示日批；已有任何批次时整体跳过（保持幂等）。"""
    if dbatch.count_batches(conn) > 0:
        print("已存在日批，跳过演示批次发布。")
        return

    base_version = db.current_version(conn)
    for day in _demo_days():
        batch = dbatch.publish_day(
            conn, day.isoformat(), base_version,
            note="演示数据：月报日批首版",
        )
        print(
            f"  发布 {batch['batch_no']}（{batch['utc_date']}，"
            f"依据台账 v{batch['ledger_version']}，"
            f"户·分钟合计 {batch['total_household_minutes']:,}）"
        )

    row = conn.execute(
        "SELECT node, start_min, end_min, status FROM outages "
        "WHERE outage_id = ?",
        (DEMO_REVISE_OUTAGE,),
    ).fetchone()
    snapshot = db.load_snapshot(conn)
    pristine_sample = (
        snapshot.version == 1
        and row is not None
        and row["status"] == "active"
        and row["node"] == "A1"
        and int(row["start_min"]) == DEMO_REVISE_ORIG_START
        and int(row["end_min"]) == DEMO_REVISE_END
    )
    if not pristine_sample:
        print(
            "当前台账不是初始样例 v1 状态（或 O-2603 已被改动），"
            "跳过脚本化台账修订与 2025-06-03 第二版；6/1–6/9 首版已按当前台账发布。"
        )
        return

    version = correct_outage(
        conn, DEMO_REVISE_OUTAGE, "A1",
        DEMO_REVISE_NEW_START, DEMO_REVISE_END,
    )
    print(
        f"演示台账修订：{DEMO_REVISE_OUTAGE} 起始更正为 "
        f"{DEMO_REVISE_NEW_START}（2025-06-03 00:00 UTC），台账版本 v{version}。"
    )
    batch2 = dbatch.publish_day(
        conn, DEMO_REVISION_DAY, version,
        note="演示数据：O-2603 起始更正后发布的同日新版；旧批 D20250603-001 保留",
    )
    print(
        f"  发布同日新版 {batch2['batch_no']}（依据台账 v{batch2['ledger_version']}，"
        f"户·分钟合计 {batch2['total_household_minutes']:,}）"
    )


def seed(force: bool = False, with_batches: bool = True) -> int:
    path = db.database_path()
    conn = db.connect(path)
    try:
        if force:
            with db.write_transaction(conn):
                for table in (
                    "day_batch_leaves", "day_batches", "reconciliations",
                    "outage_history", "imports", "outages", "tree_nodes",
                ):
                    conn.execute(f"DELETE FROM {table}")
                conn.execute(
                    "DELETE FROM sqlite_sequence WHERE name IN "
                    "('outage_history', 'imports', 'reconciliations')"
                )
            print("已清空台账、日批与对账记录。")

        if db.has_any_outages(conn) or db.tree_exists(conn):
            print("台账已有数据，跳过样例导入。")
        else:
            csv_path = os.path.join(_samples_dir(), SAMPLES_COMBINED)
            with open(csv_path, encoding="utf-8") as fh:
                text = fh.read()
            tree, outages = importer.parse_combined_csv(text, SAMPLES_COMBINED)
            version = apply_combined(
                conn, tree.nodes, outages.outages, SAMPLES_COMBINED
            )
            print(f"样例台账已导入：{SAMPLES_COMBINED}，台账版本 v{version}。")

        if with_batches:
            print("开始发布演示 UTC 日批（2025-06-01 ~ 2025-06-09）…")
            seed_demo_batches(conn)

        print(f"完成：当前台账版本 v{db.current_version(conn)}，"
              f"日批 {dbatch.count_batches(conn)} 个，"
              f"对账 {conn.execute('SELECT COUNT(*) AS n FROM reconciliations').fetchone()['n']} 条。")
        return db.current_version(conn)
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true",
                        help="清空台账/日批/对账后完整重建演示数据")
    parser.add_argument("--no-batches", action="store_true",
                        help="只导入样例台账，不发布演示日批")
    args = parser.parse_args()
    seed(force=args.force, with_batches=not args.no_batches)


if __name__ == "__main__":
    main()

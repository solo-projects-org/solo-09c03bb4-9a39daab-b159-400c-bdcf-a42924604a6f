"""UTC 日批发布与月度对账（纯计算 + SQLite 持久化服务）。

业务口径（对应交付需求）：

1. 网页按 UTC 日发布“逐末端明细”批次（day_batches / day_batch_leaves）。
   计算时使用**同一份已提交台账快照**：对每个末端，沿 leaf → … → root 路径
   收集所有**生效**停运单与当天 UTC 窗口 ``[D 00:00, D+1 00:00)`` 的交集，
   区间合并去重后得到当天失电分钟，再乘以**该批所依据台账版本中的末端户数**。
2. 同一 UTC 日可多次发布，每次生成全局唯一、按日递增序号的批号
   （``DYYYYMMDD-NNN``）；批次明细行在发布时落库，之后台账再变也不改写，
   旧批永远可按批号下载原明细。
3. 发布表单携带打开页面时的台账版本 ``base_version``；提交时若当前台账版本
   已不同，说明台账已变，本次发布退回（StalePublishError），不产生批次；
   已发布批次照常查询/下载。
4. 对账（reconciliations）：对账员填首尾 UTC 日期与实际入账批号序列
   （同一批号入账几次就出现几次，重复保留）。一次对账在创建时钉住一份
   已发布状态（每日最新批号），结果按末端列
   ``各日最新批次合计户分钟 − 实际入账合计户分钟 = 应补扣户分钟``。
   范围内只要有一天没有任何已发布批次，就列出缺日且暂不给差额。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

from . import db, intervals as iv
from .outage_logic import DataError, Tree

# ---------------------------------------------------------------- 日期/分钟

EPOCH_DATE = date(1970, 1, 1)
DAY_MINUTES = 24 * 60
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REF_SPLIT = re.compile(r"[\s,;，；、]+")
MAX_RANGE_DAYS = 370


class StalePublishError(DataError):
    """发布提交时台账版本与发布页所依据的版本不一致（台账已变，发布退回）。"""


def parse_utc_date(value: object) -> date:
    """严格解析 ``YYYY-MM-DD``（UTC 日历日）。"""
    text = str(value or "").strip()
    if not DATE_PATTERN.match(text):
        raise DataError(f"日期格式应为 YYYY-MM-DD（UTC 日），实际为 {value!r}")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise DataError(f"非法 UTC 日期：{text!r}") from None


def date_to_day_start_minute(day: date) -> int:
    return (day - EPOCH_DATE).days * DAY_MINUTES


def day_bounds(day: date) -> Tuple[int, int]:
    start = date_to_day_start_minute(day)
    return start, start + DAY_MINUTES


def iso_day(value: object) -> str:
    return parse_utc_date(value).isoformat()


# ---------------------------------------------------------------- 纯计算

def compute_day_rows(
    tree: Tree,
    outages: Sequence,
    day: date,
) -> List[dict]:
    """计算某 UTC 日每个末端的合并去重失电分钟与户·分钟。

    ``outages`` 应为该台账快照中的**生效**停运单（Outage 列表）。
    返回按末端名排序的行字典列表，每行含：
    leaf / households（该版户数）/ outage_minutes（合并去重后分钟）/
    household_minutes / intervals（合并后当天区间）/ contributions
    （每张路径上生效单落在当天的区间，供审计与下载）。
    """
    day_start, day_end = day_bounds(day)
    window = [(day_start, day_end)]
    rows: List[dict] = []
    for leaf in sorted(tree.leaves()):
        path = tree.path_to_root(leaf)
        contributions: Dict[str, dict] = {}
        merged_sets: List[List[iv.Interval]] = []
        for node in path:
            for outage in outages:
                if outage.node != node:
                    continue
                spans = iv.intersect([outage.span], window)
                if not spans:
                    continue
                contributions[outage.outage_id] = {
                    "outage_id": outage.outage_id,
                    "node": outage.node,
                    "intervals": [list(span) for span in spans],
                }
                merged_sets.append(spans)
        merged = iv.normalize(iv.union(merged_sets))
        minutes = iv.total_length(merged)
        households = tree.household_count(leaf)
        rows.append({
            "leaf": leaf,
            "households": int(households),
            "outage_minutes": int(minutes),
            "household_minutes": int(households * minutes),
            "intervals": [list(span) for span in merged],
            "contributions": [
                contributions[oid] for oid in sorted(contributions)
            ],
        })
    return rows


def ledger_fingerprint(snapshot: db.LedgerSnapshot) -> str:
    """已提交台账中影响日明细的内容指纹（树 + 生效停运单，规范 JSON + sha256）。"""
    payload = {
        "nodes": sorted(
            (n["node"], n["parent"] or "", int(n["households"]))
            for n in snapshot.nodes
        ),
        "active_outages": sorted(
            (
                o["outage_id"], o["node"],
                int(o["start_min"]), int(o["end_min"]),
            )
            for o in snapshot.active_outages
        ),
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 批次持久化

def get_batch(conn, batch_no: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT batch_no, utc_date, seq, ledger_version, ledger_fingerprint, "
        "total_leaf_minutes, total_household_minutes, leaf_count, note, created_at "
        "FROM day_batches WHERE batch_no = ?",
        (batch_no,),
    ).fetchone()
    if row is None:
        return None
    batch = dict(row)
    batch["fingerprint_short"] = batch["ledger_fingerprint"][:12]
    return batch


def get_batch_rows(conn, batch_no: str) -> List[dict]:
    rows = conn.execute(
        "SELECT leaf, households, outage_minutes, household_minutes, "
        "intervals_json, contributions_json "
        "FROM day_batch_leaves WHERE batch_no = ? ORDER BY leaf",
        (batch_no,),
    ).fetchall()
    result: List[dict] = []
    for row in rows:
        item = dict(row)
        item["intervals"] = json.loads(item.pop("intervals_json") or "[]")
        item["contributions"] = json.loads(item.pop("contributions_json") or "[]")
        result.append(item)
    return result


def list_batches(conn, limit: int = 1000) -> List[dict]:
    rows = conn.execute(
        "SELECT batch_no, utc_date, seq, ledger_version, ledger_fingerprint, "
        "total_leaf_minutes, total_household_minutes, leaf_count, note, created_at "
        "FROM day_batches ORDER BY utc_date DESC, seq DESC, batch_no DESC LIMIT ?",
        (limit,),
    ).fetchall()
    batches = []
    for row in rows:
        batch = dict(row)
        batch["fingerprint_short"] = batch["ledger_fingerprint"][:12]
        batches.append(batch)
    return batches


def batches_for_day(conn, date_text: str) -> List[dict]:
    date_str = iso_day(date_text)
    rows = conn.execute(
        "SELECT batch_no, utc_date, seq, ledger_version, ledger_fingerprint, "
        "total_leaf_minutes, total_household_minutes, leaf_count, note, created_at "
        "FROM day_batches WHERE utc_date = ? ORDER BY seq ASC, batch_no ASC",
        (date_str,),
    ).fetchall()
    return [dict(row) for row in rows]


def count_batches(conn) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM day_batches").fetchone()["n"])


def publish_day(
    conn,
    date_text: object,
    base_version: object,
    note: Optional[str] = None,
) -> dict:
    """基于当前已提交台账发布某 UTC 日的逐末端明细批次。

    乐观校验：``base_version`` 必须等于当前台账版本，否则抛
    :class:`StalePublishError` 且不写任何批次。
    """
    day = parse_utc_date(date_text)
    date_str = day.isoformat()

    snapshot = db.load_snapshot(conn)
    if snapshot.tree is None:
        raise DataError("台账尚未导入馈线树，无法发布日明细")
    try:
        base = int(base_version)
    except (TypeError, ValueError):
        raise DataError(
            "发布请求缺少有效的台账版本号（base_version），请从发布页重新提交"
        ) from None
    if base != snapshot.version:
        raise StalePublishError(
            f"台账已变更：打开发布页时依据的是台账 v{base}，"
            f"当前已提交台账为 v{snapshot.version}。本次发布已退回，"
            "请查看最新预览并重新发布。"
        )

    rows = compute_day_rows(
        snapshot.tree, snapshot.active_logic_outages(), day
    )
    fingerprint = ledger_fingerprint(snapshot)
    total_leaf_minutes = sum(r["outage_minutes"] for r in rows)
    total_hm = sum(r["household_minutes"] for r in rows)
    now = db.utc_now()
    note_value = (note or "").strip() or None

    with db.write_transaction(conn):
        # 事务内再校验一次，闭合“读预览后、提交前”的并发窗口。
        current_version = db.current_version(conn)
        if current_version != base:
            raise StalePublishError(
                f"台账已变更：发布依据 v{base}，提交时台账已为 v{current_version}。"
                "本次发布已退回，请刷新发布页后重试。"
            )
        seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq "
            "FROM day_batches WHERE utc_date = ?",
            (date_str,),
        ).fetchone()
        seq = int(seq_row["next_seq"])
        batch_no = f"D{day.strftime('%Y%m%d')}-{seq:03d}"
        conn.execute(
            "INSERT INTO day_batches ("
            "batch_no, utc_date, seq, ledger_version, ledger_fingerprint, "
            "total_leaf_minutes, total_household_minutes, leaf_count, note, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                batch_no, date_str, seq, snapshot.version, fingerprint,
                total_leaf_minutes, total_hm, len(rows), note_value, now,
            ),
        )
        conn.executemany(
            "INSERT INTO day_batch_leaves ("
            "batch_no, leaf, households, outage_minutes, household_minutes, "
            "intervals_json, contributions_json"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    batch_no, r["leaf"], r["households"], r["outage_minutes"],
                    r["household_minutes"],
                    json.dumps(r["intervals"], separators=(",", ":")),
                    json.dumps(r["contributions"], ensure_ascii=False,
                               separators=(",", ":")),
                )
                for r in rows
            ],
        )
    batch = get_batch(conn, batch_no)
    assert batch is not None
    return batch


# ---------------------------------------------------------------- 对账

def parse_batch_refs(text: Optional[str]) -> List[str]:
    """把对账员填写的批号文本拆成有序序列；重复批号原样保留（入账几次算几次）。"""
    if not text:
        return []
    return [token.strip().upper() for token in REF_SPLIT.split(text.strip())
            if token.strip()]


def _date_list(start: date, end: date) -> List[str]:
    count = (end - start).days + 1
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


def get_reconciliation(conn, recon_id: int) -> Optional[dict]:
    row = conn.execute(
        "SELECT recon_id, start_date, end_date, status, missing_days_json, "
        "state_json, entries_json, result_json, created_at "
        "FROM reconciliations WHERE recon_id = ?",
        (recon_id,),
    ).fetchone()
    if row is None:
        return None
    recon = dict(row)
    recon["missing_days"] = json.loads(recon.pop("missing_days_json") or "[]")
    recon["state"] = json.loads(recon.pop("state_json") or "{}")
    recon["entries"] = json.loads(recon.pop("entries_json") or "[]")
    result_raw = recon.pop("result_json")
    recon["result"] = json.loads(result_raw) if result_raw else None
    return recon


def list_reconciliations(conn, limit: int = 50) -> List[dict]:
    rows = conn.execute(
        "SELECT recon_id, start_date, end_date, status, missing_days_json, "
        "result_json, created_at FROM reconciliations "
        "ORDER BY recon_id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["missing_days"] = json.loads(item.pop("missing_days_json") or "[]")
        result_raw = item.pop("result_json")
        item["totals"] = (
            json.loads(result_raw).get("totals") if result_raw else None
        )
        result.append(item)
    return result


def create_reconciliation(
    conn,
    start_text: object,
    end_text: object,
    refs: Sequence[str],
) -> dict:
    """创建一次对账，钉住当前已发布状态并计算逐末端应补扣户分钟。

    - 批号序列保留重复（同一批入账几次就填几次）。
    - 批号不存在 / 批号日期越界 / 日期非法均抛 DataError，不建记录。
    - 范围内存在未发布日期时，落一条 ``missing_days`` 记录并返回，
      结果中不含差额。
    """
    start = parse_utc_date(start_text)
    end = parse_utc_date(end_text)
    if start > end:
        raise DataError("对账开始日期不能晚于结束日期")
    days = _date_list(start, end)
    if len(days) > MAX_RANGE_DAYS:
        raise DataError(f"对账范围不能超过 {MAX_RANGE_DAYS} 天")
    if not refs:
        raise DataError(
            "请填写范围内实际入账的批号：每行一个批号；"
            "同一批入账几次就重复填写几次。"
        )

    start_iso, end_iso = start.isoformat(), end.isoformat()

    # 一次对账只用同一份已发布状态：所有读取放在同一个只读事务里。
    with db.read_transaction(conn):
        entries: List[dict] = []
        batch_cache: Dict[str, dict] = {}
        for order, raw_ref in enumerate(refs, start=1):
            ref = str(raw_ref).strip().upper()
            batch = batch_cache.get(ref)
            if batch is None:
                batch = get_batch(conn, ref)
                if batch is None:
                    raise DataError(
                        f"第 {order} 个批号不存在：{str(raw_ref).strip()!r}；"
                        "请核对批号，或先在“日批发布”中发布该日明细。"
                    )
                batch_cache[ref] = batch
            if not (start_iso <= batch["utc_date"] <= end_iso):
                raise DataError(
                    f"批号 {batch['batch_no']} 的发布日为 {batch['utc_date']}，"
                    f"不在对账范围 {start_iso} 至 {end_iso} 内。"
                )
            entries.append({
                "order": order,
                "raw_ref": str(raw_ref).strip(),
                "batch_no": batch["batch_no"],
                "utc_date": batch["utc_date"],
                "seq": batch["seq"],
                "ledger_version": batch["ledger_version"],
                "total_household_minutes": batch["total_household_minutes"],
            })

        batch_rows = conn.execute(
            "SELECT batch_no, utc_date, seq, ledger_version, "
            "total_household_minutes, created_at "
            "FROM day_batches WHERE utc_date BETWEEN ? AND ? "
            "ORDER BY utc_date, seq",
            (start_iso, end_iso),
        ).fetchall()
        batches_in_range = [dict(r) for r in batch_rows]
        by_day: Dict[str, List[dict]] = defaultdict(list)
        for batch in batches_in_range:
            by_day[batch["utc_date"]].append(batch)
        latest_by_day: Dict[str, dict] = {
            day: max(items, key=lambda b: (int(b["seq"]), b["created_at"]))
            for day, items in by_day.items()
        }
        missing_days = [day for day in days if day not in by_day]

        state = {
            "start_date": start_iso,
            "end_date": end_iso,
            "pinned_at": db.utc_now(),
            "days": [
                {
                    "date": day,
                    "batch_count": len(by_day.get(day, [])),
                    "batch_numbers": [b["batch_no"] for b in by_day.get(day, [])],
                    "latest_batch_no": latest_by_day[day]["batch_no"]
                    if day in latest_by_day else None,
                    "latest_seq": latest_by_day[day]["seq"]
                    if day in latest_by_day else None,
                    "latest_ledger_version": latest_by_day[day]["ledger_version"]
                    if day in latest_by_day else None,
                }
                for day in days
            ],
        }

        result: Optional[dict] = None
        status = "complete"
        if missing_days:
            status = "missing_days"
        else:
            latest_hm: Dict[str, int] = defaultdict(int)
            latest_minutes: Dict[str, int] = defaultdict(int)
            for day in days:
                latest_no = latest_by_day[day]["batch_no"]
                for row in get_batch_rows(conn, latest_no):
                    latest_hm[row["leaf"]] += int(row["household_minutes"])
                    latest_minutes[row["leaf"]] += int(row["outage_minutes"])

            booked_hm: Dict[str, int] = defaultdict(int)
            booked_count: Counter = Counter()
            for entry in entries:
                booked_count[entry["batch_no"]] += 1
                for row in get_batch_rows(conn, entry["batch_no"]):
                    booked_hm[row["leaf"]] += int(row["household_minutes"])

            leaves = sorted(set(latest_hm) | set(booked_hm))
            result_rows = [
                {
                    "leaf": leaf,
                    "latest_household_minutes": int(latest_hm.get(leaf, 0)),
                    "booked_household_minutes": int(booked_hm.get(leaf, 0)),
                    "adjust_household_minutes": int(
                        latest_hm.get(leaf, 0) - booked_hm.get(leaf, 0)
                    ),
                    "latest_outage_minutes": int(latest_minutes.get(leaf, 0)),
                }
                for leaf in leaves
            ]
            latest_total = sum(r["latest_household_minutes"] for r in result_rows)
            booked_total = sum(r["booked_household_minutes"] for r in result_rows)
            duplicate_entries = {
                no: count for no, count in booked_count.items() if count > 1
            }
            non_latest_entries: List[dict] = []
            for entry in entries:
                latest_no = latest_by_day[entry["utc_date"]]["batch_no"]
                if entry["batch_no"] != latest_no:
                    non_latest_entries.append({
                        "order": entry["order"],
                        "batch_no": entry["batch_no"],
                        "date": entry["utc_date"],
                        "latest_batch_no": latest_no,
                    })
            booked_days = {e["utc_date"] for e in entries}
            days_without_booking = [d for d in days if d not in booked_days]
            result = {
                "rows": result_rows,
                "totals": {
                    "latest_household_minutes": latest_total,
                    "booked_household_minutes": booked_total,
                    "adjust_household_minutes": latest_total - booked_total,
                },
                "diagnostics": {
                    "duplicate_entries": duplicate_entries,
                    "non_latest_entries": non_latest_entries,
                    "days_without_booking": days_without_booking,
                },
            }

        now = db.utc_now()

    # 读取事务已提交；插入对账记录使用独立写事务（记录内容已在同一只读快照上算定）。
    with db.write_transaction(conn):
        cursor = conn.execute(
            "INSERT INTO reconciliations ("
            "start_date, end_date, status, missing_days_json, state_json, "
            "entries_json, result_json, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                start_iso, end_iso, status,
                json.dumps(missing_days, ensure_ascii=False),
                json.dumps(state, ensure_ascii=False),
                json.dumps(entries, ensure_ascii=False),
                json.dumps(result, ensure_ascii=False) if result else None,
                now,
            ),
        )
        recon_id = int(cursor.lastrowid)
    recon = get_reconciliation(conn, recon_id)
    assert recon is not None
    return recon

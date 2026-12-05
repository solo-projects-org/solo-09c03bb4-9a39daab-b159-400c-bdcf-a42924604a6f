"""Flask Web 应用：停运单复电核算台账。"""

from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from werkzeug.exceptions import HTTPException

from flask import (
    Flask, Response, abort, flash, redirect, render_template, request,
    url_for,
)

from . import daily_batches as dbatch
from . import db, importer, intervals as iv
from .outage_logic import (
    DataError, Outage, Tree, analyze_outage, check_tree, validate_all,
)

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------- formatting

def minute_to_utc(minute: int) -> str:
    return (EPOCH + timedelta(minutes=int(minute))).strftime("%Y-%m-%d %H:%M UTC")


def duration_label(minutes: int) -> str:
    minutes = int(minutes)
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    parts: List[str] = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if mins:
        parts.append(f"{mins}分钟")
    if not parts:
        parts.append("0分钟")
    return "".join(parts)


def household_minutes_label(value: int) -> str:
    return f"{int(value):,} 户·分钟"


def number_label(value: object) -> str:
    """纯整数千分位（用于差额表，负号保留）。"""
    return f"{int(value):,}"


def signed_number_label(value: object) -> str:
    number = int(value)
    return f"+{number:,}" if number > 0 else f"{number:,}"


# ---------------------------------------------------------------- ledger ops

def _existing_outages(conn: sqlite3.Connection) -> List[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT outage_id, node, start_min, end_min, status, revision FROM outages"
    )]


def _logic_outages(rows: Sequence[dict]) -> List[Outage]:
    return [
        Outage(r["outage_id"], r["node"], int(r["start_min"]), int(r["end_min"]))
        for r in rows
        if r.get("status", "active") == "active"
    ]


def _history_insert(
    conn: sqlite3.Connection,
    outage_id: str,
    action: str,
    ledger_version: int,
    from_row: Optional[dict] = None,
    to_row: Optional[dict] = None,
    note: Optional[str] = None,
) -> None:
    conn.execute(
        "INSERT INTO outage_history (outage_id, action, from_node, from_start, from_end, "
        "to_node, to_start, to_end, ledger_version, created_at, note) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            outage_id,
            action,
            from_row["node"] if from_row else None,
            int(from_row["start_min"]) if from_row else None,
            int(from_row["end_min"]) if from_row else None,
            to_row["node"] if to_row else None,
            int(to_row["start_min"]) if to_row else None,
            int(to_row["end_min"]) if to_row else None,
            ledger_version,
            db.utc_now(),
            note,
        ),
    )


def import_tree(conn: sqlite3.Connection, nodes: Sequence[dict], filename: str) -> int:
    tree = importer.tree_from_nodes(nodes)
    check_tree(tree)
    existing = _existing_outages(conn)
    validate_all(tree, _logic_outages(existing))
    for row in existing:
        if row["status"] == "active" and row["node"] not in tree.parent:
            raise DataError(f"现有停运单 {row['outage_id']} 引用了新树中不存在的节点 {row['node']}")
    with db.write_transaction(conn):
        conn.execute("DELETE FROM tree_nodes")
        conn.executemany(
            "INSERT INTO tree_nodes (node, parent, households) VALUES (?, ?, ?)",
            [(n["node"], n["parent"], int(n["households"])) for n in nodes],
        )
        version = db.bump_version(conn)
        db.record_import(conn, "tree", filename, version, {
            "nodes": len(nodes),
            "leaves": len(tree.leaves()),
            "households": sum(tree.household_count(leaf) for leaf in tree.leaves()),
        })
    return version


def import_outages(conn: sqlite3.Connection, rows: Sequence[dict], filename: str,
                   kind: str = "outage") -> int:
    if not db.tree_exists(conn):
        raise DataError("请先导入馈线树，再导入停运单")
    snapshot_nodes = [dict(r) for r in conn.execute(
        "SELECT node, parent, households FROM tree_nodes"
    )]
    tree = importer.tree_from_nodes(snapshot_nodes)
    check_tree(tree)

    existing = {r["outage_id"]: r for r in _existing_outages(conn)}
    merged = {oid: dict(r) for oid, r in existing.items()}
    incoming: Dict[str, dict] = {}
    for row in rows:
        oid = row["outage_id"]
        if oid in incoming:
            raise DataError(f"导入数据中单号重复：{oid}")
        incoming[oid] = row
        merged[oid] = {
            "outage_id": oid,
            "node": row["node"],
            "start_min": int(row["start_min"]),
            "end_min": int(row["end_min"]),
            "status": "active",
        }
    validate_all(tree, _logic_outages(merged.values()))

    now = db.utc_now()
    added = 0
    updated = 0
    with db.write_transaction(conn):
        for oid, row in incoming.items():
            previous = existing.get(oid)
            if previous is None:
                conn.execute(
                    "INSERT INTO outages (outage_id, node, start_min, end_min, status, "
                    "revision, created_at, updated_at) VALUES (?, ?, ?, ?, 'active', 1, ?, ?)",
                    (oid, row["node"], int(row["start_min"]), int(row["end_min"]), now, now),
                )
                added += 1
            else:
                if previous["status"] == "active" and (
                    previous["node"], int(previous["start_min"]), int(previous["end_min"])
                ) == (row["node"], int(row["start_min"]), int(row["end_min"])):
                    continue
                conn.execute(
                    "UPDATE outages SET node = ?, start_min = ?, end_min = ?, status = 'active', "
                    "revision = revision + 1, updated_at = ? WHERE outage_id = ?",
                    (row["node"], int(row["start_min"]), int(row["end_min"]), now, oid),
                )
                updated += 1
        if not added and not updated:
            return db.current_version(conn)
        version = db.bump_version(conn)
        for oid, row in incoming.items():
            previous = existing.get(oid)
            if previous is None:
                _history_insert(conn, oid, "import_add", version,
                                to_row=row, note=filename or None)
            elif updated:
                if (previous["node"], int(previous["start_min"]), int(previous["end_min"])) != (
                    row["node"], int(row["start_min"]), int(row["end_min"])
                ) or previous["status"] != "active":
                    _history_insert(conn, oid, "import_update", version,
                                    from_row=previous, to_row=row, note=filename or None)
        db.record_import(conn, kind, filename, version, {
            "added": added, "updated": updated, "received": len(incoming),
        })
    return version


def correct_outage(conn: sqlite3.Connection, outage_id: str, node: str,
                   start: int, end: int) -> int:
    existing = {r["outage_id"]: r for r in _existing_outages(conn)}
    if outage_id not in existing:
        raise KeyError(outage_id)
    previous = existing[outage_id]
    if not node:
        raise DataError("节点不能为空")
    if end <= start:
        raise DataError("止分钟必须大于起分钟")

    snapshot_nodes = [dict(r) for r in conn.execute(
        "SELECT node, parent, households FROM tree_nodes"
    )]
    if not snapshot_nodes:
        raise DataError("台账尚未导入馈线树")
    tree = importer.tree_from_nodes(snapshot_nodes)
    check_tree(tree)
    candidate = dict(previous)
    candidate.update({"node": node, "start_min": int(start), "end_min": int(end)})
    candidate["status"] = "active"
    merged = {oid: dict(r) for oid, r in existing.items()}
    merged[outage_id] = candidate
    validate_all(tree, _logic_outages(merged.values()))

    now = db.utc_now()
    with db.write_transaction(conn):
        conn.execute(
            "UPDATE outages SET node = ?, start_min = ?, end_min = ?, status = 'active', "
            "revision = revision + 1, updated_at = ? WHERE outage_id = ?",
            (node, int(start), int(end), now, outage_id),
        )
        version = db.bump_version(conn)
        _history_insert(conn, outage_id, "correct", version,
                        from_row=previous, to_row=candidate)
    return version


def withdraw_outage(conn: sqlite3.Connection, outage_id: str, note: Optional[str] = None) -> int:
    existing = {r["outage_id"]: r for r in _existing_outages(conn)}
    if outage_id not in existing:
        raise KeyError(outage_id)
    previous = existing[outage_id]
    if previous["status"] != "active":
        raise DataError(f"停运单 {outage_id} 已撤回")
    now = db.utc_now()
    with db.write_transaction(conn):
        conn.execute(
            "UPDATE outages SET status = 'withdrawn', revision = revision + 1, updated_at = ? "
            "WHERE outage_id = ?",
            (now, outage_id),
        )
        version = db.bump_version(conn)
        _history_insert(conn, outage_id, "withdraw", version, from_row=previous,
                        to_row={**previous, "status": "withdrawn"}, note=note)
    return version


def apply_combined(
    conn: sqlite3.Connection,
    nodes: Sequence[dict],
    outages: Sequence[dict],
    filename: str,
) -> int:
    """在一个事务内替换馈线树并合并停运单（按单号更新/新增，保留未列出的单）。"""
    tree = importer.tree_from_nodes(nodes)
    check_tree(tree)
    existing = {r["outage_id"]: r for r in _existing_outages(conn)}
    incoming: Dict[str, dict] = {}
    merged = {oid: dict(r) for oid, r in existing.items()}
    for row in outages:
        oid = row["outage_id"]
        if oid in incoming:
            raise DataError(f"导入数据中单号重复：{oid}")
        incoming[oid] = row
        merged[oid] = {
            "outage_id": oid,
            "node": row["node"],
            "start_min": int(row["start_min"]),
            "end_min": int(row["end_min"]),
            "status": "active",
        }
    validate_all(tree, _logic_outages(merged.values()))
    for oid, row in existing.items():
        if row["node"] not in tree.parent:
            raise DataError(f"现有停运单 {oid} 引用了新树中不存在的节点 {row['node']}")

    now = db.utc_now()
    with db.write_transaction(conn):
        conn.execute("DELETE FROM tree_nodes")
        conn.executemany(
            "INSERT INTO tree_nodes (node, parent, households) VALUES (?, ?, ?)",
            [(n["node"], n["parent"], int(n["households"])) for n in nodes],
        )
        added = updated = 0
        for oid, row in incoming.items():
            previous = existing.get(oid)
            if previous is None:
                conn.execute(
                    "INSERT INTO outages (outage_id, node, start_min, end_min, status, "
                    "revision, created_at, updated_at) VALUES (?, ?, ?, ?, 'active', 1, ?, ?)",
                    (oid, row["node"], int(row["start_min"]), int(row["end_min"]), now, now),
                )
                added += 1
            else:
                if previous["status"] == "active" and (
                    previous["node"], int(previous["start_min"]), int(previous["end_min"])
                ) == (row["node"], int(row["start_min"]), int(row["end_min"])):
                    continue
                conn.execute(
                    "UPDATE outages SET node = ?, start_min = ?, end_min = ?, status = 'active', "
                    "revision = revision + 1, updated_at = ? WHERE outage_id = ?",
                    (row["node"], int(row["start_min"]), int(row["end_min"]), now, oid),
                )
                updated += 1
        version = db.bump_version(conn)
        for oid, row in incoming.items():
            previous = existing.get(oid)
            if previous is None:
                _history_insert(conn, oid, "import_add", version, to_row=row,
                                note=filename or None)
            elif updated:
                if (previous["node"], int(previous["start_min"]), int(previous["end_min"])) != (
                    row["node"], int(row["start_min"]), int(row["end_min"])
                ) or previous["status"] != "active":
                    _history_insert(conn, oid, "import_update", version,
                                    from_row=previous, to_row=row, note=filename or None)
        db.record_import(conn, "combined", filename, version, {
            "nodes": len(nodes),
            "added": added, "updated": updated, "received": len(incoming),
        })
    return version


def read_import_text(file_storage, pasted: str, label: str) -> Tuple[str, str]:
    if file_storage is not None and getattr(file_storage, "filename", ""):
        raw = file_storage.read(MAX_UPLOAD_BYTES + 1)
        if len(raw) > MAX_UPLOAD_BYTES:
            raise DataError(f"{label}文件超过 25 MB 限制")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise DataError(f"{label}文件必须是 UTF-8 编码") from None
        return text, file_storage.filename or ""
    if pasted and pasted.strip():
        return pasted, ""
    raise DataError(f"请选择{label}文件或粘贴内容")


# ---------------------------------------------------------------- app factory

def create_app(config: Optional[dict] = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-secret-change-me"),
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES + 1024,
        DATABASE_PATH=db.database_path(),
    )
    if config:
        app.config.update(config)

    app.jinja_env.filters["minute_utc"] = minute_to_utc
    app.jinja_env.filters["duration"] = duration_label
    app.jinja_env.filters["hhmin"] = household_minutes_label
    app.jinja_env.filters["num"] = number_label
    app.jinja_env.filters["signed_num"] = signed_number_label

    def get_conn() -> sqlite3.Connection:
        return db.connect(app.config["DATABASE_PATH"])

    def import_error_page():
        """读取已提交台账（版本不变）并渲染首页错误态。"""
        snapshot = db.load_snapshot(get_conn())
        return render_template("index.html", snapshot=snapshot, latest=None,
                               history=[], tree_error=None, leaf_count=0,
                               households=0), 400

    @app.errorhandler(413)
    def too_large(_err):
        return render_template("error.html", title="文件过大",
                               message="上传文件超过 25 MB 限制。"), 413

    @app.get("/healthz")
    def healthz():
        try:
            conn = get_conn()
            conn.close()
        except sqlite3.Error as exc:
            return Response(f"db error: {exc}", status=503, mimetype="text/plain")
        return Response("ok", mimetype="text/plain")

    @app.get("/")
    def index():
        conn = get_conn()
        try:
            snapshot = db.load_snapshot(conn)
            latest = db.latest_import(conn)
            history = db.recent_history(conn)
            batch_count = dbatch.count_batches(conn)
            recon_total = conn.execute(
                "SELECT COUNT(*) AS n FROM reconciliations"
            ).fetchone()["n"]
            tree_error = None
            if snapshot.tree is not None:
                try:
                    check_tree(snapshot.tree)
                except DataError as exc:
                    tree_error = str(exc)
            leaf_count = len(snapshot.tree.leaves()) if snapshot.tree else 0
            households = sum(
                snapshot.tree.household_count(leaf) for leaf in snapshot.tree.leaves()
            ) if snapshot.tree else 0
        finally:
            conn.close()
        return render_template(
            "index.html",
            snapshot=snapshot, latest=latest, history=history,
            tree_error=tree_error, leaf_count=leaf_count, households=households,
            batch_count=batch_count, recon_count=int(recon_total),
        )

    @app.post("/import/tree")
    def import_tree_route():
        try:
            text, filename = read_import_text(
                request.files.get("file"), request.form.get("text", ""), "馈线树")
            parsed = importer.parse_tree_csv(text, filename)
            conn = get_conn()
            try:
                version = import_tree(conn, parsed.nodes, filename or "粘贴内容")
            finally:
                conn.close()
        except DataError as exc:
            flash(str(exc), "error")
            return import_error_page()
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - 事务已回滚
            abort(500, description=f"导入失败：{exc}")
        flash(f"馈线树导入成功，台账版本 v{version}。", "ok")
        return redirect(url_for("index"))

    @app.post("/import/outages")
    def import_outages_route():
        try:
            text, filename = read_import_text(
                request.files.get("file"), request.form.get("text", ""), "停运单")
            parsed = importer.parse_outage_csv(text, filename)
            conn = get_conn()
            try:
                version = import_outages(conn, parsed.outages, filename or "粘贴内容")
            finally:
                conn.close()
        except DataError as exc:
            flash(str(exc), "error")
            return import_error_page()
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            abort(500, description=f"导入失败：{exc}")
        flash(f"停运单导入成功，台账版本 v{version}。", "ok")
        return redirect(url_for("index"))

    @app.post("/import/combined")
    def import_combined_route():
        try:
            text, filename = read_import_text(
                request.files.get("file"), request.form.get("text", ""), "合并文件")
            kind = importer.detect_kind(text)
            if kind != "combined":
                raise DataError("合并文件第一列表头应为 kind（或：类型）")
            parsed_tree, parsed_outages = importer.parse_combined_csv(text, filename)
            if not parsed_tree.nodes:
                raise DataError("合并文件缺少 kind=tree 的馈线树行")
            if not parsed_outages.outages:
                raise DataError("合并文件缺少 kind=outage 的停运单行")
            conn = get_conn()
            try:
                version = apply_combined(
                    conn, parsed_tree.nodes, parsed_outages.outages,
                    filename or "粘贴内容",
                )
            finally:
                conn.close()
        except DataError as exc:
            flash(str(exc), "error")
            return import_error_page()
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            abort(500, description=f"导入失败：{exc}")
        flash(f"合并导入成功，台账版本 v{version}。", "ok")
        return redirect(url_for("index"))

    @app.get("/outages")
    def outages_list():
        conn = get_conn()
        try:
            snapshot = db.load_snapshot(conn)
        finally:
            conn.close()
        query = request.args.get("q", "").strip()
        status = request.args.get("status", "").strip()
        rows = snapshot.outages
        if query:
            needle = query.lower()
            rows = [r for r in rows if needle in r["outage_id"].lower()
                    or needle in r["node"].lower()]
        if status in {"active", "withdrawn"}:
            rows = [r for r in rows if r["status"] == status]
        warnings: List[str] = []
        tree = snapshot.tree
        active = snapshot.active_logic_outages()
        if tree is not None:
            for o in active:
                if not tree.subtree_leaves(o.node):
                    warnings.append(f"停运单 {o.outage_id} 所在节点 {o.node} 下没有末端")
        return render_template("outages.html", snapshot=snapshot, rows=rows,
                               query=query, status=status, warnings=warnings)

    def _render_outage_detail(conn, outage_id: str, error_message: Optional[str] = None,
                              status_code: int = 200):
        snapshot = db.load_snapshot(conn)
        target = next((r for r in snapshot.outages if r["outage_id"] == outage_id), None)
        if target is None:
            return render_template("error.html", title="未找到停运单",
                                   message=f"台账（版本 v{snapshot.version}）中没有单号 {outage_id}。"), 404
        history = db.outage_history(conn, outage_id)
        analysis = None
        analysis_error = None
        if target["status"] == "active":
            if snapshot.tree is None:
                analysis_error = "台账尚未导入馈线树，无法核算"
            else:
                try:
                    analysis = analyze_outage(
                        snapshot.tree,
                        snapshot.active_logic_outages(),
                        outage_id,
                    )
                except (DataError, KeyError) as exc:
                    analysis_error = str(exc)
        return render_template(
            "outage_detail.html", snapshot=snapshot, outage=target,
            analysis=analysis, analysis_error=analysis_error,
            history=history, error_message=error_message,
        ), status_code

    @app.get("/outage/<path:outage_id>")
    def outage_detail(outage_id: str):
        conn = get_conn()
        try:
            body, code = _render_outage_detail(conn, outage_id)
        finally:
            conn.close()
        return body, code

    @app.post("/outage/<path:outage_id>/correct")
    def outage_correct(outage_id: str):
        conn = get_conn()
        try:
            node = request.form.get("node", "").strip()
            try:
                start = int(request.form.get("start_min", "").strip())
                end = int(request.form.get("end_min", "").strip())
            except (TypeError, ValueError):
                raise DataError("起止分钟必须是整数（UTC 分钟）") from None
            version = correct_outage(conn, outage_id, node, start, end)
        except KeyError:
            conn.close()
            abort(404, description=f"未知停运单：{outage_id}")
        except DataError as exc:
            # 更正失败：事务回滚，版本不变；页面继续展示失败前的已提交台账原结果。
            body, code = _render_outage_detail(conn, outage_id, error_message=str(exc))
            conn.close()
            flash(f"更正未生效：{exc}", "error")
            return body, 400
        except Exception as exc:  # noqa: BLE001
            conn.close()
            abort(500, description=f"更正失败：{exc}")
        conn.close()
        flash(f"停运单 {outage_id} 已更正，台账版本 v{version}。", "ok")
        return redirect(url_for("outage_detail", outage_id=outage_id))

    @app.post("/outage/<path:outage_id>/withdraw")
    def outage_withdraw(outage_id: str):
        conn = get_conn()
        try:
            version = withdraw_outage(conn, outage_id, request.form.get("note") or None)
        except KeyError:
            conn.close()
            abort(404, description=f"未知停运单：{outage_id}")
        except DataError as exc:
            body, code = _render_outage_detail(conn, outage_id, error_message=str(exc))
            conn.close()
            flash(f"撤回未生效：{exc}", "error")
            return body, 400
        except Exception as exc:  # noqa: BLE001
            conn.close()
            abort(500, description=f"撤回失败：{exc}")
        conn.close()
        flash(f"停运单 {outage_id} 已撤回，台账版本 v{version}。", "ok")
        return redirect(url_for("outage_detail", outage_id=outage_id))

    # ------------------------------------------------------------ downloads
    def _download_snapshot(name: str) -> Tuple[db.LedgerSnapshot, int]:
        conn = get_conn()
        try:
            snapshot = db.load_snapshot(conn)
        finally:
            conn.close()
        return snapshot, snapshot.version

    def _csv_response(rows: Sequence[Sequence[object]], header: Sequence[str],
                      filename: str) -> Response:
        out = io.StringIO()
        out.write("﻿")
        writer = csv.writer(out)
        writer.writerow(header)
        for row in rows:
            writer.writerow(row)
        payload = out.getvalue().encode("utf-8")
        return Response(
            payload,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/download/ledger.csv")
    def download_ledger_csv():
        snapshot, version = _download_snapshot("ledger")
        rows = []
        for o in snapshot.outages:
            rows.append([
                o["outage_id"], o["node"], o["start_min"], o["end_min"],
                o["status"], o["revision"], minute_to_utc(o["start_min"]),
                minute_to_utc(o["end_min"]),
            ])
        return _csv_response(
            rows,
            ["outage_id", "node", "start_min", "end_min", "status", "revision",
             "start_utc", "end_utc"],
            f"ledger_v{version}.csv",
        )

    @app.get("/download/ledger.json")
    def download_ledger_json():
        snapshot, version = _download_snapshot("ledger")
        payload = {
            "ledger_version": version,
            "updated_at": snapshot.updated_at,
            "nodes": snapshot.nodes,
            "outages": snapshot.outages,
        }
        return Response(
            json.dumps(payload, ensure_ascii=False, indent=2),
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="ledger_v{version}.json"'},
        )

    @app.get("/download/analysis.csv")
    def download_analysis_csv():
        snapshot, version = _download_snapshot("analysis")
        tree = snapshot.tree
        rows = []
        if tree is not None:
            active = snapshot.active_logic_outages()
            for o in snapshot.outages:
                if o["status"] != "active":
                    continue
                try:
                    analysis = analyze_outage(tree, active, o["outage_id"])
                except (DataError, KeyError):
                    continue
                rows.append([
                    o["outage_id"], o["node"], o["start_min"], o["end_min"],
                    analysis.restored_household_minutes,
                    analysis.still_blocked_household_minutes,
                    len(analysis.leaves),
                    len(analysis.still_blocked_leaves),
                    ";".join(sorted({
                        bid for li in analysis.still_blocked_leaves
                        for bid, _ in li.blockers
                    })),
                ])
        return _csv_response(
            rows,
            ["outage_id", "node", "start_min", "end_min", "restored_household_minutes",
             "still_blocked_household_minutes", "affected_leaves",
             "still_blocked_leaves", "blocking_outages"],
            f"analysis_v{version}.csv",
        )

    @app.get("/download/analysis_by_leaf.csv")
    def download_analysis_by_leaf_csv():
        snapshot, version = _download_snapshot("analysis")
        tree = snapshot.tree
        rows = []
        if tree is not None:
            active = snapshot.active_logic_outages()
            for o in snapshot.outages:
                if o["status"] != "active":
                    continue
                try:
                    analysis = analyze_outage(tree, active, o["outage_id"])
                except (DataError, KeyError):
                    continue
                for leaf in analysis.leaves:
                    rows.append([
                        o["outage_id"], o["node"], o["start_min"], o["end_min"],
                        leaf.leaf, leaf.households,
                        iv.total_length(leaf.restored),
                        leaf.restored_household_minutes,
                        iv.total_length(leaf.still_blocked),
                        leaf.still_blocked_household_minutes,
                        ";".join(bid for bid, _ in leaf.blockers),
                        "|".join(f"[{s},{e})" for s, e in leaf.restored),
                        "|".join(f"[{s},{e})" for s, e in leaf.still_blocked),
                        "|".join(
                            f"{bid}[{','.join(f'[{s},{e})' for s, e in spans)}]"
                            for bid, spans in leaf.blockers
                        ),
                    ])
        return _csv_response(
            rows,
            ["outage_id", "node", "start_min", "end_min", "leaf", "households",
             "restored_minutes", "restored_household_minutes", "still_blocked_minutes",
             "still_blocked_household_minutes", "blocking_outages", "restored_intervals",
             "still_blocked_intervals", "blocking_details"],
            f"analysis_by_leaf_v{version}.csv",
        )

    @app.get("/download/analysis.json")
    def download_analysis_json():
        snapshot, version = _download_snapshot("analysis")
        tree = snapshot.tree
        results = []
        if tree is not None:
            active = snapshot.active_logic_outages()
            for o in snapshot.outages:
                if o["status"] != "active":
                    continue
                try:
                    analysis = analyze_outage(tree, active, o["outage_id"])
                except (DataError, KeyError):
                    continue
                item = analysis.to_dict()
                item["start_utc"] = minute_to_utc(o["start_min"])
                item["end_utc"] = minute_to_utc(o["end_min"])
                results.append(item)
        payload = {
            "ledger_version": version,
            "updated_at": snapshot.updated_at,
            "analyses": results,
        }
        return Response(
            json.dumps(payload, ensure_ascii=False, indent=2),
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="analysis_v{version}.json"'},
        )

    @app.get("/history")
    def history_page():
        conn = get_conn()
        try:
            snapshot = db.load_snapshot(conn)
            history = db.recent_history(conn, limit=200)
        finally:
            conn.close()
        return render_template("history.html", snapshot=snapshot, history=history)

    # ================================================== UTC 日批发布与对账

    def _day_workbench(conn: sqlite3.Connection, date_text: str,
                       reject_message: Optional[str] = None,
                       status_code: int = 200):
        """渲染某日发布工作台：当前台账实时预览 + 该日已有批次。"""
        day = dbatch.parse_utc_date(date_text)
        date_str = day.isoformat()
        snapshot = db.load_snapshot(conn)
        batches = dbatch.batches_for_day(conn, date_str)
        preview: Optional[List[dict]] = None
        preview_error: Optional[str] = None
        if snapshot.tree is None:
            preview_error = "台账尚未导入馈线树，无法计算当日逐末端明细。"
        else:
            try:
                preview = dbatch.compute_day_rows(
                    snapshot.tree, snapshot.active_logic_outages(), day)
            except DataError as exc:
                preview_error = str(exc)
        fingerprint = dbatch.ledger_fingerprint(snapshot) if snapshot.tree else ""
        return render_template(
            "day_workbench.html",
            snapshot=snapshot, day=day, date_text=date_str,
            preview=preview, preview_error=preview_error,
            batches=batches, fingerprint=fingerprint,
            reject_message=reject_message,
        ), status_code

    @app.get("/batches")
    def batches_list():
        conn = get_conn()
        try:
            snapshot = db.load_snapshot(conn)
            batches = dbatch.list_batches(conn)
            recent_recons = dbatch.list_reconciliations(conn, limit=8)
        finally:
            conn.close()
        day_groups: List[Tuple[str, List[dict]]] = []
        grouped: Dict[str, List[dict]] = {}
        for batch in batches:
            grouped.setdefault(batch["utc_date"], []).append(batch)
        for day_str in sorted(grouped, reverse=True):
            day_groups.append((day_str, grouped[day_str]))
        return render_template(
            "batches.html", snapshot=snapshot, batches=batches,
            day_groups=day_groups, recent_recons=recent_recons,
        )

    @app.get("/days")
    def days_entry():
        date_text = request.args.get("date", "").strip() or \
            datetime.now(timezone.utc).date().isoformat()
        return redirect(url_for("day_workbench", date_text=date_text))

    @app.get("/days/<date_text>")
    def day_workbench(date_text: str):
        try:
            dbatch.parse_utc_date(date_text)
        except DataError as exc:
            return render_template("error.html", title="日期无效",
                                   message=str(exc)), 400
        conn = get_conn()
        try:
            body, code = _day_workbench(conn, date_text)
        finally:
            conn.close()
        return body, code

    @app.post("/days/<date_text>/publish")
    def day_publish(date_text: str):
        base_version = request.form.get("base_version", "")
        note = request.form.get("note") or None
        conn = get_conn()
        try:
            try:
                batch = dbatch.publish_day(
                    conn, date_text, base_version, note=note)
            except dbatch.StalePublishError as exc:
                # 台账已变：本次发布退回（400 + 最新台账预览），不产生批次。
                body, code = _day_workbench(
                    conn, date_text, reject_message=str(exc), status_code=400)
                return body, code
            except DataError as exc:
                body, code = _day_workbench(
                    conn, date_text,
                    reject_message=f"发布未生效：{exc}", status_code=400)
                return body, code
        finally:
            conn.close()
        flash(
            f"已发布 {batch['utc_date']}（UTC）逐末端明细批次 "
            f"{batch['batch_no']}，依据台账 v{batch['ledger_version']}。",
            "ok",
        )
        return redirect(url_for("batch_detail", batch_no=batch["batch_no"]))

    @app.get("/batches/<batch_no>")
    def batch_detail(batch_no: str):
        conn = get_conn()
        try:
            batch = dbatch.get_batch(conn, batch_no)
            if batch is None:
                return render_template(
                    "error.html", title="未找到日批",
                    message=f"没有批号为 {batch_no} 的已发布批次。",
                ), 404
            rows = dbatch.get_batch_rows(conn, batch_no)
            snapshot = db.load_snapshot(conn)
        finally:
            conn.close()
        return render_template(
            "batch_detail.html", snapshot=snapshot, batch=batch, rows=rows)

    def _batch_csv_rows(batch: dict, rows: Sequence[dict]) -> List[list]:
        data_rows = []
        for r in rows:
            merged = "|".join(f"[{s},{e})" for s, e in r["intervals"])
            contrib_ids = ";".join(c["outage_id"] for c in r["contributions"])
            contrib_detail = "|".join(
                f"{c['outage_id']}@{c['node']}:"
                + ",".join(f"[{s},{e})" for s, e in c["intervals"])
                for c in r["contributions"]
            )
            data_rows.append([
                batch["batch_no"], batch["utc_date"], batch["seq"],
                batch["ledger_version"], batch["ledger_fingerprint"],
                r["leaf"], r["households"], r["outage_minutes"],
                r["household_minutes"], merged, contrib_ids, contrib_detail,
            ])
        return data_rows

    BATCH_CSV_HEADER = [
        "batch_no", "utc_date", "seq", "ledger_version",
        "ledger_fingerprint", "leaf", "households", "outage_minutes",
        "household_minutes", "merged_day_intervals", "contributing_outage_ids",
        "contribution_intervals",
    ]

    @app.get("/download/batch/<batch_no>.csv")
    def download_batch_csv(batch_no: str):
        conn = get_conn()
        try:
            batch = dbatch.get_batch(conn, batch_no)
            if batch is None:
                abort(404, description=f"未知批次：{batch_no}")
            rows = dbatch.get_batch_rows(conn, batch_no)
            data_rows = _batch_csv_rows(batch, rows)
        finally:
            conn.close()
        return _csv_response(
            data_rows, BATCH_CSV_HEADER, f"{batch_no}_detail.csv")

    @app.get("/download/batch/<batch_no>.json")
    def download_batch_json(batch_no: str):
        conn = get_conn()
        try:
            batch = dbatch.get_batch(conn, batch_no)
            if batch is None:
                abort(404, description=f"未知批次：{batch_no}")
            rows = dbatch.get_batch_rows(conn, batch_no)
        finally:
            conn.close()
        payload = {
            "batch": batch,
            "computation": (
                "每个末端沿 leaf→root 路径上的生效停运单与 UTC 当日窗口求交，"
                "区间合并去重得失电分钟，乘以该批台账版本的末端户数。"
            ),
            "rows": rows,
        }
        return Response(
            json.dumps(payload, ensure_ascii=False, indent=2),
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition":
                    f'attachment; filename="{batch_no}_detail.json"'},
        )

    @app.get("/reconcile")
    def reconcile_form():
        conn = get_conn()
        try:
            snapshot = db.load_snapshot(conn)
            recent = dbatch.list_reconciliations(conn, limit=20)
        finally:
            conn.close()
        form = {
            "start_date": request.args.get("start_date", "").strip(),
            "end_date": request.args.get("end_date", "").strip(),
            "batch_refs": request.args.get("batch_refs", ""),
        }
        return render_template("reconcile.html", snapshot=snapshot,
                               recent=recent, form=form, error=None)

    @app.post("/reconcile")
    def reconcile_create():
        start_date = request.form.get("start_date", "").strip()
        end_date = request.form.get("end_date", "").strip()
        refs_text = request.form.get("batch_refs", "")
        refs = dbatch.parse_batch_refs(refs_text)
        conn = get_conn()
        try:
            try:
                recon = dbatch.create_reconciliation(
                    conn, start_date, end_date, refs)
            except DataError as exc:
                snapshot = db.load_snapshot(conn)
                recent = dbatch.list_reconciliations(conn, limit=20)
                return render_template(
                    "reconcile.html", snapshot=snapshot, recent=recent,
                    form={"start_date": start_date, "end_date": end_date,
                          "batch_refs": refs_text},
                    error=str(exc)), 400
        finally:
            conn.close()
        if recon["status"] == "missing_days":
            flash(
                f"对账已建立：范围内 {len(recon['missing_days'])} 个日期尚未发布，"
                "已列出缺日，本次暂不给出差额。", "warn")
        else:
            flash("对账完成：已钉住创建时的已发布状态并按末端计算应补扣户分钟。",
                  "ok")
        return redirect(url_for("reconcile_result", recon_id=recon["recon_id"]))

    @app.get("/reconcile/<int:recon_id>")
    def reconcile_result(recon_id: int):
        conn = get_conn()
        try:
            recon = dbatch.get_reconciliation(conn, recon_id)
            if recon is None:
                snapshot = db.load_snapshot(conn)
                return render_template("error.html", title="未找到对账记录",
                                       message=f"没有编号为 {recon_id} 的对账。"), 404
            snapshot = db.load_snapshot(conn)
        finally:
            conn.close()
        return render_template("reconcile_result.html", snapshot=snapshot,
                               recon=recon)

    return app


def main() -> None:
    app = create_app()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    app.run(host=host, port=port, debug=os.environ.get("FLASK_DEBUG", "") == "1")


if __name__ == "__main__":
    main()

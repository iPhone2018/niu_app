# -*- coding: utf-8 -*-
"""地址更新操作记录库（SQLite）。

表 update_records 保证「同一雀手账号 + 店铺 + 订单号」只有一条记录：
- 自动执行首次写入为 INSERT；
- 人工重做走 UPDATE（更新结果/地址/审核状态等，retry_count+1），不新增行。

保留天数通过环境变量 NIU_UPDATE_RECORD_KEEP_DAYS 调整，默认 90 天（3 个月）。
"""

import os
import sqlite3
from datetime import datetime, timedelta

import config

RESULT_SUCCESS = "success"
RESULT_FAIL = "fail"

REVIEW_PENDING = "pending"
REVIEW_APPROVED = "approved"
REVIEW_REJECTED = "rejected"

REVIEW_TEXT = {
    REVIEW_PENDING: "待审核",
    REVIEW_APPROVED: "已通过",
    REVIEW_REJECTED: "已驳回",
}

SOURCE_AUTO = "auto"
SOURCE_MANUAL = "manual"

# 数据保留天数：环境变量可覆盖（单位：天）
RECORD_KEEP_DAYS = int(os.environ.get("NIU_UPDATE_RECORD_KEEP_DAYS", "90"))


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _conn() -> sqlite3.Connection:
    os.makedirs(config.DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(config.UPDATE_RECORD_DB_FILE, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS update_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_tid TEXT NOT NULL,
            order_time TEXT DEFAULT '',
            qz_account TEXT DEFAULT '',
            shop_name TEXT DEFAULT '',
            shop_id TEXT DEFAULT '',
            qn_account TEXT DEFAULT '',
            trigger_source TEXT DEFAULT 'auto',
            old_address TEXT DEFAULT '',
            new_address TEXT DEFAULT '',
            result TEXT NOT NULL DEFAULT 'fail',
            fail_reason TEXT DEFAULT '',
            op_time TEXT NOT NULL,
            review_status TEXT DEFAULT 'pending',
            review_time TEXT DEFAULT '',
            review_note TEXT DEFAULT '',
            batch_id TEXT DEFAULT '',
            retry_count INTEGER DEFAULT 0
        )
    """)
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_order
                    ON update_records(qz_account, shop_name, order_tid)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_op_time
                    ON update_records(op_time)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_review
                    ON update_records(review_status)""")
    conn.commit()
    return conn


# ==================== 写入 ====================
def save_record(qz: str, shop: str, qn: str, tid: str, *,
                result: str, fail_reason: str = "",
                order_time: str = "", shop_id: str = "",
                old_address: str = "", new_address: str = "",
                trigger_source: str = SOURCE_AUTO, batch_id: str = "") -> int:
    """自动执行落库。同 (qz, shop, tid) 已有记录时按「最新一次结果」覆盖更新。

    返回记录 id。自动流程理论上不会撞唯一键（processed_tids 已去重），
    撞到时按重做语义处理：retry_count+1，审核状态重置。
    """
    ts = _now()
    with _conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO update_records(
                order_tid, order_time, qz_account, shop_name, shop_id,
                qn_account, trigger_source, old_address, new_address,
                result, fail_reason, op_time, review_status, review_time,
                review_note, batch_id, retry_count)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)
            ON CONFLICT(qz_account, shop_name, order_tid) DO UPDATE SET
                order_time=excluded.order_time,
                shop_id=excluded.shop_id,
                qn_account=excluded.qn_account,
                trigger_source=excluded.trigger_source,
                old_address=CASE WHEN excluded.old_address<>''
                                 THEN excluded.old_address
                                 ELSE update_records.old_address END,
                new_address=excluded.new_address,
                result=excluded.result,
                fail_reason=excluded.fail_reason,
                op_time=excluded.op_time,
                review_status=excluded.review_status,
                review_time=excluded.review_time,
                review_note=excluded.review_note,
                batch_id=excluded.batch_id,
                retry_count=update_records.retry_count + 1
            """,
            (str(tid), order_time, qz, shop, shop_id, qn, trigger_source,
             old_address, new_address, result, fail_reason, ts,
             REVIEW_PENDING, "", "", batch_id),
        )
        return cur.lastrowid


def apply_redo(rid: int, new_address: str, ok: bool, fail_reason: str = ""):
    """人工重做后更新原记录（不新增行）。

    成功：result=success，fail_reason 清空；千牛地址列同步更新为最新（= 本次新地址）；
    失败：result=fail，fail_reason=失败原因；千牛地址列保持当前值；
    始终：op_time=now、trigger_source=manual、retry_count+1、new_address=本次输入，
    且审核状态回到「待审核」（不自动审核通过），审核时间/备注清空。
    """
    ts = _now()
    result = RESULT_SUCCESS if ok else RESULT_FAIL
    reason = "" if ok else (fail_reason or "")
    with _conn() as conn:
        conn.execute(
            """UPDATE update_records SET
                   old_address=CASE WHEN ? THEN ? ELSE old_address END,
                   new_address=?, result=?, fail_reason=?, op_time=?,
                   trigger_source=?, retry_count=retry_count+1,
                   review_status=?, review_time='', review_note=''
               WHERE id=?""",
            (1 if ok else 0, new_address, new_address, result, reason, ts,
             SOURCE_MANUAL, REVIEW_PENDING, rid),
        )


def batch_review(ids: list, status: str, note: str = "") -> int:
    """批量审核。review_time 自动取当前时间，note 允许为空。返回更新条数。"""
    if not ids or status not in (REVIEW_APPROVED, REVIEW_REJECTED):
        return 0
    ts = _now()
    with _conn() as conn:
        cur = conn.executemany(
            "UPDATE update_records SET review_status=?, review_time=?, review_note=?"
            " WHERE id=?",
            [(status, ts, note or "", int(i)) for i in ids],
        )
        return cur.rowcount


# ==================== 查询 ====================
def processed_tids(qz: str, shop: str) -> set:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT order_tid FROM update_records WHERE qz_account=? AND shop_name=?",
            (qz, shop),
        ).fetchall()
    return {r["order_tid"] for r in rows}


def get_record(rid: int) -> dict | None:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM update_records WHERE id=?",
                           (int(rid),)).fetchone()
    return dict(row) if row else None


def _where(review_status: str, result: str, time_start: str, time_end: str,
           qz: str, shop: str, qn: str, tid_keyword: str,
           trigger_source: str, fail_reasons: list | None = None) -> tuple[str, list]:
    sql = " WHERE 1=1"
    args: list = []
    if review_status:
        sql += " AND review_status=?"
        args.append(review_status)
    if result:
        sql += " AND result=?"
        args.append(result)
    # 失败原因多选：空列表/None 视为「全部」，不追加条件
    clean_reasons = [str(x).strip() for x in (fail_reasons or []) if str(x).strip()]
    if clean_reasons:
        placeholders = ",".join("?" for _ in clean_reasons)
        sql += f" AND TRIM(COALESCE(fail_reason,'')) IN ({placeholders})"
        args.extend(clean_reasons)
    if time_start:
        sql += " AND op_time>=?"
        args.append(f"{time_start} 00:00:00")
    if time_end:
        sql += " AND op_time<=?"
        args.append(f"{time_end} 23:59:59")
    if qz:
        sql += " AND qz_account=?"
        args.append(qz)
    if shop:
        sql += " AND shop_name LIKE ?"
        args.append(f"%{shop}%")
    if qn:
        sql += " AND qn_account LIKE ?"
        args.append(f"%{qn}%")
    if tid_keyword:
        sql += " AND order_tid LIKE ?"
        args.append(f"%{tid_keyword}%")
    if trigger_source:
        sql += " AND trigger_source=?"
        args.append(trigger_source)
    return sql, args


def query_records(*, review_status: str = "", result: str = "",
                  time_start: str = "", time_end: str = "",
                  qz: str = "", shop: str = "", qn: str = "",
                  tid_keyword: str = "", trigger_source: str = "",
                  fail_reasons: list | None = None,
                  limit: int = 50, offset: int = 0) -> list:
    """多条件查询，按操作时间逆序分页返回 dict 列表。"""
    where, args = _where(review_status, result, time_start, time_end, qz, shop,
                         qn, tid_keyword, trigger_source, fail_reasons)
    sql = ("SELECT * FROM update_records" + where +
           " ORDER BY op_time DESC, id DESC LIMIT ? OFFSET ?")
    args += [int(limit), int(offset)]
    with _conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def count_records(*, review_status: str = "", result: str = "",
                  time_start: str = "", time_end: str = "",
                  qz: str = "", shop: str = "", qn: str = "",
                  tid_keyword: str = "", trigger_source: str = "",
                  fail_reasons: list | None = None) -> int:
    """与 query_records 同条件的总数，用于分页。"""
    where, args = _where(review_status, result, time_start, time_end, qz, shop,
                         qn, tid_keyword, trigger_source, fail_reasons)
    with _conn() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM update_records" + where,
                           args).fetchone()
    return int(row["n"])


def distinct_fail_reasons() -> list:
    """库中实际出现过的失败原因（去重、去空白），供「失败原因」多选下拉使用。"""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT TRIM(fail_reason) AS r FROM update_records "
            "WHERE TRIM(COALESCE(fail_reason,''))<>'' ORDER BY r"
        ).fetchall()
    return [r["r"] for r in rows if r["r"]]


def distinct_shops() -> list:
    """库中实际产生过的店铺（去重、去空白），供「店铺名称」下拉使用。"""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT TRIM(shop_name) AS s FROM update_records "
            "WHERE TRIM(COALESCE(shop_name,''))<>'' ORDER BY s"
        ).fetchall()
    return [r["s"] for r in rows if r["s"]]


def cleanup_expired(days: int | None = None) -> int:
    """删除超过保留天数的记录。默认 RECORD_KEEP_DAYS（环境变量可调）。"""
    d = RECORD_KEEP_DAYS if days is None else int(days)
    cutoff = (datetime.now() - timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S")
    with _conn() as conn:
        cur = conn.execute("DELETE FROM update_records WHERE op_time < ?", (cutoff,))
        return cur.rowcount

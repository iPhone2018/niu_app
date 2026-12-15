# -*- coding: utf-8 -*-
"""千牛经营诊断明细数据层（商品负反馈率-首次品退 / 48小时揽收及时率-未及时揽收）。

独立 SQLite 库 diagnosis_records.db，与 address_update / address_verify /
update_records 三个既有库完全隔离，不影响既有功能。

设计要点：
- 两个模块（module）共用一张表；各模块专属的展示字段以 JSON(payload) 存储，
  公共查询/继承字段（店铺、订单号、实时日期、处理状态、备注）单独成列；
- 采集当天重复执行：先按 (module, shop_name, crawl_date) 删除当天旧数据，再写入；
- 处理状态 / 备注按订单号继承：写入时取该订单号「最近一条更早日期」的值，
  无历史时处理状态默认「可处理」、备注为空；
- 展示列顺序 = 店铺名称 -> 模块数据列(payload) -> 实时日期 -> 处理状态 -> 备注。
"""

import json
import os
import sqlite3
from datetime import datetime

import config

STATUS_PROCESSABLE = "可处理"
STATUS_UNPROCESSABLE = "不可处理"
PROCESS_STATUSES = (STATUS_PROCESSABLE, STATUS_UNPROCESSABLE)

MODULE_FST_REFUND = "fst_refund"   # 商品负反馈率 · 首次品退订单明细
MODULE_PICKUP = "pickup"           # 48小时揽收及时率 · 未及时揽收订单明细

# 各模块：展示标题、接口 api、kpi_type、展示列（有序表头）
MODULES = {
    MODULE_FST_REFUND: {
        "title": "首次品退订单明细",
        "api": "mtop.alibaba.tmall.item.diagnosis",
        "kpi_type": "ord_fst_rfd_new",
        "columns": ["商品", "退款编号", "订单编号", "买家昵称",
                    "退款发起时间", "首次品退原因", "签收时间"],
    },
    MODULE_PICKUP: {
        "title": "未及时揽收订单明细",
        "api": "mtop.alibaba.tmalllogistic.diagnosis",
        "kpi_type": "overtime_ord_v3",
        "columns": ["商品", "订单编号", "商品SKU", "支付时间", "考核时效(小时)",
                    "应揽收时间", "实际揽收时间", "超时时长(小时)",
                    "发货城市", "快递公司", "揽收网点", "发货类型"],
    },
}


# ==================== 基础工具 ====================
def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    """实时日期（爬取日期）YYYY-MM-DD。"""
    return datetime.now().strftime("%Y-%m-%d")


def module_title(module: str) -> str:
    return (MODULES.get(module) or {}).get("title", module)


def column_headers(module: str) -> list:
    return list((MODULES.get(module) or {}).get("columns") or [])


def api_spec(module: str) -> tuple:
    """返回 (api, kpi_type)。"""
    m = MODULES.get(module) or {}
    return m.get("api", ""), m.get("kpi_type", "")


# ==================== 响应解析 ====================
def _val(x: dict, key: str) -> str:
    """取 xN.value（空字段在接口里是 {}，统一返回空串）。"""
    v = (x or {}).get(key)
    if isinstance(v, dict):
        val = v.get("value")
        return "" if val is None else str(val)
    return ""


def _item(x: dict, key: str) -> dict:
    v = (x or {}).get(key)
    return v if isinstance(v, dict) else {}


def _norm_tid(value) -> str:
    """订单号归一化：去除首尾空白与不可见空白字符。

    接口在不同页可能对同一订单号返回带全角空格/零宽字符等隐藏差异的值，
    若不归一化会被当成两个不同订单，从而绕过页内去重和数据库唯一索引。
    """
    s = str(value if value is not None else "")
    for ch in ("\u3000", "\u00a0", "\u2028", "\u2029"):
        s = s.replace(ch, " ")
    for ch in ("\u200b", "\u200c", "\u200d", "\ufeff"):
        s = s.replace(ch, "")
    return s.strip()


def _row_from(item: dict, order_tid: str, payload: dict) -> dict:
    return {
        "order_tid": str(order_tid or ""),
        "item_id": str(item.get("id", "") or ""),
        "item_title": item.get("text", "") or "",
        "item_img": item.get("img", "") or "",
        "item_url": item.get("itemUrl", "") or "",
        "payload": payload,
    }


def _parse_fst_refund(x: dict) -> dict:
    item = _item(x, "x0")
    order_tid = _norm_tid(_val(x, "x2"))
    payload = {
        "商品": item.get("text", "") or "",
        "退款编号": _val(x, "x1"),
        "订单编号": order_tid,
        "买家昵称": _val(x, "x3"),
        "退款发起时间": _val(x, "x4"),
        "首次品退原因": _val(x, "x5"),
        "签收时间": _val(x, "x6"),
    }
    return _row_from(item, order_tid, payload)


def _parse_pickup(x: dict) -> dict:
    item = _item(x, "x1")
    order_tid = _norm_tid(_val(x, "x0"))
    payload = {
        "商品": item.get("text", "") or "",
        "订单编号": order_tid,
        "商品SKU": _val(x, "x2"),
        "支付时间": _val(x, "x3"),
        "考核时效(小时)": _val(x, "x4"),
        "应揽收时间": _val(x, "x5"),
        "实际揽收时间": _val(x, "x6"),
        "超时时长(小时)": _val(x, "x7"),
        "发货城市": _val(x, "x8"),
        "快递公司": _val(x, "x9"),
        "揽收网点": _val(x, "x10"),
        "发货类型": _val(x, "x11"),
    }
    return _row_from(item, order_tid, payload)


_PARSERS = {
    MODULE_FST_REFUND: _parse_fst_refund,
    MODULE_PICKUP: _parse_pickup,
}


def extract_rows(module: str, response: dict) -> tuple:
    """从接口响应中解析出明细列表与总数，返回 (rows, total)。

    rows 元素：{order_tid, item_id, item_title, item_img, item_url, payload}。
    同一响应内按订单号去重（保留首条），空行跳过。
    """
    ds = (((response or {}).get("data") or {}).get("dataSource") or {})
    lst = ds.get("list") or []
    try:
        total = int(ds.get("total") or 0)
    except Exception:
        total = 0
    parser = _PARSERS.get(module)
    if parser is None:
        return [], total
    rows, seen = [], set()
    for item in lst:
        if not isinstance(item, dict):
            continue
        row = parser(item)
        tid = row["order_tid"]
        if tid:
            if tid in seen:
                continue
            seen.add(tid)
        elif not row["payload"].get("商品"):
            # 既无订单号也无商品信息的空行直接跳过
            continue
        rows.append(row)
    return rows, total


# ==================== 数据库 ====================
def _normalize_existing_tids(conn) -> int:
    """把历史行订单号做与 _norm_tid 等价的 SQL 归一化。

    兼容旧库中带全角空格/不间断空格/零宽字符的订单号，避免同一订单被唯一索引
    当成不同记录。
    """
    expr = ("TRIM(REPLACE(REPLACE(REPLACE(REPLACE(order_tid, char(12288), ' '), "
            "char(160), ' '), char(8203), ''), char(65279), ''))")
    cur = conn.execute(
        f"UPDATE diagnosis_records SET order_tid = {expr} WHERE order_tid <> {expr}")
    return max(0, cur.rowcount)


def _dedupe_records(conn) -> int:
    """按唯一键 (module, shop_name, order_tid, crawl_date) 保留一条。

    优先保留最近更新（处理状态/备注被改过）的行，其次保留 id 最大的一条；
    返回删除的重复条数。
    """
    try:
        cur = conn.execute("""
            DELETE FROM diagnosis_records WHERE id NOT IN (
                SELECT id FROM (
                    SELECT id, ROW_NUMBER() OVER (
                        PARTITION BY module, shop_name, order_tid, crawl_date
                        ORDER BY COALESCE(updated_at, '') DESC, id DESC) AS rn
                    FROM diagnosis_records)
                WHERE rn = 1)
        """)
        return max(0, cur.rowcount)
    except sqlite3.OperationalError:
        # 极旧 SQLite 不支持窗口函数：退化为每个唯一键保留最大 id
        cur = conn.execute("""
            DELETE FROM diagnosis_records WHERE id NOT IN (
                SELECT MAX(id) FROM diagnosis_records
                GROUP BY module, shop_name, order_tid, crawl_date)
        """)
        return max(0, cur.rowcount)


def _ensure_unique_index(conn) -> int:
    """确保唯一索引 idx_diag_unique 存在且定义正确（自愈旧库）。

    - 索引已存在且包含 module/shop_name/order_tid/crawl_date：直接返回；
    - 索引缺失或定义不一致：先归一化历史订单号、清理重复数据，再重建索引。
    返回清理掉的重复条数。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_diag_unique'"
    ).fetchone()
    if row:
        sql = (row["sql"] or "").lower()
        if all(k in sql for k in ("module", "shop_name", "order_tid", "crawl_date")):
            return 0
        conn.execute("DROP INDEX IF EXISTS idx_diag_unique")
    _normalize_existing_tids(conn)
    removed = _dedupe_records(conn)
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_diag_unique
                    ON diagnosis_records(module, shop_name, order_tid, crawl_date)""")
    return removed


def _conn() -> sqlite3.Connection:
    os.makedirs(config.DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(config.DIAGNOSIS_DB_FILE, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS diagnosis_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            module TEXT NOT NULL,
            shop_name TEXT DEFAULT '',
            shop_id TEXT DEFAULT '',
            qn_account TEXT DEFAULT '',
            order_tid TEXT DEFAULT '',
            item_id TEXT DEFAULT '',
            item_title TEXT DEFAULT '',
            item_img TEXT DEFAULT '',
            item_url TEXT DEFAULT '',
            crawl_date TEXT DEFAULT '',
            payload TEXT DEFAULT '{}',
            process_status TEXT DEFAULT '可处理',
            note TEXT DEFAULT '',
            created_at TEXT,
            updated_at TEXT
        )
    """)
    # 唯一索引自愈：旧库缺失/定义不符/存在重复数据时自动修复
    _ensure_unique_index(conn)
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_diag_query
                    ON diagnosis_records(module, crawl_date)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_diag_order
                    ON diagnosis_records(module, order_tid)""")
    conn.commit()
    return conn


# ==================== 写入 ====================
def get_day_state(module: str, shop_name: str, crawl_date: str) -> dict:
    """读取某店铺某天已有记录的 (处理状态, 备注)。

    用于同一天再次采集：先快照当天数据（含用户人工修改），删除当天旧数据后
    新写入的行优先沿用这些值，避免人工修改被历史继承值覆盖。
    返回 {order_tid: (process_status, note)}，空订单号不纳入。
    """
    with _conn() as conn:
        rows = conn.execute(
            "SELECT order_tid, process_status, note FROM diagnosis_records "
            "WHERE module=? AND shop_name=? AND crawl_date=? AND order_tid<>''",
            (module, shop_name, crawl_date)).fetchall()
    return {r["order_tid"]: (r["process_status"] or STATUS_PROCESSABLE,
                             r["note"] or "") for r in rows}


def delete_day(module: str, shop_name: str, crawl_date: str) -> int:
    """删除某店铺某天（实时日期）的旧数据，供重复执行时先清空再重爬。"""
    with _conn() as conn:
        cur = conn.execute(
            "DELETE FROM diagnosis_records "
            "WHERE module=? AND shop_name=? AND crawl_date=?",
            (module, shop_name, crawl_date))
        return cur.rowcount


def _latest_status(conn, module: str, shop_name: str, order_tid: str,
                   before_date: str) -> tuple:
    """取该店铺该订单号最近一条更早日期的 (处理状态, 备注)。无历史则返回默认值。

    严格按店铺隔离：不同店铺即使出现相同订单号，也不会互相继承状态/备注。
    """
    if not order_tid:
        return STATUS_PROCESSABLE, ""
    row = conn.execute(
        "SELECT process_status, note FROM diagnosis_records "
        "WHERE module=? AND shop_name=? AND order_tid=? AND crawl_date<? "
        "ORDER BY crawl_date DESC, id DESC LIMIT 1",
        (module, shop_name or "", order_tid, before_date)).fetchone()
    if row:
        return (row["process_status"] or STATUS_PROCESSABLE, row["note"] or "")
    return STATUS_PROCESSABLE, ""


def save_rows(module: str, shop_name: str, shop_id: str, qn_account: str,
              crawl_date: str, rows: list,
              keep_state: dict | None = None) -> int:
    """批量写入明细，返回写入条数。

    处理状态/备注的取值优先级：
    1) keep_state 中有该订单号（同日再次采集前对当天记录的快照，可能含人工修改）；
    2) 否则取「早于当天」的最新一条历史记录；
    3) 都没有则用默认「可处理 / 空备注」。
    """
    if not rows:
        return 0
    ts = _now()
    with _conn() as conn:
        saved = 0
        for r in rows:
            tid = r["order_tid"]
            if keep_state and tid and tid in keep_state:
                status, note = keep_state[tid]
            else:
                status, note = _latest_status(conn, module, shop_name, tid, crawl_date)
            conn.execute(
                "INSERT OR REPLACE INTO diagnosis_records("
                "module, shop_name, shop_id, qn_account, order_tid, item_id, "
                "item_title, item_img, item_url, crawl_date, payload, "
                "process_status, note, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (module, shop_name, shop_id, qn_account, r["order_tid"],
                 r["item_id"], r["item_title"], r["item_img"], r["item_url"],
                 crawl_date, json.dumps(r["payload"], ensure_ascii=False),
                 status, note, ts, ts))
            saved += 1
        return saved


# ==================== 查询 ====================
def _where(module: str, shop: str, order_tid: str,
           crawl_date_start: str, crawl_date_end: str,
           process_status: str) -> tuple:
    sql = " WHERE module=?"
    args: list = [module]
    if shop:
        sql += " AND shop_name=?"
        args.append(shop)
    if order_tid:
        sql += " AND order_tid LIKE ?"
        args.append(f"%{order_tid}%")
    if crawl_date_start:
        sql += " AND crawl_date>=?"
        args.append(crawl_date_start)
    if crawl_date_end:
        sql += " AND crawl_date<=?"
        args.append(crawl_date_end)
    if process_status:
        sql += " AND process_status=?"
        args.append(process_status)
    return sql, args


def _to_dict(row) -> dict:
    d = dict(row)
    try:
        d["payload"] = json.loads(d.get("payload") or "{}")
    except Exception:
        d["payload"] = {}
    return d


def query_records(module: str, *, shop: str = "", order_tid: str = "",
                  crawl_date_start: str = "", crawl_date_end: str = "",
                  process_status: str = "",
                  limit: int = 50, offset: int = 0) -> list:
    where, args = _where(module, shop, order_tid, crawl_date_start,
                         crawl_date_end, process_status)
    sql = ("SELECT * FROM diagnosis_records" + where +
           " ORDER BY crawl_date DESC, id DESC LIMIT ? OFFSET ?")
    args += [int(limit), int(offset)]
    with _conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [_to_dict(r) for r in rows]


def count_records(module: str, *, shop: str = "", order_tid: str = "",
                  crawl_date_start: str = "", crawl_date_end: str = "",
                  process_status: str = "") -> int:
    where, args = _where(module, shop, order_tid, crawl_date_start,
                         crawl_date_end, process_status)
    with _conn() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM diagnosis_records" + where,
                           args).fetchone()
    return int(row["n"])


def distinct_shops(module: str) -> list:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT shop_name FROM diagnosis_records "
            "WHERE module=? AND shop_name<>'' ORDER BY shop_name",
            (module,)).fetchall()
    return [r["shop_name"] for r in rows]


def get_record(module: str, rid: int) -> dict | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM diagnosis_records WHERE module=? AND id=?",
            (module, int(rid))).fetchone()
    return _to_dict(row) if row else None


# ==================== 处理状态 / 备注 ====================
def set_status(module: str, ids: list, status: str) -> int:
    """批量设置处理状态。返回更新条数。"""
    if not ids or status not in PROCESS_STATUSES:
        return 0
    ts = _now()
    with _conn() as conn:
        cur = conn.executemany(
            "UPDATE diagnosis_records SET process_status=?, updated_at=? "
            "WHERE module=? AND id=?",
            [(status, ts, module, int(i)) for i in ids])
        return cur.rowcount


def toggle_status(module: str, rid: int) -> str | None:
    """单条切换处理状态（可处理 <-> 不可处理），返回新状态。"""
    with _conn() as conn:
        row = conn.execute(
            "SELECT process_status FROM diagnosis_records WHERE module=? AND id=?",
            (module, int(rid))).fetchone()
        if not row:
            return None
        cur = row["process_status"] or STATUS_PROCESSABLE
        new = (STATUS_UNPROCESSABLE if cur == STATUS_PROCESSABLE
               else STATUS_PROCESSABLE)
        conn.execute(
            "UPDATE diagnosis_records SET process_status=?, updated_at=? "
            "WHERE module=? AND id=?",
            (new, _now(), module, int(rid)))
        return new


def set_note(module: str, rid: int, note: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE diagnosis_records SET note=?, updated_at=? "
            "WHERE module=? AND id=?",
            (note or "", _now(), module, int(rid)))

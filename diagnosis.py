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
    payload = {
        "商品": item.get("text", "") or "",
        "退款编号": _val(x, "x1"),
        "订单编号": _val(x, "x2"),
        "买家昵称": _val(x, "x3"),
        "退款发起时间": _val(x, "x4"),
        "首次品退原因": _val(x, "x5"),
        "签收时间": _val(x, "x6"),
    }
    return _row_from(item, _val(x, "x2"), payload)


def _parse_pickup(x: dict) -> dict:
    item = _item(x, "x1")
    payload = {
        "商品": item.get("text", "") or "",
        "订单编号": _val(x, "x0"),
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
    return _row_from(item, _val(x, "x0"), payload)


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
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_diag_unique
                    ON diagnosis_records(module, shop_name, order_tid, crawl_date)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_diag_query
                    ON diagnosis_records(module, crawl_date)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_diag_order
                    ON diagnosis_records(module, order_tid)""")
    conn.commit()
    return conn


# ==================== 写入 ====================
def delete_day(module: str, shop_name: str, crawl_date: str) -> int:
    """删除某店铺某天（实时日期）的旧数据，供重复执行时先清空再重爬。"""
    with _conn() as conn:
        cur = conn.execute(
            "DELETE FROM diagnosis_records "
            "WHERE module=? AND shop_name=? AND crawl_date=?",
            (module, shop_name, crawl_date))
        return cur.rowcount


def _latest_status(conn, module: str, order_tid: str, before_date: str) -> tuple:
    """取该订单号最近一条更早日期的 (处理状态, 备注)。无历史则返回默认值。"""
    if not order_tid:
        return STATUS_PROCESSABLE, ""
    row = conn.execute(
        "SELECT process_status, note FROM diagnosis_records "
        "WHERE module=? AND order_tid=? AND crawl_date<? "
        "ORDER BY crawl_date DESC, id DESC LIMIT 1",
        (module, order_tid, before_date)).fetchone()
    if row:
        return (row["process_status"] or STATUS_PROCESSABLE, row["note"] or "")
    return STATUS_PROCESSABLE, ""


def save_rows(module: str, shop_name: str, shop_id: str, qn_account: str,
              crawl_date: str, rows: list) -> int:
    """批量写入明细。写入前按订单号继承最近日期的处理状态与备注。返回写入条数。"""
    if not rows:
        return 0
    ts = _now()
    with _conn() as conn:
        saved = 0
        for r in rows:
            status, note = _latest_status(conn, module, r["order_tid"], crawl_date)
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

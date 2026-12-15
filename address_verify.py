# -*- coding: utf-8 -*-
"""模块三：地址核对（比对、备注更新、结果存储与查询）。

说明：
- 地址一致性判断**仅使用大模型**（OpenAI 兼容接口），未配置或调用失败则中止，
  不做启发式兜底，避免在生产数据上产生误判。
- 结果存储、组合查询、已核对订单去重，保证不重复消耗模型调用与重复改备注。
"""

import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta

import requests

import config, store
from common import TaskStoppedException, check_stop, safe_sleep
from common import log as _base_log


def log(msg):
    """地址核对模块日志：统一加 [核对] 前缀，便于与地址更新日志区分。"""
    s = str(msg)
    stripped = s.lstrip("\n")
    lead = s[:len(s) - len(stripped)]
    _base_log(lead + "[核对] " + stripped)

# 核对记录展示列（勾选列由 Treeview 的 #0 tree 列承载，不在此列表内）
RESULT_HEADERS = ["店铺名称", "订单号", "寄回地址", "退货地址",
                  "核对结果", "备注内容", "核对时间", "审核状态"]

# 审核状态
REVIEW_PENDING = "pending"
REVIEW_APPROVED = "approved"
REVIEW_REJECTED = "rejected"
REVIEW_TEXT = {
    REVIEW_PENDING: "待审核",
    REVIEW_APPROVED: "已通过",
    REVIEW_REJECTED: "已驳回",
}

# 备注内容过滤选项：既支持「有无备注」快速过滤（含空串），
# 也支持直接输入关键字做模糊搜索（见 _memo_filter_sql）。
MEMO_FILTER_ALL = "全部"
MEMO_FILTER_NONE = "无备注"
MEMO_FILTER_HAS = "有备注"
MEMO_FILTER_OPTIONS = [MEMO_FILTER_ALL, MEMO_FILTER_NONE, MEMO_FILTER_HAS]

# 备注写入后的回读确认：最多尝试次数与每次失败后的等待秒数
MEMO_MAX_RETRY = 3
MEMO_RETRY_DELAY = 1.0


# ==================== 大模型异常 ====================
class LLMNotConfiguredError(Exception):
    """未配置大模型（base_url/api_key 缺失），地址核对无法进行。"""


class LLMCompareError(Exception):
    """大模型调用失败（网络/鉴权/返回异常），地址核对中止。"""


def llm_config() -> dict:
    """读取当前大模型配置（供界面展示/校验）。

    优先级：环境变量 > 界面设置(app_store.json)。
      QZ_LLM_BASE_URL / QZ_LLM_API_KEY / QZ_LLM_MODEL
    便于“不在本地保存密钥/临时切换模型”的场景。
    """
    cfg = (store.get_settings().get("llm") or {})
    store_base = (cfg.get("base_url") or "").strip()
    store_key = (cfg.get("api_key") or "").strip()
    store_model = (cfg.get("model") or "").strip()
    env_base = (os.environ.get("QZ_LLM_BASE_URL") or "").strip()
    env_key = (os.environ.get("QZ_LLM_API_KEY") or "").strip()
    env_model = (os.environ.get("QZ_LLM_MODEL") or "").strip()
    if env_key:
        key_source = "环境变量"
    elif store_key:
        key_source = "设置"
    else:
        key_source = "无"
    return {
        "base_url": env_base or store_base,
        "api_key": env_key or store_key,
        "model": env_model or store_model or "gpt-4o-mini",
        "key_source": key_source,
    }


def llm_configured() -> bool:
    c = llm_config()
    return bool(c["base_url"] and c["api_key"])


def test_llm_connection(base_url: str = "", api_key: str = "", model: str = "",
                        prompt: str = "hello", timeout: int = 30) -> str:
    """用一次最小对话请求验证大模型配置是否可用。

    参数留空时回退到当前生效配置（环境变量 > 设置）。
    成功返回模型回复文本；未配置抛 LLMNotConfiguredError，调用失败抛 LLMCompareError。
    """
    cfg = llm_config()
    base_url = (base_url or "").strip() or cfg["base_url"]
    api_key = (api_key or "").strip() or cfg["api_key"]
    model = (model or "").strip() or cfg["model"] or "gpt-4o-mini"
    if not (base_url and api_key):
        raise LLMNotConfiguredError("未配置大模型(base_url/api_key)，请填写后再测试")

    endpoint = _build_llm_endpoint(base_url)
    try:
        resp = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}",
                     "Content-Type": "application/json"},
            json={
                "model": model,
                "temperature": 0,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=timeout,
        )
    except Exception as e:
        raise LLMCompareError(f"连接失败: {e}")

    if resp.status_code != 200:
        raise LLMCompareError(f"HTTP {resp.status_code}: {resp.text[:300]}")
    try:
        content = resp.json()["choices"][0]["message"]["content"]
    except Exception:
        raise LLMCompareError(f"返回格式异常: {resp.text[:300]}")
    content = (content or "").strip()
    if not content:
        raise LLMCompareError("模型返回内容为空")
    return content


# ==================== 数据库 ====================
def _ensure_column(conn, table: str, column: str, decl: str):
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _db():
    os.makedirs(config.DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(config.RESULT_DB_FILE)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            qz TEXT, shop TEXT, tid TEXT, refund_id TEXT,
            merchant_addr TEXT, upstream_addr TEXT,
            result TEXT, memo TEXT, noted INTEGER,
            review_status TEXT DEFAULT 'pending',
            review_time TEXT DEFAULT '',
            review_note TEXT DEFAULT '',
            ts TEXT
        )
    """)
    # 兼容旧库：补齐新增列
    _ensure_column(conn, "results", "refund_id", "TEXT")
    _ensure_column(conn, "results", "memo", "TEXT")
    _ensure_column(conn, "results", "review_status", "TEXT DEFAULT 'pending'")
    _ensure_column(conn, "results", "review_time", "TEXT DEFAULT ''")
    _ensure_column(conn, "results", "review_note", "TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_qs ON results(qz, shop)")
    conn.commit()
    return conn


def append_result(qz: str, shop: str, tid: str, merchant_addr: str,
                  upstream_addr: str, result: str, noted: bool, reason: str = "",
                  refund_id: str = "", memo: str = ""):
    """写入一条核对记录。

    memo 为实际写入的「处理备注」内容（一致并更新成功时通常为 "1"），
    未更新备注则为空字符串；review_status 默认待审核。
    """
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 核对记录统一写 SQLite，供 UI 查询（不再使用任何文本记录文件）
    conn = _db()
    try:
        conn.execute(
            "INSERT INTO results(qz,shop,tid,refund_id,merchant_addr,upstream_addr,"
            "result,memo,noted,review_status,ts)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (qz, shop, str(tid), str(refund_id or ""), merchant_addr, upstream_addr,
             result, memo, 1 if noted else 0, REVIEW_PENDING, ts),
        )
        conn.commit()
    finally:
        conn.close()


def cleanup_results(days: int = config.RECORD_KEEP_DAYS):
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    conn = _db()
    try:
        conn.execute("DELETE FROM results WHERE ts < ?", (cutoff,))
        conn.commit()
    finally:
        conn.close()


def _memo_filter_sql(memo: str) -> tuple[str, list]:
    """备注内容过滤条件。

    - 空 / 全部：不过滤
    - 无备注：备注为空串或纯空白（支持空串过滤查询）
    - 有备注：备注非空
    - 其它文本：按关键字模糊搜索备注内容
    """
    m = str(memo or "").strip()
    if m in ("", MEMO_FILTER_ALL):
        return "", []
    if m in (MEMO_FILTER_NONE, "无", "空", "无备注内容"):
        return " AND COALESCE(TRIM(memo),'')=''", []
    if m in (MEMO_FILTER_HAS, "有", "有备注内容"):
        return " AND COALESCE(TRIM(memo),'')<>''", []
    return " AND COALESCE(memo,'') LIKE ?", [f"%{m}%"]


def _where(shop: str = "", result: str = "", review_status: str = "",
           time_range: str = "", qz: str = "",
           tid_keyword: str = "", memo: str = "") -> tuple[str, list]:
    sql = " FROM results WHERE 1=1"
    params: list = []
    if qz:
        sql += " AND qz=?"
        params.append(qz)
    if shop:
        sql += " AND shop LIKE ?"
        params.append(f"%{shop}%")
    if tid_keyword:
        sql += " AND tid LIKE ?"
        params.append(f"%{tid_keyword}%")
    memo_sql, memo_params = _memo_filter_sql(memo)
    sql += memo_sql
    params.extend(memo_params)
    if result:
        sql += " AND result=?"
        params.append(result)
    if review_status:
        sql += " AND review_status=?"
        params.append(review_status)
    since, until = _time_range_bounds(time_range)
    if since:
        sql += " AND ts >= ?"
        params.append(since)
    if until:
        sql += " AND ts < ?"
        params.append(until)
    # 「无法核对」不再写入核对记录；历史遗留的此类记录也不参与查询/展示
    sql += " AND COALESCE(result,'') <> '无法核对'"
    return sql, params


def distinct_shops() -> list:
    """库中实际产生过的店铺（去重、去空白），供「店铺名称」下拉使用。"""
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT DISTINCT TRIM(shop) AS s FROM results "
            "WHERE TRIM(COALESCE(shop,''))<>'' "
            "AND COALESCE(result,'') <> '无法核对' ORDER BY s"
        ).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows if r[0]]


def query_results(*, shop: str = "", result: str = "", review_status: str = "",
                  time_range: str = "", qz: str = "", tid_keyword: str = "",
                  memo: str = "", limit: int = 50, offset: int = 0) -> list:
    """多条件查询，按核对时间逆序分页返回 dict 列表（含记录 id）。"""
    where, params = _where(shop, result, review_status, time_range, qz,
                           tid_keyword, memo)
    sql = ("SELECT id,qz,shop,tid,refund_id,merchant_addr,upstream_addr,"
           "result,memo,noted,review_status,review_time,review_note,ts"
           + where + " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?")
    params += [int(limit), int(offset)]
    conn = _db()
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        out.append({
            "id": r[0], "qz": r[1], "shop": r[2], "tid": r[3], "refund_id": r[4],
            "merchant_addr": r[5], "upstream_addr": r[6], "result": r[7],
            "memo": r[8] or "", "noted": bool(r[9]), "review_status": r[10],
            "review_time": r[11], "review_note": r[12], "ts": r[13],
        })
    return out


def count_results(*, shop: str = "", result: str = "", review_status: str = "",
                  time_range: str = "", qz: str = "", tid_keyword: str = "",
                  memo: str = "") -> int:
    where, params = _where(shop, result, review_status, time_range, qz,
                           tid_keyword, memo)
    conn = _db()
    try:
        row = conn.execute("SELECT COUNT(*) AS n" + where, params).fetchone()
    finally:
        conn.close()
    return int(row[0])


def get_result(rid: int) -> dict | None:
    conn = _db()
    try:
        row = conn.execute(
            "SELECT id,qz,shop,tid,refund_id,merchant_addr,upstream_addr,"
            "result,memo,noted,review_status,review_time,review_note,ts"
            " FROM results WHERE id=?", (int(rid),)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {
        "id": row[0], "qz": row[1], "shop": row[2], "tid": row[3], "refund_id": row[4],
        "merchant_addr": row[5], "upstream_addr": row[6], "result": row[7],
        "memo": row[8] or "", "noted": bool(row[9]), "review_status": row[10],
        "review_time": row[11], "review_note": row[12], "ts": row[13],
    }


def batch_review(ids: list, status: str, note: str = "") -> int:
    """批量审核。review_time 自动取当前时间。返回更新条数。"""
    if not ids or status not in (REVIEW_APPROVED, REVIEW_REJECTED):
        return 0
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = _db()
    try:
        cur = conn.executemany(
            "UPDATE results SET review_status=?, review_time=?, review_note=?"
            " WHERE id=?",
            [(status, ts, note or "", int(i)) for i in ids],
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def update_result_and_memo(rid: int, result: str, memo: str,
                           noted: bool | None = None) -> bool:
    """人工修改某条记录的核对结果与备注内容（本地落库）。

    noted 传入时同步更新「备注已生效」标记；不传则按 memo 是否有值推断。
    """
    if noted is None:
        noted = bool(str(memo or "").strip())
    conn = _db()
    try:
        conn.execute(
            "UPDATE results SET result=?, memo=?, noted=? WHERE id=?",
            (result, memo, 1 if noted else 0, int(rid)))
        conn.commit()
        return True
    finally:
        conn.close()


def consistent_tids(qz: str, shop: str) -> set:
    """库中「核对结果=一致」的订单号集合（供任务完成后的备注补写使用）。"""
    tids = set()
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT DISTINCT tid FROM results"
            " WHERE qz=? AND shop=? AND result='一致'", (qz, shop)).fetchall()
        tids |= {str(r[0]) for r in rows if r[0] is not None}
    finally:
        conn.close()
    return tids


def get_memo_by_tid(qz: str, shop: str, tid: str) -> str | None:
    """取该订单最近一条核对记录的本地备注内容；无记录返回 None。"""
    conn = _db()
    try:
        row = conn.execute(
            "SELECT memo FROM results WHERE qz=? AND shop=? AND tid=?"
            " ORDER BY ts DESC, id DESC LIMIT 1",
            (qz, shop, str(tid))).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return row[0] or ""


def update_memo_by_tid(qz: str, shop: str, tid: str, memo: str,
                       noted: bool = True) -> int:
    """把该订单所有核对记录的本地备注内容更新为 memo，返回更新条数。"""
    conn = _db()
    try:
        cur = conn.execute(
            "UPDATE results SET memo=?, noted=? WHERE qz=? AND shop=? AND tid=?",
            (memo, 1 if noted else 0, qz, shop, str(tid)))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


# ===== 临时：备注更新接口 Mock（验证定时任务风控/重登用；置 False 恢复真实调用）=====
MOCK_MEMO_UPDATE = False


def _apply_refund_memo(client, qz: str, refund_id: str, memo: str) -> bool:
    """统一入口：调雀手「处理备注更新」接口，MOCK 开启时只记日志并返回成功。"""
    if MOCK_MEMO_UPDATE:
        log(f"[MOCK] 跳过备注更新接口：雀手={qz} 退款单={refund_id} "
            f"备注={memo!r}")
        return True
    # 真实调用（验证完成后由 MOCK_MEMO_UPDATE=False 恢复）
    return bool(client.update_refund_memo(refund_id, memo or ""))


def _read_refund_item(client, shop_ids: list, tid: str, refund_id: str,
                      start_date: str, end_date: str):
    """按订单号回读雀手退款单（仅「待商家收货」），返回 (found, item)。"""
    page = 1
    total_pages = 1
    while page <= total_pages:
        check_stop()
        data = client.get_refund_list(shop_ids, start_date, end_date, page,
                                      tid=str(tid))
        if data is None:
            return False, None
        items = data.get("res") or []
        same_tid = [it for it in items
                    if str(_pick(it, "tid", "tidStr")) == str(tid)]
        # 优先按 refundId 精确匹配，避免同一订单多条退款记录时读错
        for it in same_tid:
            if str(_pick(it, "refundId", "refundIdStr")) == str(refund_id):
                return True, it
        if same_tid:
            return True, same_tid[0]
        try:
            total_pages = int(data.get("pnCount") or 1)
        except Exception:
            total_pages = 1
        page += 1
    return False, None


def read_refund_memo(client, shop_ids: list, tid: str, refund_id: str,
                     start_date: str = "", end_date: str = ""):
    """回读雀手该退款单的处理备注，返回 (found, memo_text)。"""
    found, item = _read_refund_item(client, shop_ids, tid, refund_id,
                                    start_date, end_date)
    if not found or item is None:
        return False, ""
    return True, _refund_memo_text(item)


def push_memo_verified(client, qz: str, shop_ids: list, tid: str,
                       refund_id: str, memo: str, start_date: str = "",
                       end_date: str = "",
                       max_retry: int = MEMO_MAX_RETRY) -> bool:
    """写入备注并回读确认。

    只有「接口返回成功 且 回读内容等于写入内容」才算成功；否则最多重试
    max_retry 次，全部失败返回 False（调用方按失败处理，备注落空串）。
    """
    want = str(memo or "")
    for attempt in range(1, max_retry + 1):
        check_stop()
        ok = _apply_refund_memo(client, qz, refund_id, want)
        found, got = read_refund_memo(client, shop_ids, tid, refund_id,
                                      start_date, end_date)
        if ok and found and got == want:
            log(f"[*] 备注已回读确认：订单 {tid} 退款单 {refund_id} 备注={want!r}")
            return True
        detail = f"回读={got!r}" if found else "退款单未查询到，无法回读"
        log(f"[!] 备注回读未确认（第 {attempt}/{max_retry} 次）：订单 {tid} "
            f"退款单 {refund_id} 接口ok={ok} {detail} 期望={want!r}")
        if attempt < max_retry:
            safe_sleep(MEMO_RETRY_DELAY)
    return False


def push_memo(qz: str, refund_id: str, memo: str, shop: str = "", tid: str = "",
              start_date: str = "", end_date: str = "") -> bool:
    """人工编辑备注：先推送并回读确认，成功后才由调用方落库。

    shop/tid 用于回读定位；缺失时退化为单次写入（无法回读确认）。
    """
    if not refund_id:
        log(f"[!] 备注同步失败：订单 {tid or '-'} 缺少 refundId，无法更新雀手备注")
        return False
    if MOCK_MEMO_UPDATE:
        log(f"[MOCK] 跳过备注同步接口：雀手={qz} 退款单={refund_id} 备注={memo!r}")
        return True
    from qz_client import QzClient
    client = QzClient.from_store(qz)
    if not client.ensure_alive():
        log(f"[!] 备注同步失败：雀手 {qz} 登录已失效")
        return False
    log(f"[*] 调用备注更新接口入参：雀手={qz} 退款单={refund_id} 备注={memo!r}")
    shop_ids = _resolve_shop_ids(client, qz, shop) if shop else []
    if not (shop_ids and tid):
        log(f"[!] 缺少回读上下文（店铺/订单号），仅执行写入不校验回读："
            f"订单 {tid or '-'} 退款单 {refund_id}")
        return _apply_refund_memo(client, qz, refund_id, memo or "")
    if not start_date:
        start_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
    if not end_date:
        end_date = datetime.now().strftime("%Y-%m-%d")
    ok = push_memo_verified(client, qz, shop_ids, tid, refund_id, memo,
                            start_date, end_date)
    log(f"[*] 备注更新接口返回（含回读校验）：ok={ok}")
    return ok


def _time_range_bounds(time_range: str):
    """返回 (since, until) 时间字符串，闭下界开上界。"""
    now = datetime.now()
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    fmt = "%Y-%m-%d %H:%M:%S"
    if time_range in ("今日", "today"):
        return today0.strftime(fmt), ""
    if time_range in ("昨日", "yesterday"):
        return (today0 - timedelta(days=1)).strftime(fmt), today0.strftime(fmt)
    if time_range in ("7天", "7d"):
        return (now - timedelta(days=7)).strftime(fmt), ""
    if time_range in ("30天", "30d"):
        return (now - timedelta(days=30)).strftime(fmt), ""
    return "", ""


# ==================== 地址比对（仅大模型）====================
def _build_llm_endpoint(base_url: str) -> str:
    """兼容两种填法：填到 /v1 或直接填完整 /chat/completions 端点。"""
    base_url = (base_url or "").rstrip("/")
    if base_url.endswith("/chat/completions"):
        return base_url
    return f"{base_url}/chat/completions"


def _build_compare_prompt(a: str, b: str) -> str:
    return (
        "你是电商退货地址核对助手。请判断下面的【寄回地址】与【退货地址】"
        "是否指向同一个实际收件地点。\n"
        "判定规则：\n"
        "1. 只比较具体的收件地点是否相同，忽略姓名、电话、邮编的差异；\n"
        "2. 忽略空格、标点，以及省/市/区/县/镇/街道等行政区划写法差异，"
        "这些不同不算地址不一致；\n"
        "3. 忽略地址末尾的括号备注（如【七小安】）及“几个卷帘门”这类描述性补充；\n"
        "4. 但如果门牌号、楼栋号、单元/楼层、房间号等具体编号不同，"
        "则一定判为不一致；\n"
        "5. 只有确认是同一收件地点时才判为一致。\n"
        "只输出一个英文单词：一致输出 true，不一致输出 false。"
        "不要输出任何其他内容，不要解释，不要 JSON。\n\n"
        f"【寄回地址】：{a}\n"
        f"【退货地址】：{b}"
    )


def _parse_llm_bool(content: str) -> bool:
    """从模型输出中解析一致性布尔结果。

    只期望 true / false，容错处理：
    - 代码块包裹（```/```json）、大小写、前后空白；
    - 兼容历史 JSON 形式 {"consistent": true/false, ...}。
    """
    text = (content or "").strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()
    low = text.lower()

    # 兼容旧 JSON 形式
    if "consistent" in low:
        try:
            data = json.loads(text)
            return bool(data.get("consistent"))
        except Exception:
            m = re.search(r"\{.*\}", text, re.S)
            if m:
                try:
                    return bool(json.loads(m.group(0)).get("consistent"))
                except Exception:
                    pass

    # 只取 true/false
    if re.search(r"\btrue\b", low):
        return True
    if re.search(r"\bfalse\b", low):
        return False
    raise ValueError(f"无法解析模型输出: {text[:200]}")


def compare_addresses(a: str, b: str) -> tuple[bool, str]:
    """地址一致性判定：**只允许走大模型**。

    - 未配置大模型 → 抛 LLMNotConfiguredError；
    - 多次调用失败 → 抛 LLMCompareError；
    不提供启发式兜底，避免在生产数据上产生误判。
    """
    cfg = llm_config()
    if not (cfg["base_url"] and cfg["api_key"]):
        raise LLMNotConfiguredError(
            "未配置大模型(base_url/api_key)，请在「设置」中填写后重试")

    endpoint = _build_llm_endpoint(cfg["base_url"])
    prompt = _build_compare_prompt(a, b)
    payload = {
        "model": cfg["model"],
        "temperature": 0,
        "messages": [{"role": "user", "content": prompt}],
    }

    last_err = None
    for attempt in range(1, 4):
        try:
            # 大模型请求体必须完整记录到按天日志（便于追溯核对依据）
            try:
                log(f"[LLM] 请求体(第{attempt}次): "
                    f"{json.dumps(payload, ensure_ascii=False)}")
            except Exception:
                pass
            resp = requests.post(
                endpoint,
                headers={"Authorization": f"Bearer {cfg['api_key']}",
                         "Content-Type": "application/json"},
                json=payload,
                timeout=60,
            )
            # 大模型响应体必须完整记录
            try:
                log(f"[LLM] 响应体(第{attempt}次) HTTP {resp.status_code}: {resp.text}")
            except Exception:
                pass
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            content = resp.json()["choices"][0]["message"]["content"]
            consistent = _parse_llm_bool(content)
            return consistent, "大模型判定"
        except Exception as e:
            last_err = e
            log(f"[!] 大模型比对失败({attempt}/3): {e}")
            if attempt < 3:
                time.sleep(2 * attempt)

    raise LLMCompareError(f"大模型调用连续失败: {last_err}")


# ==================== 已核对订单 ====================
def verified_tids(qz: str, shop: str) -> set:
    """已调用大模型核对过的订单号集合（仅 SQLite）。"""
    tids = set()
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT tid FROM results WHERE qz=? AND shop=?", (qz, shop)
        ).fetchall()
        tids |= {str(r[0]) for r in rows if r[0] is not None}
    finally:
        conn.close()
    return tids


# ==================== 运行入口 ====================
def _pick(item: dict, *keys):
    for k in keys:
        v = item.get(k)
        if v not in (None, ""):
            return v
    return ""


# 备注接口 update_refund_memo 写入的字段名（refundMemo）；列表响应通常以同名键返回。
# 兼容少量可能的命名差异；备注是自由文本，"0"/"false" 等字符串内容都算有效备注。
_REFUND_MEMO_KEYS = ("refundMemo", "refund_memo", "memo")


def _refund_memo_text(item: dict) -> str:
    """从退款列表项解析「处理备注」文本。

    None / False / 空串（含纯空白）视为无备注；其余任何字符串内容
    （包括 "0"、"false" 等）均视为有备注。本程序自身只会写 "1" 或空值，
    "0" 只可能来自外部/人工填写，应作为有效备注处理。
    """
    raw = _pick(item, *_REFUND_MEMO_KEYS)
    if raw is None or raw is False:
        return ""
    return str(raw).strip()


def _resolve_shop_ids(client, qz: str, shop: str) -> list:
    # shopId 在【同步店铺】时已随店铺一起落库，这里直接取用；
    # 不再临时调用店铺列表接口兜底，缺失由调用方提示重新同步。
    return store.get_shop_ids(qz, shop)


def _verify_one_shop(qz: str, shop: str, start_date: str, end_date: str,
                     stats: dict):
    from qz_client import QzClient

    client = QzClient.from_store(qz)
    if not client.ensure_alive():
        log(f"[!] 雀手账号 {qz} 登录已失效且无法自动恢复，跳过 {qz}/{shop}")
        stats["failed"] += 1
        return
    shop_ids = _resolve_shop_ids(client, qz, shop)
    if not shop_ids:
        log(f"[!] {qz}/{shop} 无法获取 shopId，跳过（请先在登录页同步店铺）")
        stats["failed"] += 1
        return

    done = verified_tids(qz, shop)
    log(f"[*] {qz}/{shop} 已核对 {len(done)} 笔，开始拉取退款列表 {start_date}~{end_date}")

    page = 1
    total_pages = 1
    while page <= total_pages:
        check_stop()
        data = client.get_refund_list(shop_ids, start_date, end_date, page)
        if data is None:
            log(f"[!] {qz}/{shop} 第 {page} 页拉取失败，跳过该店铺剩余页")
            stats["failed"] += 1
            return
        items = data.get("res") or []
        try:
            total_pages = int(data.get("pnCount") or 1)
        except Exception:
            total_pages = 1

        for item in items:
            check_stop()
            tid = _pick(item, "tid", "tidStr")
            refund_id = _pick(item, "refundId", "refundIdStr")
            merchant_addr = str(_pick(item, "address") or "").strip()  # 商家订单寄回地址
            upstream_addr = str(_pick(item, "refundInfoAddress") or "").strip()  # 上家订单退货地址

            if not tid:
                continue
            if str(tid) in done:
                stats["skipped"] += 1
                continue
            if not refund_id:
                log(f"[!] 订单 {tid} 缺少 refundId，跳过")
                stats["skipped"] += 1
                continue
            # 退款单已有处理备注（备注更新接口写入的同一 refundMemo 字段）：
            # 视为已处理，跳过核对且不写 results，仅记日志、计入 memo_skipped。
            existing_memo = _refund_memo_text(item)
            if existing_memo:
                log(f"[=] {qz}/{shop} 订单 {tid} 退款单 {refund_id} 已存在处理备注"
                    f"（{existing_memo!r}），跳过核对、不写入 results")
                stats["memo_skipped"] = stats.get("memo_skipped", 0) + 1
                continue
            if not merchant_addr or not upstream_addr:
                missing = []
                if not merchant_addr:
                    missing.append("寄回地址(address)")
                if not upstream_addr:
                    missing.append("退货地址(refundInfoAddress)")
                log(f"[?] 无法核对（地址缺失，不写入核对记录）："
                    f"雀手={qz} 店铺={shop} 订单={tid} 退款单={refund_id} "
                    f"缺失字段={'、'.join(missing)}；"
                    f"寄回地址={merchant_addr!r} 退货地址={upstream_addr!r}")
                done.add(str(tid))
                stats["unverifiable"] = stats.get("unverifiable", 0) + 1
                continue

            consistent, reason = compare_addresses(merchant_addr, upstream_addr)
            if consistent:
                ok = push_memo_verified(client, qz, shop_ids, tid, refund_id, "1",
                                        start_date, end_date)
                append_result(qz, shop, tid, merchant_addr, upstream_addr,
                              "一致", ok, reason,
                              refund_id=refund_id, memo=("1" if ok else ""))
                if ok:
                    stats["noted"] += 1
                    log(f"[+] {qz}/{shop} 订单 {tid} 地址一致，已更新备注=1（{reason}）")
                else:
                    stats["memo_unconfirmed"] = stats.get("memo_unconfirmed", 0) + 1
                    log(f"[!] {qz}/{shop} 订单 {tid} 地址一致，但备注更新失败"
                        f"（重试 {MEMO_MAX_RETRY} 次仍未回读确认，备注内容落空串；{reason}）")
            else:
                append_result(qz, shop, tid, merchant_addr, upstream_addr,
                              "不一致", False, reason,
                              refund_id=refund_id, memo="")
                stats["diff"] += 1
                log(f"[-] {qz}/{shop} 订单 {tid} 地址不一致，跳过（{reason}）")
            done.add(str(tid))
            stats["checked"] += 1
        page += 1


def _fetch_waiting_items(client, shop_ids: list, start_date: str,
                         end_date: str) -> list | None:
    """分页拉取「待商家收货」全部退款单；任一分页失败返回 None。"""
    items = []
    page = 1
    total_pages = 1
    while page <= total_pages:
        check_stop()
        data = client.get_refund_list(shop_ids, start_date, end_date, page)
        if data is None:
            return None
        items.extend(data.get("res") or [])
        try:
            total_pages = int(data.get("pnCount") or 1)
        except Exception:
            total_pages = 1
        page += 1
    return items


def _reconcile_one_shop(qz: str, shop: str, start_date: str, end_date: str,
                        stats: dict):
    from qz_client import QzClient

    client = QzClient.from_store(qz)
    if not client.ensure_alive():
        log(f"[!] 备注补写：雀手账号 {qz} 登录已失效，跳过 {qz}/{shop}")
        stats["failed_shop"] += 1
        return
    shop_ids = _resolve_shop_ids(client, qz, shop)
    if not shop_ids:
        log(f"[!] 备注补写：{qz}/{shop} 无法获取 shopId，跳过（请先同步店铺）")
        stats["failed_shop"] += 1
        return
    items = _fetch_waiting_items(client, shop_ids, start_date, end_date)
    if items is None:
        log(f"[!] 备注补写：{qz}/{shop} 待商家收货列表拉取失败，跳过该店铺")
        stats["failed_shop"] += 1
        return

    consistent = consistent_tids(qz, shop)
    log(f"[*] 备注补写：{qz}/{shop} 待商家收货 {len(items)} 笔，"
        f"库中核对一致 {len(consistent)} 笔")
    for item in items:
        check_stop()
        tid = _pick(item, "tid", "tidStr")
        refund_id = _pick(item, "refundId", "refundIdStr")
        stats["scanned"] += 1
        if not tid or str(tid) not in consistent:
            continue
        stats["matched"] += 1
        # 雀手订单已有备注内容 → 跳过
        if _refund_memo_text(item):
            stats["skipped"] += 1
            continue
        if not refund_id:
            stats["failed"] += 1
            log(f"[!] 备注补写：{qz}/{shop} 订单 {tid} 缺少 refundId，无法更新")
            continue
        desired = (get_memo_by_tid(qz, shop, tid) or "").strip() or "1"
        ok = push_memo_verified(client, qz, shop_ids, tid, refund_id, desired,
                                start_date, end_date)
        if ok:
            update_memo_by_tid(qz, shop, tid, desired, noted=True)
            stats["updated"] += 1
            log(f"[+] 备注补写成功：{qz}/{shop} 订单 {tid} 备注={desired!r}")
        else:
            stats["failed"] += 1
            log(f"[!] 备注补写失败：{qz}/{shop} 订单 {tid} 重试 {MEMO_MAX_RETRY} "
                f"次仍未回读确认")


def reconcile_memos(pairs: list, start_date: str, end_date: str):
    """地址核对任务完成后的备注补写校验。

    拉取所有「待商家收货」退款单，与库中「核对结果=一致」的订单号比对：
    - 雀手已有备注内容 → 跳过；
    - 雀手无备注 → 取库中备注内容（为空则用 "1"）写入雀手并回读确认，
      最多重试 MEMO_MAX_RETRY 次；确认成功才把库中备注更新为该值。
    """
    if not pairs:
        return
    total = {"scanned": 0, "matched": 0, "skipped": 0,
             "updated": 0, "failed": 0, "failed_shop": 0}
    log("[*] 开始备注补写校验（待商家收货订单 vs 库中核对一致记录）")
    for qz, shop in pairs:
        check_stop()
        try:
            _reconcile_one_shop(qz, shop, start_date, end_date, total)
        except TaskStoppedException:
            raise
        except Exception as e:
            total["failed_shop"] += 1
            log(f"[!] {qz}/{shop} 备注补写异常: {e}")
    log(f"[*] 备注补写校验完成：扫描 {total['scanned']} 笔，"
        f"命中核对一致 {total['matched']} 笔，雀手已有备注跳过 {total['skipped']} 笔，"
        f"补写确认成功 {total['updated']} 笔，补写失败 {total['failed']} 笔，"
        f"店铺异常 {total['failed_shop']} 个")


def run_verify(pairs: list, start_date: str, end_date: str):
    """地址核对主流程。

    pairs: [(雀手账号, 店铺名称), ...]
    1) 按店铺获取 shopId，分页拉取雀手“退款管理列表”；
    2) 商家订单 address vs 上家订单 refundInfoAddress 做**大模型**比对；
    3) 已核对过（SQLite 记录库有记录）的订单直接跳过，不重复调用大模型；
    4) 一致 → 更新“处理备注(refundMemo)”=1，noted=True；否则 noted=False。

    大模型未配置/调用失败会抛异常并中止，避免在生产数据上误判误写。
    """
    if not pairs:
        log("[!] 没有可核对的店铺")
        return
    if not llm_configured():
        raise LLMNotConfiguredError(
            "地址一致性判断仅支持大模型，请先在「大模型配置」中填写 base_url 与 api_key")

    total = {"checked": 0, "noted": 0, "diff": 0, "skipped": 0,
             "failed": 0, "unverifiable": 0, "memo_skipped": 0,
             "memo_unconfirmed": 0}
    log(f"[*] 地址核对开始，共 {len(pairs)} 个店铺")
    for qz, shop in pairs:
        check_stop()
        try:
            _verify_one_shop(qz, shop, start_date, end_date, total)
        except (LLMNotConfiguredError, LLMCompareError):
            # 大模型异常：终止整个任务，交由界面展示
            raise
        except Exception as e:
            log(f"[!] {qz}/{shop} 核对异常: {e}")
            total["failed"] += 1
    log(f"[*] 地址核对完成：新核对 {total['checked']} 笔，"
        f"一致并备注 {total['noted']} 笔，不一致 {total['diff']} 笔，"
        f"已有备注跳过 {total.get('memo_skipped', 0)} 笔，"
        f"备注回读未确认 {total.get('memo_unconfirmed', 0)} 笔，"
        f"无法核对 {total.get('unverifiable', 0)} 笔（地址缺失，仅记日志不落库），"
        f"跳过 {total['skipped']} 笔，失败 {total['failed']} 项")
    # 本轮核对任务完成后，对「待商家收货」中库内核对一致的订单做备注补写校验
    reconcile_memos(pairs, start_date, end_date)

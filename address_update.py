# -*- coding: utf-8 -*-
"""模块二：地址更新。

使用登录模块已保存的雀手 cookie / 千牛 cookie 执行：
  雀手按店铺查订单 -> 取供应商退货地址 -> 千牛改第 3 条退货地址 + mtop 改订单地址 + 回查校验。
记录统一写入 SQLite 记录库（update_records），保留 30 天。
"""

import json
import re
from datetime import datetime

import store, update_records
from common import TaskStoppedException, check_stop, safe_sleep
from common import log as _base_log


def log(msg):
    """地址更新模块日志：统一加 [更新] 前缀，便于与地址核对日志区分。"""
    s = str(msg)
    stripped = s.lstrip("\n")
    lead = s[:len(s) - len(stripped)]
    _base_log(lead + "[更新] " + stripped)
from qn_client import NeedVerifyException, QnSession, is_valid_parsed_address
from qz_client import QzClient


_PHONE_RE = re.compile(r"1[3-9]\d{9}")


def _norm_space(s) -> str:
    """把任意文本收敛成单空格分隔的紧凑字符串。"""
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _collapse_repeat(s: str) -> str:
    """折叠形如 “A A” 的整段重复（例如详情被拼接了两遍）。"""
    s = _norm_space(s)
    if not s:
        return s
    n = len(s)
    mid = n // 2
    if n % 2 == 1 and s[mid] == " " and s[:mid] == s[mid + 1:]:
        return s[:mid].strip()
    toks = s.split(" ")
    out = []
    for t in toks:
        if out and out[-1] == t:
            continue
        out.append(t)
    return " ".join(out)


def _dedupe_parts(parts) -> str:
    """按顺序拼接地址分段，自动去掉互相包含的重复段（如镇名里已含详情）。"""
    vals = [_norm_space(p) for p in parts]
    vals = [v for v in vals if v]
    out = []
    for v in vals:
        if out:
            last = out[-1]
            if v == last or v in last:
                continue
            if last in v:
                out[-1] = v
                continue
        if v in " ".join(out):
            continue
        out.append(v)
    return " ".join(out)


def _format_person_text(text: str) -> str:
    """把“姓名 手机号 地址”或纯地址文本规整为“姓名 手机号 地址”（去重）。

    雀手地址在未做结构化解析时使用：能提取到姓名/手机号就展示，
    取不到则只展示地址，绝不拼接未获取到的字段。
    """
    s = _norm_space(text)
    if not s:
        return ""
    phone = ""
    m = _PHONE_RE.search(s)
    if m:
        phone = m.group(0)
        s = (s[:m.start()] + " " + s[m.end():]).strip()
    name = ""
    mm = re.match(r"^([\u4e00-\u9fa5]{2,4})\s+", s)
    if mm:
        name = mm.group(1)
        s = s[mm.end():].strip()
    s = _collapse_repeat(s)
    return " ".join(x for x in (name, phone, s) if x).strip()


def _format_parsed_new(info: dict) -> str:
    """结构化解析结果 -> “姓名 手机号 省 市 区 镇 详情”（去重）。"""
    if not info:
        return ""
    name = str(info.get("contactName") or "").strip()
    phone = str(info.get("mobilePhone") or "").strip()
    addr = _dedupe_parts([info.get("provinceName"), info.get("cityName"),
                          info.get("districtName"), info.get("townName"),
                          info.get("adr")])
    return " ".join(x for x in (name, phone, addr) if x).strip()


def _summary_address_text(summary: str) -> str:
    """把 addressSummary（^^^ 分隔）规整为“省 市 区 镇 门牌详情”。

    addressSummary 结构为：省^^^市^^^区^^^镇+完整详情，
    其中最后一段往往又拼了一遍“省市区镇”，例如：
    “天山路街道 上海上海市长宁区天山路街道中山西路522号3号楼1026座”。
    这里按“镇 完整详情”拆开，把详情里已出现的行政区名剔除，只留门牌，
    从而既保留区县信息又不会出现重复前缀。
    """
    parts = [_norm_space(p) for p in str(summary or "").split("^^^")]
    parts = [p for p in parts if p]
    if not parts:
        return ""

    admin = parts[:-1]
    tail = parts[-1]
    head, sep, rest = tail.partition(" ")
    if sep and rest:
        town = head
        detail = rest
    else:
        town = ""
        detail = tail

    # 从详情中剔除已出现的行政区名（镇名按长度优先，避免“市/区”残片）
    names = sorted({n for n in (admin + ([town] if town else [])) if n},
                   key=len, reverse=True)
    leftover = detail
    for name in names:
        leftover = leftover.replace(name, " ")
    leftover = _norm_space(leftover)

    seq = list(admin)
    if town:
        seq.append(town)
    if leftover:
        seq.append(leftover)
    return " ".join(seq).strip()


def _old_address_text(rav: dict) -> str:
    """从订单 returnAddressVO 提取修改前的千牛退货地址。

    展示格式：{姓名} {手机号} {退货地址(去重)}。
    实际字段：returnAddressContentVO 的 fullName / mobile / addressSummary
    （addressSummary 以 ^^^ 分隔省市区与镇+详情，需要专门去重解析）。
    """
    rav = rav or {}
    c = rav.get("returnAddressContentVO") or {}
    name = str(c.get("fullName") or "").strip()
    phone = str(c.get("mobile") or "").strip()

    summary = str(c.get("addressSummary") or "").strip()
    if summary:
        addr = _summary_address_text(summary)
    else:
        addr = _dedupe_parts([c.get("provinceName"), c.get("cityName"),
                              c.get("areaName") or c.get("districtName"),
                              c.get("townName"), c.get("addressDetail")])

    # 兜底：结构化字段缺失时，退回 addressText（“姓名 手机<br>地址”）
    if not addr or not name or not phone:
        text = str(rav.get("addressText") or "")
        head, _, tail = text.partition("<br>")
        if not phone:
            pm = _PHONE_RE.search(text)
            if pm:
                phone = pm.group(0)
        if not name:
            head_clean = _norm_space(head)
            nm = re.match(r"^([\u4e00-\u9fa5]{2,4})", head_clean)
            if nm:
                name = nm.group(1)
        if not addr and tail:
            if "^^^" in tail:
                addr = _summary_address_text(tail)
            else:
                addr = _dedupe_parts([tail])

    addr = _collapse_repeat(addr)
    return " ".join(x for x in (name, phone, addr) if x).strip()


# ===== 临时：更新地址接口 Mock（验证定时任务风控/重登用；置 False 恢复真实调用）=====
MOCK_UPDATE_ADDRESS = False


def _apply_update_address(qn_session, target_addr: dict, new_info: dict,
                          csrf: str) -> bool:
    """更新店铺退货地址接口（Mock 开启时只记日志并返回成功）。"""
    if MOCK_UPDATE_ADDRESS:
        log(f"[MOCK] 跳过更新地址接口：contactId="
            f"{target_addr.get('contactId', '')} 新地址={new_info}")
        return True
    return bool(qn_session.update_address(target_addr, new_info, csrf))


def _apply_update_order_address(qn_session, payload: str) -> tuple[bool, str]:
    """mtop 修改订单地址接口（Mock 开启时只记日志并返回成功）。"""
    if MOCK_UPDATE_ADDRESS:
        log(f"[MOCK] 跳过订单地址修改接口：{payload[:300]}")
        return True, ""
    return qn_session.update_order_address(payload)


def _apply_verify_return_address(qn_session, tid: str,
                                 address_id: str) -> tuple[bool, str]:
    """回查地址是否生效（Mock 开启时只记日志并返回成功）。"""
    if MOCK_UPDATE_ADDRESS:
        log(f"[MOCK] 跳过地址生效校验：订单={tid} 地址ID={address_id}")
        return True, ""
    return qn_session.verify_order_return_address(tid, address_id)


def _ensure_qn_cookies(qn_session, qn: str) -> bool:
    """确保千牛会话有可用 Cookie；无 Cookie（登录失效）时自动弹浏览器完成登录。

    定时任务执行过程中若发现千牛 Cookie 缺失/失效，直接调用 QnSession 的
    _trigger_verify，以 config.DEFAULT_VERIFY_URL（订单列表页）为起始页临时
    打开浏览器：
      - Cookie 仅过期时，订单页会重定向到登录页 → 浏览器回退账号密码登录；
      - 若服务端下发滑块/短信，则由浏览器按既有策略自动滑动或无限等待人工完成。
    返回是否已获得可用 Cookie。
    """
    if qn_session.has_cookies():
        return True
    import config
    log(f"[!] 千牛账号 {qn} 无可用 Cookie（登录可能失效），"
        f"自动打开浏览器完成登录/验证...")
    ok = False
    try:
        ok = qn_session._trigger_verify(config.DEFAULT_VERIFY_URL,
                                        session=qn_session.session)
    except Exception as e:
        log(f"[!] 千牛自动登录异常: {e}")
        ok = False
    if ok and qn_session.has_cookies():
        log(f"[+] 千牛账号 {qn} 自动登录完成，已获得可用 Cookie，继续执行")
        return True
    log(f"[!] 千牛账号 {qn} 自动登录未完成，本次跳过（下次任务自动重试）")
    return False


def list_configured_pairs(only_enabled: bool = True):
    """返回已配置千牛账号的 (雀手账号, 店铺) 列表。"""
    pairs = []
    data = store.load_store()
    for qz, shops in (data.get("shops") or {}).items():
        for shop, item in (shops or {}).items():
            if only_enabled and not item.get("enabled", True):
                continue
            qn = (item.get("qn_account") or "").strip()
            if qn:
                pairs.append((qz, shop))
    return pairs


def _fetch_orders(qz_client: QzClient, shop_ids: list, start_date: str, end_date: str) -> list:
    all_orders = []
    page = 1
    while True:
        check_stop()
        res = qz_client.get_trade_list(shop_ids, start_date, end_date, page_num=page)
        if not res:
            break
        page_data = res.get("res", [])
        if not page_data:
            break
        all_orders.extend(page_data)
        log(f"    第{page}页 {len(page_data)} 条，累计 {len(all_orders)}")
        page += 1
        safe_sleep(0.5)
    return all_orders


def _query_orders_with_fallback(qn_session: QnSession, tids: list, batch_size: int = 10):
    uniq = []
    seen = set()
    for t in tids:
        t = str(t).strip()
        if t and t not in seen:
            seen.add(t)
            uniq.append(t)
    found = {}
    for i in range(0, len(uniq), batch_size):
        check_stop()
        batch = uniq[i:i + batch_size]
        log(f"    [*] 批量查询订单 {i + 1}~{i + len(batch)}/{len(uniq)}")
        data = qn_session.query_order_by_tid(",".join(batch))
        for mo in (data or {}).get("mainOrders", []):
            oid = str(mo.get("id", ""))
            if oid:
                found[oid] = mo
        safe_sleep(0.5)
    missing = [t for t in uniq if t not in found]
    if missing:
        log(f"    [*] 逐个补查缺失订单 {len(missing)} 个...")
        for tid in missing:
            check_stop()
            data = qn_session.query_order_by_tid(tid)
            for mo in (data or {}).get("mainOrders", []):
                oid = str(mo.get("id", ""))
                if oid:
                    found[oid] = mo
            safe_sleep(0.5)
    return found


def run_for_shop(qz: str, shop: str, start_date: str, end_date: str) -> tuple[int, int]:
    """执行单个店铺的地址更新。返回 (成功数, 失败数)。"""
    data = store.load_store()
    item = (data.get("shops", {}).get(qz, {}) or {}).get(shop)
    if not item:
        log(f"[!] 未找到店铺配置：{qz} / {shop}")
        return 0, 0
    qn = (item.get("qn_account") or "").strip()
    if not qn:
        log(f"[!] 店铺 {shop} 未配置千牛账号，跳过")
        return 0, 0

    qz_client = QzClient.from_store(qz)
    if not qz_client.ensure_alive():
        log(f"[!] 雀手账号 {qz} 无可用 Cookie 或登录已失效且无法自动恢复，"
            f"请先到【登录模块】登录")
        return 0, 0

    # shopId 在【同步店铺】时已随店铺一起落库，这里直接取用；
    # 不再临时调用店铺列表接口兜底，缺失就提示重新同步，避免查询范围不确定。
    shop_id = str(item.get("shopId", "")).strip()
    if not shop_id:
        log(f"[!] 店铺 {shop} 缺少 shopId，请先到登录模块点【同步店铺】后重试")
        return 0, 0
    shop_ids = [shop_id]

    # 严格单店铺查询：只查本店铺的 shopId，绝不把多个店铺合并成一次查询，避免串号
    log(f"\n===== 店铺 {qz} / {shop}（shopId={shop_id}）=====")
    log(f"[*] 雀手订单查询范围：账号={qz} 店铺={shop} shopId={shop_id} 时间={start_date}~{end_date}")
    orders = _fetch_orders(qz_client, shop_ids, start_date, end_date)
    log(f"[*] 店铺 {shop} 雀手订单总数：{len(orders)}（仅本店铺）")
    if not orders:
        return 0, 0

    processed = update_records.processed_tids(qz, shop)
    log(f"[*] 历史已处理订单：{len(processed)}")
    batch_id = datetime.now().strftime("%Y%m%d%H%M%S")

    # 每个 tid 选定一个退货地址来源
    tid_choice = {}       # tid -> {"refund_address": str} or {"targetShopId": int}
    target_ids = []
    seen_sid = set()
    for row in orders:
        check_stop()
        tid = str(row.get("tid", "")).strip()
        if not tid or tid in processed or tid in tid_choice:
            continue
        for p in (row.get("printOrder") or []):
            cg = p.get("cgDanhao")
            if not cg:
                continue
            refund_info = p.get("refundInfoAddress")
            if refund_info:
                tid_choice[tid] = {"refund_address": refund_info}
                break
            sid = p.get("targetShopId")
            if not sid:
                continue
            try:
                sid = int(sid)
            except (ValueError, TypeError):
                continue
            tid_choice[tid] = {"targetShopId": sid}
            if sid not in seen_sid:
                seen_sid.add(sid)
                target_ids.append({"targetShopId": sid, "plat": 4})
            break

    if not tid_choice:
        log("[*] 没有需要处理的新订单")
        return 0, 0

    # 批量查询供应商退货地址
    addr_map = {}
    for i in range(0, len(target_ids), 20):
        check_stop()
        batch = target_ids[i:i + 20]
        log(f"    [*] 供应商地址批次 {i + 1}~{i + len(batch)}")
        addr_map.update(qz_client.get_shop_addr(batch))
        safe_sleep(0.5)

    succ = fail = 0
    final = {}  # tid -> refund_address
    for tid, choice in tid_choice.items():
        if choice.get("refund_address"):
            final[tid] = choice["refund_address"]
        else:
            addr = addr_map.get(str(choice.get("targetShopId")), "")
            if addr and addr.strip():
                final[tid] = addr
            else:
                update_records.save_record(
                    qz, shop, qn, tid, result=update_records.RESULT_FAIL,
                    fail_reason="供应商无退货地址", shop_id=shop_id, batch_id=batch_id)
                fail += 1
    if not final:
        log("[*] 无有效退货地址")
        return 0, fail

    qn_session = QnSession(qn)
    if not _ensure_qn_cookies(qn_session, qn):
        return 0, fail

    log(f"[*] 待处理订单 {len(final)} 个，开始查询千牛订单...")
    found = _query_orders_with_fallback(qn_session, list(final.keys()))

    def _save(tid: str, *, ok: bool, reason: str = "",
              old_addr: str = "", new_addr: str = "", order_time: str = ""):
        update_records.save_record(
            qz, shop, qn, tid,
            result=update_records.RESULT_SUCCESS if ok else update_records.RESULT_FAIL,
            fail_reason="" if ok else reason,
            order_time=order_time, shop_id=shop_id,
            old_address=old_addr, new_address=new_addr, batch_id=batch_id)
        if not ok:
            log(f"    [!] 订单 {tid} 跳过：{reason}")

    for idx, (tid, refund_address) in enumerate(final.items(), 1):
        check_stop()
        log(f"\n[{idx}/{len(final)}] 订单 {tid}")
        main_order = found.get(str(tid))
        if not main_order:
            log("    [!] 千牛批量查询未返回该订单，本次跳过（下次自动重试）")
            fail += 1
            continue
        order_time = str((main_order.get("orderInfo") or {}).get("gmtCreate", "") or "")
        subs = main_order.get("subOrders", [])
        if len(subs) != 1:
            _save(tid, ok=False, reason="订单子订单数量异常", order_time=order_time)
            fail += 1
            continue
        sub = subs[0]
        rav = sub.get("returnAddressVO", {})
        old_addr = _old_address_text(rav)
        # 雀手地址：只要拿到地址就先按“姓名 手机号 地址”格式化，失败/跳过也展示
        qz_addr_raw = _format_person_text(refund_address)
        if rav.get("placeHolderInfo") == "订单不支持":
            _save(tid, ok=False, reason="订单不支持", old_addr=old_addr,
                  new_addr=qz_addr_raw, order_time=order_time)
            fail += 1
            continue
        if rav.get("expectStateText") == "已指定":
            _save(tid, ok=False, reason="订单已指定", old_addr=old_addr,
                  new_addr=qz_addr_raw, order_time=order_time)
            fail += 1
            continue
        if rav.get("expectColor", "") != "#FF0000":
            _save(tid, ok=False, reason="订单指定地址熄灭不支持修改", old_addr=old_addr,
                  new_addr=qz_addr_raw, order_time=order_time)
            fail += 1
            continue

        try:
            new_info = qn_session.parse_refund_address(refund_address)
            # 解析成功用解析出的姓名/手机号/地址；解析失败退回文本格式化结果
            qz_addr_display = _format_parsed_new(new_info) or qz_addr_raw
            if not is_valid_parsed_address(new_info):
                _save(tid, ok=False, reason="地址解析无效", old_addr=old_addr,
                      new_addr=qz_addr_display, order_time=order_time)
                fail += 1
                continue

            csrf = qn_session.get_csrf_token()
            if not csrf:
                _save(tid, ok=False, reason="csrf获取失败", old_addr=old_addr,
                      new_addr=qz_addr_display, order_time=order_time)
                fail += 1
                continue

            addr_list = qn_session.get_address_list()
            if not addr_list or len(addr_list) < 3:
                _save(tid, ok=False, reason="地址列表不足3条", old_addr=old_addr,
                      new_addr=qz_addr_display, order_time=order_time)
                fail += 1
                continue

            target_addr = addr_list[2]
            if not _apply_update_address(qn_session, target_addr, new_info, csrf):
                _save(tid, ok=False, reason="地址更新失败", old_addr=old_addr,
                      new_addr=qz_addr_display, order_time=order_time)
                fail += 1
                continue

            new_address_id = target_addr.get("contactId", "")
            old_address_id = rav.get("returnAddressContentVO", {}).get("addressId", "")
            data_content = {
                "orderId": tid, "operation": "update", "source": "qn",
                "params": json.dumps({
                    "orderId": tid, "newAddressId": new_address_id,
                    "oldAddressId": old_address_id,
                }, ensure_ascii=False),
            }
            ok, reason = _apply_update_order_address(
                qn_session, json.dumps(data_content, ensure_ascii=False))
            if not ok:
                _save(tid, ok=False, reason=f"订单地址修改失败:{reason}", old_addr=old_addr,
                      new_addr=qz_addr_display, order_time=order_time)
                fail += 1
                continue

            try:
                verify_ok, msg = _apply_verify_return_address(
                    qn_session, tid, new_address_id)
            except TaskStoppedException:
                _save(tid, ok=False, reason="mtop已提交但校验被中断", old_addr=old_addr,
                      new_addr=qz_addr_display, order_time=order_time)
                raise
            if verify_ok:
                # 成功后千牛地址已更新为新地址：千牛地址列展示最新的（= 本次写入的新地址）
                _save(tid, ok=True, old_addr=qz_addr_display, new_addr=qz_addr_display,
                      order_time=order_time)
                succ += 1
                log("    [+] ✅ 修改成功并校验通过")
            else:
                _save(tid, ok=False, reason=f"mtop成功但地址未生效:{msg}", old_addr=old_addr,
                      new_addr=qz_addr_display, order_time=order_time)
                fail += 1
            safe_sleep(0.5)
        except TaskStoppedException:
            raise
        except NeedVerifyException as e:
            # 单个订单的千牛风控验证无法完成时，只记该订单失败并继续后续订单，
            # 不再中断整个店铺剩余订单（下一轮任务会自动重试）。
            _save(tid, ok=False, reason=f"千牛验证未完成:{e}", old_addr=old_addr,
                  new_addr=qz_addr_raw, order_time=order_time)
            fail += 1
            continue

    log(f"\n[✓] 店铺 {shop} 完成：成功 {succ} | 失败 {fail}")
    return succ, fail


def run(pairs: list, start_date: str, end_date: str):
    """批量执行多个 (雀手账号, 店铺)。"""
    total_s = total_f = 0
    # 按 (雀手账号, 店铺) 逐店铺串行：每家店铺独立查询订单、独立千牛会话，互不串号
    log(f"[*] 本次按店铺逐个执行（共 {len(pairs)} 个）：{pairs}")
    for qz, shop in pairs:
        check_stop()
        try:
            s, f = run_for_shop(qz, shop, start_date, end_date)
            total_s += s
            total_f += f
        except TaskStoppedException:
            log("[!] 任务已停止")
            raise
        except Exception as e:
            log(f"[!] 店铺 {shop} 执行异常: {e}")
        finally:
            # 清理超过保留天数的记录（默认 90 天，环境变量 NIU_UPDATE_RECORD_KEEP_DAYS 可调）
            try:
                removed = update_records.cleanup_expired()
                if removed:
                    log(f"[*] 已清理 {removed} 条超期地址更新记录")
            except Exception as e:
                log(f"[!] 清理超期记录异常: {e}")
    log(f"\n{'=' * 50}\n[✓] 全部完成：成功 {total_s} | 失败 {total_f}\n{'=' * 50}")
    return total_s, total_f


def _mask_phone(phone: str) -> str:
    """日志中脱敏手机号，仅保留首 3 位与末 4 位。"""
    p = (phone or "").strip()
    if len(p) < 7:
        return p
    return f"{p[:3]}****{p[-4:]}"


def redo_order(record: dict, new_address: str) -> tuple[bool, str]:
    """人工单条重做：对已存在记录的订单，用新地址重新执行地址更新。

    成功/失败后由调用方调用 update_records.apply_redo 更新原记录。
    返回 (ok, reason)。生产环境操作，调用方必须让用户显式确认。
    """
    qz = record.get("qz_account", "")
    shop = record.get("shop_name", "")
    tid = str(record.get("order_tid", "")).strip()
    new_address = (new_address or "").strip()
    if not tid:
        return False, "记录缺少订单号"
    if not new_address:
        return False, "新地址为空"

    data = store.load_store()
    item = (data.get("shops", {}).get(qz, {}) or {}).get(shop)
    if not item:
        return False, "未找到店铺配置"
    qn = (item.get("qn_account") or "").strip()
    if not qn:
        return False, "店铺未配置千牛账号"

    qn_session = QnSession(qn)
    if not _ensure_qn_cookies(qn_session, qn):
        return False, "千牛账号自动登录未完成，请检查【登录模块】或稍后重试"

    log(f"[*] 人工重做：{qz} / {shop} 订单 {tid}，新地址="
        f"{_PHONE_RE.sub(lambda m: _mask_phone(m.group(0)), new_address)}")
    found = _query_orders_with_fallback(qn_session, [tid])
    main_order = found.get(tid)
    if not main_order:
        return False, "千牛查询未返回该订单"
    subs = main_order.get("subOrders", [])
    if len(subs) != 1:
        return False, "订单子订单数量异常"
    rav = subs[0].get("returnAddressVO", {})
    if rav.get("placeHolderInfo") == "订单不支持":
        return False, "订单不支持"

    new_info = qn_session.parse_refund_address(new_address)
    valid = is_valid_parsed_address(new_info)
    log(f"[*] 新地址解析结果（有效={valid}）：姓名={new_info.get('contactName', '')} "
        f"电话={_mask_phone(new_info.get('mobilePhone', ''))} "
        f"省={new_info.get('provinceName', '')} 市={new_info.get('cityName', '')} "
        f"区={new_info.get('districtName', '')} 镇={new_info.get('townName', '')} "
        f"地址={new_info.get('adr', '')} divisionId={new_info.get('divisionId', '')}")
    if not valid:
        return False, "新地址解析无效"

    csrf = qn_session.get_csrf_token()
    if not csrf:
        return False, "csrf获取失败"
    addr_list = qn_session.get_address_list()
    if not addr_list or len(addr_list) < 3:
        return False, "地址列表不足3条"

    target_addr = addr_list[2]
    log(f"[*] 更新退货地址入参：contactId={target_addr.get('contactId', '')} "
        f"原地址={target_addr.get('adr', '')}")
    ok_addr = _apply_update_address(qn_session, target_addr, new_info, csrf)
    log(f"[*] 更新退货地址（店铺地址）返回：ok={ok_addr}")
    if not ok_addr:
        return False, "地址更新失败"

    new_address_id = target_addr.get("contactId", "")
    old_address_id = rav.get("returnAddressContentVO", {}).get("addressId", "")
    data_content = {
        "orderId": tid, "operation": "update", "source": "qn",
        "params": json.dumps({
            "orderId": tid, "newAddressId": new_address_id,
            "oldAddressId": old_address_id,
        }, ensure_ascii=False),
    }
    log(f"[*] 订单地址修改入参 payload={json.dumps(data_content, ensure_ascii=False)}")
    ok, reason = _apply_update_order_address(
        qn_session, json.dumps(data_content, ensure_ascii=False))
    log(f"[*] 订单地址修改返回：ok={ok} reason={reason or '-'}")
    if not ok:
        return False, f"订单地址修改失败:{reason}"

    verify_ok, msg = _apply_verify_return_address(qn_session, tid, new_address_id)
    log(f"[*] 地址生效校验：ok={verify_ok} msg={msg or '-'}")
    if verify_ok:
        log(f"[+] ✅ 人工重做成功并校验通过：{tid}")
        return True, ""
    return False, f"mtop成功但地址未生效:{msg}"

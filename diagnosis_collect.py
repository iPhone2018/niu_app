# -*- coding: utf-8 -*-
"""经营诊断明细采集编排。

按「店铺」逐个采集：先删除该店铺当天（实时日期）旧数据，再翻页拉取全部明细并写入。
- 每完成一次接口调用后 sleep 指定间隔（默认 30 秒）再发起下一次，避免风控；
  该间隔完全由本模块控制，不改变全局接口节流值；
- 全程响应停止信号（scope 独立，如 "diagnosis_fst_refund"），点「停止采集」立即中断；
- 服务端 total 反映全部条数，按 pageSize 翻页直到取满或返回空页。
"""

import config
import diagnosis
from common import check_stop, log, safe_sleep
from qn_client import QnSession


def collect(pairs: list, module: str, start_ymd: str, end_ymd: str,
            scope: str, page_size: int = 10, interval: int | None = None,
            on_progress=None) -> dict:
    """执行一次采集。

    pairs: [{"qz":, "shop":, "qn":, "shop_id":}, ...]
    start_ymd/end_ymd: ``YYYYMMDD``
    on_progress: 可选回调 on_progress(shop, page_no, page_count, written, total)

    返回 {"written": 写入条数, "shops": 店铺数}。
    """
    if interval is None:
        interval = int(getattr(config, "DIAGNOSIS_FETCH_INTERVAL", 30) or 30)
    api, kpi_type = diagnosis.api_spec(module)
    if not api:
        raise ValueError(f"未知诊断模块: {module}")

    crawl_date = diagnosis.today_str()
    total_written = 0
    first_call = True   # 跨店铺统一节流：首次调用前不等待，之后每次调用前等待

    for p in pairs:
        check_stop(scope)
        qn = p.get("qn") or ""
        shop = p.get("shop") or ""
        shop_id = p.get("shop_id") or ""
        if not qn:
            log(f"[采集] [!] 店铺 {shop} 未绑定千牛账号，跳过")
            continue
        try:
            sess = QnSession(qn)
        except Exception as e:
            log(f"[采集] [!] 店铺 {shop} 初始化千牛会话失败：{e}，跳过")
            continue
        if not sess.has_cookies():
            log(f"[采集] [!] 千牛账号 {qn} 无可用 Cookie（未登录），跳过店铺 {shop}")
            continue

        # 同日再次采集：先快照当天已有记录（可能含用户人工修改的状态/备注），
        # 删除当天旧数据后，新数据优先沿用快照值，避免人工修改被历史继承覆盖。
        day_state = diagnosis.get_day_state(module, shop, crawl_date)
        removed = diagnosis.delete_day(module, shop, crawl_date)
        if removed:
            log(f"[采集] [*] 店铺 {shop} 已清除当天旧数据 {removed} 条"
                f"（保留 {len(day_state)} 条状态/备注）")

        page = 1
        shop_written = 0
        total = 0
        # 本轮该店铺已写入过的订单号：接口翻页排序不稳定时，同一订单可能
        # 在第 2 页再次返回，这里在写库前直接过滤，从源头消除跨页重复。
        seen_tids = set()
        while True:
            check_stop(scope)
            if not first_call:
                # 每完成一次接口调用后等待指定间隔（可被停止信号打断）
                safe_sleep(interval, scope)
            first_call = False

            try:
                data = sess.fetch_diagnosis_detail(
                    api, kpi_type, start_ymd, end_ymd, page, page_size)
            except Exception as e:
                check_stop(scope)
                log(f"[采集] [!] 店铺 {shop} 第 {page} 页采集异常：{e}")
                break

            raw_rows, total = diagnosis.extract_rows(module, data)
            # 跨页去重：仅首次出现的订单号进入本轮写入列表
            rows = []
            for r in raw_rows:
                tid = r["order_tid"]
                if tid:
                    if tid in seen_tids:
                        continue
                    seen_tids.add(tid)
                rows.append(r)
            written = diagnosis.save_rows(
                module, shop, shop_id, qn, crawl_date, rows,
                keep_state=day_state)
            shop_written += written
            total_written += written
            log(f"[采集] [*] 店铺 {shop} 第 {page} 页：解析 {len(raw_rows)} 条，"
                f"跨页去重后 {len(rows)} 条，写入 {written} 条"
                f"（累计 {shop_written}/{total}）")
            if on_progress:
                try:
                    on_progress(shop, page, len(rows), shop_written, total)
                except Exception:
                    pass

            if not raw_rows or (total and page * page_size >= total):
                break
            page += 1

    return {"written": total_written, "shops": len(pairs)}

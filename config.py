# -*- coding: utf-8 -*-
"""全局配置：路径、请求头、常量、跨平台适配。"""

import os
import sys

# ==================== 路径 ====================
# 本文件位于项目根目录（扁平化布局：config.py 与 run.py 同级）
_SRC_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if getattr(sys, "frozen", False):
    # PyInstaller 打包后的 exe：__file__ 指向临时解包目录（_MEIPASS），
    # 数据/日志必须落在 exe 所在目录，否则每次启动都读不到上次的数据。
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
    APP_DIR = BASE_DIR
else:
    BASE_DIR = _SRC_BASE_DIR
    # 源码模式：日志、store 等运行产物（*.json / *.jsonl / log/ / data/）统一落在
    # 项目根目录（即程序目录）下，由 .gitignore 统一排除。
    APP_DIR = _SRC_BASE_DIR
DATA_DIR = os.path.join(APP_DIR, "data")
STORE_FILE = os.path.join(APP_DIR, "app_store.json")
LEGACY_STORE_FILE = os.path.join(APP_DIR, "account_store.json")
STORE_LOCK_FILE = STORE_FILE + ".lock"

# 源码模式首次运行时，把旧版「niu_app/ 子目录」布局下的历史 store / data 迁移到
# 新的扁平化根目录，避免升级后读到空 store、丢数据库。复制而非移动，保留原文件。
if not getattr(sys, "frozen", False):
    import shutil as _shutil

    _legacy_app_dir = os.path.join(BASE_DIR, "niu_app")

    for _name in ("app_store.json", "account_store.json"):
        _new_path = os.path.join(APP_DIR, _name)
        _old_path = os.path.join(_legacy_app_dir, _name)
        if (not os.path.exists(_new_path)) and os.path.exists(_old_path):
            try:
                _shutil.copy2(_old_path, _new_path)
            except Exception:
                pass

    # 旧版数据库在 niu_app/data/ 下，新版统一到根目录 data/：
    # 新位置缺失时从旧位置复制（复制保留原文件，避免升级丢历史记录库）。
    _old_data_dir = os.path.join(_legacy_app_dir, "data")
    if os.path.isdir(_old_data_dir):
        for _db in ("verify_result.db", "update_records.db"):
            _new_db = os.path.join(DATA_DIR, _db)
            _old_db = os.path.join(_old_data_dir, _db)
            if (not os.path.exists(_new_db)) and os.path.exists(_old_db):
                try:
                    os.makedirs(DATA_DIR, exist_ok=True)
                    _shutil.copy2(_old_db, _new_db)
                except Exception:
                    pass

# 所有账号共用一张 result 查询库（模块三）
RESULT_DB_FILE = os.path.join(DATA_DIR, "verify_result.db")

# 地址更新操作记录库（模块二）：SQLite，保留天数由环境变量控制，默认 3 个月
UPDATE_RECORD_DB_FILE = os.path.join(DATA_DIR, "update_records.db")
UPDATE_RECORD_KEEP_DAYS = int(os.environ.get("NIU_UPDATE_RECORD_KEEP_DAYS", "90"))

# 千牛经营诊断明细库（商品负反馈率-首次品退 / 48小时揽收及时率-未及时揽收）：
# 独立库文件，与 update_records / verify_result 完全隔离，避免影响既有功能。
DIAGNOSIS_DB_FILE = os.path.join(DATA_DIR, "diagnosis_records.db")
# 采集接口每完成一次调用后的间隔秒数（避免风控）。仅用于诊断采集循环，
# 不改变 QN_ORDER_QUERY_MIN_INTERVAL / QN_API_MIN_INTERVAL 的全局节流语义。
DIAGNOSIS_FETCH_INTERVAL = int(os.environ.get("NIU_DIAGNOSIS_FETCH_INTERVAL", "30"))

# ==================== 常量 ====================
DEBUG_PORT_RANGE = (9222, 9322)
RECORD_KEEP_DAYS = 30  # 数据保留一个月

TARGET_URL = (
    "https://myseller.taobao.com/home.htm/QnworkbenchHome/"
    "?spm=a21bo.jianhua/a.1997525073.1.5af92a892zcUYK"
)
DEFAULT_VERIFY_URL = "https://myseller.taobao.com/home.htm/trade-platform/tp/sold"

# 千牛触发「链接拒绝(punish/deny)」时的递增退避秒数序列：按序取用，末位重复。
# 拒绝页没有任何可完成的验证控件，打开浏览器也无济于事，只能等待风控自然解除；
# 探测间隔逐级拉长到 5 分钟封顶，既不会高频冲击账号，又能在解除后尽快恢复执行。
RISK_DENY_BACKOFF = (20, 40, 80, 150, 240, 300)

# 千牛接口的账号级调用节流（秒）：分两级，按「同一千牛账号」独立累计。
# 1) 订单列表查询（asyncSold.htm，地址更新的批量订单查询）——实测唯一会把风控
#    从「给滑块」升级为「链接拒绝(deny)」的接口（间隔 0.5s、约 40 次即触发）。
# 2) 其它千牛接口（地址解析、地址列表、退货地址更新、mtop 修改订单地址、
#    回查校验、登录态探测）。
# 现状：按业务要求，地址更新模块相关接口间隔统一调整为 0.5 秒（原 10 / 5 秒）。
# 风险提示：该值低于实测风控阈值（订单查询接口 0.5s × 约 40 次即触发链接拒绝），
# 批量执行时仍有较高概率触发滑块/链接拒绝。
QN_ORDER_QUERY_MIN_INTERVAL = 0.5
QN_API_MIN_INTERVAL = 0.5
# 兼容旧名（订单查询曾是唯一节流点），与通用接口间隔同义。
QN_QUERY_MIN_INTERVAL = QN_API_MIN_INTERVAL

APP_KEY = "12574478"
COMMON_PARAMS = {
    "jsv": "2.6.1",
    "appKey": APP_KEY,
    "api": "mtop.com.taobao.order.sold.returnaddress",
    "v": "1.0",
    "ttid": "11320@taobao_WEB_9.9.99",
    "type": "originaljson",
    "dataType": "json",
}

QZ_HOST = "vip.quezhongzhuan.com"

UA_PC = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/148.0.0 Safari/537.36"
)
UA_TB = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/150.0.0.0 Safari/537.36"
)

BASE_HEADERS = {
    "Accept": "*/*",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "Host": QZ_HOST,
    "Pragma": "no-cache",
    "User-Agent": UA_PC,
}

QZ_JSON_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "Host": QZ_HOST,
    "Origin": f"http://{QZ_HOST}",
    "Pragma": "no-cache",
    "User-Agent": UA_PC,
    "X-Requested-With": "XMLHttpRequest",
}

TB_API_HEADERS = {
    "accept": "application/json, text/plain, */*",
    # 只声明本环境确实能解码的压缩算法：未安装 brotli/zstandard 时若声明 br/zstd，
    # 服务端可能返回无法解压的报文，response.text 变成乱码、JSON 解析失败、
    # 风控特征也无从识别。gzip/deflate 由 requests 内置支持。
    "accept-encoding": "gzip, deflate",
    "accept-language": "zh-CN,zh;q=0.9",
    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
    "origin": "https://myseller.taobao.com",
    "referer": "https://myseller.taobao.com/home.htm/trade-platform/tp/sold",
    "sec-ch-ua": '"Not;A=Brand";v="8", "Chromium";v="150", "Google Chrome";v="150"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-site",
    "user-agent": UA_TB,
}

WL_HEADERS = {
    "accept": "application/json",
    "accept-language": "zh-CN,zh;q=0.9",
    "origin": "https://qn.taobao.com",
    "sec-ch-ua": '"Not;A=Brand";v="8", "Chromium";v="150", "Google Chrome";v="150"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-site",
    "user-agent": UA_TB,
}

# ==================== Chrome 路径探测 ====================
def find_chrome_executable(user_path: str = "") -> str | None:
    """返回可用的 Chrome 可执行文件路径（mac/win/linux）。"""
    if user_path and os.path.isfile(user_path):
        return user_path
    if sys.platform == "darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
        ]
    elif sys.platform == "win32":
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.join(BASE_DIR, "chrome", "chrome.exe"),
        ]
    else:
        candidates = [
            "/usr/bin/google-chrome",
            "/usr/bin/chromium-browser",
            "/usr/bin/chromium",
        ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None

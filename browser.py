# -*- coding: utf-8 -*-
"""千牛浏览器管理：独立 Profile、端口分配、登录、人工验证、cookie 导出与自动关闭。

核心设计：一个千牛账号 = 一个独立持久 Profile + 一个固定调试端口 + 一份 cookie 快照。
所有浏览器操作通过全局 BROWSER_LOCK 串行化，避免多账号滑块窗口互相冲突。
"""

import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import config, slider, store
from common import BROWSER_LOCK, TaskStoppedException, check_stop, log, safe_sleep

# 端口注册表放 HOME 下，跨进程共享
_SHARED_DIR = os.path.join(os.path.expanduser("~"), ".niu_port_registry")
try:
    os.makedirs(_SHARED_DIR, exist_ok=True)
except Exception:
    _SHARED_DIR = config.BASE_DIR
_REGISTRY_FILE = os.path.join(_SHARED_DIR, "registry.json")

try:
    from filelock import FileLock
    _PORT_LOCK = FileLock(os.path.join(_SHARED_DIR, "port_alloc.lock"), timeout=30)
except Exception:
    _PORT_LOCK = contextlib.nullcontext()


# ==================== 端口 & Chrome 进程 ====================

def is_port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _is_cdp_healthy(port: int, timeout: float = 3.0) -> bool:
    try:
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{port}/json/version")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _load_registry() -> dict:
    if not os.path.exists(_REGISTRY_FILE):
        return {}
    try:
        with open(_REGISTRY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_registry(reg: dict):
    tmp = _REGISTRY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reg, f)
    if os.path.exists(_REGISTRY_FILE):
        os.replace(tmp, _REGISTRY_FILE)
    else:
        os.rename(tmp, _REGISTRY_FILE)


def _unregister_port(port: int):
    with _PORT_LOCK:
        reg = _load_registry()
        reg.pop(str(port), None)
        _save_registry(reg)


def find_free_port(start_port: int, end_port: int, _depth: int = 0) -> int:
    if _depth > 5:
        raise RuntimeError(f"端口分配重试超限（{start_port}-{end_port}）")
    grace = 60
    with _PORT_LOCK:
        reg = _load_registry()
        now = time.time()
        for k, t in list(reg.items()):
            if now - t > grace:
                try:
                    if not is_port_open(int(k)):
                        reg.pop(k, None)
                except ValueError:
                    reg.pop(k, None)
        for port in range(start_port, end_port + 1):
            key = str(port)
            if key in reg and now - reg[key] < grace:
                continue
            if not is_port_open(port):
                reg[key] = now
                _save_registry(reg)
                return port
            if not _is_cdp_healthy(port):
                break
        else:
            raise RuntimeError(f"在 {start_port}-{end_port} 未找到可用端口")
    _kill_chrome_by_port(port)
    time.sleep(1)
    return find_free_port(start_port, end_port, _depth + 1)


def _kill_chrome_by_port(port: int):
    if not is_port_open(port):
        return
    try:
        if sys.platform == "win32":
            result = subprocess.run(
                f'netstat -ano | findstr /C:":{port} "',
                shell=True, capture_output=True, text=True, timeout=10,
            )
            pids = set()
            for line in result.stdout.splitlines():
                parts = line.strip().split()
                if "LISTENING" not in line or len(parts) < 5:
                    continue
                local = parts[1]
                if ":" in local and local.rsplit(":", 1)[-1] != str(port):
                    continue
                if parts[-1].isdigit():
                    pids.add(parts[-1])
            for pid in pids:
                try:
                    tl = subprocess.run(
                        f'tasklist /FI "PID eq {pid}" /FO CSV /NH',
                        shell=True, capture_output=True, text=True, timeout=5,
                    )
                    if "chrome.exe" not in tl.stdout.lower():
                        continue
                except Exception:
                    pass
                subprocess.run(f"taskkill /F /PID {pid}", shell=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
                log(f"[*] 已结束 Chrome PID:{pid} (端口 {port})")
        else:
            result = subprocess.run(f"lsof -ti tcp:{port}", shell=True,
                                    capture_output=True, text=True, timeout=10)
            for pid in result.stdout.strip().split():
                if pid:
                    subprocess.run(f"kill -9 {pid}", shell=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
                    log(f"[*] 已结束进程 PID:{pid} (端口 {port})")
    except Exception as e:
        log(f"[!] 结束 Chrome 失败: {e}")


def _safe_rmtree_profile(path: str):
    if not path or not os.path.isabs(path):
        return
    if "playwright_chrome_profile" not in os.path.normpath(path):
        log(f"[!] 安全拦截：拒绝删除非 Profile 目录 {path}")
        return
    try:
        shutil.rmtree(path)
    except Exception as e:
        log(f"[!] 清理 Profile 失败: {e}")


def _make_session_profile(qn: str) -> str:
    """为一次登录会话创建一次性、空的临时 Profile 目录。

    关键：CDP + 持久 Profile 时，Playwright 的默认上下文会带上磁盘上的历史
    cookie（即使加了 --incognito 也不会隔离），导致“启动即已登录”，并可能残留
    上一账号的数据。改用一次性空 Profile，确保每次登录都是真正干净的无痕会话；
    会话结束即删除，磁盘上不留任何账号数据。
    """
    root = os.path.join(tempfile.gettempdir(), "playwright_chrome_profile_niu_sessions")
    os.makedirs(root, exist_ok=True)
    return tempfile.mkdtemp(prefix=f"niu_{_safe_name(qn)}_", dir=root)


def _close_via_cdp(port: int):
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            browser.close()
    except Exception:
        pass


def _apply_window_fullscreen(context, page) -> bool:
    """把当前验证窗口切换为「全屏」，让页面自适应铺满屏幕。

    为什么不用 Chrome 启动参数：macOS 下 `--start-maximized` 常被忽略；且
    Playwright 在「CDP 已连接浏览器」上用新上下文 new_page() 会另开一个默认尺寸
    窗口，启动参数对它并不生效。因此改用 CDP `Browser.setWindowBounds` 在页面
    创建后显式设置窗口状态：全屏 → 最大化 → 按屏幕可用尺寸铺满，逐级兜底。

    仅调整窗口尺寸，不改变任何滑块/短信验证逻辑；失败也不影响验证流程。
    """
    try:
        cdp = context.new_cdp_session(page)
        wid = cdp.send("Browser.getWindowForTarget")["windowId"]
    except Exception as e:
        log(f"[!] 获取浏览器窗口信息失败（不影响验证）: {e}")
        return False
    for state in ("fullscreen", "maximized"):
        try:
            cdp.send("Browser.setWindowBounds",
                     {"windowId": wid, "bounds": {"windowState": state}})
            log(f"[*] 浏览器窗口已切换为{'全屏' if state == 'fullscreen' else '最大化'}")
            return True
        except Exception as e:
            log(f"[!] 设置浏览器窗口为 {state} 失败: {e}")
    try:
        size = page.evaluate(
            "() => ({w: window.screen.availWidth, h: window.screen.availHeight})")
        cdp.send("Browser.setWindowBounds", {
            "windowId": wid,
            "bounds": {"left": 0, "top": 0,
                       "width": int(size["w"]), "height": int(size["h"]),
                       "windowState": "normal"},
        })
        log(f"[*] 浏览器窗口已按屏幕可用尺寸铺满（{size['w']}x{size['h']}）")
        return True
    except Exception as e:
        log(f"[!] 设置浏览器窗口尺寸失败（不影响验证）: {e}")
    return False


def _primary_screen_size() -> tuple[int, int]:
    """返回主屏可用宽高（逻辑像素）；获取失败时回退 1440x900。

    跨平台实现：
    - Windows：SystemParametersInfoW(SPI_GETWORKAREA) 取工作区（已排除任务栏）；
    - macOS：Finder 桌面窗口边界（减去菜单栏高度）；
    - 其它/失败：回退 1440x900。
    仅用于给 Chrome 传 --window-size，不影响任何验证逻辑。
    """
    try:
        if sys.platform == "win32":
            import ctypes

            class _RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                            ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

            rect = _RECT()
            # SPI_GETWORKAREA = 0x0030：返回主屏工作区，已扣除任务栏
            ok = ctypes.windll.user32.SystemParametersInfoW(
                0x0030, 0, ctypes.byref(rect), 0)
            if ok:
                w = rect.right - rect.left
                h = rect.bottom - rect.top
                if w > 800 and h > 600:
                    return w, h
        elif sys.platform == "darwin":
            out = subprocess.run(
                ["osascript", "-e",
                 'tell application "Finder" to get bounds of window of desktop'],
                capture_output=True, text=True, timeout=3,
            ).stdout.strip()
            parts = [int(x.strip()) for x in out.split(",")]
            if len(parts) == 4:
                w, h = parts[2] - parts[0], parts[3] - parts[1]
                if w > 800 and h > 600:
                    return w, max(600, h - 25)
    except Exception:
        pass
    return 1440, 900


def ensure_chrome_debugging(port: int, profile_dir: str, user_chrome_path: str = "") -> bool:
    """确保指定端口上的 Chrome 处于可 CDP 连接状态。"""
    if is_port_open(port) and _is_cdp_healthy(port):
        log(f"[*] 复用已运行的 Chrome（端口 {port}）")
        return True
    chrome = config.find_chrome_executable(user_chrome_path)
    if not chrome:
        log("[!] 未找到 Chrome，请在设置中指定 Chrome 可执行文件路径")
        return False
    os.makedirs(profile_dir, exist_ok=True)
    for lock in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = os.path.join(profile_dir, lock)
        if os.path.exists(p):
            try:
                os.remove(p)
            except Exception:
                pass
    scr_w, scr_h = _primary_screen_size()
    cmd = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        # 无痕模式：每次启动都是干净的会话，不在磁盘上残留上一账号的
        # cookie/缓存/登录态；配合「每账号独立 Profile 目录」，彻底避免多账号串号。
        "--incognito",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-metrics",
        "--disable-metrics-reporting",
        "--disable-logging",
        # 窗口自适应屏幕：优先按主屏实际尺寸指定窗口大小并最大化；
        # macOS 下 --start-maximized 常被忽略，--window-size 作为可靠兜底。
        # 仅影响窗口尺寸，不改变任何验证逻辑。
        "--start-maximized",
        f"--window-size={scr_w},{scr_h}",
        "--window-position=0,0",
    ]
    log(f"[*] 启动 Chrome（端口 {port}，窗口 {scr_w}x{scr_h}）...")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(15):
        safe_sleep(1)
        if is_port_open(port) and _is_cdp_healthy(port):
            # 打印进程 PID：便于用户核对「本轮到底只开了一个 Chrome」，
            # 桌面上若还有另一个普通 Chrome 窗口，必定不是本程序启动的。
            log(f"[+] Chrome 启动成功（PID={proc.pid}，无痕窗口，端口 {port}）")
            safe_sleep(1)
            return True
    log("[!] Chrome 启动后端口未就绪")
    return False


def ensure_closed(port: int):
    """关闭浏览器：直接结束占用端口的 Chrome，并快速确认端口释放。

    为什么不再走 CDP 优雅关闭：connect_over_cdp 场景下 browser.close() 通常只
    断开连接、并不结束无痕窗口进程（日志每轮都是“未优雅退出”），为它保留超时
    等待纯属白等；而且旧实现用 with ThreadPoolExecutor，退出 with 会
    shutdown(wait=True) 继续等线程，进一步拖慢关窗。
    这里改为：端口在 → 直接 kill -9 → 快速轮询端口释放（最多约 1.5 秒）。
    Cookie 已在此前导出并写回快照，直接结束进程不会丢失登录态。
    """
    if not is_port_open(port):
        return
    log(f"[*] 关闭 Chrome（端口 {port}）...")
    _kill_chrome_by_port(port)
    for _ in range(10):
        if not is_port_open(port):
            break
        safe_sleep(0.15)
    _unregister_port(port)


# ==================== 登录判定 ====================

def find_login_frame(page):
    try:
        if page.locator("#fm-login-id").count() > 0:
            return page, "当前页面"
    except Exception:
        pass
    for frame in page.frames:
        url = frame.url or ""
        if "login" in url or "passport" in url or "havanalogin" in url:
            try:
                if frame.locator("#fm-login-id").count() > 0:
                    return frame, f"iframe({url[:60]}...)"
            except Exception:
                pass
    return None, ""


def is_still_on_login_page(page) -> bool:
    frame, _ = find_login_frame(page)
    return frame is not None


def is_logged_in(page) -> tuple[bool, str]:
    if is_still_on_login_page(page):
        return False, "仍存在登录框"
    try:
        trade_btn = page.locator('[role="button"]').filter(has_text="交易")
        if trade_btn.count() > 0:
            return True, "首页'交易'按钮已出现"
    except Exception:
        pass
    try:
        for sel in (".workbench-container", ".seller-nav", ".qn-workbench",
                    "[data-spm*='workbench']"):
            if page.locator(sel).count() > 0:
                return True, f"工作台元素已出现: {sel}"
    except Exception:
        pass
    return False, "登录框已消失，等待工作台加载..."


_VERIFY_URL_MARKERS = ("punish", "_____tmd_____", "x5sec", "nocaptcha",
                       # 阿里新版滑块验证码平台（rgv587 / sufei / baxia / yoda）
                       "rgv587", "sufei.taobao", "baxia", "nc.taobao",
                       "sec.taobao", "yoda")
# 只保留明确的验证页文案，避免把普通页面里的“验证码/安全验证”等字样误判为未完成
_VERIFY_TEXT_MARKERS = ("请完成验证", "滑动验证", "滑块验证", "亲，访问受限了",
                        "请完成安全验证", "拖动滑块", "向右滑动", "向右拖动",
                        "请按住滑块", "按住滑块", "拖动到最右", "被挤爆",
                        "rgv587", "请拖动下方滑块")


def is_on_verify_page(page) -> bool:
    """判断当前是否停留在人机/风控验证页（滑块、短信、punish 等）。

    风控场景下商品页面可能已渲染出“交易”按钮等元素，但滑块仍覆盖在上面；
    必须确认验证页已消失，才算真正完成验证，避免提前导出无效 Cookie 并关窗。
    """
    # 最稳妥的判据：页面上确实存在可拖动的滑块把手（如新版 rgv587 的 #nc_1_n1z）。
    # 该滑块常以 iframe 异步弹出，其 URL/正文可能不含 punish/x5sec 等旧标记，
    # 只靠 URL/文案会漏判，进而跳过自动滑动、误当成“已登录”导出旧 Cookie。
    try:
        if slider.has_slider(page):
            return True
    except Exception:
        pass
    try:
        url = (page.url or "").lower()
        if any(m in url for m in _VERIFY_URL_MARKERS):
            return True
    except Exception:
        pass
    try:
        for fr in page.frames:
            u = (fr.url or "").lower()
            if not any(m in u for m in _VERIFY_URL_MARKERS):
                continue
            # 只认“可见的”验证 iframe：滑块通过后承载悬停的 punish iframe 会被隐藏
            # 却残留在 page.frames 中，若仅凭 url 判定会误报“仍在验证”，导致死等。
            try:
                el = fr.frame_element()
                box = el.bounding_box()
            except Exception:
                box = None
            if not (box and box.get("width", 0) > 2 and box.get("height", 0) > 2):
                continue
            # 人工（短信/点选）验证完成后，punish iframe 有时不会立刻被移除，只是
            # 内容变成“验证通过”。若仍按可见 iframe 判为待完成验证，就会无限等待、
            # 窗口一直不关闭。这里以滑块组件状态元素上的成功文案为准排除。
            if slider.success_text_in_frame(fr):
                continue
            return True
    except Exception:
        pass
    try:
        # 注意：成功判定只看滑块组件状态元素（slider.success_marker），不能扫
        # 整页正文——punish 页说明文案「验证通过后将自动跳转」含「验证通过」，
        # 正文匹配会把尚未完成的验证判成已完成。
        if slider.success_marker(page):
            return False
        body = page.locator("body").inner_text(timeout=1500) or ""
        if any(k in body for k in _VERIFY_TEXT_MARKERS):
            return True
    except Exception:
        pass
    return False


# 「必须到达订单页」验证的完成判定不使用固定宽限时间。滚动/验证页可能在订单页
# URL 到位后仍在渲染，也可能因识别不到而看起来“没有验证”；若仅凭“停留够久”就
# 导出 Cookie，会在验证尚未真正通过时提前关窗。现在只认两种确凿证据：
#   1) 验证页（滑块/短信/punish）确实出现过，且现在已消失；
#   2) 全程没有验证页，但订单列表内容已真实渲染出来（表头/订单行）。
# 两者都不满足时无限等待，不自动关窗。

# 订单列表“已真实加载”的判据（新版卖家中心订单列表页）
_ORDER_LIST_ROW_SELECTORS = (
    "a[href*='tradeId=']",
    "a[href*='bizOrderId=']",
    "tr[data-id]",
    "[class*='order-item']",
)
_ORDER_LIST_TEXT_MARKERS = ("订单号", "买家", "实收款", "交易状态", "宝贝")


def is_order_list_ready(page) -> tuple[bool, str]:
    """订单页的订单列表是否已真实渲染（区别于仅 URL 到位、内容仍是空骨架）。

    用于 require_business_page 场景：没有出现任何验证页时，只有订单列表确实
    加载出来才判成功，避免页面还在加载/被跳转时就导出 Cookie 关窗。
    新版/旧版卖家中心的订单列表可能位于 iframe 内，因此主文档与所有子 frame
    都要检查。
    """
    try:
        targets = [page] + list(page.frames)
    except Exception:
        targets = [page]
    for tgt in targets:
        try:
            body = tgt.locator("body").inner_text(timeout=1200) or ""
        except Exception:
            body = ""
        hit = [k for k in _ORDER_LIST_TEXT_MARKERS if k in body]
        if "订单号" in body and len(hit) >= 2:
            return True, f"订单列表表头已出现（{'/'.join(hit)}）"
        for sel in _ORDER_LIST_ROW_SELECTORS:
            try:
                if tgt.locator(sel).count() > 0:
                    return True, f"订单行已出现: {sel}"
            except Exception:
                pass
    return False, ""


def _on_target_page(page, target_url: str) -> bool:
    """当前页面是否仍停在目标业务页（如订单页），而非被跳回工作台首页/登录页。

    仅用于「必须到达业务页才算验证成功」的场景（require_business_page）。原因：
    注入 Cookie 打开订单页时，若该账号没有『已卖出的宝贝』权限或登录态对订单
    接口失效，淘宝会把页面 302 回工作台首页；此时首页会渲染出「交易」按钮，
    若仅凭 is_logged_in 判定，就会被误判为「已登录」并导出旧 Cookie，订单接口
    依旧风控——这正是隔夜每 30 分钟空转的根因。这里用 URL 判定是否真的进入了
    目标业务页。
    """
    tgt = (target_url or "").strip()
    if not tgt:
        return False
    try:
        cur = (page.url or "").strip()
    except Exception:
        return False
    if not cur:
        return False
    if cur.lower() == tgt.lower():
        return True
    try:
        from urllib.parse import urlparse
        cp = urlparse(cur)
        tp = urlparse(tgt)
        if cp.netloc != tp.netloc:
            return False
        # 允许查询串/尾部斜杠差异，但路径必须一致
        return cp.path.rstrip("/") == tp.path.rstrip("/")
    except Exception:
        return cur.startswith(tgt)


# 短信验证：只认「验证码输入框可见」或「获取验证码」等明确文案，避免把登录页上的
# “短信验证登录”标签页误判为需要无限等待
_SMS_INPUT_SELECTORS = (
    "#fm-login-checkcode",
    "input[name='checkcode']",
    "input[id*='checkcode']",
    "input[id*='smsCode']",
    "input[id*='sms_code']",
    "input[placeholder*='验证码']",
)
_SMS_TEXT_MARKERS = ("获取验证码", "请输入验证码", "短信验证码", "输入验证码")

# 风控升级为「直接拒绝」时，服务端返回的 punish 页没有滑块/短信，无法人工通过
_DENY_TEXT_MARKERS = ("访问被拒绝", "访问被限制", "暂时无法访问",
                      "请稍后再试", "拒绝访问")


def is_pure_deny_page(page) -> bool:
    """判断是否为「直接拒绝」页（有拒绝文案且没有任何可完成的验证控件）。

    这种情况验证窗口里没有滑块/短信可做，继续等待毫无意义，应尽快关闭并提示
    用户稍后重试，避免误以为程序卡死。
    """
    try:
        body = page.locator("body").inner_text(timeout=1500) or ""
    except Exception:
        return False
    if not any(k in body for k in _DENY_TEXT_MARKERS):
        return False
    # 只要页面上还有登录框或滑块，就仍然属于可人工完成的验证
    if is_still_on_login_page(page):
        return False
    frame, _, _ = slider.find_slider(page)
    if frame is not None:
        return False
    return True


# 验证通过文案：滑块/短信通过后，承载验证的 iframe 往往不会立刻移除，仍可能被
# 判定为「可见的验证页」，导致 is_on_verify_page 一直为 True —— 用户已输入验证码
# 并通过，程序却继续死等、迟迟不关窗。这里以成功文案作为「确实已通过」的硬证据。
# 但文案必须来自滑块组件的状态元素（见 slider.success_marker），绝不能整页正文
# 模糊匹配：punish 页说明文案「验证通过后将自动跳转」会让判定恒真（真机假通过）。


def is_verify_success_page(page) -> bool:
    """当前滑块组件状态元素是否真的显示「验证通过」类成功文案。"""
    try:
        return bool(slider.success_marker(page))
    except Exception:
        return False


def is_sms_verify_page(page) -> bool:
    """判断当前是否停留在需要人工输入短信验证码的页面。

    注意：已登录账号触发风控时的短信验证，通常出现在 punish/`_____tmd_____`
    验证 iframe 中，而不是账号密码登录框里。若只在登录框里找验证码输入，
    就会漏判、既不提示也不切换为无限等待，最终靠宽限时间误关窗口。
    因此这里扫描主文档与所有登录/验证类 frame。
    """
    try:
        frames = list(page.frames)
    except Exception:
        frames = []
    for fr in frames:
        try:
            u = (fr.url or "").lower()
        except Exception:
            continue
        if not (any(k in u for k in ("login", "passport", "havanalogin"))
                or any(m in u for m in _VERIFY_URL_MARKERS)):
            continue
        for sel in _SMS_INPUT_SELECTORS:
            try:
                loc = fr.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    return True
            except Exception:
                pass
        try:
            body = fr.locator("body").inner_text(timeout=1200) or ""
        except Exception:
            body = ""
        if body and any(k in body for k in _SMS_TEXT_MARKERS):
            return True
    return False


def _unique_cookies(cookies: list) -> list:
    seen = {}
    for c in cookies:
        seen[(c["name"], c.get("domain", ""), c.get("path", "/"))] = c
    return list(seen.values())


_VALID_SAME_SITE = {"Strict", "Lax", "None"}


def _build_playwright_cookies(seed_cookies: list) -> list:
    """把保存的 Cookie 快照转换为 context.add_cookies 可接受的格式。

    只保留能同时确定 name/domain 的项；已过期的直接丢弃（注入也无效）。
    """
    if not seed_cookies:
        return []
    now = time.time()
    out = []
    for c in seed_cookies:
        try:
            name = c.get("name")
            value = c.get("value")
            domain = c.get("domain") or ""
            if not name or value is None or not domain:
                continue
            item = {
                "name": str(name),
                "value": str(value),
                "domain": str(domain),
                "path": c.get("path") or "/",
                "httpOnly": bool(c.get("httpOnly", False)),
                "secure": bool(c.get("secure", False)),
            }
            try:
                expires = float(c.get("expires", -1))
            except (TypeError, ValueError):
                expires = -1
            # expires<=0 视为会话 Cookie：省略 expires 即可
            if expires > 0:
                if expires <= now:
                    continue
                item["expires"] = expires
            ss = c.get("sameSite")
            if isinstance(ss, str) and ss in _VALID_SAME_SITE:
                item["sameSite"] = ss
                if ss == "None":
                    item["secure"] = True
            out.append(item)
        except Exception:
            continue
    return out


def _inject_cookies(context, seed_cookies: list | None) -> int:
    """向当前（无痕）上下文注入已保存的 Cookie，使浏览器直接处于已登录态。

    这是「Cookie 未过期、仅需完成滑动/短信验证」场景的关键：注入后打开页面
    就是已登录状态，不会再次出现账号密码登录。注入失败只记录日志，不中断流程
    （后续会按未登录处理）。
    """
    items = _build_playwright_cookies(seed_cookies or [])
    if not items:
        return 0
    try:
        context.add_cookies(items)
        log(f"[*] 已注入 {len(items)} 条 Cookie（保持已登录态，仅需完成滑动/短信验证）")
        return len(items)
    except Exception as e:
        log(f"[!] 注入 Cookie 失败（将按未登录处理）: {e}")
        return 0


def _export_cookies_via_cdp(context, page) -> list:
    """通过 CDP Network.getAllCookies 导出当前浏览器窗口的 Cookie。

    复用启动窗口（--incognito）时，Playwright 的 context.cookies() 可能读不到
    实际上下文里的 Cookie（返回空），导致「已登录却导出 0 条」。CDP 直接读取
    浏览器 Cookie 存储，与注入路径对称，能稳定拿到最新 Cookie。
    失败时回退 context.cookies()；均失败返回空列表（上层按未获取处理）。
    """
    try:
        cdp = context.new_cdp_session(page)
        res = cdp.send("Network.getAllCookies")
        out = []
        for c in res.get("cookies", []) or []:
            name = c.get("name") or ""
            domain = c.get("domain") or ""
            if not name or not domain:
                continue
            item = {
                "name": name,
                "value": c.get("value", ""),
                "domain": domain,
                "path": c.get("path") or "/",
                "httpOnly": bool(c.get("httpOnly", False)),
                "secure": bool(c.get("secure", False)),
            }
            exp = c.get("expires")
            if isinstance(exp, (int, float)) and exp > 0:
                item["expires"] = exp
            ss = c.get("sameSite")
            if isinstance(ss, str) and ss in _VALID_SAME_SITE:
                item["sameSite"] = ss
            out.append(item)
        return out
    except Exception as e:
        log(f"[!] CDP 导出 Cookie 失败，回退上下文导出: {e}")
        try:
            return context.cookies()
        except Exception:
            return []


def _inject_cookies_via_cdp(context, page, seed_cookies: list | None) -> int:
    """通过 CDP Network.setCookies 把 Cookie 写进「启动时那个浏览器窗口」的上下文。

    与 Playwright 的 context.add_cookies 相比，CDP 直接作用于该 page 所属的
    浏览器上下文（含 --incognito），注入后页面请求一定携带这些 Cookie，避免
    「add_cookies 看似成功、请求却不带 Cookie」的问题。失败时回退 Playwright 注入；
    再不成功只记日志、不中断验证流程（后续按未登录处理）。
    """
    items = _build_playwright_cookies(seed_cookies or [])
    if not items:
        return 0
    try:
        cdp = context.new_cdp_session(page)
        cdp.send("Network.enable")
        cdp_items = []
        for it in items:
            d = {"name": it["name"], "value": it["value"],
                 "domain": it["domain"], "path": it["path"],
                 "secure": it["secure"], "httpOnly": it["httpOnly"]}
            if "expires" in it:
                d["expires"] = it["expires"]
            if "sameSite" in it:
                d["sameSite"] = it["sameSite"]
            cdp_items.append(d)
        cdp.send("Network.setCookies", {"cookies": cdp_items})
        log(f"[*] 已注入 {len(cdp_items)} 条 Cookie（保持已登录态，仅需完成滑动/短信验证）")
        return len(cdp_items)
    except Exception as e:
        log(f"[!] CDP 注入 Cookie 失败，改用上下文注入: {e}")
    return _inject_cookies(context, seed_cookies)


# ==================== 浏览器会话（登录 / 验证通用）====================

def _safe_name(name: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]", "_", name)[:40]


def get_runtime(qn: str) -> tuple[int, str]:
    """返回该千牛账号的 (固定调试端口, 独立 Profile 目录)。"""
    acc = store.get_qn_accounts().get(qn, {})
    port = int(acc.get("port") or 0)
    profile_dir = acc.get("profile_dir") or ""
    if not profile_dir:
        profile_dir = os.path.expanduser(
            f"~/playwright_chrome_profile_niu_{_safe_name(qn)}"
        )
    if port <= 0:
        port = find_free_port(*config.DEBUG_PORT_RANGE)
    os.makedirs(profile_dir, exist_ok=True)
    store.set_qn_runtime(qn, port=port, profile_dir=profile_dir)
    return port, profile_dir


def _login_frame_op(page, desc, op, retries=3):
    last = None
    for attempt in range(1, retries + 1):
        check_stop()
        frame, _ = find_login_frame(page)
        if not frame:
            last = RuntimeError("未找到登录框")
            safe_sleep(1)
            continue
        try:
            op(frame)
            return
        except Exception as e:
            last = e
            if "detached" not in str(e).lower() and "closed" not in str(e).lower():
                raise
            safe_sleep(1)
    raise last if last else RuntimeError(desc + " 失败")


# ==================== 最近一次验证结局 ====================
# qn_client 需要区分「验证窗口里是拒绝页(deny)」与「验证没做完(fail)」：
# 前者没有可完成的滑块/短信，重开窗口毫无意义，应转为递增退避探测。
_LAST_OUTCOME = {"kind": ""}


def _set_outcome(kind: str):
    _LAST_OUTCOME["kind"] = kind


def last_outcome() -> str:
    """返回最近一次 open_and_login 的结局："ok" / "deny" / "fail" / ""。"""
    return _LAST_OUTCOME["kind"]


def open_and_login(qn: str, password: str = "", user_chrome_path: str = "",
                   purpose: str = "登录", wait_timeout: int = 0,
                   seed_cookies: list | None = None, start_url: str = "",
                   require_business_page: bool = False,
                   seed_provider=None) -> list:
    """打开该千牛账号的浏览器，按需登录/验证，成功后导出 cookie 并自动关闭。

    - seed_cookies：先注入无痕上下文的 Cookie。用于「Cookie 未过期、仅需完成
      滑动/短信验证」的场景——注入后浏览器即为已登录态，不会重新登录。
      为空则按未登录处理（首次登录 / Cookie 已过期）。
    - start_url：初始导航地址，默认工作台首页。
    - wait_timeout>0 时限制人工操作等待时长（供无人值守的轮询自动重登使用，超时则放弃并关闭）；
      为 0 时一直等待（供 UI 手动登录 / 业务主动风控验证使用，需人工完成验证）。
    """
    if not BROWSER_LOCK.acquire(timeout=1):
        log("[*] 等待其他浏览器窗口操作完成...")
        BROWSER_LOCK.acquire()
    port = 0
    profile_dir = ""
    _set_outcome("")
    try:
        check_stop()
        # 排队等待浏览器锁期间，Cookie 快照可能已被上一轮登录刷新。因此拿到锁后
        # 再读取一次最新快照，避免用「排队前读到的旧/空快照」开窗，导致明明刚
        # 登录成功却又退化成账号密码登录。
        if seed_provider is not None:
            try:
                seed_cookies = seed_provider() or []
            except Exception as e:
                log(f"[!] 读取最新 Cookie 快照失败，沿用传入快照: {e}")
        # 每次登录都用一次性空 Profile（真无痕、不留历史数据），端口每轮重新分配
        port = find_free_port(*config.DEBUG_PORT_RANGE)
        profile_dir = _make_session_profile(qn)
        if not ensure_chrome_debugging(port, profile_dir, user_chrome_path):
            _set_outcome("fail")
            return []

        from playwright.sync_api import sync_playwright
        cookies = []
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            # 按需求「直接用浏览器打开」：复用启动时 Chrome 打开的那个窗口，
            # 不新建 CDP 上下文/页面。该窗口里的 page 就是后续交互、滑动验证的页面。
            # Cookie 通过 CDP Network.setCookies 注入到该窗口所属上下文，保证请求
            # 真正携带 Cookie（仅用 add_cookies 可能因 incognito 上下文对不上而不生效）。
            context = browser.contexts[0] if browser.contexts else None
            if context is None:
                log("[!] 未取到启动浏览器上下文，回退新建上下文")
                context = browser.new_context(viewport=None)
            page = context.pages[0] if context.pages else context.new_page()
            log(f"[*] 已接管启动的浏览器窗口（页面 {len(context.pages)} 个）")
            # 窗口自适应：把启动的这个窗口显式切成全屏（macOS 常忽略启动参数）。
            _apply_window_fullscreen(context, page)
            _inject_cookies_via_cdp(context, page, seed_cookies)
            try:
                page.goto(start_url or config.TARGET_URL,
                          wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                log(f"[!] 打开目标页失败: {e}")
            safe_sleep(3)
            try:
                page.bring_to_front()
            except Exception:
                pass

            authenticated = False
            # 注意：这两个计数变量必须在分支前初始化。否则当页面「已是登录状态、
            # 直接导出 Cookie」时，会跳过下面的验证等待分支，而后面的收尾汇总
            # (`if slider_solved or sms_waiting`) 引用到未定义变量，抛
            # UnboundLocalError，导致整轮验证流程异常、Cookie 无法正确保存。
            slider_solved = 0
            sms_waiting = False
            bounce_hits = 0
            # 一旦识别到人机/滑块/短信验证，就进入「无限等待人工完成」状态：
            # 此后不再按宽限时间判定完成、也不再按超时放弃关窗，只等验证页真正消失。
            human_verify_seen = False
            verify_done_hits = 0
            logged, reason = is_logged_in(page)
            on_verify0 = is_on_verify_page(page)
            on_login0 = is_still_on_login_page(page)
            # 滑块/验证页（尤其 rgv587）常在页面打开后异步弹出：订单页被 302 回首页
            # 且「交易」按钮已渲染时，is_logged_in 会先判为“已登录”，此刻滑块尚未
            # 出现、is_on_verify_page 仍为 False，若就此短路导出旧 Cookie，就会
            # 出现「弹出了滑块但程序没自动滑」的问题。这里给一个短暂的“验证出现”
            # 观察窗口，一旦捕获到验证页/滑块就转入等待循环（由 try_solve 自动滑）。
            if (not require_business_page) and logged and not on_verify0 and not on_login0:
                wait_deadline = time.time() + 6.0
                while time.time() < wait_deadline:
                    check_stop()
                    if is_on_verify_page(page):
                        on_verify0 = True
                        break
                    safe_sleep(0.5)
                if on_verify0:
                    logged, reason = is_logged_in(page)
            # require_business_page 场景不在初始直接判成功：订单页 URL 到位后，滑块/
            # 验证页往往还要几秒才完整弹出，此刻 is_on_verify_page 仍为 False，若直接
            # 导出 Cookie 会在验证尚未完成时提前关闭浏览器。因此一律进入等待循环，由
            # 循环内“验证页是否真正出现并消失 / 稳定停留宽限时间”来判定完成。
            saw_verify = bool(on_verify0 or on_login0)
            if (not require_business_page) and logged and not on_verify0:
                authenticated = True
                log(f"[+] 已是登录状态（{reason}），直接导出 Cookie")
            else:
                need_login = is_still_on_login_page(page)
                if need_login:
                    log(f"[*] 未登录（{reason}），开始账号密码登录流程")
                    # 切换密码登录 tab
                    try:
                        tab = page.locator(".password-login-tab-item")
                        if tab.count() > 0 and tab.is_visible():
                            tab.click(timeout=10000)
                            safe_sleep(1)
                    except Exception:
                        pass
                    if password:
                        log("[*] 填写账号密码...")
                        _login_frame_op(page, "填写账号", lambda f: f.fill("#fm-login-id", qn))
                        safe_sleep(0.8)
                        _login_frame_op(page, "填写密码", lambda f: f.fill("#fm-login-password", password))
                        safe_sleep(0.8)
                        try:
                            _login_frame_op(page, "点击登录", lambda f: f.click(".fm-submit.password-login"))
                        except Exception as e:
                            log(f"    [!] 点击登录异常（可能已提交）: {e}")
                else:
                    log(f"[+] 已带登录态打开（{reason}），无需重新登录，等待手动完成滑块/短信验证")
                log("=" * 60)
                log(f"  ⚠️【{purpose}】滑块验证需人工手动拖动完成（程序不再自动滑动，会一直等待）")
                log("  若出现短信验证码，请在浏览器中手动输入，程序会一直等待直到通过。")
                if wait_timeout and wait_timeout > 0:
                    log(f"  程序最多等待 {wait_timeout} 秒，验证完成后自动导出 Cookie 并关闭浏览器。")
                else:
                    log("  程序会一直等待，验证完成后自动导出 Cookie 并关闭浏览器。")
                log("=" * 60)
                last_tip = ""
                start = time.time()
                slider_attempt = 0
                # 【人工滑动模式开关】监测逻辑保持不变，但自动滑动在此处停用：
                # 识别到滑块后不再由程序自动拖动，而是「无限等待用户手动滑动通过
                # 后继续」。下面完整的自动滑动调用代码与注释全部保留，仅通过该
                # 开关关闭，便于以后需要时恢复自动拖动。
                AUTO_SLIDE_ENABLED = False
                # 自动拖动最多尝试的次数。真机实测：账号被密集重试推到高风控态后，
                # 服务端对任何滑动都回 code:300，继续自动拖动只会加重风控、把
                # 「给滑块」升级成「直接拒绝」。因此超过上限就停止自动拖动，
                # 改为等待人工完成（不关窗、不超时）。
                MAX_AUTO_SLIDE = 6
                auto_slide_given_up = False
                no_slider_tip = False
                deny_retried = False
                order_wait_tip = False
                last_beat = 0
                passed_hits = 0
                while True:
                    check_stop()

                    # ③ 验证已通过：短信验证码提交成功（或滑块通过）后，验证 iframe
                    # 常残留且仍可见，is_on_verify_page 会持续为 True。若只依赖它，
                    # 就会出现「用户已通过、程序仍在等」的假死。这里以成功文案为硬
                    # 证据，连续两次确认（约 1.6 秒）即立刻导出 Cookie 并关闭浏览器。
                    if human_verify_seen and is_verify_success_page(page):
                        passed_hits += 1
                        if passed_hits >= 2:
                            authenticated = True
                            log("[+] ✅ 检测到『验证通过』，立即导出 Cookie 并关闭浏览器")
                            break
                    else:
                        passed_hits = 0

                    # ① 短信验证：不自动处理，转为无限等待人工完成
                    if not sms_waiting and is_sms_verify_page(page):
                        sms_waiting = True
                        saw_verify = True
                        human_verify_seen = True
                        wait_timeout = 0
                        last_tip = ""
                        log("[*] 检测到短信验证码输入，已切换为无限等待人工完成"
                            "（不超时、不自动关窗）")

                    on_verify = is_on_verify_page(page)
                    if on_verify:
                        saw_verify = True
                        if not human_verify_seen:
                            human_verify_seen = True
                            log("[*] 识别到人机/滑块/短信验证，已切换为无限等待人工完成"
                                "（不受宽限时间/超时关窗影响）。请在浏览器中手动拖动滑块"
                                "或完成短信验证，验证通过后程序会自动继续。")
                        # 验证页一旦出现就彻底禁用超时放弃，直到验证真正完成
                        wait_timeout = 0

                    # ② 滑块验证：自动拖动通过；连续失败到上限后停止自动拖动，
                    # 转为等待人工完成（避免继续加重风控）
                    if (AUTO_SLIDE_ENABLED and not sms_waiting and on_verify
                            and not auto_slide_given_up):
                        status, smsg = slider.try_solve(page, slider_attempt + 1)
                        if status == "solved":
                            log(f"[+] ✅ 滑块验证已自动通过（{smsg}），继续等待页面跳转")
                            slider_attempt = 0
                            slider_solved += 1
                            no_slider_tip = False
                            safe_sleep(2)
                            # 关键修复：千牛登录页的滑块是“点击登录后弹出的前置人机验证”，
                            # 滑块通过只代表验证完成，登录表单并不会自动提交；若此时页面
                            # 仍停留在登录框，必须再点一次登录按钮，否则会永远停在登录页
                            # （表现为“滑块已通过但没有登录”）。若滑块是登录后的风控验证
                            # （页面已不在登录框），则不重复点击，保持原逻辑。
                            if password and is_still_on_login_page(page):
                                try:
                                    _login_frame_op(page, "滑块通过后再次点击登录",
                                                    lambda f: f.click(".fm-submit.password-login"))
                                    log("[+] 滑块已通过，已重新点击登录按钮提交表单")
                                except Exception as e:
                                    log(f"    [!] 滑块通过后点击登录异常（可能已提交）: {e}")
                            continue
                        if status in ("failed", "error"):
                            slider_attempt += 1
                            if slider_attempt >= MAX_AUTO_SLIDE:
                                auto_slide_given_up = True
                                log(f"[!] 滑块自动验证连续 {slider_attempt} 次未通过"
                                    f"（{smsg}）。该账号已处于较高风控等级，服务端会"
                                    "拒绝任何自动滑动；继续拖动只会加重风控。"
                                    "已停止自动拖动，请手动拖动滑块或等风控自动解除。"
                                    "程序会继续等待，不会关窗、不会超时。")
                                continue
                            if slider_attempt == 1 or slider_attempt % 3 == 0:
                                log(f"[*] 滑块自动验证第 {slider_attempt} 次未通过"
                                    f"（{smsg}），放慢节奏继续重试...")
                            # 逐次拉长间隔：连续高频拖动本身会被风控从「给滑块」
                            # 升级为「直接拒绝」，间隔由 4 秒逐步退避到 30 秒。
                            wait_s = min(2.0 + slider_attempt * 2.0, 30.0)
                            safe_sleep(wait_s)
                            continue
                        # status == "none"：页面有验证但未识别到滑块
                        if is_pure_deny_page(page):
                            # 服务端风控升级为「直接拒绝」页时，没有任何可完成的滑块/短信；
                            # 先回退到工作台首页重新触发一次正常风控（通常能拿到滑块），
                            # 仍被拒绝才明确提示并退出，避免用户误以为程序没弹验证/卡死。
                            if not deny_retried:
                                deny_retried = True
                                log("[*] 检测到『访问被拒绝』页（无滑块/短信可完成），"
                                    "回退到工作台首页重新触发验证")
                                try:
                                    page.goto(config.TARGET_URL,
                                              wait_until="domcontentloaded", timeout=60000)
                                    safe_sleep(3)
                                except Exception as e:
                                    log(f"    [!] 回退打开工作台失败: {e}")
                                continue
                            log("[!] 服务端已直接拒绝（无滑块/短信可完成），关闭验证窗口，"
                                "转由调用方做递增退避探测，解除后自动继续")
                            _set_outcome("deny")
                            break
                        if not no_slider_tip:
                            no_slider_tip = True
                            log("[*] 当前验证不是滑块（可能为图片/点选等），请人工完成")
                    elif not sms_waiting:
                        no_slider_tip = False
                        # 人工滑动模式下自动滑动分支不会执行，但「拒绝页」监测必须保留：
                        # 验证页存在却没有任何可拖动滑块（如服务端直接拒绝）时，仍按
                        # 原逻辑回退重试或退出，避免无滑块可完成时无限干等。
                        if (on_verify and not AUTO_SLIDE_ENABLED
                                and is_pure_deny_page(page)):
                            # 服务端风控升级为「直接拒绝」页时，没有任何可完成的滑块/短信；
                            # 先回退到工作台首页重新触发一次正常风控（通常能拿到滑块），
                            # 仍被拒绝才明确提示并退出，避免用户误以为程序没弹验证/卡死。
                            if not deny_retried:
                                deny_retried = True
                                log("[*] 检测到『访问被拒绝』页（无滑块/短信可完成），"
                                    "回退到工作台首页重新触发验证")
                                try:
                                    page.goto(config.TARGET_URL,
                                              wait_until="domcontentloaded", timeout=60000)
                                    safe_sleep(3)
                                except Exception as e:
                                    log(f"    [!] 回退打开工作台失败: {e}")
                                continue
                            log("[!] 服务端已直接拒绝（无滑块/短信可完成），关闭验证窗口，"
                                "转由调用方做递增退避探测，解除后自动继续")
                            _set_outcome("deny")
                            break

                    if require_business_page:
                        on_target = _on_target_page(page, start_url)
                        login_now = is_still_on_login_page(page)
                        if on_target and not on_verify and not login_now:
                            # 只认两种确凿证据，绝不再按“停留够久”判成功：
                            #   1) 验证页确实出现过且现在已消失；
                            #   2) 全程没有验证页，但订单列表已真实渲染出来。
                            # 两者都不满足就继续等，不自动关窗。
                            if saw_verify:
                                authenticated = True
                                log("[+] ✅ 验证页已消失，订单页恢复正常，验证完成")
                                safe_sleep(2)
                                break
                            ready, rmsg = is_order_list_ready(page)
                            if ready:
                                authenticated = True
                                log(f"[+] ✅ 订单列表已加载（{rmsg}），验证完成")
                                safe_sleep(2)
                                break
                            if not order_wait_tip:
                                order_wait_tip = True
                                log("[*] 订单页已打开但订单列表尚未加载，继续等待"
                                    "（不按时间判定成功、不会自动关窗）")
                        elif not on_target and not on_verify and not login_now:
                            if human_verify_seen:
                                # 人工验证已完成、验证页已消失，但页面被跳回工作台首页
                                # （订单页未直达）。此时验证确实通过并已刷新 Cookie，应
                                # 正常导出并关闭窗口，避免窗口长时间挂起。连续 3 次确认。
                                verify_done_hits += 1
                                if verify_done_hits >= 3:
                                    authenticated = True
                                    log("[+] ✅ 人工验证已完成（验证页已消失，页面回到工作台），"
                                        "导出 Cookie 并关闭浏览器")
                                    break
                            else:
                                verify_done_hits = 0
                                # 被 302 跳回工作台首页（典型：该账号无『已卖出的宝贝』权限）
                                # 注意：这是“验证失败退出”，不是“判成功关窗”。连续 15 次
                                # （约 30 秒）确认仍停留在首页才放弃，避免刚打开就被秒关。
                                logged_now, _ = is_logged_in(page)
                                if logged_now:
                                    bounce_hits += 1
                                    if bounce_hits >= 15:
                                        log("[!] 打开订单页后始终未进入订单页、也无登录/验证"
                                            "控件（疑似被跳回工作台首页且无『已卖出的宝贝』"
                                            "权限），本次验证失败，不导出旧 Cookie")
                                        break
                                else:
                                    bounce_hits = 0
                        else:
                            bounce_hits = 0
                            verify_done_hits = 0

                    ok, msg = is_logged_in(page)
                    if ok and not on_verify and not require_business_page:
                        authenticated = True
                        log(f"[+] ✅ 验证/登录完成（{msg}）")
                        safe_sleep(1)
                        break
                    if ok and on_verify:
                        msg = ("等待人工完成短信验证（无限等待，不会自动关窗）" if sms_waiting
                               else "已登录，但仍有验证页覆盖，等待完成验证（不会自动关窗）")
                    if (wait_timeout and wait_timeout > 0 and not require_business_page
                            and (time.time() - start) >= wait_timeout):
                        log(f"[!] 等待人工登录/验证超时（{wait_timeout}s），本轮放弃并关闭浏览器")
                        break
                    if msg != last_tip:
                        log(f"    [等待验证] {msg}")
                        last_tip = msg
                    beat = int((time.time() - start) // 30)
                    if beat != last_beat:
                        last_beat = beat
                        try:
                            page.bring_to_front()
                        except Exception:
                            pass
                        if human_verify_seen and on_verify:
                            log(f"    [等待验证] 已等待人工完成验证 "
                                f"{int(time.time() - start)} 秒（无限等待，不会自动关窗）")
                        elif require_business_page and not human_verify_seen:
                            log(f"    [等待验证] 已等待 {int(time.time() - start)} 秒，"
                                "订单页/验证页尚未确认完成（不会自动关窗）")
                    # 轮询间隔压到 0.8 秒：短信验证码通过后要在 1~2 秒内收尾关窗，
                    # 不能因为 2 秒轮询 + 多次确认而让用户以为程序没反应。
                    safe_sleep(0.8)

            if authenticated:
                if slider_solved or sms_waiting:
                    log(f"[+] 本次验证方式：滑块自动通过 {slider_solved} 次"
                        f"{'；短信验证由人工完成' if sms_waiting else ''}")
                cookies = _unique_cookies(_export_cookies_via_cdp(context, page))
                log(f"[+] 导出 Cookie {len(cookies)} 条")
                _set_outcome("ok")
            else:
                cookies = []
                if _LAST_OUTCOME["kind"] != "deny":
                    _set_outcome("fail")
                log("[!] 未完成登录，本轮不导出/不覆盖 Cookie")
        # 退出 with 前已经拿到 cookies
        _persist_and_close(qn, port, cookies)
        return cookies
    except TaskStoppedException:
        raise
    except Exception as e:
        log(f"[!] 浏览器登录流程异常: {e}")
        _set_outcome("fail")
        return []
    finally:
        if port:
            ensure_closed(port)
        if profile_dir:
            # 一次性 Profile：会话结束立即删除，磁盘不留任何账号 cookie/缓存
            _safe_rmtree_profile(profile_dir)
        BROWSER_LOCK.release()


def _persist_and_close(qn: str, port: int, cookies: list):
    if cookies:
        store.set_qn_cookies(qn, cookies, login_ok=True)
        log(f"[+] 已保存 {qn} 的 Cookie 快照")
    else:
        log("[!] 未获取到 Cookie")


# ==================== 独立验证入口（供 qn_client 按需调用）====================

def verify_account(qn: str, password: str = "", user_chrome_path: str = "",
                   wait_timeout: int = 0, seed_cookies: list | None = None,
                   start_url: str = "", require_business_page: bool = False,
                   seed_provider=None) -> bool:
    """临时打开无痕浏览器完成登录/风控验证，成功后导出 Cookie 并自动关闭。

    seed_cookies：该账号当前有效的 Cookie 快照。传入时浏览器直接以已登录态打开，
    只需完成滑动/短信验证，不会重新走账号密码登录；为空则按未登录处理（Cookie
    已过期 / 首次登录），此时才需要 password。

    wait_timeout>0 时限时等待人工操作（供无人值守的轮询自动重登使用）；
    为 0 时一直等待（供地址更新/核对的主动风控验证使用，需人工完成验证）。
    """
    cookies = open_and_login(qn, password, user_chrome_path,
                             purpose="登录失效/风控验证", wait_timeout=wait_timeout,
                             seed_cookies=seed_cookies, start_url=start_url,
                             require_business_page=require_business_page,
                             seed_provider=seed_provider)
    return bool(cookies)

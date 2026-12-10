# -*- coding: utf-8 -*-
"""淘宝/阿里 punish 页滑块（nc_1_n1z）自动通过。

设计要点：
- 拟人化拖动：smoothstep 缓入缓出、带轻微纵向抖动，采样间隔约 16ms（贴近真实
  浏览器 mousemove 频率），全程约 1.0~1.4 秒，末端精确到最右端且不回拉；
- 拖动前先做「命中校验」：按下后微移 3px 回读把手是否跟随，未命中立即松开，
  避免被页面引导层/残留隐藏滑块骗着提交一次无效轨迹；
- 失败自动重试：单次失败不放弃，由调用方循环重试；重试次数越多，拖动越慢；
- 只处理滑块。短信验证、图片点选等复杂验证一律不自动处理，交回人工。

本模块不做日志输出，返回结构化状态，由调用方（browser.py）决定日志与重试策略。
"""

import math
import os
import random
import time

from . import config
from .common import check_stop, TaskStoppedException

# 失败取证目录：滑块连续失败时保存截图与 iframe HTML，便于定位是「没拖动」
# 还是「服务端判定轨迹异常」。
DEBUG_DIR = os.path.join(config.DATA_DIR, "debug")

# 滑块把手（可拖动元素）
HANDLE_SELECTORS = (
    "#nc_1_n1z",
    ".nc_1_n1z",
    "#nc_1_n1z .nc_iconfont",
    "[id^='nc_'][id$='_n1z']",
    ".btn_slide",
)
# 轨道（用于计算需要拖动的距离）。优先用“容器级”元素（宽度=真实可拖动行程），
# 文字提示层 #nc_1__scale_text 往往偏窄，会导致“没滑到最右端”。
TRACK_SELECTORS = (
    ".nc_scale",
    ".nc_1_wrapper",
    "#nc_1__scale_text",
    ".nc_1__scale_text",
)
# 验证失败后可能出现的刷新按钮（新版失败态是 #nc_1_refresh1.errloading /
# #nc_1_refresh2，文案「验证失败，点击框体重试(error:xxx)」）。
REFRESH_SELECTORS = (
    "#nc_1_refresh1",
    ".nc_1_refresh1",
    "#nc_1_refresh2",
    ".nc_1_refresh2",
    ".nc_1_refresh",
    "#nc_1_refresh",
    ".nc-lang-cnt .refresh",
    "#baxia-dialog-content .refresh",
)
# 只保留滑块自身“真实失败”的专属文案。绝不能放 "重试"/"error:"/"哎呀" 这类
# 泛化词——punish 页正文「哎哟喂,被挤爆啦,请稍后重试」、脚本里的
# `rgv587_error::` 都会命中，导致刚拖完就被误判为“出现验证失败提示”。
ERROR_TEXTS = ("验证失败", "点击框体重试", "点击框体", "点击刷新", "出错了",
               "验证未通过", "滑动不正确")
# 只保留中文成功文案。绝不能放 "success" 这类通用英文词——页面脚本/其它文本
# 里到处都有 success，会导致「拖动瞬间误判为已通过」。
# 也不能放 "通过验证"：punish 页的静态提示
# 「亲，请拖动下方滑块完成验证 通过验证以确保正常访问」含这四个字，
# 2026-12-10 真机实测导致连续两轮「15 秒后判通过 → 导出旧 Cookie → 关窗 →
# 接口仍 RGV587」的假通过。这里只保留不会被说明文案复用的完成态文案。
SUCCESS_TEXTS = ("验证通过", "验证成功")

# 滑块组件自身的「状态文本」元素。只有这些元素上的文字才代表 nc 组件的真实
# 状态（通过时显示「验证通过」），绝不能拿整页 / 整个 iframe 的 body 文本做
# 成功判定（说明文案会穿透）。#nc_1_wrapper 作为兜底：真实通过时组件根节点
# 的文本会变成「验证通过」，而失败时这里只有「验证失败，点击框体重试」。
STATUS_TEXT_SELECTORS = (
    "#nc_1__scale_text",
    ".nc_1__scale_text",
    "#nc_1_n1t",
    ".nc-lang-cnt",
    "#nc_1_wrapper",
    ".nc_wrapper",
)


def _visible_box(loc):
    try:
        if loc.count() <= 0:
            return None
        el = loc.first
        if not el.is_visible():
            return None
        box = el.bounding_box()
        if not box or box.get("width", 0) <= 2 or box.get("height", 0) <= 2:
            return None
        return box
    except Exception:
        return None


def _stable_box(loc, samples: int = 3, interval: float = 0.12):
    """等待元素盒子稳定后再返回。

    punish 页是异步弹出的遮罩层，刚出现时 iframe/滑块带有入场动画，此刻量到的
    x/width 与最终位置不同。按动画中间态算距离去拖，必然滑不到位、被服务端判
    “验证失败”。这里连续采样，位置连续两次一致才认为稳定。
    """
    last = None
    same = 0
    for _ in range(samples * 3):
        box = _visible_box(loc)
        if not box:
            return None
        if last is not None and abs(box["x"] - last["x"]) <= 1.0 \
                and abs(box["width"] - last["width"]) <= 1.0 \
                and abs(box["y"] - last["y"]) <= 1.0:
            same += 1
            if same >= 1:
                return box
        else:
            same = 0
        last = box
        time.sleep(interval)
    return last


def _topmost_tag(page, x: float, y: float) -> str:
    """返回页面坐标系 (x, y) 处最上层元素的 tagName（用于判断把手是否被遮挡）。"""
    try:
        return page.evaluate(
            "([x, y]) => { const e = document.elementFromPoint(x, y);"
            " return e ? e.tagName : ''; }",
            [x, y],
        ) or ""
    except Exception:
        return ""


def find_slider(page, stable: bool = True, hit_test: bool = False):
    """在所有 frame 中定位滑块。

    返回 (frame, handle_box, track_box)；未找到时返回 (None, None, None)。
    stable=True 时要求把手位置稳定（避开弹出动画的中间态）。
    hit_test=True 时优先返回「把手中心点确实落在该 iframe 上」的候选，避免
    页面上残留的隐藏/被遮挡滑块被误当成当前可拖动滑块（真机实测：此时拖动
    实际位移 0px，服务端根本收不到 slide 请求）。
    """
    try:
        frames = list(page.frames)
    except Exception:
        return None, None, None
    candidates = []
    for frame in frames:
        try:
            for sel in HANDLE_SELECTORS:
                loc = frame.locator(sel)
                hb = _stable_box(loc) if stable else _visible_box(loc)
                if not hb:
                    continue
                # 在所有候选轨道里取“最宽”的一个，作为真实可拖动行程
                tb = None
                for tsel in TRACK_SELECTORS:
                    cand = (_stable_box(frame.locator(tsel)) if stable
                            else _visible_box(frame.locator(tsel)))
                    if cand and (tb is None or cand["width"] > tb["width"]):
                        tb = cand
                candidates.append((frame, hb, tb))
                break
        except Exception:
            continue
    if not candidates:
        return None, None, None
    if hit_test:
        for frame, hb, tb in candidates:
            tag = _topmost_tag(page, hb["x"] + hb["width"] / 2.0,
                               hb["y"] + hb["height"] / 2.0)
            if tag.upper() == "IFRAME":
                return frame, hb, tb
    return candidates[0]


def has_slider(page) -> bool:
    # 存在性判定不要求几何稳定，避免高频探测（is_on_verify_page / 通过判定）变慢
    frame, _, _ = find_slider(page, stable=False)
    return frame is not None


def _frame_text(frame) -> str:
    try:
        return frame.locator("body").inner_text(timeout=1200) or ""
    except Exception:
        return ""


def status_text_in_frame(frame) -> str:
    """读取滑块组件状态元素上的文本（如 #nc_1__scale_text），无则返回空串。

    诊断用：日志/排查时判断组件当前显示的是什么状态文案。
    """
    for sel in STATUS_TEXT_SELECTORS:
        try:
            loc = frame.locator(sel)
            if loc.count() <= 0:
                continue
            first = loc.first
            if not first.is_visible():
                continue
            txt = (first.inner_text(timeout=600) or "").strip()
        except Exception:
            continue
        if txt:
            return txt
    return ""


def success_text_in_frame(frame) -> str:
    """该 frame 的滑块状态元素上是否显示成功文案；命中时返回该文案。

    逐个状态元素检查，任一命中即成功。只看滑块组件自身的元素文本，不看整页，
    避免把「通过验证以确保正常访问」这类静态提示当成已经通过验证。
    """
    for sel in STATUS_TEXT_SELECTORS:
        try:
            loc = frame.locator(sel)
            if loc.count() <= 0:
                continue
            first = loc.first
            if not first.is_visible():
                continue
            txt = (first.inner_text(timeout=600) or "").strip()
        except Exception:
            continue
        if not txt:
            continue
        for marker in SUCCESS_TEXTS:
            if marker in txt:
                return marker
    return ""


def success_marker(page) -> str:
    """返回页面上真实出现的「验证通过」文案（来自滑块组件状态元素），无则空串。"""
    try:
        frames = list(page.frames)
    except Exception:
        return ""
    for frame in frames:
        txt = success_text_in_frame(frame)
        if txt:
            return txt
    return ""


def _page_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=1200) or ""
    except Exception:
        return ""


def _handle_box(frame):
    """回读当前把手盒子；读不到返回 None。"""
    for sel in HANDLE_SELECTORS:
        box = _visible_box(frame.locator(sel))
        if box:
            return box
    return None


def _smooth_cums(steps: int, rng) -> list:
    """生成单调递增到 1 的位移比例曲线：smoothstep 缓入缓出 + 随机扰动。

    与旧的“正弦钟形”相比，这里中段速度更接近真人（先慢起手、中段快、
    到终点前明显减速），并且配合 _drag 里约 16ms 的采样间隔，整体节奏更接近
    真实浏览器产生的 mousemove（约 60Hz），避免“每 5~7ms 一个点”这种只有
    脚本才会出现的高频轨迹。
    """
    weights = []
    for i in range(1, steps + 1):
        p = i / steps
        base = 0.35 + (3 * p * p - 2 * p * p * p) * 1.3
        weights.append(max(0.05, base * rng.uniform(0.9, 1.1)))
    total_w = sum(weights)
    cum, acc = [], 0.0
    for w in weights:
        acc += w
        cum.append(acc / total_w)
    cum[-1] = 1.0
    return cum


def _drag(page, frame, handle_box, distance: float, slowdown: float = 1.0) -> bool:
    """拟人化拖动：悬停进入 → 按下 → 命中校验 → 变速拖动 → 停稳抬起。

    真机经验（2026-12-08 / 2026-12-10 / 2026-12-10 晚复验）：
    - 采样间隔必须是 ~16ms（真人浏览器 mousemove 约 60Hz）。旧实现 5~7ms
      一个点，142 个事件/秒，属于脚本特征，/slide 会稳定返回 code:300；
    - 全程约 1.0~1.4 秒，smoothstep 缓入缓出，末端精确到最右端且不回拉；
    - 按下后先微移 3px 回读把手是否真的跟随：若被页面引导层/遮罩挡住，
      鼠标事件不会作用在滑块上（真机实测「实际位移 0px」），此时立刻松开
      并返回 False，绝不能继续拖——那会白白向服务端提交一次无效轨迹。

    返回 True 表示本次拖动确实作用在把手上（已抬起）；False 表示未命中。
    slowdown 仅用于重试时逐次放慢（factor 越大越慢）。
    """
    rng = random.Random()
    factor = max(0.9, min(slowdown, 2.6))
    total = max(1.0, distance)
    x0 = handle_box["x"] + handle_box["width"] / 2.0
    y0 = handle_box["y"] + handle_box["height"] / 2.0

    # 1) 悬停进入：先把鼠标移到把手外侧，再滑入把手中心（真人先定位再按）
    page.mouse.move(x0 - rng.uniform(8, 16), y0 + rng.uniform(-4, 4))
    time.sleep(rng.uniform(0.06, 0.12))
    page.mouse.move(x0, y0)
    time.sleep(rng.uniform(0.08, 0.14))

    # 2) 按下后短暂保持
    page.mouse.down()
    time.sleep(rng.uniform(0.09, 0.15))

    # 3) 命中校验：微移 3px 后回读把手位置。被遮罩/引导层挡住时把手不动。
    probe = 3.0
    page.mouse.move(x0 + probe, y0 + rng.uniform(-1.0, 1.0))
    time.sleep(rng.uniform(0.05, 0.08))
    box_after = _handle_box(frame)
    if box_after is not None and (box_after["x"] - handle_box["x"]) < 1.0:
        try:
            page.mouse.up()
        except Exception:
            pass
        return False

    # 4) 变速拖动：52~72 个采样点，每点间隔 13~19ms（*factor 后随重试放慢）
    steps = rng.randint(52, 72)
    cum = _smooth_cums(steps, rng)
    phase = rng.uniform(0.0, math.pi * 2)
    amp = rng.uniform(0.8, 1.6)
    last_x = probe
    for i in range(1, steps + 1):
        check_stop()
        target = probe + (total - probe) * cum[i - 1]
        if i == steps:
            target = total                     # 末步精确到位，确保滑到最右端
        if target <= last_x:
            target = min(total, last_x + 0.8)
        last_x = target
        # 纵向：缓慢正弦漂移 + 少量噪声，而不是每步独立乱跳
        y_off = amp * math.sin(phase + i * 0.18) + rng.uniform(-0.4, 0.4)
        page.mouse.move(x0 + target, y0 + y_off)
        dt = rng.uniform(0.013, 0.019) * factor
        if i <= 3 or i >= steps - 2:
            dt += rng.uniform(0.01, 0.03)
        if rng.random() < 0.05:
            dt += rng.uniform(0.02, 0.05)
        time.sleep(dt)

    # 5) 末端停稳再抬起（真人在终点会短暂停顿，而不是甩到边就松手）
    page.mouse.move(x0 + total, y0)
    time.sleep(rng.uniform(0.18, 0.35))
    page.mouse.up()
    return True


def _try_refresh(frame) -> bool:
    """验证失败后重置滑块：优先点专用刷新按钮，其次点错误框体/容器重试。"""
    text = _frame_text(frame)
    if not any(k in text for k in ERROR_TEXTS):
        return False
    for sel in REFRESH_SELECTORS:
        try:
            loc = frame.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=3000)
                time.sleep(0.6)
                return True
        except Exception:
            continue
    # 淘宝新版失败提示是「验证失败，点击框体重试(error:xxx)」，整个弹窗/框体可点
    for sel in (".nc-container", ".nc_scale", "#baxia-dialog-content", "body"):
        try:
            loc = frame.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=3000, force=True)
                time.sleep(0.8)
                return True
        except Exception:
            continue
    return False


def _handle_at_start(page, start_right: float) -> bool:
    """判断把手是否已回到起点（可理解为“滑块已复位，可再次拖动”）。"""
    try:
        for frame in page.frames:
            for sel in HANDLE_SELECTORS:
                box = _visible_box(frame.locator(sel))
                if box:
                    return abs((box["x"] + box["width"]) - start_right) <= 12
    except Exception:
        pass
    return False


def reset_slider(page, frame=None, start_right: float | None = None) -> bool:
    """把失败的滑块恢复到可再次拖动的状态。

    失败后淘宝会显示「验证失败，点击框体重试」，但很多情况下把手仍停在最右端，
    此时直接再拖只是重复失败。这里按「点刷新/点框体 → 确认把手回起点 → 仍不行
    就整页重载」的顺序复位。
    """
    if frame is not None:
        try:
            _try_refresh(frame)
        except Exception:
            pass
        # 点“点击框体重试”后，淘宝会在**原 punish 页内**重建滑块，不会重新请求
        # punish 页面。只要重新看到滑块把手就视为复位成功，避免每次都整页 reload
        # ——reload 等于向服务端再申请一次 punish，风控计数持续累加，越重试越难通过。
        deadline = time.time() + 2.5
        while time.time() < deadline:
            try:
                if find_slider(page, stable=False)[0] is not None:
                    return True
            except Exception:
                pass
            time.sleep(0.25)
        if start_right is not None and _handle_at_start(page, start_right):
            return True
    # 刷新无效（把手仍卡在最右端）：整页重载，让 punish 页重新生成滑块
    try:
        page.reload(wait_until="domcontentloaded", timeout=30000)
        time.sleep(2.0)
        return True
    except Exception:
        return False


_PUNISH_URL_MARKERS = ("_____tmd_____", "x5sec", "punish", "captcha", "nocaptcha")


def _frame_visible(frame) -> bool:
    """判断某个子 frame 对应的 iframe 是否在当前页面上真实可见。

    滑块验证通过后，承载滑块的 punish iframe 往往不会被立即从 DOM 移除，而是
    被隐藏（display:none / 尺寸归零）。如果仅凭 frame.url 含 punish 就认为“仍在
    验证”，会导致验证成功后仍被判为未通过、无限重试。这里要求 iframe 元素有
    实际可见尺寸才算数。
    """
    try:
        el = frame.frame_element()
        box = el.bounding_box()
        if not box:
            return False
        return box.get("width", 0) > 2 and box.get("height", 0) > 2
    except Exception:
        return False


def _has_punish_frame(page) -> bool:
    """是否仍存在**可见的**风控/验证类 iframe（存在即代表尚未真正通过验证）。"""
    try:
        for fr in page.frames:
            u = (fr.url or "").lower()
            if not any(m in u for m in _PUNISH_URL_MARKERS):
                continue
            if _frame_visible(fr):
                return True
    except Exception:
        pass
    return False


def _verify_passed(page, frame) -> bool:
    """真正的通过判定：风控 iframe 已消失且无残留滑块，或验证 frame 内出现成功文案。

    注意：拖动后滑块元素/iframe 会短暂刷新（消失又出现），只看某一瞬间
    「滑块没了」必然误判。这里要求：① 滑块组件状态元素出现中文成功文案，或
    ② 当前已无任何风控 iframe **且** 已无残留滑块 **且主页面已离开风控路由**；
    再由调用方用「连续多次稳定成立」来过滤掉瞬时刷新。
    """
    try:
        if frame is not None and success_text_in_frame(frame):
            return True
    except Exception:
        pass
    # 一次定位当前滑块所在 frame，后续失败文案检查与残留判定都复用它。
    try:
        cur_frame = find_slider(page, stable=False)[0]
    except Exception:
        cur_frame = None
    # 组件仍在显示失败文案（如「验证失败，点击框体重试(error:xxx)」）时绝不判通过：
    # 拖动后 punish iframe 重载的空档里，旧 iframe 与滑块可能同时不可见，若只靠
    # URL 兜底就会把“已判失败”误当成通过。这里对传入 frame 与当前滑块所在 frame
    # 都做一次状态文案确认。
    for fr in (frame, cur_frame):
        if fr is None:
            continue
        try:
            st = status_text_in_frame(fr)
        except Exception:
            st = ""
        if st and any(k in st for k in ERROR_TEXTS):
            return False
    if _has_punish_frame(page):
        return False
    if cur_frame is not None:
        return False
    # 兜底条件必须同时确认主页面已不在风控路由上。真机误报（2026-12-10）：
    # 拖动后 punish iframe 重载的空档里，iframe 与滑块同时不可见，旧实现直接
    # 判通过，但页面 URL 仍是 /_____tmd_____/punish，接口随后仍返回 411 manual
    # 且 Cookie 无新增 —— 属于假通过。真正通过后主页面会自动跳回业务页。
    try:
        url = (page.url or "").lower()
    except Exception:
        return False
    if any(m in url for m in _PUNISH_URL_MARKERS):
        return False
    return True


def _dump_debug(page, frame, attempt: int):
    """连续失败时落盘截图与验证 frame 的 HTML，供离线定位问题。

    只保留最近 10 组，避免磁盘堆积。任何异常都静默忽略，绝不影响验证主流程。
    """
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        stamp = time.strftime("%H%M%S")
        shot = os.path.join(DEBUG_DIR, f"slider_{stamp}_{attempt}.png")
        page.screenshot(path=shot)
        if frame is not None:
            html = frame.content()
            with open(os.path.join(DEBUG_DIR, f"slider_{stamp}_{attempt}.html"),
                      "w", encoding="utf-8") as f:
                f.write(html)
        files = sorted(
            (os.path.join(DEBUG_DIR, n) for n in os.listdir(DEBUG_DIR)),
            key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0,
        )
        for old in files[:-20]:
            try:
                os.remove(old)
            except Exception:
                pass
    except Exception:
        pass


def try_solve(page, attempt: int = 1):
    """尝试通过当前滑块验证一次。

    返回 (status, message)，status 取值：
    - "none"   ：当前页面没有可拖动的滑块
    - "solved" ：本次拖动后滑块消失 / 出现成功文案
    - "failed" ：滑块仍在，判定本次未通过
    - "error"  ：拖动过程异常，建议重试
    """
    frame, hb, tb = find_slider(page, stable=True, hit_test=True)
    if frame is None:
        return "none", "未检测到滑块"

    try:
        # 无痕/多窗口场景下页面可能不在前台，鼠标事件会被吞掉；先置前
        page.bring_to_front()
    except Exception:
        pass

    handle_right0 = hb["x"] + hb["width"]
    drag_info = ""
    try:
        handle_right = hb["x"] + hb["width"]
        if tb:
            # 目标：把手右边缘精确对齐轨道右边缘（不要过冲，超出轨道会被钳制，
            # 且 nc 服务端按最终偏移校验，过冲反而更容易被判失败）
            distance = (tb["x"] + tb["width"]) - handle_right
        else:
            distance = 260.0
        distance = max(20.0, distance)
        if tb:
            drag_info = (f"轨道 {tb['width']:.0f}px/把手 {hb['width']:.0f}px/"
                         f"拖动 {distance:.0f}px/起点 x={hb['x']:.0f}")
        else:
            drag_info = (f"未识别轨道/把手 {hb['width']:.0f}px/"
                         f"拖动 {distance:.0f}px/起点 x={hb['x']:.0f}")
        # 重试次数越多，拖动越慢（逐步放慢到约 2.6 倍；太快/太慢都不像真人）
        slowdown = 1.0 + min(max(attempt - 1, 0), 6) * 0.22
        hit = _drag(page, frame, hb, distance, slowdown)
        if not hit:
            # 鼠标事件没有作用在把手上（被引导层/遮罩挡住，或拿到的是隐藏的
            # 残留滑块）。此时绝不能继续等待/提交，先复位再交给调用方重试。
            try:
                reset_slider(page, frame, handle_right0)
            except Exception:
                pass
            return "error", "未命中滑块把手（被页面遮罩/引导层遮挡）"
    except TaskStoppedException:
        raise
    except Exception as e:
        return "error", f"拖动异常: {e}"

    # 拖动后立刻回读把手位置，确认鼠标事件真的作用在把手上。
    # 若位移远小于预期，说明坐标/事件没落到滑块上（而不是轨迹被判异常）。
    moved_info = ""
    try:
        _, hb_after, _ = find_slider(page, stable=False)
        if hb_after is not None:
            moved = hb_after["x"] - hb["x"]
            moved_info = f"/实际位移 {moved:.0f}px"
    except Exception:
        pass
    drag_info = (drag_info or "未取到轨道") + moved_info

    # 等待结果：必须以「风控 iframe 稳定消失 / 滑块组件出现成功文案」为准，
    # 且需连续多次成立，避免把拖动瞬间的 iframe 刷新误判成通过。
    #
    # 关于失败提示：真机上「验证失败，点击框体重试(error:xxx)」有时会在拖动
    # 结束的瞬间先渲染出来，服务端随后异步放行（2026-12-10 实测：第 1 次判失败
    # 后 reload 即通过）。因此这里不因一次失败文案就立即判定，而是给 2.5 秒
    # 宽限期，期间若验证确实通过则按通过处理；宽限期结束仍失败才算真失败。
    deadline = time.time() + 14.0
    error_grace = 2.5
    stable = 0
    err_at = 0.0
    saw_error = False
    while time.time() < deadline:
        check_stop()
        if not err_at:
            try:
                txt = frame.locator("body").inner_text(timeout=400) or ""
            except Exception:
                txt = ""
            if txt and any(k in txt for k in ERROR_TEXTS):
                err_at = time.time()
        if _verify_passed(page, frame):
            stable += 1
            if stable >= 2:          # 连续两次（≥1 秒）成立才算真正通过
                return "solved", "验证通过"
        else:
            stable = 0
            if err_at and (time.time() - err_at) >= error_grace:
                saw_error = True
                break
        time.sleep(0.4)

    if not saw_error and _verify_passed(page, frame):
        return "solved", "验证通过"

    # 未通过：先复位（点刷新/点框体，必要时整页重载），否则把手卡在最右端会导致
    # 后续每一轮都只是重复失败。
    # 前若干次失败落盘取证，便于区分「拖不动」与「轨迹被判异常」。
    if attempt <= 6:
        _dump_debug(page, frame, attempt)
    reset_slider(page, frame, handle_right0)
    if saw_error:
        return "failed", f"出现验证失败提示（{drag_info}）"
    return "failed", f"验证页未退出，本次未通过（{drag_info}）"

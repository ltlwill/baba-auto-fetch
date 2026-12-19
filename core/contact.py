"""供应商联系方式采集 —— 基于商家主页（推荐方案）。

设计要点（2026-12-05 用户提出的优化）：
  列表页**只读不操作**，只提取商家名称 + 商家主页链接；
  联系方式改到商家主页上采集，每个商家新开一个窗口独立处理，处理完就关。

  为什么不在列表页点「立即沟通」：
  实测在列表页反复点击会破坏页面状态——IM 对话框 iframe（1014×780，占右半屏）
  不会自动关闭，会遮挡后续按钮；界面上没有关闭按钮，Escape 无效，
  用 JS 删除节点又会导致页面的 JS 状态坏掉（之后点按钮不再弹对话框）。
  而且来回操作容易触发搜索页反复刷新，频繁访问直接吃滑块验证。

流程（实测验证）：
  1. 新开窗口，打开商家主页（supplier_url）
  2. 主页右侧固定悬浮条上找按钮：优先「立即沟通」，没有则用「立即聊天」
  3. 点击 → 主页弹出 IM 对话框 iframe（onetalk.alibaba.com/message/weblite.htm）
  4. 等 iframe 内 .top-entrance-arrow-icon 出现并点击
     → 浏览器打开完整版 IM 窗口（message.alibaba.com/message/messenger.htm）
  5. 新窗口右上角点「个人资料」
     （.icon-wrapper:has(.tool-icon-tip:text-is("个人资料"))）
  6. 右侧出现「会话信息」区域，点其中的 .contact-arrow 展开个人信息面板
  7. 从 .contact-info .contact-item 提取 邮件 / 公司电话

实测 DOM 结构：
  <div class="contact-info">
    <div class="contact-header">联系方式</div>
    <div class="contact-content">
      <div class="contact-item contact-item-email">
        <span class="contact-item-label">邮件:</span>
        <span class="contact-item-value">xxx@xxx.com</span>
      </div>
      <div class="contact-item">
        <span class="contact-item-label">公司电话:</span>
        <span class="contact-item-value">15989462780</span>
      </div>
      <div class="contact-item">
        <span class="contact-item-label">手机:</span>
        <span class="contact-item-value">隐藏</span>   ← 不采集
      </div>
    </div>
  </div>

只采「邮件」和「公司电话」：商家没填就留空，不做「请求查看」。
实测手机号默认「隐藏」，点请求查看只提示「已发送请求，请耐心等待」，
需供应商同意才能看到，不是即时返回，所以不采集。

风控处理：
  出现滑块验证时**不破解、不硬刚**。有人值守就暂停等人处理；
  无人值守则等待后复查，仍不通过就跳过这个商家（返回状态里带「风控验证」），
  由调用方计数并决定是否熔断。窗口一律优雅关闭，不强杀进程。
"""
from __future__ import annotations

import time
from typing import Any

from loguru import logger
from playwright.sync_api import Page

from core.actions import auto_login, click_login_entry, human_delay
from core.anti_detect import detect_captcha, handle_captcha
from core.browser import check_login, close_page_safely

# 商家主页上的联系按钮（按优先级）
# 「立即聊天」实测固定在页面右侧中间（position:fixed），不随页面滚动
# 2026-12-05 14:45 用户补充：主页还有第三种「Chat Now!」，且它常常不是 <button> 标签
#   （实测是 div.action-item / .searchx-product-e-chat-now），所以选择器要覆盖多种标签
CONTACT_BTN_SELECTORS = [
    "button:has-text('立即沟通')",
    "a:has-text('立即沟通')",
    "[class*='contact'] button:has-text('立即沟通')",
    "button:has-text('立即聊天')",
    "a:has-text('立即聊天')",
    # 第三种：Chat Now!（英文主页 / 部分商家）
    ".searchx-product-e-chat-now",
    "[class*='chat-now']",
    "button:has-text('Chat Now')",
    "a:has-text('Chat Now')",
    "div.action-item:has-text('Chat Now')",
    ".im-alitalk-container button",
    "button:has-text('Contact Supplier')",
    "a:has-text('Contact Supplier')",
]

# iframe 内的右上角箭头（打开完整版 IM 窗口）
TOP_ARROW_SELECTOR = ".top-entrance-arrow-icon"

# 「个人资料」按钮的候选选择器（按精确度排序）
# 2026-12-05 16:33 用户反馈：点完联系按钮后，聊天面板里**经常已经出现「个人资料」**
#   （页面还在转圈加载，但元素已可点击），旧流程却因为「没找到右上角箭头」而整轮重来。
#   所以：① 选择器放宽（加载中/新旧面板/中英文都覆盖）② 流程改为**先到处找个人资料**，
#   找到就直接点，不再强制先开完整版 IM 窗口。
PROFILE_BTN_SELECTORS = [
    '.icon-wrapper:has(.tool-icon-tip:text-is("个人资料"))',
    '.icon-wrapper:has(.tool-icon-tip:has-text("个人资料"))',
    '[class*="icon-wrapper"]:has-text("个人资料")',
    '[title*="个人资料"]',
    '[aria-label*="个人资料"]',
    '.icon-wrapper:has(.tool-icon-tip:text-is("Profile"))',
    '.icon-wrapper:has(.tool-icon-tip:has-text("Profile"))',
    '[title*="Profile"]',
]

# 兼容旧引用
PROFILE_BTN_SELECTOR = PROFILE_BTN_SELECTORS[0]

# 会话信息区域的箭头（展开个人信息面板）
CONTACT_ARROW_SELECTORS = [
    ".contact-arrow",
    "[class*='contact-arrow']",
]

CONTACT_ARROW_SELECTOR = CONTACT_ARROW_SELECTORS[0]

# 联系方式面板容器
CONTACT_INFO_SELECTORS = [".contact-info", "[class*='contact-info']"]

# 字段名映射（阿里界面文案 → 输出字段）
# 只采邮件和公司电话；手机/传真/地址不采（手机默认「隐藏」，需对方同意）
LABEL_MAP = {
    "邮件": "contact_email",
    "公司电话": "contact_phone",
}

# 这些值视为「商家没填」，留空而不是原样写入
EMPTY_VALUES = {"隐藏", "未填写", "暂无", "-", "--", "—", "N/A", "n/a", "无"}

# 状态里出现这些字样说明撞上了风控，调用方要单独计数
CAPTCHA_STATUS_KEYWORD = "风控验证"


def _clean_value(value: str) -> str:
    """把「隐藏 / 未填写」这类占位值清成空字符串。"""
    v = (value or "").strip()
    return "" if v in EMPTY_VALUES else v


def _iter_targets(context, shop_page):
    """所有可能承载聊天 UI 的上下文：商家主页各 frame + 其它已打开页面（含各自 frame）。"""
    targets = []
    try:
        if shop_page is not None and not shop_page.is_closed():
            targets.append(shop_page)
            for frame in shop_page.frames:
                if frame is not shop_page.main_frame:
                    targets.append(frame)
    except Exception:  # noqa: BLE001
        pass
    for page in list(context.pages):
        try:
            if page.is_closed() or page is shop_page:
                continue
            targets.append(page)
            for frame in page.frames:
                if frame is not page.main_frame:
                    targets.append(frame)
        except Exception:  # noqa: BLE001
            continue
    return targets


def _find_any(context, shop_page, selectors, seconds: float = 20.0, interval: float = 2.0, prefer=None):
    """在所有页面/frame 里找任一选择器，返回 (target, locator, selector)；找不到返回 (None, None, "")。

    只要求元素**存在于 DOM**（不要求可见）——页面还在加载时元素已可点击。
    prefer：优先搜索的上下文（例如刚打开的完整版 IM 窗口）。
    """
    passes = max(1, int(seconds / interval)) if seconds > 0 else 1
    for _ in range(passes):
        targets = _iter_targets(context, shop_page)
        if prefer is not None:
            targets = [prefer] + [t for t in targets if t is not prefer]
        for target in targets:
            for selector in selectors:
                try:
                    loc = target.locator(selector).first
                    if loc.count() > 0:
                        return target, loc, selector
                except Exception:  # noqa: BLE001
                    continue
        if seconds <= 0:
            break
        time.sleep(interval)
    return None, None, ""


def _wait_chat_ready(context, shop_page, seconds: float = 24.0, interval: float = 2.5):
    """点完联系按钮后轮询，判断聊天 UI 到哪一步了。

    返回：
      ("profile", target, locator, selector)  —— 「个人资料」已经出现（直接点，不用开完整版窗口）
      ("arrow", frame, None, "")              —— iframe 里有右上角箭头（可开完整版 IM 窗口）
      None                                    —— 两者都没有
    """
    deadline = time.time() + seconds
    while time.time() < deadline:
        target, loc, sel = _find_any(context, shop_page, PROFILE_BTN_SELECTORS, seconds=0)
        if target is not None:
            return ("profile", target, loc, sel)
        try:
            for frame in shop_page.frames:
                try:
                    if frame.locator(TOP_ARROW_SELECTOR).count() > 0:
                        return ("arrow", frame, None, "")
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        time.sleep(interval)
    return None


def _click_contact_button(page: Page) -> str:
    """点击商家主页上的联系按钮，返回命中的选择器（未找到返回空串）。"""
    for selector in CONTACT_BTN_SELECTORS:
        try:
            loc = page.locator(selector)
            if loc.count() == 0:
                continue
            btn = loc.first
            if not btn.is_visible(timeout=3000):
                continue
            btn.scroll_into_view_if_needed(timeout=5000)
            time.sleep(0.6)
            btn.click(timeout=15000)
            logger.info(f"已点击主页联系按钮（{selector}）")
            return selector
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"点击 {selector} 失败: {str(exc)[:80]}")
            continue
    logger.warning("主页未找到「立即沟通 / 立即聊天」按钮")
    return ""


def _wait_visible(page: Page, selector: str, seconds: float = 20.0, interval: float = 2.0):
    """轮询等待某个元素出现且可见，返回 Locator 或 None（仅用于兜底场景）。"""
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            loc = page.locator(selector).first
            if loc.count() > 0 and loc.is_visible(timeout=1500):
                return loc
        except Exception:  # noqa: BLE001
            pass
        time.sleep(interval)
    return None


def _robust_click(loc, tries: int = 3) -> bool:
    """尽量把元素点掉：普通点击 → 强制点击 → JS 触发 click。

    页面加载中时元素可能「不可见」但可点，所以不能只依赖普通 click。
    """
    for attempt in range(tries):
        try:
            loc.click(timeout=8000)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"普通点击失败（第 {attempt + 1} 次）: {str(exc)[:70]}")
        try:
            loc.click(timeout=8000, force=True)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"强制点击失败（第 {attempt + 1} 次）: {str(exc)[:70]}")
        try:
            loc.evaluate("el => el.click()")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"JS 点击失败（第 {attempt + 1} 次）: {str(exc)[:70]}")
        time.sleep(2)
    return False


def _open_profile_panel(context, shop_page, prefer=None, found=None):
    """点「个人资料」→ 点会话信息箭头 → 等联系方式面板。

    **关键（2026-12-05 16:33 用户反馈）**：点完联系按钮后「个人资料」常常已经出现
    （页面还在转圈加载，但元素已可点击）。所以这里**在所有页面/frame 里找**，
    找到就直接点，绝不因为「没找到右上角箭头 / 没开完整版窗口」而整轮重来。

    found: (target, locator, selector) —— 外部已定位到的「个人资料」按钮，第一轮直接用。
    prefer: 优先搜索的上下文（例如刚打开的完整版 IM 窗口）。
    返回：承载联系方式面板的 target（Page 或 Frame）；失败返回 None。
    """
    for attempt in range(1, 4):  # 原地最多点 3 次「个人资料」
        if attempt == 1 and found is not None:
            target, btn, sel = found
        else:
            target, btn, sel = _find_any(
                context,
                shop_page,
                PROFILE_BTN_SELECTORS,
                seconds=40.0 if attempt == 1 else 15.0,
                prefer=prefer,
            )

        if target is None or btn is None:
            logger.warning(f"第 {attempt} 次：所有页面/框架里都没有「个人资料」元素")
            return None  # 真的没有 → 外层才回到上一步重新点联系按钮

        if not _robust_click(btn):
            logger.warning(f"第 {attempt} 次：「个人资料」点击失败，原地重试")
            found = None
            continue
        logger.info(f"已点击「个人资料」（第 {attempt} 次）")
        human_delay(3.0, 4.5)

        t2, arrow, _ = _find_any(
            context, shop_page, CONTACT_ARROW_SELECTORS, seconds=30.0, prefer=target
        )
        if arrow is None:
            logger.warning("30 秒内没出现会话信息箭头，原地再点一次「个人资料」")
            found = None
            continue
        if not _robust_click(arrow, tries=2):
            logger.warning("会话信息箭头点击失败，原地再点一次「个人资料」")
            found = None
            continue
        logger.info("已点击会话信息箭头")
        human_delay(3.5, 5.0)

        # 面板内容异步渲染，等 .contact-info 出现（可能在别的 frame/页面里）
        t3, info, _ = _find_any(
            context, shop_page, CONTACT_INFO_SELECTORS, seconds=15.0, prefer=t2
        )
        if info is not None:
            return t3
        logger.warning("点了会话箭头但联系方式面板没出现，原地再试一次")
        found = None

    return None


def _extract_contact_fields(target) -> dict[str, str]:
    """从联系方式面板提取「邮件」和「公司电话」，没有就留空。

    target 可以是 Page 或 Frame（面板可能开在聊天面板 iframe 里）。
    """
    result: dict[str, str] = {"contact_email": "", "contact_phone": ""}

    items: list[dict[str, str]] = []
    for _ in range(3):  # 面板内容可能还在渲染，读不到就稍等再读
        try:
            items = target.evaluate(
                """() => {
                    const out = [];
                    document.querySelectorAll('.contact-info .contact-item').forEach(el => {
                        const l = el.querySelector('.contact-item-label');
                        const v = el.querySelector('.contact-item-value');
                        out.push({
                            label: l ? l.innerText.trim() : '',
                            value: v ? v.innerText.trim() : ''
                        });
                    });
                    return out;
                }"""
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"读取联系方式面板失败: {str(exc)[:80]}")
            items = []
        if items:
            break
        time.sleep(2)

    if not items:
        logger.warning("联系方式面板里没读到任何条目")

    for item in items:
        label = item.get("label", "").rstrip(":：").strip()
        field = LABEL_MAP.get(label)
        if field:
            result[field] = _clean_value(item.get("value", ""))
    return result


def fetch_contact_by_supplier(
    context,
    supplier_url: str,
    supplier_name: str,
    log_dir: str,
    *,
    unattended: bool = False,
    captcha_wait: tuple[float, float] = (60.0, 120.0),
    captcha_retry: int = 3,
    login_wait: int = 300,
) -> dict[str, Any]:
    """打开商家主页，采集联系方式（邮件 + 公司电话）。

    全程在新开的窗口里操作，不触碰列表页——这是本方案的核心，
    避免列表页状态被破坏和搜索页被反复刷新。

    返回 dict：contact_email / contact_phone / contact_status
    """
    from core.log import dump_failure

    result: dict[str, Any] = {
        "contact_email": "",
        "contact_phone": "",
        "contact_status": "",
    }

    def _captcha_ok(page: Page, tag: str) -> bool:
        """验证码处理：有人值守等人工，无人值守等待复查，都不通就跳过。"""
        if not detect_captcha(page):
            return True
        ok = handle_captcha(
            page,
            log_dir,
            tag=tag,
            unattended=unattended,
            wait_min=captcha_wait[0],
            wait_max=captcha_wait[1],
            max_retry=captcha_retry,
        )
        if not ok:
            result["contact_status"] = f"主页{CAPTCHA_STATUS_KEYWORD}"
        return ok

    # 记录开始前已有的窗口，结束时只关本次新开的。
    # 浏览器可能已经崩了（2026-12-05 20:56 实测），这里访问 context.pages 会直接抛异常，
    # 必须兜住并把状态写成「浏览器已关闭」，外层才能识别并重启浏览器续采。
    try:
        pages_before = list(context.pages)
    except Exception as exc:  # noqa: BLE001
        result["contact_status"] = f"异常: {str(exc)[:160]}"
        logger.error(f"读取标签页列表失败（浏览器可能已关闭）: {str(exc)[:100]}")
        return result
    before_ids = {id(p) for p in pages_before}
    before_im_keys = set()
    for p in pages_before:
        try:
            if "messenger.htm" in p.url:
                before_im_keys.add(p.url.split("activeAccountId=")[-1][:40])
        except Exception:  # noqa: BLE001
            continue

    shop_page: Page | None = None
    im_window: Page | None = None

    try:
        # ---- 第 1 步：新开窗口打开商家主页 ----
        shop_page = context.new_page()
        shop_page.goto(supplier_url, wait_until="domcontentloaded", timeout=60000)
        human_delay(6.0, 9.0)
        logger.info(f"商家主页已打开: {supplier_name[:28]} | {supplier_url[:70]}")

        if not _captcha_ok(shop_page, "shop_captcha"):
            return result

        # ---- 登录态：主页掉登录就自动登录（点入口 → 表单已自动填充 → 点「登录」）----
        if not check_login(shop_page):
            logger.warning("商家主页显示未登录 —— 自动登录")
            if not auto_login(
                shop_page,
                context,
                log_dir=log_dir,
                unattended=unattended,
                captcha_wait=captcha_wait,
                captcha_retry=captcha_retry,
            ):
                result["contact_status"] = "未登录"
                dump_failure(shop_page, log_dir, tag="shop_logged_out")
                return result
            logger.success("已登录，重新回到商家主页")
            try:
                shop_page.goto(supplier_url, wait_until="domcontentloaded", timeout=60000)
                human_delay(5.0, 8.0)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"重新打开主页失败: {str(exc)[:80]}")
            if not _captcha_ok(shop_page, "shop_captcha_after_login"):
                return result

        # ---- 第 2~6 步：点联系按钮 → 找「个人资料」→ 会话箭头 → 联系方式面板 ----
        # 「个人资料」只要出现（哪怕页面还在转圈加载）就直接点，不强制先开完整版 IM 窗口。
        # 只有**所有页面/框架里都找不到「个人资料」**、或面板始终展不开，才回到上一步
        # 重新点联系按钮（重新建立会话）重试最多 2 次；仍不行就当失败跳过，**不阻塞**后续商家。
        MAX_RETRIES = 2
        clicked_once = False
        frame_seen_once = False
        profile_seen_once = False
        profile_ok = False
        panel_target = None

        for round_no in range(MAX_RETRIES + 1):
            if round_no > 0:
                logger.warning(
                    f"聊天面板/个人资料未就绪 —— 回到上一步，重新点击联系按钮（{round_no}/{MAX_RETRIES}）"
                )
                # 清掉上一轮残留的 IM 窗口，避免下一轮误认成新窗口
                for stale in list(context.pages):
                    try:
                        if id(stale) in before_ids or stale.is_closed():
                            continue
                        if "messenger.htm" in stale.url:
                            before_im_keys.add(stale.url.split("activeAccountId=")[-1][:40])
                            close_page_safely(stale)
                    except Exception:  # noqa: BLE001
                        continue
                im_window = None

                # 用全新标签页重开商家主页（比 reload 干净：不会带着上一轮的坏聊天组件状态）
                try:
                    close_page_safely(shop_page)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"关闭旧主页失败: {str(exc)[:80]}")
                shop_page = context.new_page()
                try:
                    shop_page.goto(supplier_url, wait_until="domcontentloaded", timeout=60000)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"重开商家主页失败: {str(exc)[:100]}")
                    continue
                human_delay(6.0, 9.0)
                if not _captcha_ok(shop_page, f"shop_captcha_retry{round_no}"):
                    return result
                if not check_login(shop_page):
                    logger.warning("重开的主页显示未登录 —— 自动登录")
                    if not auto_login(
                        shop_page,
                        context,
                        log_dir=log_dir,
                        unattended=unattended,
                        captcha_wait=captcha_wait,
                        captcha_retry=captcha_retry,
                    ):
                        result["contact_status"] = "未登录"
                        dump_failure(shop_page, log_dir, tag="shop_logged_out")
                        return result
                    try:
                        shop_page.goto(supplier_url, wait_until="domcontentloaded", timeout=60000)
                        human_delay(5.0, 8.0)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(f"登录后回商家主页失败: {str(exc)[:80]}")

            # 主页按钮有时渲染慢，找不到就等几秒再试一次
            if not _click_contact_button(shop_page):
                human_delay(3.0, 5.0)
                if not _click_contact_button(shop_page):
                    logger.warning("主页未找到联系按钮（立即沟通 / 立即聊天 / Chat Now!）")
                    continue
            clicked_once = True

            # ---- 第 3 步：判断聊天 UI 到哪一步了 ----
            # 「个人资料」可能已经直接出现在聊天面板里（页面还在转圈，但元素已可点），
            # 这时**直接点它**，不再去点右上角箭头开完整版窗口（2026-12-05 16:33 用户反馈）。
            ready = _wait_chat_ready(context, shop_page, seconds=24.0)
            if ready is None:
                logger.warning("聊天面板未加载出来（既没有「个人资料」也没有右上角箭头）")
                continue

            im_frame = None
            if ready[0] == "profile":
                profile_seen_once = True
                logger.info("聊天面板里已出现「个人资料」，直接点击（无需开完整版窗口）")
                panel_target = _open_profile_panel(
                    context, shop_page, found=(ready[1], ready[2], ready[3])
                )
                if panel_target is not None:
                    profile_ok = True
                    break
                # 兜底：面板里展不开，就改走「右上角箭头 → 完整版窗口」，不直接整轮重来
                logger.warning("「个人资料」点了但面板展不开 —— 改为点右上角箭头开完整版窗口")
                deadline = time.time() + 8
                while time.time() < deadline and im_frame is None:
                    try:
                        for frame in shop_page.frames:
                            try:
                                if frame.locator(TOP_ARROW_SELECTOR).count() > 0:
                                    im_frame = frame
                                    break
                            except Exception:  # noqa: BLE001
                                continue
                    except Exception:  # noqa: BLE001
                        pass
                    if im_frame is None:
                        time.sleep(2)
            else:
                im_frame = ready[1]

            if im_frame is not None:
                frame_seen_once = True

                # ---- 第 4 步：点右上角箭头，开完整版 IM 窗口 ----
                # 实测第 1 次点箭头几乎都要等满 25 秒才开，第 2 次点很快就开，
                # 所以首次只等 10 秒，没开立刻重点一次（2026-12-05 用户认可的可优化点）。
                for attempt in range(2):
                    try:
                        im_frame.locator(TOP_ARROW_SELECTOR).first.click(timeout=10000)
                        logger.info(f"已点击右上角箭头（第 {attempt + 1} 次）")
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"点击右上角箭头失败: {str(exc)[:80]}")
                        time.sleep(2)
                        continue

                    wait_seconds = 10 if attempt == 0 else 20
                    deadline = time.time() + wait_seconds
                    while time.time() < deadline:
                        time.sleep(1.5)
                        for candidate in context.pages:
                            try:
                                if "messenger.htm" not in candidate.url:
                                    continue
                                key = candidate.url.split("activeAccountId=")[-1][:40]
                                if key not in before_im_keys:
                                    im_window = candidate
                                    break
                            except Exception:  # noqa: BLE001
                                continue
                        if im_window is not None:
                            break

                    if im_window is not None:
                        break
                    logger.warning(f"完整版 IM 窗口 {wait_seconds} 秒内未打开，重试点击箭头")

                if im_window is not None:
                    # 2026-12-19：不主动 bring_to_front —— 采集期浏览器在屏幕外启动，
                    # 置顶会把 IM 窗口拉回屏幕抢焦点。有人值守时窗口本就可见，无需置顶。
                    human_delay(3.0, 5.0)
                    logger.info(f"IM 窗口已就绪: {im_window.url[:70]}")

                    if detect_captcha(im_window):
                        if not _captcha_ok(im_window, "im_captcha"):
                            result["contact_status"] = f"IM 窗口{CAPTCHA_STATUS_KEYWORD}"
                            return result
                else:
                    logger.warning("完整版 IM 窗口未打开，再全局找一次「个人资料」")
            else:
                logger.warning("没找到右上角箭头，再全局找一次「个人资料」")

            # ---- 第 5-6 步：个人资料 → 会话信息箭头 ----
            # 在所有页面/frame 里找「个人资料」（优先刚开的完整版窗口），
            # 元素只要存在就点，页面加载中也照样能点成功。
            panel_target = _open_profile_panel(context, shop_page, prefer=im_window)
            if panel_target is not None:
                profile_seen_once = True
                profile_ok = True
                break
            logger.warning("「个人资料」始终没出现或面板始终展不开 —— 回到上一步重新点联系按钮")

        if not profile_ok:
            if not clicked_once:
                result["contact_status"] = "主页无联系按钮"
                dump_failure(shop_page, log_dir, tag="shop_nobtn")
            elif not frame_seen_once and not profile_seen_once:
                result["contact_status"] = "IM 对话框未加载"
                dump_failure(shop_page, log_dir, tag="shop_noframe")
            elif im_window is None and not profile_seen_once:
                result["contact_status"] = "IM 窗口未打开"
                dump_failure(shop_page, log_dir, tag="shop_nowindow")
            else:
                result["contact_status"] = "资料面板未展开"
                dump_failure(im_window or shop_page, log_dir, tag="shop_nopanel")
            logger.warning(f"  跳过该商家（{result['contact_status']}），继续下一个")
            return result

        # ---- 第 7 步：提取 ----
        fields = _extract_contact_fields(panel_target)
        result.update(fields)

        if not any(fields.values()):
            result["contact_status"] = "无联系方式"
            logger.info("  面板已展开，但商家未填邮件和公司电话")
            return result

        result["contact_status"] = "成功"
        return result

    except Exception as exc:  # noqa: BLE001
        logger.error(f"采集联系方式异常: {exc}")
        # 截断放宽到 160 字符：外层靠这段文本判断「浏览器是否已关闭」，
        # 截太短会把关键字（Target page, context or browser has been closed）切掉
        result["contact_status"] = f"异常: {str(exc)[:160]}"
        if shop_page is not None:
            try:
                dump_failure(shop_page, log_dir, tag="shop_error")
            except Exception:  # noqa: BLE001
                pass
        return result
    finally:
        # 只关本次新开的窗口，列表页保持原样；统一走优雅关闭。
        # 浏览器/上下文可能已经崩了（2026-12-05 20:56 实测），这里必须整体兜住，
        # 否则 finally 里的异常会盖掉上面已经拿到的结果。
        try:
            for p in list(context.pages):
                if id(p) in before_ids:
                    continue
                close_page_safely(p)
            if len(context.pages) != len(pages_before):
                logger.debug(f"窗口已清理：{len(pages_before)} → {len(context.pages)}")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"清理窗口时忽略异常（浏览器可能已关闭）: {str(exc)[:100]}")

"""页面操作：拟人化的搜索、滚动、翻页、限速。

**核心原则（2026-12-05 用户强调）**：
  全程只通过「点击 / 输入页面元素」操作，和真人一样。
  不自己构造搜索 URL 跳转、不改 URL 参数翻页、不直接请求接口——
  这些「模拟 HTTP 请求」的行为最容易触发阿里风控（滑块验证）。

  数据仍然从页面自己发出的接口响应里读取（被动监听，不主动发请求），
  这只是「读」页面已经加载的内容，不产生额外请求。
"""
from __future__ import annotations

import random
import time
from urllib.parse import quote

from loguru import logger
from playwright.sync_api import Page

# 阿里首页搜索框的候选选择器（页面改版时依次尝试）
# 2026-12-05 14:08 实测：搜索框是 **textarea**（不是 input！）
#   <textarea class="header-tab-shade-input-item header-tab-input-text header-tab-input-textarea"
#             aria-label="Search Alibaba" rows="1">
# 之前一直用 input[...] 所以永远匹配不到 —— 这是搜索框「不可用」的真实原因。
SEARCH_BOX_SELECTORS = [
    "textarea.header-tab-input-text",
    "textarea[aria-label='Search Alibaba']",
    ".home-search-input-wrapper textarea",
    "input.header-tab-input-text",
    "input[name='SearchText']",
    "input[placeholder*='Search']",
    "input[placeholder*='search']",
]

# 首页搜索提交按钮（实测：右侧 <button aria-label="搜索" class="header-tab-input-button ...">）
SEARCH_BTN_SELECTORS = [
    "button[aria-label='搜索']",
    ".fullscreen-tab-action-full-screen-right button",
    "button.header-tab-input-button",
    "button:has-text('搜索')",
    "button[aria-label='Search']",
]

# 页面上的「登录 / Sign in」入口（未登录时点击它，走正常登录流程）
# 实测（2026-12-05 14:15）：未登录时页头有可见的 passport 登录链接，
# 以及 .tnh-ma 里显示「登录」的可点击区域。
# 实测（2026-12-12 16:55）：首页页头改版，登录入口变成
#   <div class="tnh-sign-in" data-tnh-auto-clk="sign_in">…<span>登录</span></div>
# 旧选择器（.tnh-ma / passport 链接）在新版页头里全部 count=0，必须把 .tnh-sign-in 放在最前。
# 点它之后会同标签页跳到 login.alibaba.com/newlogin/icbuLogin.htm，
# 表单结构（input[name=account] / input[name=password] / button.sif_form-submit）没变。
LOGIN_ENTRY_SELECTORS = [
    ".tnh-sign-in",
    "[data-tnh-auto-clk='sign_in']",
    "a[href*='passport.alibaba.com']",
    "a[href*='icbu_login']",
    ".tnh-ma [data-tnh-auto-clk='ma']",
    ".tnh-ma",
    "a:has-text('登录')",
    "button:has-text('登录')",
    "a:has-text('Sign in')",
    "button:has-text('Sign in')",
    "a[href*='login.alibaba.com']",
    "a[href*='signin']",
]

HOME_URL = "https://www.alibaba.com/"


def human_delay(low: float, high: float) -> None:
    """随机停顿，模拟人的反应时间。"""
    seconds = random.uniform(low, high)
    time.sleep(seconds)


def scroll_to_bottom(
    page: Page, times: int = 6, pause_min: float = 0.8, pause_max: float = 2.0
) -> None:
    """分步滚动到底部，触发懒加载内容。

    滚动步长随机变化，偶尔回滚一点，轨迹更接近真人。
    """
    for i in range(times):
        # 偶尔小幅回滚，模拟人往回看
        if random.random() < 0.15:
            page.mouse.wheel(0, -random.randint(120, 300))
            human_delay(0.4, 0.9)
        page.mouse.wheel(0, random.randint(500, 1300))
        human_delay(pause_min, pause_max)
        logger.debug(f"滚动 {i + 1}/{times}")


# ---------------- 搜索：只走首页搜索框 ----------------


def do_search(
    page: Page,
    keyword: str,
    delay_min: float,
    delay_max: float,
    max_attempts: int = 3,
) -> bool:
    """在首页搜索框里逐字输入关键词并回车。

    **不再做 URL 直跳**：自己拼搜索 URL 相当于绕过页面发请求，
    实测既容易触发风控，也可能拿到降级/空结果。
    搜索框渲染不出来就刷新首页重试，多次失败直接报错停下，
    宁可失败也不做可疑操作。

    返回 True 表示已进入搜索结果页。
    """
    for attempt in range(1, max_attempts + 1):
        logger.info(f"准备搜索: {keyword}（第 {attempt}/{max_attempts} 次，走首页搜索框）")
        if _search_via_box(page, keyword, delay_min, delay_max):
            logger.success("已通过搜索框完成搜索")
            return True
        logger.warning("搜索框未就绪或未跳转结果页，刷新首页后重试")
        human_delay(2.0, 4.0)

    logger.error("首页搜索框多次不可用；为避免触发风控，不做 URL 直跳，本次终止")
    return False


def _search_via_box(page: Page, keyword: str, delay_min: float, delay_max: float) -> bool:
    """在首页搜索框逐字输入 + 回车/点搜索按钮，并确认真的进了搜索结果页。"""
    try:
        if "alibaba.com" not in page.url or "search" in page.url:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"打开首页失败: {str(exc)[:80]}")
        return False
    human_delay(delay_min, delay_max)

    # 搜索框懒渲染，轮询等待（最多 30 秒）
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if page.locator(SEARCH_BOX_SELECTORS[0]).count() > 0:
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)

    for selector in SEARCH_BOX_SELECTORS:
        try:
            box = page.locator(selector).first
            if box.count() == 0:
                continue
            if not box.is_visible(timeout=3000):
                continue

            logger.info(f"找到搜索框: {selector}")
            box.scroll_into_view_if_needed(timeout=3000)
            human_delay(0.3, 0.8)
            try:
                box.click()
            except Exception:  # noqa: BLE001
                # 上面可能盖着「您在找什么？」的占位层，被挡住就强制点
                logger.debug("搜索框被遮挡，改用强制点击")
                box.click(force=True)
            human_delay(0.4, 1.0)

            # 逐字输入而非一次性 fill，模拟真人打字节奏
            box.fill("")
            for char in keyword:
                box.type(char, delay=random.randint(80, 220))
            human_delay(delay_min, delay_max)

            # 先按回车；textarea 里回车不一定提交，10 秒没反应就点「搜索」按钮
            box.press("Enter")
            logger.info("已逐字输入关键词并回车")
            if _wait_search_page(page, 10):
                return True

            if _click_search_button(page):
                logger.info("回车未生效，已点击「搜索」按钮")
                if _wait_search_page(page, 25):
                    return True

            logger.warning("提交后仍未进入搜索结果页")
            return False
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"选择器 {selector} 不可用: {str(exc)[:80]}")
            continue

    logger.debug("首页搜索框未渲染出来")
    return False


def _wait_search_page(page: Page, seconds: float) -> bool:
    """等待 URL 变成搜索结果页。"""
    deadline = time.time() + seconds
    while time.time() < deadline:
        time.sleep(1)
        try:
            if "search" in page.url.lower():
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _click_search_button(page: Page) -> bool:
    """点击首页的「搜索」提交按钮。"""
    for selector in SEARCH_BTN_SELECTORS:
        try:
            btn = page.locator(selector).first
            if btn.count() == 0 or not btn.is_visible(timeout=2000):
                continue
            btn.scroll_into_view_if_needed(timeout=3000)
            human_delay(0.4, 0.9)
            btn.click(timeout=10000)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"搜索按钮 {selector} 不可用: {str(exc)[:80]}")
            continue
    return False


def build_search_url(keyword: str, page_num: int = 1) -> str:
    """构造搜索页 URL —— 仅保留给人工排查/手工打开用，脚本流程不再调用。

    历史教训：脚本用这个 URL 直跳会被风控判定为异常流量，
    现在搜索一律走首页搜索框、翻页一律点分页按钮。
    """
    query = quote(" ".join(keyword.strip().split()), safe="")
    url = f"https://www.alibaba.com/trade/search?SearchText={query}"
    if page_num > 1:
        url += f"&page={page_num}"
    return url


# ---------------- 翻页：只点分页按钮 ----------------


def goto_next_page(page: Page, page_num: int, delay_min: float, delay_max: float) -> bool:
    """点击分页按钮翻到指定页。

    实测（2026-12-05）：
      - 新版搜索页分页是 <a><span class="pagination-item">2</span></a>，点击才真正翻页
      - 改 URL 的 page 参数**无效**，接口仍返回第 1 页数据
      - 而且改 URL 属于「模拟请求」，容易触发风控
    所以这里只保留点击，找不到按钮就返回 False，让调用方停下来。
    """
    pagination_selectors = [
        f"a:has(span.pagination-item:text-is('{page_num}'))",
        f"span.pagination-item:text-is('{page_num}')",
        f".seb-pagination a:text-is('{page_num}')",
        f"[class*='pagination'] a:text-is('{page_num}')",
        f"a[class*='page']:text-is('{page_num}')",
    ]
    for selector in pagination_selectors:
        try:
            btn = page.locator(selector).first
            if btn.count() > 0 and btn.is_visible(timeout=1500):
                btn.scroll_into_view_if_needed(timeout=3000)
                human_delay(0.8, 1.8)
                btn.click()
                human_delay(delay_min, delay_max)
                logger.info(f"已点击翻页到第 {page_num} 页（{selector}）")
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"分页选择器 {selector} 不可用: {str(exc)[:80]}")
            continue

    logger.warning(f"未找到第 {page_num} 页的分页按钮（不做 URL 翻页，避免触发风控）")
    return False


# ---------------- 登录：点页面上的登录入口 + 自动提交 ----------------

# 登录表单（实测 2026-12-05 14:20，账号密码已由浏览器自动填充）
#   <div class="sign-in-form-pc">
#     <input name="account"  class="sif_form sif_form-account"  value="xxx@outlook.com">
#     <input name="password" class="sif_form sif_form-password" value="********">
#     <button class="sif_form-submit">登录</button>
LOGIN_ACCOUNT_SELECTORS = [
    "input[name='account']",
    "input.sif_form-account",
    "input[placeholder*='电子邮箱']",
    "input[placeholder*='会员 ID']",
    "input[placeholder*='email' i]",
]
LOGIN_PASSWORD_SELECTORS = [
    "input[name='password']",
    "input.sif_form-password",
    "input[type='password']",
]
LOGIN_SUBMIT_SELECTORS = [
    "button.sif_form-submit",
    ".sign-in-form-pc button[type='submit']",
    "button[type='submit']:has-text('登录')",
    "button:has-text('登录')",
    "button[type='submit']:has-text('Sign in')",
    "input[type='submit'][value*='登录']",
]

# 判定「登录表单已经出现」的标志元素：必须是登录表单**特有**的，
# 不能用宽泛的 button:has-text('登录')。2026-12-12 实测：首页页头改版后，
# 首页上就有含「登录」文字的可见元素，点完入口、页面还在跳转时，
# 宽泛选择器会把首页误判成「登录表单已出现」，后续读账号框全部落空。
LOGIN_FORM_MARKERS = [
    "input[name='account']",
    "input[name='password']",
    "button.sif_form-submit",
    ".sign-in-form-pc",
]


def _first_visible(page: Page, selectors: list[str], timeout: float = 1.5):
    """按候选选择器找第一个可见元素，找不到返回 None。"""
    for selector in selectors:
        try:
            loc = page.locator(selector)
            if loc.count() == 0:
                continue
            for i in range(min(loc.count(), 3)):
                item = loc.nth(i)
                if item.is_visible(timeout=int(timeout * 1000)):
                    return item
        except Exception:  # noqa: BLE001
            continue
    return None


def _find_login_page(context, page: Page, seconds: float = 20.0):
    """在所有标签页里找带登录表单的页面（登录可能开在弹层，也可能开新标签）。

    判定依据是 LOGIN_FORM_MARKERS（账号框 / 密码框 / 提交按钮 / 表单容器），
    而不是宽泛的「含登录文字的按钮」，否则首页页头会被误判。
    """
    deadline = time.time() + seconds
    while time.time() < deadline:
        candidates = [page]
        if context is not None:
            try:
                candidates += [p for p in context.pages if not p.is_closed() and p is not page]
            except Exception:  # noqa: BLE001
                pass
        for pg in candidates:
            try:
                if pg.is_closed():
                    continue
                if _first_visible(pg, LOGIN_FORM_MARKERS, timeout=1.0) is not None:
                    return pg
            except Exception:  # noqa: BLE001
                continue
        time.sleep(1)
    return None


def _input_value(item) -> str:
    """安全读取输入框当前值。"""
    if item is None:
        return ""
    try:
        return (item.input_value(timeout=2000) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _wait_autofill(page: Page, account, password, seconds: float = 25.0) -> bool:
    """等浏览器把账号密码自动填充进表单。

    实测（2026-12-05 14:22）：点完登录入口后表单立刻可见，但自动填充要晚几秒才写入，
    立刻读 input_value 会读到空值。所以这里轮询等待，必要时点一下账号框触发填充
    （点击 = 用户手势，Chrome 的密码管理器有时只在有手势时才填）。
    """
    deadline = time.time() + seconds
    focused = False
    while time.time() < deadline:
        if _input_value(account) and _input_value(password):
            return True
        if not focused and account is not None:
            try:
                account.click(timeout=3000)
                human_delay(0.5, 1.0)
                focused = True
                logger.debug("已点击账号输入框，尝试触发浏览器自动填充")
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"点击账号输入框失败: {str(exc)[:80]}")
                focused = True
        time.sleep(1)
    return False


def click_login_entry(page: Page) -> bool:
    """未登录时点击页面上的「登录 / Sign in」入口。

    只负责把登录表单唤出来；真正的账号提交在 auto_login() 里完成。

    2026-12-12：滚动失败不再算致命 —— 实测旧版页头的 .tnh-ma 元素
    is_visible() 为真但 scroll_into_view_if_needed 一直超时（元素被页头吸顶层挡住），
    于是整个入口被判为「不可用」。现在滚动失败只记 debug，继续尝试点击；
    常规点击再失败就退到 force 点击。
    """
    for selector in LOGIN_ENTRY_SELECTORS:
        try:
            loc = page.locator(selector)
            if loc.count() == 0:
                continue
            entry = loc.first
            if not entry.is_visible(timeout=2000):
                continue
            try:
                entry.scroll_into_view_if_needed(timeout=3000)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"登录入口 {selector} 滚动失败，改为直接点击: {str(exc)[:60]}")
            human_delay(0.5, 1.2)
            try:
                entry.click(timeout=10000)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"登录入口 {selector} 常规点击失败，改用 force: {str(exc)[:60]}")
                entry.click(timeout=5000, force=True)
            logger.info(f"已点击登录入口（{selector}）")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"登录入口 {selector} 不可用: {str(exc)[:80]}")
            continue
    logger.warning("页面上没找到「登录 / Sign in」入口")
    return False


def auto_login(
    page: Page,
    context=None,
    *,
    log_dir: str = "logs",
    unattended: bool = False,
    captcha_wait: tuple[float, float] = (60.0, 120.0),
    captcha_retry: int = 3,
    max_attempts: int = 2,
    verify_seconds: float = 60.0,
) -> bool:
    """自动完成登录：主页 → 点登录入口 → 表单已自动填充 → 只点「登录」按钮。

    实测流程（2026-12-05）：
      1. 打开 https://www.alibaba.com/ 首页
      2. 未登录时点页头账号区，弹出内嵌登录表单（.sign-in-form-pc）
      3. 浏览器已自动填充账号密码（input[name=account] / input[name=password]）
      4. 脚本只需点击 button.sif_form-submit
      5. 登录成功后回到首页，账号区不再显示「登录」

    脚本**不输入任何账号密码**——只点提交按钮，和真人「回车登录」一样。
    遇到滑块验证不破解：交给人工，无人值守则等待复查。
    """
    from core.anti_detect import detect_captcha, handle_captcha
    from core.browser import check_login

    for attempt in range(1, max_attempts + 1):
        logger.info(f"自动登录第 {attempt}/{max_attempts} 次：点击登录入口")
        if not click_login_entry(page):
            logger.warning("没点到登录入口")

        login_page = _find_login_page(context, page, seconds=20.0)
        if login_page is None:
            logger.warning("20 秒内没出现登录表单")
            continue

        if login_page is not page:
            logger.info(f"登录表单在新标签页: {login_page.url[:80]}")

        # 登录入口可能是跳转到独立登录页（login.alibaba.com/newlogin/icbuLogin.htm），
        # 表单出现不代表页面已加载完，先等加载再读值
        try:
            login_page.wait_for_load_state("domcontentloaded", timeout=30000)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"登录页加载等待超时: {str(exc)[:80]}")
        human_delay(1.0, 2.0)

        account = _first_visible(login_page, LOGIN_ACCOUNT_SELECTORS)
        password = _first_visible(login_page, LOGIN_PASSWORD_SELECTORS)
        submit = _first_visible(login_page, LOGIN_SUBMIT_SELECTORS)
        if submit is None:
            logger.warning("登录表单里没找到「登录」提交按钮")
            continue

        # 账号密码由浏览器自动填充（脚本不负责输入），等它填好
        if not _wait_autofill(login_page, account, password, seconds=25.0):
            missing = [
                name
                for name, item in (("账号", account), ("密码", password))
                if not _input_value(item)
            ]
            logger.warning(f"{'、'.join(missing) or '账号密码'}未自动填充，脚本不代填，请手动登录一次（之后会一直记住）")
            return False

        logger.info("账号密码已自动填充，点击「登录」按钮")
        try:
            submit.scroll_into_view_if_needed(timeout=3000)
            human_delay(0.6, 1.4)
            submit.click(timeout=10000)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"点击「登录」按钮失败: {str(exc)[:100]}")
            continue

        # 等待登录结果
        deadline = time.time() + verify_seconds
        while time.time() < deadline:
            time.sleep(3)
            if detect_captcha(login_page):
                logger.warning("登录过程出现滑块验证，需要人工完成")
                if not handle_captcha(
                    login_page,
                    log_dir,
                    tag="login_captcha",
                    unattended=unattended,
                    wait_min=captcha_wait[0],
                    wait_max=captcha_wait[1],
                    max_retry=captcha_retry,
                    allow_reload=False,
                ):
                    logger.error("登录验证未解除")
                    return False
                continue

            for pg in ([page] + ([p for p in context.pages] if context else [])):
                try:
                    if pg.is_closed():
                        continue
                    if check_login(pg):
                        logger.success(f"登录成功（{pg.url[:70]}）")
                        return True
                except Exception:  # noqa: BLE001
                    continue

            # 表单消失说明已提交跳转
            if _first_visible(login_page, LOGIN_SUBMIT_SELECTORS, timeout=1.0) is None:
                logger.debug("登录表单已消失，继续确认登录态")

        logger.warning(f"点击登录后 {verify_seconds:.0f} 秒内未确认登录成功")

    logger.error("自动登录失败，请手动在浏览器里登录一次后重试")
    return False

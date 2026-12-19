"""接管本机 Chrome（专用 profile + CDP），复用已登录状态。

Chrome 136+ 规定：--remote-debugging-port 对默认 profile 目录失效，
必须搭配非默认的 --user-data-dir。所以这里用项目内的 .chrome-profile，
首次需要手动登录一次阿里，登录态会永久保留在该目录。

关于「浏览器未正确关闭」：
  Chrome 每次启动都会读 Default/Preferences 里的 exit_type / exited_cleanly，
  上次进程是被强杀（exit_type=Crashed）就弹这个提示。
  所以本模块做三件事：
    1. 启动前把退出状态改写成「正常退出」
    2. 关闭标签页统一走 close_page_safely（不触发 beforeunload、不强杀）
    3. 退出浏览器只发 CDP Browser.close 正常退出指令，绝不 taskkill
"""
from __future__ import annotations

import json
import subprocess
import time
import urllib.request
from pathlib import Path

from loguru import logger
from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright


def close_page_safely(page: Page | None, wait: float = 0.3) -> None:
    """优雅关闭一个标签页。

    要点：
      - run_before_unload=False：不等页面 beforeunload 弹窗，避免卡住或残留状态
      - page.close() 失败时用 CDP Target.closeTarget 兜底
      - 绝不强杀进程（强杀才是「未正确关闭」提示的来源）
    """
    if page is None:
        return
    try:
        if page.is_closed():
            return
    except Exception:  # noqa: BLE001
        return

    try:
        page.close(run_before_unload=False)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"page.close 失败，改用 CDP 兜底: {str(exc)[:80]}")
        try:
            cdp = page.context.new_cdp_session(page)
            info = cdp.send("Target.getTargetInfo")
            cdp.send("Target.closeTarget", {"targetId": info["targetInfo"]["targetId"]})
        except Exception as exc2:  # noqa: BLE001
            logger.debug(f"CDP 关闭标签页失败: {str(exc2)[:80]}")
    time.sleep(wait)


class BrowserManager:
    def __init__(
        self,
        chrome_path: str,
        user_data_dir: str,
        debug_port: int = 9222,
        minimize_on_connect: bool = True,
    ) -> None:
        self.chrome_path = chrome_path
        self.user_data_dir = user_data_dir
        self.debug_port = debug_port
        self.endpoint = f"http://127.0.0.1:{debug_port}"
        # 采集期间是否把浏览器窗口最小化到后台（避免抢焦点打扰用户）
        self.minimize_on_connect = minimize_on_connect
        self._pw = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None

    # ---------- 进程管理 ----------

    def is_port_alive(self) -> bool:
        """调试端口是否已就绪。"""
        try:
            with urllib.request.urlopen(f"{self.endpoint}/json/version", timeout=2) as resp:
                data = json.loads(resp.read().decode())
                logger.debug(f"已连接 Chrome: {data.get('Browser')}")
                return True
        except Exception:  # noqa: BLE001
            return False

    def patch_clean_exit(self) -> None:
        """把 profile 的退出状态改写成「正常退出」，从根上避免启动时弹恢复提示。

        只能在 Chrome 未运行时调用（运行中改会被 Chrome 覆盖回去）。
        """
        prefs_path = Path(self.user_data_dir) / "Default" / "Preferences"
        if not prefs_path.exists():
            return
        try:
            data = json.loads(prefs_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"读取 Preferences 失败: {exc}")
            return

        profile = data.setdefault("profile", {})
        if profile.get("exit_type") == "Normal" and profile.get("exited_cleanly") is True:
            return
        profile["exit_type"] = "Normal"
        profile["exited_cleanly"] = True
        try:
            prefs_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            logger.debug("已把 profile 退出状态改写为正常退出")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"写入 Preferences 失败: {exc}")

    def launch(self, wait_seconds: int = 20) -> None:
        """用专用 profile 启动 Chrome 并开启调试端口（已启动则跳过）。

        启动参数目标是让浏览器表现接近普通用户，**不是**为了破解风控：
        关掉会暴露自动化身份的默认开关，保持正常浏览器功能。
        """
        if self.is_port_alive():
            logger.info(f"调试端口 {self.debug_port} 已就绪，直接复用现有 Chrome")
            return

        Path(self.user_data_dir).mkdir(parents=True, exist_ok=True)
        self.patch_clean_exit()  # 启动前把上次异常退出的标记清掉
        args = [
            self.chrome_path,
            f"--remote-debugging-port={self.debug_port}",
            f"--user-data-dir={self.user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            # 减少自动化特征
            "--disable-blink-features=AutomationControlled",
            "--disable-features=Translate,MediaRouter,OptimizationHints",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-infobars",
            # 保持正常用户行为
            "--window-size=1920,1080",
        ]
        if self.minimize_on_connect:
            # 2026-12-19 用户要求：采集期间浏览器不要弹出来抢焦点。
            # 关键实测：事后 CDP setWindowBounds(minimized) 不可靠 —— 每 new_page()
            # （联系方式阶段每个商家都开新标签页）窗口会自动变回 normal 弹出来。
            # 从源头用 --window-position 把窗口放到屏幕外才是根治：
            # 实测反复 new_page() 后窗口始终停在 (-32000,-32000)，不再弹出。
            # 注意不能同时用 --start-maximized —— 它会覆盖 position 把窗口拉回屏幕。
            # 页面渲染/DOM/点击/定时器均不受影响（视口尺寸由 --window-size 保证）。
            args.append("--window-position=-32000,-32000")
            logger.info("浏览器将在屏幕外启动（采集期不弹窗、不抢焦点）")
        else:
            args.append("--start-maximized")
        args.append("https://www.alibaba.com/")
        logger.info("正在启动专用 Chrome ...")
        subprocess.Popen(args, close_fds=True)

        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if self.is_port_alive():
                logger.success("Chrome 已就绪")
                return
            time.sleep(1)
        raise RuntimeError(f"Chrome 启动超时，端口 {self.debug_port} 未就绪")

    # ---------- Playwright 接管 ----------

    def connect(self):
        """CDP 接管，返回 (browser, context)。"""
        self.launch()
        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.connect_over_cdp(self.endpoint)
        # 复用 profile 自带的默认 context，登录态和 Cookie 都在里面
        self.context = (
            self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
        )
        self._stealth()
        logger.info(f"已接管 Chrome，当前标签页数: {len(self.context.pages)}")
        # 采集期不弹窗（2026-12-19 二次修复）：
        # launch() 的 --window-position 只在「真正新启动 Chrome」时生效；若 9222 端口
        # 已有 Chrome（如 start_chrome.bat 用 --start-maximized 启动、或上次残留），
        # launch() 会直接复用，屏幕外参数从没机会生效 —— 这正是「打开商家页仍弹窗」的根因。
        # 所以接管后必须主动用 CDP 把窗口移到屏幕外，覆盖「复用已有窗口」这条真实路径。
        if self.minimize_on_connect:
            self.move_windows_offscreen()
        return self.browser, self.context

    def move_windows_offscreen(self) -> None:
        """把接管到的所有浏览器窗口移到屏幕外（协议级），采集期不遮挡桌面、不抢焦点。

        2026-12-19 实测两种 CDP 方案的差别：
          - setWindowBounds(windowState=minimized)：每 new_page() 会被激活弹回 normal —— 失败
          - setWindowBounds(normal + left/top=-32000)：反复 new_page() 窗口始终停在屏幕外 —— 成功
        原因：窗口处于 normal 且坐标在屏幕外时，Chrome 的标签激活机制不会去改它的坐标。
        保留窗口原宽高，避免视口变化影响页面渲染/采集。失败不影响采集，仅记录。
        """
        if self.context is None:
            return
        seen: set[int] = set()
        for page in list(self.context.pages):
            try:
                if page.is_closed():
                    continue
                cdp = self.context.new_cdp_session(page)
                window_id = cdp.send("Browser.getWindowForTarget").get("windowId")
                if not window_id or window_id in seen:
                    continue
                seen.add(window_id)
                bounds = cdp.send("Browser.getWindowBounds", {"windowId": window_id})["bounds"]
                cdp.send(
                    "Browser.setWindowBounds",
                    {
                        "windowId": window_id,
                        "bounds": {
                            "windowState": "normal",
                            "left": -32000,
                            "top": -32000,
                            "width": bounds.get("width", 1920),
                            "height": bounds.get("height", 1080),
                        },
                    },
                )
                logger.info("浏览器窗口已移到屏幕外（采集期不弹窗、不抢焦点）")
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"移动窗口到屏幕外失败（忽略，不影响采集）: {str(exc)[:80]}")

    def _stealth(self) -> None:
        """对已有页面注入脚本，去掉最明显的自动化标志。

        只做基础处理：navigator.webdriver、languages、plugins。
        不试图伪造完整指纹——阿里风控看的是行为轨迹，行为像人才是关键。
        """
        script = """
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en']});
        Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
        window.chrome = window.chrome || {runtime: {}};
        """
        if self.context is None:
            return
        try:
            self.context.add_init_script(script)
            for page in self.context.pages:
                if not page.is_closed():
                    try:
                        page.evaluate(script)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(f"注入已打开页面失败: {exc}")
            logger.debug("已注入反自动化特征脚本")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"注入脚本失败（不影响功能）: {exc}")

    def get_page(self):
        """取一个可用的页面，优先复用已有标签页。"""
        if self.context is None:
            raise RuntimeError("请先调用 connect()")
        for page in self.context.pages:
            if not page.is_closed():
                return page
        return self.context.new_page()

    def close_extra_pages(self, keep: Page | None = None) -> None:
        """优雅关闭脚本遗留的多余标签页（IM 窗口等）。"""
        if self.context is None:
            return
        for page in list(self.context.pages):
            if keep is not None and page is keep:
                continue
            try:
                if page.is_closed():
                    continue
                url = page.url
            except Exception:  # noqa: BLE001
                continue
            # 只关 IM 窗口这类脚本自己开的东西，不动用户自己的标签页
            if "messenger.htm" in url or "weblite.htm" in url:
                close_page_safely(page)
                logger.info(f"已关闭遗留窗口: {url[:60]}")

    # ---------- 退出 ----------

    def quit(self, wait_seconds: int = 20) -> bool:
        """优雅退出 Chrome。

        实测：Playwright 的 browser.close() 对 CDP 接管的浏览器**不会**真正退出进程，
        必须显式发 CDP 的 Browser.close 指令（= 浏览器正常退出，不会记为异常退出）。
        退出后等端口消失，再把 profile 的退出状态改回 Normal，双保险避免「未正确关闭」。
        绝不使用 taskkill / 强制结束进程。
        """
        if not self.is_port_alive():
            self.patch_clean_exit()
            return True

        sent = False
        try:
            if self.browser:
                cdp = self.browser.new_browser_cdp_session()
                cdp.send("Browser.close")
                sent = True
                logger.info("已发送浏览器正常退出指令")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"CDP Browser.close 失败: {str(exc)[:80]}")

        if not sent:
            try:
                if self.browser:
                    self.browser.close()
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"browser.close 兜底失败: {str(exc)[:80]}")

        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if not self.is_port_alive():
                break
            time.sleep(1)

        if self.is_port_alive():
            logger.warning("Chrome 仍未退出（可能有弹窗或正在保存会话）")
            logger.warning("请手动点窗口右上角关闭，**不要**用任务管理器强制结束进程")
            return False

        time.sleep(1.5)
        self.patch_clean_exit()
        logger.info("Chrome 已正常退出")
        return True

    def close(self, quit_browser: bool = True) -> None:
        """收尾。quit_browser=True 时优雅退出 Chrome，False 时只断开脚本连接。"""
        if quit_browser:
            self.quit()
        else:
            logger.info("按配置保留浏览器窗口（仅断开脚本连接）")
        try:
            if self._pw:
                self._pw.stop()
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"停止 playwright 时忽略异常: {exc}")


# 浏览器/上下文已关闭的典型报错特征（2026-12-05 20:56 实测：Chrome 意外退出后，
# 后续每个商家都报 `BrowserContext.new_page: Target page, context or browser has been closed`）
BROWSER_DEAD_HINTS = (
    "target page, context or browser has been closed",
    "browser has been closed",
    "context has been closed",
    "target closed",
    "browser closed",
    "connection closed",
    "websocket error",
    "connection reset",
    "pipe closed",
    "transport closed",
)


def is_browser_dead(text: str) -> bool:
    """判断一段报错文本是否表示「浏览器/上下文已经没了」。

    这类故障和「商家页面结构变了」「被风控」完全不同：不是账号风险，
    而是本机 Chrome 崩了/被关了。处理方式应该是重启浏览器续采，而不是算失败。
    """
    t = (text or "").lower()
    return any(hint in t for hint in BROWSER_DEAD_HINTS)


# 未登录的可靠标志：可见的登录链接（passport / icbu_login / signin）
LOGIN_LINK_SELECTORS = [
    "a[href*='passport.alibaba.com']",
    "a[href*='icbu_login']",
    "a[href*='login.alibaba.com']",
    "a[href*='signin']",
]

# 已登录的可靠标志
LOGGED_IN_SELECTORS = (
    ".tnh-loggedin, .im-header-notification, "
    "a[href*='my.alibaba.com'], [class*='tnh-account']"
)

# 登录票据 cookie（存在说明浏览器里还留着登录态）
LOGIN_COOKIES = {"xman_t", "intl_common_forever", "acs_usuc_t"}


def check_login(page) -> bool:
    """判断当前页面是否处于已登录状态。

    实测要点（2026-12-05 14:15）：
      - 搜索结果页未登录时：`.tnh-ma` 里显示「登录」，且有**可见**的
        `a[href*='passport.alibaba.com']` 登录链接
      - 已登录时：出现 `.tnh-loggedin` / `.im-header-notification` / my.alibaba 链接，
        且没有可见的登录链接
      - **不能用 URL 里是否含 "login" 判断**：搜索页 spm 参数里就有
        `home_login_first_screen...`，之前因此误判并白等 5 分钟

    判定顺序：登录页 URL → 可见登录链接（未登录）→ 已登录 DOM → cookie 兜底。
    """
    url = (page.url or "").lower()
    if "passport.alibaba.com" in url or "/icbu_login" in url or "login.alibaba.com" in url:
        return False

    try:
        # 0) 账号组件里显示「登录」= 未登录（实测搜索页掉登录时的典型表现）
        # 2026-12-12：首页页头改版，旧版是 .tnh-ma，新版是 .tnh-sign-in / .tnh-login，
        # 三个都查一遍，避免新版页头下漏判成「已登录」。
        for ma_sel in (".tnh-ma", ".tnh-sign-in", ".tnh-login"):
            ma = page.locator(ma_sel)
            if ma.count() == 0:
                continue
            try:
                if ma.first.is_visible(timeout=1000):
                    text = ma.first.inner_text(timeout=1000) or ""
                    if "登录" in text or "Sign in" in text:
                        logger.debug(f"账号组件 {ma_sel} 显示「登录」，判为未登录")
                        return False
            except Exception:  # noqa: BLE001
                pass

        # 1) 有可见的登录链接 = 未登录（最可靠）
        for selector in LOGIN_LINK_SELECTORS:
            loc = page.locator(selector)
            count = loc.count()
            for i in range(min(count, 3)):
                try:
                    if loc.nth(i).is_visible(timeout=1000):
                        logger.debug(f"检测到可见登录入口（未登录）: {selector}")
                        return False
                except Exception:  # noqa: BLE001
                    continue

        # 2) 已登录 DOM 标志
        if page.locator(LOGGED_IN_SELECTORS).count() > 0:
            return True

        # 3) cookie 兜底
        try:
            names = {c["name"] for c in page.context.cookies("https://www.alibaba.com")}
            if names & LOGIN_COOKIES:
                logger.debug("DOM 无明确标志，但存在登录 cookie，判为已登录")
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"读取 cookie 失败: {str(exc)[:80]}")

        logger.debug("登录态标志不明确，保守判为未登录")
        return False
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"登录态判断异常: {exc}")
        return False

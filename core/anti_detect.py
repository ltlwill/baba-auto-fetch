"""反爬检测与人工兜底。

阿里的 baxia 风控会弹滑块验证（"请拖动下方滑块完成验证"）。
我们不去破解它——破解是军备竞赛且违反平台条款，一旦账号被风控整个方案就废了。

两种处理方式：
  1. 有人值守：暂停，等人拖完滑块，回车继续（wait_for_human_verification）
  2. 无人值守：不阻塞、不卡死。等待一段时间后复查（期间有人补验证也能自动接上），
     仍不通过就返回 False，由调用方「跳过当前这条 / 停止当前阶段」，
     已采到的数据照常落盘（handle_captcha）
"""
from __future__ import annotations

import random
import sys
import time

from loguru import logger
from playwright.sync_api import Page

# 滑块验证的识别特征（任一命中即认为需要人工介入）
CAPTCHA_TEXT_PATTERNS = [
    "请拖动下方滑块完成验证",
    "拖动下方滑块",
    "请完成安全验证",
    "通过验证以确保正常访问",
    "请按住滑块",
    "slide to verify",
    "drag the slider",
    "verify to continue",
]

# baxia / 阿里验证码容器的 DOM 特征
# 注意：只认滑块本体特征。baxia-dialog 容器在正常页面里也存在，
# 单独用它判断会误报（实测正常搜索页也命中），所以不放在这里。
CAPTCHA_DOM_SELECTORS = [
    "[class*='nc_wrapper']",
    "[class*='nc-container']",
    "[class*='nc_iconfont']",
    "[id^='nc_']",
    "[class*='captcha-container']",
    "iframe[src*='captcha']",
    "iframe[src*='baxia']",
]

# 滑块本体必须可见才算（容器存在但没渲染滑块 = 正常页面）
SLIDER_SELECTORS = [
    "[class*='nc_wrapper']",
    "[class*='nc_iconfont']",
    "[class*='nc-container']",
    "[id^='nc_']",
]


def detect_captcha(page: Page) -> str:
    """检测是否出现验证码。返回命中的原因描述，未命中返回空字符串。"""
    # 1) 文案特征（最可靠）
    try:
        body_text = page.inner_text("body", timeout=3000)
    except Exception:  # noqa: BLE001
        body_text = ""

    for pattern in CAPTCHA_TEXT_PATTERNS:
        if pattern.lower() in body_text.lower():
            return f"文案命中: {pattern}"

    # 2) 滑块本体可见（要求有实际尺寸，避免命中隐藏节点）
    for selector in CAPTCHA_DOM_SELECTORS:
        try:
            loc = page.locator(selector)
            n = loc.count()
            if n == 0:
                continue
            for i in range(min(n, 3)):
                if loc.nth(i).is_visible(timeout=1000):
                    return f"DOM 命中: {selector}"
        except Exception:  # noqa: BLE001
            continue

    return ""


def wait_for_human_verification(page: Page, log_dir: str, tag: str = "captcha", max_wait: int = 600) -> bool:
    """检测到验证码时暂停，等人工完成。

    返回 True 表示验证已通过可继续，False 表示用户放弃或超时。
    """
    from core.log import dump_failure

    reason = detect_captcha(page)
    if not reason:
        return True

    logger.warning("=" * 60)
    logger.warning(f"检测到阿里风控验证（{reason}）")
    logger.warning("脚本已暂停。请在浏览器窗口中手动拖动滑块完成验证。")
    logger.warning("完成后回到终端按回车继续；输入 q 放弃本次采集。")
    logger.warning("=" * 60)
    dump_failure(page, log_dir, tag=tag)

    # 等待人工输入（若非交互环境则直接放弃，避免卡死）
    try:
        answer = input(">>> 完成验证后按回车继续（q 放弃）: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        logger.error("非交互环境，无法等待人工验证。请手动完成验证后重试。")
        return False

    if answer == "q":
        logger.info("用户放弃本次采集")
        return False

    # 复查：验证是否真的通过了
    still = detect_captcha(page)
    if still:
        logger.warning(f"验证似乎仍未通过（{still}）")
        logger.warning("请再确认一次，完成后按回车继续；输入 q 放弃。")
        try:
            answer2 = input(">>> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        if answer2 == "q" or detect_captcha(page):
            logger.error("验证未通过，终止采集")
            return False

    logger.success("验证已通过，继续采集")
    return True


def handle_captcha(
    page: Page,
    log_dir: str,
    tag: str = "captcha",
    *,
    unattended: bool = False,
    wait_min: float = 60.0,
    wait_max: float = 120.0,
    max_retry: int = 3,
    allow_reload: bool = True,
) -> bool:
    """统一的验证码处理入口。

    返回 True = 页面现在可用，可继续；False = 验证没解除，调用方应跳过/停止。
    无人值守模式下**不会**等待键盘输入，所以不会把整条流水线卡死。
    """
    reason = detect_captcha(page)
    if not reason:
        return True

    if not unattended:
        return wait_for_human_verification(page, log_dir, tag=tag)

    from core.log import dump_failure

    logger.warning("=" * 60)
    logger.warning(f"检测到阿里风控验证（{reason}）—— 无人值守模式")
    logger.warning("不阻塞等待输入：自动等待后复查；期间你手动拖完滑块也会自动接上")
    logger.warning("=" * 60)
    dump_failure(page, log_dir, tag=tag)

    for attempt in range(1, max_retry + 1):
        wait = random.uniform(wait_min, wait_max)
        logger.warning(f"第 {attempt}/{max_retry} 轮：等待 {wait:.0f} 秒后复查验证状态")
        time.sleep(wait)
        if not detect_captcha(page):
            logger.success("验证已解除，继续采集")
            return True

        # 第一轮结束还没解除：刷新一次页面，部分验证会在刷新后放行
        if attempt == 1 and allow_reload:
            try:
                logger.info("验证仍在，尝试刷新页面")
                page.reload(wait_until="domcontentloaded", timeout=60000)
                time.sleep(5)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"刷新失败: {str(exc)[:80]}")
            if not detect_captcha(page):
                logger.success("刷新后验证已解除，继续采集")
                return True

    logger.error("验证持续未解除，本次按「跳过」处理（已采数据不受影响）")
    return False


def is_interactive() -> bool:
    """当前是否可交互（能等待用户输入）。"""
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except Exception:  # noqa: BLE001
        return False

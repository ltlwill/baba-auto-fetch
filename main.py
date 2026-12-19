"""阿里国际站自动化采集 —— 主入口。

流程（两阶段）：
  阶段一 列表采集：关键词搜索 → 翻页 → 最多采 max_items 条（默认 500）
                   → 按 product_id 去重 → 立即落库 + 导出 Excel 检查点
  阶段二 联系方式：按商家主页去重 → 逐个新开窗口进商家主页
                   → 「立即沟通」/「立即聊天」→ IM → 个人资料 → 提取邮件 + 公司电话
                   → 每采完一个商家立刻落库（中途断掉也不丢数据）

用法：
    python main.py                        # 用 config.yaml 里的默认关键词
    python main.py -k "phone case"        # 指定关键词
    python main.py -k "laptop" --max-items 100
    python main.py -k "laptop" --contact-limit 20   # 先小量试跑联系方式
    python main.py -k "laptop" --no-contact         # 只采列表
    python main.py -k "laptop" --unattended         # 无人值守（遇验证码不等待输入，默认已开启）
    python main.py -k "laptop" --attended           # 有人值守：遇验证码暂停等你按回车
    python main.py --check                # 只检查登录态，不采集
    python main.py --keep-browser         # 跑完保留浏览器窗口
"""
from __future__ import annotations

import argparse
import random
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml
from loguru import logger

from core.actions import (
    auto_login,
    click_login_entry,
    do_search,
    goto_next_page,
    human_delay,
    scroll_to_bottom,
)
from core.anti_detect import detect_captcha, handle_captcha, is_interactive
from core.browser import BrowserManager, check_login, close_page_safely, is_browser_dead
from core.contact import CAPTCHA_STATUS_KEYWORD, fetch_contact_by_supplier
from core.extract import (
    ApiSniffer,
    extract_detail,
    extract_links_from_dom,
    normalize_api_product,
)
from core.log import dump_failure, setup_logger
from core.power import KeepAwake
from core.safety import RateGuard
from core.store import Store

ROOT = Path(__file__).resolve().parent


def load_config(path: str = "config.yaml") -> dict:
    with open(ROOT / path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="阿里国际站自动化采集")
    parser.add_argument("-k", "--keyword", help="搜索关键词")
    parser.add_argument("--max-items", type=int, help="列表最多采多少条（去重后），默认取配置 500")
    parser.add_argument(
        "--force-list",
        action="store_true",
        help="强制重采商品列表：即使库中该关键词产品已达上限也照常翻页采集（默认会跳过，直接采联系方式）",
    )
    parser.add_argument("-p", "--pages", type=int, help="最多翻多少页（安全上限）")
    parser.add_argument("--no-detail", action="store_true", help="不采集详情页")
    parser.add_argument("--detail-limit", type=int, help="详情页最多采几条")
    parser.add_argument("--force-detail", action="store_true", help="强制重采详情页")
    parser.add_argument("--contact", action="store_true", help="采集联系方式（邮件+公司电话）")
    parser.add_argument("--no-contact", action="store_true", help="不采集联系方式，只采列表")
    parser.add_argument("--contact-limit", type=int, help="联系方式最多采多少个商家")
    parser.add_argument("--force-contact", action="store_true", help="强制重采联系方式")
    parser.add_argument("--unattended", action="store_true", help="无人值守：遇验证码不等待输入（默认已开启）")
    parser.add_argument("--attended", action="store_true", help="有人值守：遇验证码暂停，等你回终端按回车")
    parser.add_argument("--keep-browser", action="store_true", help="跑完保留浏览器窗口（默认行为）")
    parser.add_argument(
        "--show-window",
        action="store_true",
        help="采集时保持浏览器窗口可见（默认无人值守时最小化到后台，不抢焦点）",
    )
    parser.add_argument(
        "--quit-browser",
        action="store_true",
        help="跑完优雅退出浏览器（会重新登录一次，一般不需要）",
    )
    parser.add_argument("--check", action="store_true", help="只检查登录态")
    parser.add_argument("--sniff", action="store_true", help="打印捕获到的接口，用于定位数据接口")
    return parser.parse_args()


def merge(base: dict, extra: dict) -> dict:
    """详情页字段合并到列表记录上，详情有值则覆盖。"""
    for key, value in extra.items():
        if value:
            base[key] = value
    return base


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _any_logged_in(context) -> object | None:
    """在所有标签页里找已登录的阿里页面（登录可能在新标签/跳转页完成）。"""
    for p in context.pages:
        try:
            if p.is_closed():
                continue
            if check_login(p):
                return p
        except Exception:  # noqa: BLE001
            continue
    return None


def ensure_logged_in(context, page, wait_seconds: int = 300, *, log_dir: str = "logs", unattended: bool = False, captcha_wait=(60.0, 120.0), captcha_retry: int = 3):
    """登录态检查 + 未登录时自动登录。

    流程（按用户要求）：
      1. 先打开主页 https://www.alibaba.com/
      2. 检查登录状态（页面还没渲染完时重试几次，避免误判）
      3. 未登录 → 点击页面上的登录入口 → 登录页账号密码已自动填充 → 只点「登录」按钮
      4. 登录成功回到主页，确认已登录后返回该 page

    返回已登录的 page；失败返回 None。
    """
    from core.actions import HOME_URL

    try:
        page.wait_for_load_state("domcontentloaded", timeout=30000)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"等待页面加载超时: {str(exc)[:80]}")

    # 每次搜索前都先回到主页（用户要求：先打开主页看登录状态）
    if page.url.rstrip("/") != HOME_URL.rstrip("/"):
        logger.info("打开阿里国际站主页，检查登录状态")
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"打开首页失败: {str(exc)[:80]}")
    human_delay(2.0, 4.0)

    for attempt in range(1, 4):
        logged = _any_logged_in(context)
        if logged is not None:
            logger.success("登录态检查通过")
            return logged
        logger.debug(f"登录态第 {attempt} 次判断为未登录，等待页面渲染后重试")
        human_delay(3.0, 5.0)

    logger.warning("未检测到登录态，开始自动登录（点登录入口 → 表单已自动填充 → 点「登录」）")
    if auto_login(
        page,
        context,
        log_dir=log_dir,
        unattended=unattended,
        captcha_wait=captcha_wait,
        captcha_retry=captcha_retry,
    ):
        # 登录成功后回到主页再确认一次
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
            human_delay(3.0, 5.0)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"登录后回首页失败: {str(exc)[:80]}")
        logged = _any_logged_in(context)
        if logged is not None:
            logger.success("自动登录完成，已回到主页")
            return logged
        logger.warning("登录后仍未检测到登录态")

    # 兜底：自动登录失败时，仍允许人工在浏览器里完成登录
    if unattended or not is_interactive():
        logger.error("自动登录失败，且当前无法等待人工登录")
        logger.error("请先手动在专用 Chrome 里登录，再重试；确认登录态：python main.py --check")
        return None

    logger.warning("自动登录未成功。请在浏览器窗口里手动完成登录，完成后回到终端按回车继续")
    try:
        input(">>> 登录完成后按回车继续: ")
    except (EOFError, KeyboardInterrupt):
        logger.error("当前为非交互环境或用户取消，无法等待登录")
        return None

    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        logged = _any_logged_in(context)
        if logged is not None:
            logger.success("检测到登录成功，继续执行")
            return logged
        time.sleep(5)

    logger.error("等待登录超时。请手动登录后重试：python main.py --check")
    return None


def login_with_browser_retry(
    bm: BrowserManager,
    context,
    page,
    wait_seconds: int,
    *,
    log_dir: str,
    unattended: bool,
    captcha_wait=(60.0, 120.0),
    captcha_retry: int = 3,
    login_captcha_retry: int = 1,
    browser_retries: int = 3,
    retry_wait=(180.0, 300.0),
):
    """登录 + 无人值守下的「关浏览器 → 等几分钟 → 重开回主页再登录」重试。

    背景（2026-12-05 用户要求）：
      登录时弹出滑块验证、而人又不在（锁屏/离开），旧逻辑是等 3 轮后直接放弃，
      整个任务就此结束 —— 这是最糟的结果：既没数据也没在继续。
      滑块往往是「这一次会话/IP 组合被临时盯上」，关掉浏览器晾几分钟再重开，
      多数情况下就恢复正常了。

    策略：
      1. 先按常规流程登录（ensure_logged_in）
      2. 失败且无人值守 → **优雅关闭浏览器**（发 CDP Browser.close，不弹「未正确关闭」）
         → 随机等 retry_wait（默认 3–5 分钟）→ 重新启动专用 Chrome
         → 回到主页重新检查登录态并自动登录
      3. 最多重试 browser_retries 次（默认 3 次），全部失败才返回 None

    登录阶段的验证码只等 login_captcha_retry 轮（默认 1 轮）就交给外层重启，
    不在登录页死等 —— 没人会来拖滑块，等再久也没意义。

    返回 (context, page)：浏览器重启后 context/page 都会变，调用方必须用返回值。
    """
    total = browser_retries if unattended else 0

    for attempt in range(total + 1):
        if attempt > 0:
            logger.warning(f"登录重试 {attempt}/{total}：重新打开浏览器回主页再登录")

        logged = ensure_logged_in(
            context,
            page,
            wait_seconds,
            log_dir=log_dir,
            unattended=unattended,
            captcha_wait=captcha_wait,
            captcha_retry=login_captcha_retry,
        )
        if logged is not None:
            return context, logged

        if attempt >= total:
            break

        wait = random.uniform(retry_wait[0], retry_wait[1])
        logger.warning("=" * 60)
        logger.warning("登录未成功（多为滑块验证），无人值守下不放弃，改为重启浏览器重试")
        logger.warning(f"第 {attempt + 1}/{total} 次重启：先优雅关闭浏览器，等待 {wait:.0f} 秒")
        logger.warning("=" * 60)

        try:
            # quit_browser=True：发正常退出指令，profile 不会记为异常退出
            bm.close(quit_browser=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"关闭浏览器时出现异常（继续重试）: {str(exc)[:100]}")

        time.sleep(wait)

        try:
            _browser, context = bm.connect()
            page = bm.get_page()
            bm.close_extra_pages(keep=page)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"重新启动浏览器失败: {str(exc)[:150]}")
            return context, None

    logger.error(f"登录连续失败（已重启浏览器重试 {total} 次），终止采集")
    return context, None


def make_browser_reviver(
    bm: BrowserManager,
    *,
    log_dir: str,
    login_wait: int,
    unattended: bool,
    captcha_wait=(60.0, 120.0),
    captcha_retry: int = 3,
    login_captcha_retry: int = 1,
    browser_retries: int = 3,
    retry_wait=(180.0, 300.0),
    wait=(20.0, 40.0),
):
    """生成「浏览器意外关闭 → 重启并重新登录」的回调，给联系方式阶段用。

    和登录重试的区别：这里浏览器已经没了（Chrome 崩溃 / 被手动关掉），
    不需要等 3–5 分钟冷却，短暂等待后直接重开、重新登录即可。
    返回新的 context；彻底失败返回 None（调用方据此停止本阶段）。
    """

    def _revive():
        pause = random.uniform(wait[0], wait[1])
        logger.warning(f"浏览器自愈：等待 {pause:.0f} 秒后重新启动专用 Chrome")
        time.sleep(pause)

        # 浏览器已经没了，close() 只是清理 playwright 连接；端口还活着就顺手优雅退出
        try:
            bm.close(quit_browser=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"自愈前清理旧连接时忽略异常: {str(exc)[:100]}")

        try:
            _browser, new_context = bm.connect()
            new_page = bm.get_page()
            bm.close_extra_pages(keep=new_page)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"自愈失败：重新启动浏览器出错: {str(exc)[:150]}")
            return None

        new_context, new_page = login_with_browser_retry(
            bm,
            new_context,
            new_page,
            login_wait,
            log_dir=log_dir,
            unattended=unattended,
            captcha_wait=captcha_wait,
            captcha_retry=captcha_retry,
            login_captcha_retry=login_captcha_retry,
            browser_retries=browser_retries,
            retry_wait=retry_wait,
        )
        if new_page is None:
            logger.error("自愈失败：浏览器已重启，但登录未成功")
            return None

        logger.success("浏览器自愈成功：已重启并重新登录")
        return new_context

    return _revive


def make_browser_probe(bm: BrowserManager):
    """生成「浏览器还活着吗」的探活回调，签名 () -> bool。

    2026-12-12 新增（缺口 3）：原来是「等报错才知道浏览器没了」——如果浏览器被关掉，
    而脚本正好在 human_delay 睡觉或做别的事，要等下一次 context.new_page() 才报错，
    中间白等十几秒到几十秒。改成每个商家/每一页开始前主动探一次活，
    成本只有一次本机 HTTP 请求（127.0.0.1:9222），发现没了立刻自愈。

    判定顺序：调试端口是否响应 → context 是否还在 → 能否读到标签页列表。
    任何一步抛异常都按「没了」处理（宁可多重启一次，也不要带着死连接继续跑）。
    """

    def _probe() -> bool:
        try:
            if not bm.is_port_alive():
                logger.debug("探活：调试端口无响应")
                return False
            ctx = bm.context
            if ctx is None:
                logger.debug("探活：context 为空")
                return False
            _ = len(ctx.pages)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"探活失败，按浏览器已关闭处理: {str(exc)[:100]}")
            return False

    return _probe


def make_list_reviver(
    bm: BrowserManager,
    *,
    keyword: str,
    bh: dict,
    log_dir: str,
    login_wait: int,
    unattended: bool,
    captcha_wait=(60.0, 120.0),
    captcha_retry: int = 3,
    login_captcha_retry: int = 1,
    browser_retries: int = 3,
    retry_wait=(180.0, 300.0),
    wait=(20.0, 40.0),
):
    """生成列表阶段的浏览器自愈回调，签名 () -> (context, page, sniffer) | None。

    2026-12-12 新增（缺口 1）：原来列表翻页时浏览器挂掉 → goto_next_page 返回 False →
    直接「停止翻页」收工。已采数据不会丢（逐页落库），但整趟任务白跑一半。

    自愈动作比联系方式阶段多一步：重启 → 重新登录 → **重新搜索关键词**回到结果页第 1 页。
    返回的 sniffer 是新建并已 attach 到新页面的（旧的绑在已销毁的页面上，必须换掉）。
    """

    def _revive():
        pause = random.uniform(wait[0], wait[1])
        logger.warning(f"列表阶段自愈：等待 {pause:.0f} 秒后重新启动专用 Chrome")
        time.sleep(pause)

        try:
            bm.close(quit_browser=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"自愈前清理旧连接时忽略异常: {str(exc)[:100]}")

        try:
            _browser, new_context = bm.connect()
            new_page = bm.get_page()
            bm.close_extra_pages(keep=new_page)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"列表阶段自愈失败：重新启动浏览器出错: {str(exc)[:150]}")
            return None

        new_context, new_page = login_with_browser_retry(
            bm,
            new_context,
            new_page,
            login_wait,
            log_dir=log_dir,
            unattended=unattended,
            captcha_wait=captcha_wait,
            captcha_retry=captcha_retry,
            login_captcha_retry=login_captcha_retry,
            browser_retries=browser_retries,
            retry_wait=retry_wait,
        )
        if new_page is None:
            logger.error("列表阶段自愈失败：浏览器已重启，但登录未成功")
            return None

        new_sniffer = ApiSniffer()
        new_sniffer.attach(new_page)

        if not do_search(new_page, keyword, bh["delay_min"], bh["delay_max"]):
            logger.error("列表阶段自愈失败：重新搜索未完成")
            return None
        human_delay(bh["delay_min"], bh["delay_max"])
        try:
            new_page.wait_for_load_state("domcontentloaded", timeout=60000)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"自愈后等待搜索页加载超时: {str(exc)[:80]}")

        logger.success("列表阶段自愈成功：已重启、重新登录并回到搜索结果第 1 页")
        return new_context, new_page, new_sniffer

    return _revive


# ---------------- 阶段一：列表采集 ----------------


def _page_records(page, sniffer: ApiSniffer, bh: dict, max_wait: float = 45.0) -> list[dict]:
    """取当前页的产品记录：接口优先，DOM 兜底。

    实测接口响应有时很慢（首屏 30 秒内都可能没数据），所以要轮询 + 滚动触发懒加载，
    而不是等一次就判空。
    """
    deadline = time.time() + max_wait
    records: list[dict] = []
    while time.time() < deadline:
        records = [normalize_api_product(r) for r in sniffer.extract_products(log=False)]
        records = [r for r in records if r["product_id"]]
        if records:
            logger.info(f"接口通道提取到 {len(records)} 条")
            return records
        # 还没数据：滚一下触发懒加载，再等
        scroll_to_bottom(page, 2, bh["scroll_pause_min"], bh["scroll_pause_max"])
        time.sleep(2)

    logger.info("接口通道在等待时间内无结果，切换 DOM 兜底")
    return extract_links_from_dom(page)


def collect_list(
    page,
    sniffer: ApiSniffer,
    keyword: str,
    bh: dict,
    max_items: int,
    max_pages: int,
    log_dir: str,
    unattended: bool,
    on_page=None,
    context=None,
    probe=None,
    revive=None,
    max_revives: int = 3,
) -> tuple[list[dict], object, object, ApiSniffer]:
    """翻页采集搜索列表，直到采够 max_items 或翻页失败/被风控。

    on_page（2026-12-05 新增）：每翻完一页就把**本页新增**的记录交给它，
    由调用方立刻落库 + 同步 Excel。
    起因：原来列表数据要等全部翻完页才一次性写数据库，中途被停/被杀就前功尽弃
    （实测 18:44 那次翻了 30 页，19:00 一暂停全丢）。现在改成逐页落库，
    任何时候停下数据都在。
    回调抛异常只告警，绝不能因为写库失败而中断采集。

    probe / revive（2026-12-12 新增，缺口 1 + 缺口 3）：
      probe  () -> bool            每页开始前主动探活，浏览器没了立刻自愈，不等它报错
      revive () -> (context, page, sniffer) | None
                                   重启浏览器 → 重新登录 → 重新搜索（回到第 1 页）
      浏览器意外关闭（Chrome 崩溃/被手动关掉）不再等于「停止翻页收工」，而是自愈后
      **快进回当前页**继续采。快进阶段只点击分页、不提取数据，所以不会产生重复记录。
      这类故障不是账号风险，不计入任何熔断计数。

    返回 (records, context, page, sniffer)：自愈后这三样都会变，调用方必须用返回值，
    后续阶段不能再用旧对象。
    """
    captcha_wait = (bh.get("captcha_wait_min", 60.0), bh.get("captcha_wait_max", 120.0))
    captcha_retry = int(bh.get("captcha_max_retry", 3))
    pd_min = bh.get("page_delay_min", bh["delay_min"])
    pd_max = bh.get("page_delay_max", bh["delay_max"])

    records: dict[str, dict] = {}
    empty_streak = 0
    page_num = 1
    revives = 0

    def _recover(target_page: int) -> bool:
        """浏览器没了 → 自愈重启 + 重新搜索 + 快进回 target_page。成功返回 True。"""
        nonlocal context, page, sniffer, revives

        if revive is None:
            logger.error("浏览器已关闭且没有自愈回调，停止翻页（已采数据保留）")
            return False
        if revives >= max_revives:
            logger.error(
                f"浏览器已连续关闭 {revives} 次，超过自愈上限 {max_revives}，"
                "停止翻页（已采数据保留）"
            )
            return False

        revives += 1
        logger.warning("=" * 60)
        logger.warning(f"列表阶段检测到浏览器已关闭（第 {revives}/{max_revives} 次自愈）")
        logger.warning("这不是风控也不是页面问题：重启浏览器 → 重新登录 → 重新搜索 → 快进回当前页")
        logger.warning("=" * 60)

        revived = revive()
        if revived is None:
            logger.error("列表阶段浏览器自愈失败，停止翻页（已采数据保留）")
            return False
        context, page, sniffer = revived

        if target_page > 1:
            logger.info(f"自愈完成，快进回第 {target_page} 页（只点击分页，不提取数据）")
            for p in range(2, target_page + 1):
                sniffer.clear()
                if not goto_next_page(page, p, pd_min, pd_max):
                    logger.warning(f"快进到第 {p} 页失败，停止翻页（已采数据保留）")
                    return False
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=60000)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"快进时等待页面加载超时: {str(exc)[:80]}")
        return True

    while page_num <= max_pages and len(records) < max_items:
        need_turn = page_num > 1

        # 主动探活：不等报错，浏览器已经没了就立刻自愈（成本仅一次本机 HTTP 请求）
        if probe is not None and not probe():
            logger.warning(f"第 {page_num} 页开始前探活失败：浏览器已关闭")
            if not _recover(page_num):
                break
            need_turn = False  # 自愈后已经停在目标页

        if need_turn:
            sniffer.clear()  # 只保留当前页的接口响应
            turned = False
            try:
                turned = goto_next_page(page, page_num, pd_min, pd_max)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"第 {page_num} 页翻页异常: {str(exc)[:120]}")
            if not turned:
                if probe is not None and not probe():
                    # 翻页失败的真因是浏览器没了 → 自愈后已在目标页，继续处理本页
                    if not _recover(page_num):
                        break
                else:
                    logger.warning(f"第 {page_num} 页翻页失败，停止翻页（已采数据保留）")
                    break
            try:
                page.wait_for_load_state("domcontentloaded", timeout=60000)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"等待页面加载超时: {str(exc)[:80]}")

        # ---- 本页处理：浏览器中途挂掉时自愈后重试本页（最多 2 次）----
        page_retry = 0
        while True:
            try:
                # 风控检查：有人值守等人工，无人值守等待复查，都不通就停止翻页
                if not handle_captcha(
                    page,
                    log_dir,
                    tag=f"list_p{page_num}",
                    unattended=unattended,
                    wait_min=captcha_wait[0],
                    wait_max=captcha_wait[1],
                    max_retry=captcha_retry,
                ):
                    logger.warning("列表页验证未解除，停止翻页（已采数据保留）")
                    page_records = None
                    stop_paging = True
                    break

                logger.info(f"--- 处理第 {page_num} 页（已采 {len(records)}/{max_items}）---")
                scroll_to_bottom(
                    page, bh["scroll_times"], bh["scroll_pause_min"], bh["scroll_pause_max"]
                )

                page_records = _page_records(page, sniffer, bh)
                stop_paging = False
                break
            except Exception as exc:  # noqa: BLE001
                dead = is_browser_dead(str(exc)) or (probe is not None and not probe())
                if not dead:
                    logger.error(f"第 {page_num} 页处理异常，停止翻页（已采数据保留）: {str(exc)[:150]}")
                    page_records = None
                    stop_paging = True
                    break
                page_retry += 1
                logger.warning(f"第 {page_num} 页处理中浏览器已关闭: {str(exc)[:100]}")
                if page_retry > 2 or not _recover(page_num):
                    page_records = None
                    stop_paging = True
                    break
                logger.info(f"浏览器已恢复，重试第 {page_num} 页")

        if stop_paging:
            break

        if not page_records:
            logger.warning(f"第 {page_num} 页未提取到任何产品")
            try:
                if detect_captcha(page):
                    logger.warning("原因是风控验证，先完成验证再重试")
                    if not handle_captcha(
                        page,
                        log_dir,
                        tag=f"list_p{page_num}_empty",
                        unattended=unattended,
                        wait_min=captcha_wait[0],
                        wait_max=captcha_wait[1],
                        max_retry=captcha_retry,
                    ):
                        break
                else:
                    dump_failure(page, log_dir, tag=f"list_p{page_num}_empty")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"第 {page_num} 页空数据排查异常（继续按无数据处理）: {str(exc)[:120]}")
            empty_streak += 1
            if empty_streak >= 2:
                logger.warning("连续 2 页无数据，停止翻页")
                break
            page_num += 1
            continue

        # 全局按 product_id 去重
        new_count = 0
        new_records: list[dict] = []
        for rec in page_records:
            pid = rec["product_id"]
            if pid in records:
                continue
            rec["keyword"] = keyword
            rec["crawled_at"] = now_str()
            records[pid] = rec
            new_records.append(rec)
            new_count += 1
            if len(records) >= max_items:
                break

        logger.success(
            f"第 {page_num} 页提取 {len(page_records)} 条，新增 {new_count} 条，"
            f"累计 {len(records)}/{max_items}"
        )

        # 逐页落库 + 同步 Excel：中途任何时候停下，已采的页都不会丢
        if on_page is not None and new_records:
            try:
                on_page(new_records, page_num)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"第 {page_num} 页增量落库失败（不影响继续采集）: {str(exc)[:120]}")

        if new_count == 0:
            empty_streak += 1
            if empty_streak >= 2:
                logger.warning("连续 2 页没有新产品，停止翻页")
                break
        else:
            empty_streak = 0

        page_num += 1

    result = list(records.values())[:max_items]
    logger.info(
        f"列表采集结束：共 {len(result)} 条（翻了 {page_num - 1} 页）"
        + (f"（期间浏览器自愈重启 {revives} 次）" if revives else "")
    )
    return result, context, page, sniffer


def aggregate_suppliers(records: list[dict]) -> tuple[list[dict], dict[str, list[dict]]]:
    """按商家主页去重，返回（商家列表, 主页 → 该商家的产品记录）。"""
    by_url: dict[str, list[dict]] = {}
    for rec in records:
        url = (rec.get("supplier_url") or "").strip()
        if not url:
            continue
        by_url.setdefault(url, []).append(rec)

    suppliers = []
    for url, recs in by_url.items():
        first = recs[0]
        suppliers.append(
            {
                "supplier_url": url,
                "supplier_name": first.get("supplier_name", ""),
                "keyword": first.get("keyword", ""),
                "supplier_id": first.get("supplier_id", ""),
                "supplier_location": first.get("supplier_location", ""),
                "supplier_years": first.get("supplier_years", ""),
                "product_count": str(len(recs)),
                "contact_email": "",
                "contact_phone": "",
                "contact_status": "未采集",
                "crawled_at": first.get("crawled_at", now_str()),
                # 留空：列表阶段不写联系方式采集时间，合并规则是「空值不覆盖旧值」，
                # 所以重跑列表不会把已经采过联系方式的商家时间冲掉（2026-12-12）
                "contact_at": "",
            }
        )
    return suppliers, by_url


# ---------------- 阶段二：联系方式 ----------------


def sync_excel(store: Store, out_dir: str, keyword: str, excel_path: str) -> str:
    """把库里最新数据同步进 Excel（每采一条就写一次）。

    2026-12-05 用户要求：不能等全部采完才写表格——中途进程被杀/断电就全白费。
    这里是全量重写（几百行只要几十毫秒），数据始终以数据库为准；
    写失败只告警不抛异常，绝不能因为表格写不进去而中断采集。
    返回当前实际使用的 Excel 路径（文件被占用时会换成新文件）。
    """
    if not out_dir:
        return excel_path
    try:
        return store.export_excel(out_dir, keyword, file_path=excel_path or None, quiet=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Excel 增量同步失败（数据已在数据库，不影响采集）: {str(exc)[:120]}")
        return excel_path


def collect_contacts(
    context,
    store: Store,
    suppliers: list[dict],
    by_url: dict[str, list[dict]],
    keyword: str,
    bh: dict,
    log_dir: str,
    contact_limit: int,
    force: bool,
    unattended: bool,
    out_dir: str = "",
    excel_path: str = "",
    revive=None,
    max_revives: int = 5,
    probe=None,
) -> tuple[str, object]:
    """逐个商家采联系方式，每采完一个立刻落库 + 同步 Excel。

    revive：可选回调，签名 () -> context | None。浏览器意外关闭（Chrome 崩溃/被关掉）时
    用来重启浏览器并重新登录，拿到新的 context 后**重采当前这个商家**。
    这类故障不是账号风险，不该计入熔断（2026-12-05 20:56 实测：浏览器挂掉后
    连续 5 个商家全失败，被熔断腰斩，白白丢了 140 多家）。

    probe（2026-12-12 新增，缺口 3）：可选回调，签名 () -> bool。每个商家开始前先探一次活，
    浏览器已经没了就立刻自愈，不用等下一次 context.new_page() 报错。
    原来「等报错才知道」的问题：浏览器被关掉时脚本可能正在 human_delay 睡觉，
    要白等十几秒到几十秒才报错。探活成本只有一次本机 HTTP 请求。

    返回 (excel_path, context)：浏览器自愈后 context 会变，调用方必须用返回值，
    后续阶段（详情页）不能再用旧 context。
    """
    targets = suppliers[:contact_limit] if contact_limit else suppliers
    logger.info(
        f"开始采集联系方式：{len(suppliers)} 个去重商家，本次采 {len(targets)} 个"
        + ("（--force-contact 强制重采）" if force else "")
    )
    if excel_path:
        logger.info(f"每采完一个商家立即同步 Excel：{excel_path}")
    if revive is None:
        logger.warning("未提供浏览器自愈回调：浏览器意外关闭时无法自动恢复，会按失败处理")

    guard = RateGuard(bh)
    captcha_wait = (bh.get("captcha_wait_min", 60.0), bh.get("captcha_wait_max", 120.0))
    captcha_retry = int(bh.get("captcha_max_retry", 3))
    login_wait = int(bh.get("login_wait_seconds", 300))
    ok = skipped = failed = 0
    revives = 0

    def _revive_now(reason: str) -> bool:
        """重启浏览器并重新登录，成功返回 True（context 已更新）。"""
        nonlocal context, revives
        if revive is None:
            logger.error(f"浏览器已关闭且没有自愈回调，停止联系方式采集（已采数据均已落库）: {reason[:80]}")
            return False
        if revives >= max_revives:
            logger.error(
                f"浏览器已连续关闭 {revives} 次，超过自愈上限 {max_revives}，"
                "停止联系方式采集（已采数据均已落库）"
            )
            return False
        revives += 1
        logger.warning("=" * 60)
        logger.warning(f"检测到浏览器已关闭（第 {revives}/{max_revives} 次自愈）：{reason[:80]}")
        logger.warning("这不是风控也不是页面问题，重启浏览器并重新登录后重采当前商家")
        logger.warning("=" * 60)
        new_context = revive()
        if new_context is None:
            logger.error("浏览器重启/重新登录失败，停止联系方式采集（已采数据均已落库）")
            return False
        context = new_context
        return True

    for idx, sup in enumerate(targets, 1):
        url = sup["supplier_url"]
        name = sup.get("supplier_name", "")

        # 断点续跑：库里已有联系方式就跳过
        if not force and store.supplier_has_contact(url, keyword):
            logger.info(f"[{idx}/{len(targets)}] 已采过联系方式，跳过: {name[:30]}")
            skipped += 1
            continue

        logger.info(f"[{idx}/{len(targets)}] 商家: {name[:32]}")

        # ---- 主动探活：不等报错，浏览器已经没了就立刻自愈 ----
        if probe is not None and not probe():
            logger.warning(f"[{idx}/{len(targets)}] 探活失败：浏览器已关闭，先自愈再采当前商家")
            if not _revive_now("主动探活发现浏览器已关闭"):
                return excel_path, context

        # ---- 采集；浏览器意外关闭时重启浏览器并重采当前商家（不计入失败）----
        while True:
            contact = fetch_contact_by_supplier(
                context,
                url,
                name,
                log_dir,
                unattended=unattended,
                captcha_wait=captcha_wait,
                captcha_retry=captcha_retry,
                login_wait=login_wait,
            )
            status = contact.get("contact_status", "")
            if not is_browser_dead(status):
                break

            if not _revive_now(status):
                return excel_path, context
            logger.info(f"浏览器已恢复，重采当前商家: {name[:32]}")

        # 立刻落库：商家表 + 该商家名下所有产品
        sup.update(contact)
        sup["crawled_at"] = now_str()
        # contact_at 只在这里写：只有真的采过联系方式的商家才有这个时间。
        # 列表阶段重跑会刷 crawled_at，但不会碰 contact_at（2026-12-12 用户要求）
        sup["contact_at"] = now_str()
        store.upsert_suppliers([sup])
        recs = by_url.get(url, [])
        for rec in recs:
            rec.update(contact)
        if recs:
            store.upsert_many(recs)

        # 立刻同步 Excel：采到一个就写一个，中途意外停止也不丢
        excel_path = sync_excel(store, out_dir, keyword, excel_path)

        status = contact.get("contact_status", "")
        if CAPTCHA_STATUS_KEYWORD in status:
            guard.on_captcha()
            failed += 1
            logger.warning(f"  触发风控：{status}")
        elif status in ("成功", "无联系方式"):
            guard.on_success()
            ok += 1
            if status == "成功":
                logger.success(
                    f"  邮件={contact.get('contact_email') or '（未填）'} "
                    f"公司电话={contact.get('contact_phone') or '（未填）'}"
                )
            else:
                logger.info("  商家未填邮件和公司电话")
        else:
            guard.on_failure(status)
            failed += 1
            logger.warning(f"  失败: {status}")

        if guard.should_stop():
            logger.error("触发熔断，停止联系方式采集（已采数据均已落库）")
            break

        if idx < len(targets):
            guard.between_items()

    logger.info(
        f"联系方式采集完成: 成功 {ok} / 跳过 {skipped} / 失败 {failed}"
        + (f"（期间浏览器自愈重启 {revives} 次）" if revives else "")
    )
    return excel_path, context


# ---------------- 详情页（可选）----------------


def collect_details(
    context,
    store: Store,
    records: list[dict],
    bh: dict,
    log_dir: str,
    detail_limit: int,
    force: bool,
    unattended: bool,
    keyword: str = "",
    out_dir: str = "",
    excel_path: str = "",
) -> str:
    targets = records[:detail_limit] if detail_limit else records
    logger.info(f"开始采集详情页，共 {len(targets)} 条")
    done = skipped = failed = 0
    captcha_wait = (bh.get("captcha_wait_min", 60.0), bh.get("captcha_wait_max", 120.0))

    for idx, rec in enumerate(targets, 1):
        url = rec.get("detail_url")
        if not url:
            skipped += 1
            continue
        if not force and store.has_detail(rec["product_id"]):
            logger.info(f"[{idx}/{len(targets)}] 已采集过详情，跳过: {rec['product_id']}")
            skipped += 1
            continue

        logger.info(f"[{idx}/{len(targets)}] 详情: {rec['product_id']}")
        detail_page = None
        try:
            detail_page = context.new_page()
            detail_page.goto(url, wait_until="domcontentloaded", timeout=60000)
            human_delay(bh["detail_delay_min"], bh["detail_delay_max"])

            if not handle_captcha(
                detail_page,
                log_dir,
                tag=f"detail_{rec['product_id']}",
                unattended=unattended,
                wait_min=captcha_wait[0],
                wait_max=captcha_wait[1],
                max_retry=2,
            ):
                logger.warning("验证未解除，跳过该详情页")
                failed += 1
                continue

            scroll_to_bottom(detail_page, 3, 0.6, 1.4)
            extra = extract_detail(detail_page, rec["product_id"])
            merge(rec, extra)
            rec["detail_done"] = "1"
            store.upsert_many([rec])  # 逐条落库，避免中途断掉全丢
            excel_path = sync_excel(store, out_dir, keyword, excel_path)
            done += 1
        except Exception as exc:  # noqa: BLE001
            logger.error(f"详情页失败 {rec['product_id']}: {exc}")
            failed += 1
            if detail_page:
                dump_failure(detail_page, log_dir, tag=f"detail_{rec['product_id']}")
        finally:
            close_page_safely(detail_page)
    logger.info(f"详情页完成: 成功 {done} / 跳过 {skipped} / 失败 {failed}")
    return excel_path


# ---------------- 主流程 ----------------


def main() -> int:
    args = parse_args()
    cfg = load_config()

    setup_logger(cfg["logging"]["dir"], cfg["logging"]["level"])
    bcfg = cfg["browser"]
    scfg = cfg["search"]
    bh = cfg["behavior"]

    keyword = args.keyword or scfg["keyword"]
    max_items = args.max_items or scfg.get("max_items", 500)
    max_pages = args.pages or scfg.get("max_pages", 20)
    fetch_detail = not args.no_detail and scfg.get("fetch_detail", False)
    detail_limit = (
        args.detail_limit if args.detail_limit is not None else scfg.get("detail_limit", 0)
    )
    fetch_contact = not args.no_contact and (
        args.contact or scfg.get("fetch_contact", True)
    )
    contact_limit = (
        args.contact_limit
        if args.contact_limit is not None
        else scfg.get("contact_limit", 0)
    )
    unattended = (args.unattended or bh.get("unattended", False)) and not args.attended
    login_wait = int(bh.get("login_wait_seconds", 300))
    log_dir = cfg["logging"]["dir"]
    captcha_wait = (bh.get("captcha_wait_min", 60.0), bh.get("captcha_wait_max", 120.0))
    captcha_retry = int(bh.get("captcha_max_retry", 3))
    # 登录阶段的验证码：不在登录页死等，1 轮不通过就交给外层「关浏览器→等几分钟→重开」
    login_captcha_retry = int(bh.get("login_captcha_retry", 1))
    # 无人值守时登录失败后的浏览器级重试
    login_browser_retries = int(bh.get("login_browser_retries", 3))
    login_retry_wait = (
        float(bh.get("login_retry_wait_min", 180.0)),
        float(bh.get("login_retry_wait_max", 300.0)),
    )
    # 联系方式阶段：浏览器意外关闭（Chrome 崩溃/被关）时的自愈次数与重启前等待
    contact_browser_revives = int(bh.get("contact_browser_revives", 5))
    contact_revive_wait = (
        float(bh.get("contact_revive_wait_min", 20.0)),
        float(bh.get("contact_revive_wait_max", 40.0)),
    )
    # 列表阶段：浏览器意外关闭时的自愈次数（2026-12-12 新增，缺口 1）
    list_browser_revives = int(bh.get("list_browser_revives", 3))
    # 是否每个商家/每页开始前主动探活（2026-12-12 新增，缺口 3）
    enable_probe = bool(bh.get("browser_probe", True))
    quit_browser = args.quit_browser or (not args.keep_browser and bcfg.get("quit_on_exit", False))

    logger.info("=" * 60)
    logger.info(f"关键词: {keyword} | 列表上限: {max_items} 条 | 最多翻页: {max_pages}")
    logger.info(
        f"联系方式: {'是' if fetch_contact else '否'}"
        + (f"（上限 {contact_limit} 个商家）" if fetch_contact and contact_limit else "")
    )
    logger.info(f"详情页: {'是' if fetch_detail else '否'} | 无人值守: {'是' if unattended else '否'}")
    if unattended:
        logger.info(
            "无人值守：全程不会等待键盘输入；遇验证码自动等待复查，"
            "仍不通过则跳过当前条目/阶段，已采数据照常落库"
        )
    logger.info("=" * 60)

    # 运行期阻止系统自动睡眠：人离开后锁屏，超过电源计划的 15 分钟会进 S3 待机，
    # 进程被冻结、CDP 断连，脚本直接退出。这里只挡「睡眠」，锁屏和显示器熄灭照常。
    # 进程结束（含被强杀）后请求自动失效，不改任何全局电源设置。
    # config.yaml 的 behavior.prevent_sleep 可关闭。
    keep_awake = KeepAwake()
    if bh.get("prevent_sleep", True):
        keep_awake.start()
    else:
        logger.info("已按配置关闭防睡眠（behavior.prevent_sleep=false）")

    # 采集期间是否最小化浏览器窗口：无人值守时默认最小化（不抢焦点），
    # 有人值守（可能要人工拖滑块）默认保持可见；--show-window 可强制可见。
    minimize_on_connect = bool(unattended) and not args.show_window
    bm = BrowserManager(
        bcfg["chrome_path"],
        bcfg["user_data_dir"],
        bcfg["debug_port"],
        minimize_on_connect=minimize_on_connect,
    )
    if minimize_on_connect:
        logger.info("已开启采集期窗口最小化：浏览器在后台运行，不遮挡桌面、不抢焦点")
    store = Store(cfg["output"]["db"])
    # 旧版本升级：把产品表里已有的联系方式聚合进商家表，重跑时不重复采
    store.backfill_suppliers_from_products()
    sniffer = ApiSniffer()

    try:
        browser, context = bm.connect()
        page = bm.get_page()

        # 清理上次遗留的 IM 窗口，避免拖慢本次运行
        bm.close_extra_pages(keep=page)

        # ---- 登录：先打开主页检查登录态，未登录就自动点「登录」完成登录 ----
        # 无人值守时若撞上滑块验证：不放弃，优雅关浏览器 → 等几分钟 → 重开再登录
        context, page = login_with_browser_retry(
            bm,
            context,
            page,
            login_wait,
            log_dir=log_dir,
            unattended=unattended,
            captcha_wait=captcha_wait,
            captcha_retry=captcha_retry,
            login_captcha_retry=login_captcha_retry,
            browser_retries=login_browser_retries,
            retry_wait=login_retry_wait,
        )
        if page is None:
            return 1

        # 登录后页面可能已变化，重新挂上接口监听
        sniffer.attach(page)

        if args.check:
            logger.info(f"当前页面: {page.url}")
            logger.info("登录态检查完成，退出（未采集）")
            return 0

        # ---- 阶段一：搜索 + 列表采集 ----
        # 断点优化（2026-12-19 用户要求）：停止后重试原本每次都从搜索第 1 页重采，
        # collect_list 的计数只认本次进程内存里的记录，不知道库里已经攒了多少，
        # 于是产品数越滚越多、远超上限，还重复爬页浪费大量时间。
        # 现在：库里该产品已达本次上限 → 跳过搜索+翻页，直接用库中数据进联系方式阶段。
        # 需要强制重爬商品时加 --force-list。
        # 探活回调（缺口 3）：每页 / 每个商家开始前先确认浏览器还在，不等它报错。
        # 阶段二采联系方式也要用它，所以定义在 skip_list 判断之外。
        probe = make_browser_probe(bm) if enable_probe else None
        if probe is None:
            logger.info("已按配置关闭主动探活（behavior.browser_probe=false）")

        list_state: dict[str, str] = {"excel": ""}
        records: list[dict] = []
        db_count = store.count_records(keyword)
        skip_list = (not args.force_list) and db_count >= max_items
        if skip_list:
            records = store.all_records(keyword)
            logger.success(
                f"库中「{keyword}」已有 {db_count} 条产品（≥ 本次上限 {max_items}）："
                f"跳过商品采集，直接用库中 {len(records)} 条已有产品进入联系方式阶段"
                "（如需强制重爬商品请加 --force-list）"
            )

        if not skip_list:
            # 搜索只走首页搜索框（逐字输入 + 回车），不做 URL 直跳
            if not do_search(page, keyword, bh["delay_min"], bh["delay_max"]):
                logger.error("搜索未完成，终止（不做 URL 直跳，避免触发风控）")
                return 2
            human_delay(bh["delay_min"], bh["delay_max"])
            try:
                page.wait_for_load_state("domcontentloaded", timeout=60000)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"等待搜索页加载超时: {str(exc)[:80]}")

            # 结果页也要确认登录态：搜索页有时会掉登录，掉了就自动登录再搜一次
            if not check_login(page):
                logger.warning("搜索结果页显示未登录 —— 自动登录后重新搜索")
                context, page = login_with_browser_retry(
                    bm,
                    context,
                    page,
                    login_wait,
                    log_dir=log_dir,
                    unattended=unattended,
                    captcha_wait=captcha_wait,
                    captcha_retry=captcha_retry,
                    login_captcha_retry=login_captcha_retry,
                    browser_retries=login_browser_retries,
                    retry_wait=login_retry_wait,
                )
                if page is None:
                    logger.error("未登录，终止采集")
                    return 1
                sniffer.attach(page)
                if not do_search(page, keyword, bh["delay_min"], bh["delay_max"]):
                    logger.error("重新搜索未完成，终止")
                    return 2
                human_delay(bh["delay_min"], bh["delay_max"])

            # 每翻完一页就落库 + 同步 Excel（2026-12-05 用户要求：不能等全部弄完才入库）
            def persist_page(new_recs: list[dict], page_num: int) -> None:
                """列表阶段的增量落库回调：产品 + 商家一起写，再同步一次 Excel。"""
                store.upsert_many(new_recs)
                sups, _ = aggregate_suppliers(new_recs)
                store.upsert_suppliers(sups, preserve_contact=True)
                path = sync_excel(store, cfg["output"]["dir"], keyword, list_state["excel"])
                list_state["excel"] = path
                logger.info(f"第 {page_num} 页已落库并同步 Excel（累计库内 {len(new_recs)} 条新增）: {path}")

            # 列表阶段自愈回调（缺口 1）：重启 → 重新登录 → 重新搜索 → 快进回当前页
            list_reviver = make_list_reviver(
                bm,
                keyword=keyword,
                bh=bh,
                log_dir=log_dir,
                login_wait=login_wait,
                unattended=unattended,
                captcha_wait=captcha_wait,
                captcha_retry=captcha_retry,
                login_captcha_retry=login_captcha_retry,
                browser_retries=login_browser_retries,
                retry_wait=login_retry_wait,
                wait=contact_revive_wait,
            )

            records, context, page, sniffer = collect_list(
                page,
                sniffer,
                keyword,
                bh,
                max_items,
                max_pages,
                cfg["logging"]["dir"],
                unattended,
                on_page=persist_page,
                context=context,
                probe=probe,
                revive=list_reviver,
                max_revives=list_browser_revives,
            )

            if args.sniff:
                sniffer.summary()

        if not records:
            # 本次一页都没采到，但库里可能有上次中断前落下的数据 —— 优先用库里的继续
            records = store.all_records(keyword)
            if records:
                logger.warning(
                    f"本次未采到新数据，改用数据库里已有的 {len(records)} 条继续后续步骤"
                )
            else:
                logger.error("没有采集到任何数据")
                dump_failure(page, cfg["logging"]["dir"], tag="no_data")
                return 2

        # 收尾：全量再落一次（逐页落库的兜底），并沿用增量同步用的那个 Excel 文件
        store.upsert_many(records)
        suppliers, by_url = aggregate_suppliers(records)
        store.upsert_suppliers(suppliers, preserve_contact=True)
        no_url = len(records) - sum(len(v) for v in by_url.values())
        logger.info(
            f"列表数据已落库：{len(records)} 个产品 → {len(suppliers)} 个去重商家"
            + (f"（另有 {no_url} 个产品没有商家主页，无法采联系方式）" if no_url else "")
        )
        checkpoint_excel = store.export_excel(
            cfg["output"]["dir"], keyword, file_path=list_state["excel"] or None
        )

        # ---- 阶段二：联系方式 ----
        excel = checkpoint_excel
        if fetch_contact and suppliers:
            reviver = make_browser_reviver(
                bm,
                log_dir=log_dir,
                login_wait=login_wait,
                unattended=unattended,
                captcha_wait=captcha_wait,
                captcha_retry=captcha_retry,
                login_captcha_retry=login_captcha_retry,
                browser_retries=login_browser_retries,
                retry_wait=login_retry_wait,
                wait=contact_revive_wait,
            )
            # 浏览器自愈后 context 会变，后续阶段必须用返回值里最新的那个
            excel, context = collect_contacts(
                context,
                store,
                suppliers,
                by_url,
                keyword,
                bh,
                cfg["logging"]["dir"],
                contact_limit,
                args.force_contact,
                unattended,
                out_dir=cfg["output"]["dir"],
                excel_path=excel,
                revive=reviver,
                max_revives=contact_browser_revives,
                probe=probe,
            )
        elif fetch_contact:
            logger.warning("列表里没有可用的商家主页，跳过联系方式采集")

        # ---- 详情页（可选）----
        if fetch_detail:
            excel = collect_details(
                context,
                store,
                records,
                bh,
                cfg["logging"]["dir"],
                detail_limit,
                args.force_detail,
                unattended,
                keyword=keyword,
                out_dir=cfg["output"]["dir"],
                excel_path=excel,
            )

        # ---- 最终导出 ----
        # 采集过程中已经逐条同步过 Excel；这里只做一次收尾全量刷新，
        # 保证表格内容和数据库完全一致（并把路径统一成最终那份）。
        if fetch_contact or fetch_detail:
            excel = store.export_excel(
                cfg["output"]["dir"], keyword, file_path=excel or None
            )
        else:
            excel = checkpoint_excel

        logger.info("=" * 60)
        logger.success(f"完成！产品 {len(records)} 条 / 商家 {len(suppliers)} 个")
        if excel:
            logger.success(f"Excel: {excel}（sheet1 商家汇总 / sheet2 产品明细）")
        logger.info(f"数据库: {cfg['output']['db']}")
        logger.info("=" * 60)
        return 0

    except KeyboardInterrupt:
        logger.warning("用户中断（已采数据均已落库）")
        return 130
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"运行出错: {exc}")
        try:
            page = bm.get_page()
            dump_failure(page, cfg["logging"]["dir"], tag="crash")
        except Exception:  # noqa: BLE001
            pass
        return 1
    finally:
        # 收尾：先关脚本自己开的窗口，再优雅退出浏览器（不弹「未正确关闭」）
        try:
            bm.close_extra_pages()
        except Exception:  # noqa: BLE001
            pass
        bm.close(quit_browser=quit_browser)
        # 最后恢复系统默认睡眠策略（正常结束 / 异常 / Ctrl+C 都会走到这里）
        keep_awake.stop()


if __name__ == "__main__":
    sys.exit(main())

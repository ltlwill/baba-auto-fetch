"""限速与熔断：让采集节奏接近真人，异常时主动停下来保护账号。

设计原则：
  - 慢比快划算：一次风控/封号 = 整条链路报废
  - 宁可少采几个，也不能把账号搞坏
  - 出问题要「停下来」，不要「硬刚」
"""
from __future__ import annotations

import random
import time

from loguru import logger

from core.actions import human_delay


class RateGuard:
    """联系方式采集阶段的节奏控制 + 熔断。"""

    def __init__(self, behavior: dict) -> None:
        self.behavior = behavior
        self.consecutive_failures = 0
        self.captcha_hits = 0
        self.total_done = 0

        self.max_consecutive_failures = int(behavior.get("max_consecutive_failures", 5))
        self.max_captcha_hits = int(behavior.get("max_captcha_hits", 3))
        self.rest_every = int(behavior.get("rest_every", 10))
        self.rest_min = float(behavior.get("rest_min", 60))
        self.rest_max = float(behavior.get("rest_max", 120))
        self.delay_min = float(behavior.get("contact_delay_min", 12))
        self.delay_max = float(behavior.get("contact_delay_max", 22))

    # ---------- 状态反馈 ----------

    def on_success(self) -> None:
        self.consecutive_failures = 0
        self.total_done += 1

    def on_failure(self, status: str) -> None:
        self.consecutive_failures += 1
        self.total_done += 1
        logger.warning(
            f"连续失败 {self.consecutive_failures}/{self.max_consecutive_failures}: {status}"
        )

    def on_captcha(self) -> None:
        """触发验证码：计数 + 额外冷却，让风控热度降下来。"""
        self.captcha_hits += 1
        cool = random.uniform(self.rest_min, self.rest_max)
        logger.warning(
            f"累计触发验证 {self.captcha_hits}/{self.max_captcha_hits}，额外冷却 {cool:.0f} 秒"
        )
        time.sleep(cool)

    # ---------- 决策 ----------

    def should_stop(self) -> bool:
        if self.captcha_hits >= self.max_captcha_hits:
            logger.error(
                f"已累计触发 {self.captcha_hits} 次验证，达到上限，"
                "为保护账号停止本阶段（已采数据已落盘）"
            )
            return True
        if self.consecutive_failures >= self.max_consecutive_failures:
            logger.error(
                f"连续失败 {self.consecutive_failures} 次，达到上限，"
                "可能页面结构变化或被限流，停止本阶段（已采数据已落盘）"
            )
            return True
        return False

    # ---------- 节奏 ----------

    def between_items(self) -> None:
        """两条之间的常规停顿。"""
        human_delay(self.delay_min, self.delay_max)

        if self.rest_every > 0 and self.total_done > 0 and self.total_done % self.rest_every == 0:
            rest = random.uniform(self.rest_min, self.rest_max)
            logger.info(f"已连续处理 {self.total_done} 个商家，长休息 {rest:.0f} 秒（模拟人中途离开）")
            time.sleep(rest)

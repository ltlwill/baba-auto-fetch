"""日志与失败留证。"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from loguru import logger


def setup_logger(log_dir: str, level: str = "INFO") -> None:
    """配置 loguru：控制台 + 文件双输出。"""
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    logger.remove()
    logger.add(
        sys.stdout,
        level=level,
        format="<green>{time:HH:mm:ss}</green> | <level>{level: <7}</level> | {message}",
    )
    logger.add(
        log_path / "run_{time:YYYY-MM-DD}.log",
        level="DEBUG",
        rotation="10 MB",
        retention="14 days",
        encoding="utf-8",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <7} | {name}:{line} | {message}",
    )


def dump_failure(page, log_dir: str, tag: str = "fail") -> str | None:
    """异常时截图 + 记录当前 URL，方便回溯问题。"""
    try:
        shot_dir = Path(log_dir) / "screenshots"
        shot_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        shot_path = shot_dir / f"{tag}_{stamp}.png"
        page.screenshot(path=str(shot_path), full_page=False)
        logger.error(f"失败截图已保存: {shot_path}")
        logger.error(f"失败时 URL: {page.url}")
        return str(shot_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"截图失败: {exc}")
        return None

"""运行期阻止系统自动睡眠（Windows）。

背景（2026-12-05 实测本机）：
  电源方案「平衡」，插电「进入睡眠」= 15 分钟、「进入显示器关闭」= 5 分钟。
  人离开后锁屏，Windows 仍按「无输入」计时，15 分钟后整机进 S3 待机，
  Chrome 进程被冻结、网络断开、CDP 握手超时 → 脚本直接异常退出。

锁屏本身不影响（不杀进程、CDP 走 127.0.0.1 回环），所以这里只挡「睡眠」，
**不阻止锁屏，也不阻止显示器关闭**（省电，且对自动化没有副作用）。

做法：调用 kernel32 的 SetThreadExecutionState
  - 开启：ES_CONTINUOUS | ES_SYSTEM_REQUIRED  → 进程存活期间系统不进入睡眠
  - 关闭：ES_CONTINUOUS                       → 撤销本进程之前的所有请求
ES_CONTINUOUS 的语义是「状态持续生效直到下次调用」，因此
  - 脚本正常结束 / 异常退出 / 被 Ctrl+C 打断 → 都会走 __exit__ 撤销
  - 进程被强杀（任务管理器结束）→ 请求随进程一起消失，**不会残留**在系统里
  - 不修改任何全局电源设置（powercfg 未被触碰），屏幕照常 5 分钟熄灭

非 Windows 平台自动降级为无操作（no-op），不影响跨平台调试。
"""
from __future__ import annotations

import sys

from loguru import logger

# Windows SetThreadExecutionState 标志位
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002  # 本项目故意不用：允许显示器正常熄灭


class KeepAwake:
    """上下文管理器：with 块内阻止系统睡眠，退出时恢复。

    用法：
        with KeepAwake():
            ...长时间采集...
    """

    def __init__(self, prevent_display_sleep: bool = False) -> None:
        # 默认只挡系统睡眠；显式传 True 才会连显示器一起保持点亮
        self.prevent_display_sleep = prevent_display_sleep
        self._active = False
        self._kernel32 = None

    # ---------- 内部 ----------

    def _resolve(self):
        """取 kernel32（仅 Windows 可用）。"""
        if self._kernel32 is not None:
            return self._kernel32
        if not sys.platform.startswith("win"):
            return None
        try:
            import ctypes

            self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"加载 kernel32 失败，跳过防睡眠: {str(exc)[:80]}")
            self._kernel32 = None
        return self._kernel32

    # ---------- 生命周期 ----------

    def start(self) -> bool:
        """开始阻止睡眠。返回是否真正生效。"""
        kernel32 = self._resolve()
        if kernel32 is None:
            logger.debug("非 Windows 环境，跳过防睡眠")
            return False

        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        if self.prevent_display_sleep:
            flags |= ES_DISPLAY_REQUIRED

        try:
            result = kernel32.SetThreadExecutionState(flags)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"防睡眠设置失败（不影响采集，但可能被系统睡眠打断）: {str(exc)[:80]}")
            return False

        if not result:
            logger.warning("防睡眠设置被系统拒绝（不影响采集，但可能被系统睡眠打断）")
            return False

        self._active = True
        logger.info(
            "已开启防睡眠：运行期间系统不会自动睡眠"
            + ("（含显示器）" if self.prevent_display_sleep else "（显示器仍会正常熄灭，锁屏不受影响）")
        )
        return True

    def stop(self) -> None:
        """撤销防睡眠请求，幂等。"""
        if not self._active:
            return
        kernel32 = self._resolve()
        self._active = False
        if kernel32 is None:
            return
        try:
            kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            logger.info("已恢复系统默认睡眠策略")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"恢复睡眠策略失败（进程退出后自动失效）: {str(exc)[:80]}")

    # ---------- 上下文协议 ----------

    def __enter__(self) -> "KeepAwake":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.stop()
        return False  # 不吞异常

"""任务队列 + 子进程管理 + 日志读取。

设计要点（2026-12-12）：
  - **零第三方依赖**：只用标准库。之前 Python 环境被重置过一次（pyyaml / playwright /
    openpyxl / loguru 全丢过），UI 层再引依赖的话，下次环境一重置连界面都起不来。
  - **串行队列**：三个任务共用同一个专用 Chrome Profile、同一个 9222 调试端口、同一个
    SQLite，并行只会互相抢资源。所以同一时刻只允许一个 main.py 在跑。
  - **停止只杀子进程，不动 Chrome**：专用 Chrome 留着，下次任务 bm.connect() 直接复用。
  - 任务状态落盘 data/tasks.json（原子写），服务重启后历史任务还在；
    服务重启时仍标着「运行中」的任务改标「被中断」，可以一键重试。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASKS_FILE = ROOT / "data" / "tasks.json"
LOG_DIR = ROOT / "logs" / "tasks"
MAIN_SCRIPT = ROOT / "main.py"

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
STOPPED = "stopped"
INTERRUPTED = "interrupted"

# 日志尾部出现这些字样，说明任务不是正常跑完的（退出码可能是 0）
_EARLY_STOP_HINTS = (
    "触发熔断",
    "未登录，终止",
    "登录失败",
    "搜索未完成",
    "没有采集到任何数据",
    "运行出错",
)
# main.py 正常收尾时打印的是「完成！产品 X 条 / 商家 Y 个」（2026-12-12 儿童手表实测：
# 原来只认「全部完成 / 任务完成」，导致正常跑完的任务被误判成失败）
_DONE_HINTS = ("完成！产品", "全部完成", "任务完成")


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def safe_keyword(keyword: str) -> str:
    """和 core/store.py 的导出目录名保持一致。"""
    return "".join(c if c.isalnum() else "_" for c in keyword)[:40] or "all"


def auto_pages(max_items: int) -> int:
    """按商品上限估算要翻多少页。

    实测每页新增 60–79 条（毛绒玩具 1000 条用了 16 页），按每页 50 条保守估算再留 5 页余量。
    """
    return min(100, max(20, max_items // 50 + 5))


class TaskManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tasks: list[dict] = []
        self._procs: dict[str, subprocess.Popen] = {}
        self._stop_flags: set[str] = set()
        self._wake = threading.Event()
        self._load()
        self._worker = threading.Thread(target=self._loop, name="task-worker", daemon=True)
        self._worker.start()

    # ---------------- 落盘 ----------------

    def _load(self) -> None:
        if not TASKS_FILE.exists():
            return
        try:
            data = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = []
        if not isinstance(data, list):
            data = []
        changed = False
        for task in data:
            # 服务重启时不可能还有任务在跑（子进程已随服务退出）
            if task.get("status") == RUNNING:
                task["status"] = INTERRUPTED
                task["note"] = "服务重启，任务被中断（已采数据都在，可重试续采）"
                task["pid"] = None
                changed = True
        self._tasks = data
        if changed:
            self._save()

    def _save(self) -> None:
        TASKS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = TASKS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._tasks, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, TASKS_FILE)

    # ---------------- 对外接口 ----------------

    def list_tasks(self) -> list[dict]:
        with self._lock:
            return [dict(t) for t in self._tasks]

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            for t in self._tasks:
                if t["id"] == task_id:
                    return dict(t)
        return None

    def running_task(self) -> dict | None:
        with self._lock:
            for t in self._tasks:
                if t.get("status") == RUNNING:
                    return dict(t)
        return None

    def add(self, keyword: str, max_items: int, contact: bool, unattended: bool) -> dict:
        keyword = keyword.strip()
        if not keyword:
            raise ValueError("关键词不能为空")
        max_items = max(1, min(int(max_items), 20000))
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        task_id = f"{stamp}_{uuid.uuid4().hex[:4]}"
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        task = {
            "id": task_id,
            "keyword": keyword,
            "max_items": max_items,
            "pages": auto_pages(max_items),
            "contact": bool(contact),
            "unattended": bool(unattended),
            # 重采（done 任务的「重采」按钮）会置 True → build_command 加 --force-list，
            # 强制从头爬商品、不受「已达上限跳过列表」优化影响。默认 False = 普通续采。
            "force_list": False,
            "status": QUEUED,
            "pid": None,
            "log_path": str(LOG_DIR / f"{task_id}.log"),
            "created_at": now_str(),
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "note": "",
        }
        with self._lock:
            self._tasks.append(task)
            self._save()
        self._wake.set()
        return dict(task)

    def stop(self, task_id: str) -> dict:
        with self._lock:
            task = next((t for t in self._tasks if t["id"] == task_id), None)
            if not task:
                raise KeyError(task_id)
            if task["status"] == QUEUED:
                task["status"] = STOPPED
                task["note"] = "排队中被取消（任务记录保留，可随时重试）"
                task["finished_at"] = now_str()
                self._save()
                return dict(task)
            if task["status"] != RUNNING:
                raise ValueError("只有排队中或运行中的任务可以停止")
            self._stop_flags.add(task_id)
            proc = self._procs.get(task_id)
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        return self.get(task_id) or {}

    def retry(self, task_id: str, force: bool = False) -> dict:
        """把任务重新排队。

        force=True（已完成任务的「重采」）：加 --force-list，强制从头爬商品，
        即使库里已达上限也不跳过列表阶段；force=False（普通重试/开始）：续采语义，
        已达上限会跳过商品采集、直接进入联系方式阶段。
        """
        with self._lock:
            task = next((t for t in self._tasks if t["id"] == task_id), None)
            if not task:
                raise KeyError(task_id)
            if task["status"] in (QUEUED, RUNNING):
                raise ValueError("任务还在排队或运行中")
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            task["status"] = QUEUED
            task["log_path"] = str(LOG_DIR / f"{task_id}_{stamp}.log")
            task["started_at"] = None
            task["finished_at"] = None
            task["exit_code"] = None
            task["pid"] = None
            task["force_list"] = bool(force)
            task["note"] = (
                "重新排队（重采：强制从头爬商品，加 --force-list）" if force
                else "重新排队（续采：已达上限会跳过商品采集，已采商家自动跳过）"
            )
            self._save()
        self._wake.set()
        return dict(task)

    def remove(self, task_id: str) -> None:
        """删除任务记录。

        运行中的任务会**先停止再删除**（2026-12-12 用户要求队列要有「删除」按钮，
        原来运行中只能先点停止、再点移除，两步）。已采数据逐页落库，删除不受影响。
        """
        with self._lock:
            idx = next((i for i, t in enumerate(self._tasks) if t["id"] == task_id), None)
            if idx is None:
                raise KeyError(task_id)
            proc = None
            if self._tasks[idx]["status"] == RUNNING:
                self._stop_flags.add(task_id)
                proc = self._procs.get(task_id)

        # 终止子进程放在锁外做（和 stop() 一样，避免长时间持锁）
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

        with self._lock:
            idx = next((i for i, t in enumerate(self._tasks) if t["id"] == task_id), None)
            if idx is None:
                return  # 等待子进程退出的间隙里已经被别处删掉了
            self._tasks.pop(idx)
            self._save()

    def read_log(self, task_id: str, offset: int = 0) -> dict:
        task = self.get(task_id)
        if not task:
            raise KeyError(task_id)
        path = Path(task["log_path"])
        if not path.exists():
            return {"text": "", "offset": 0, "size": 0}
        size = path.stat().st_size
        offset = max(0, min(int(offset), size))
        with path.open("rb") as fh:
            fh.seek(offset)
            raw = fh.read()
        return {
            "text": raw.decode("utf-8", errors="replace"),
            "offset": offset + len(raw),
            "size": size,
        }

    # ---------------- 队列执行 ----------------

    def build_command(self, task: dict) -> list[str]:
        cmd = [
            sys.executable,
            str(MAIN_SCRIPT),
            "-k",
            task["keyword"],
            "--max-items",
            str(task["max_items"]),
            "--pages",
            str(task["pages"]),
        ]
        cmd.append("--contact" if task["contact"] else "--no-contact")
        cmd.append("--unattended" if task["unattended"] else "--attended")
        if task.get("force_list"):
            cmd.append("--force-list")
        return cmd

    def _loop(self) -> None:
        while True:
            task = None
            with self._lock:
                for t in self._tasks:
                    if t["status"] == QUEUED:
                        task = t
                        break
            if task is None:
                self._wake.wait(timeout=2)
                self._wake.clear()
                continue
            self._run(task)

    def _run(self, task: dict) -> None:
        task_id = task["id"]
        log_path = Path(task["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = self.build_command(task)

        env = dict(os.environ)
        # Windows 下子进程 stdout 默认 GBK，中文日志会乱码
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"

        with self._lock:
            task["status"] = RUNNING
            task["started_at"] = now_str()
            task["note"] = ""
            self._save()

        header = (
            f"=== 任务 {task_id} ===\n"
            f"关键词: {task['keyword']} | 商品上限: {task['max_items']} | 翻页上限: {task['pages']}\n"
            f"联系方式: {'是' if task['contact'] else '否'} | 无人值守: {'是' if task['unattended'] else '否'}\n"
            f"命令: {' '.join(cmd)}\n"
            f"开始: {task['started_at']}\n"
            + "=" * 60
            + "\n"
        )
        exit_code = None
        error = ""
        try:
            with log_path.open("ab") as fh:
                fh.write(header.encode("utf-8"))
                fh.flush()
                kwargs = {}
                if os.name == "nt":
                    kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW，不弹黑窗口
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(ROOT),
                    env=env,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    **kwargs,
                )
                with self._lock:
                    self._procs[task_id] = proc
                    task["pid"] = proc.pid
                    self._save()
                exit_code = proc.wait()
        except Exception as exc:  # noqa: BLE001
            error = str(exc)[:200]

        tail = ""
        try:
            with log_path.open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 4000))
                tail = fh.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

        with self._lock:
            self._procs.pop(task_id, None)
            user_stopped = task_id in self._stop_flags
            self._stop_flags.discard(task_id)
            task["finished_at"] = now_str()
            task["exit_code"] = exit_code
            task["pid"] = None
            if user_stopped:
                task["status"] = STOPPED
                task["note"] = "手动停止（已采数据均已落库，可重试续采）"
            elif error:
                task["status"] = FAILED
                task["note"] = f"启动失败: {error}"
            elif exit_code == 0 and any(h in tail for h in _DONE_HINTS):
                task["status"] = DONE
                task["note"] = "正常完成"
            else:
                task["status"] = FAILED
                hint = next((h for h in _EARLY_STOP_HINTS if h in tail), "")
                task["note"] = (
                    f"提前结束（退出码 {exit_code}）" + (f"：{hint}" if hint else "")
                )
            self._save()

    def shutdown(self) -> None:
        """服务退出时不强杀正在跑的任务 —— 留给它自己跑完更安全。"""
        self._wake.set()

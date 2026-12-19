"""采集控制台本地服务（标准库 http.server，零第三方依赖）。

只做三件事：拼命令启子进程（交给 ui/tasks.py）、读日志文件、**只读**查数据库。
采集逻辑（拟人延迟、逐页落库、浏览器自愈、熔断）全部在 main.py / core 里，这里一行不碰。

数据库用 `file:...?mode=ro` 只读连接：不跟正在跑的采集进程抢写锁，查询带 timeout=5。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ui.tasks import TaskManager, safe_keyword  # noqa: E402

UI_DIR = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.yaml"

# ---------------- 配置读取（不强依赖 pyyaml）----------------


def _read_config() -> dict:
    """优先用 pyyaml；没有就退化成正则只取需要的几个键（UI 不该因为缺依赖起不来）。"""
    text = CONFIG_FILE.read_text(encoding="utf-8") if CONFIG_FILE.exists() else ""
    try:
        import yaml  # noqa: PLC0415

        return yaml.safe_load(text) or {}
    except Exception:  # noqa: BLE001
        def grab(key: str, default: str) -> str:
            m = re.search(rf"^\s*{key}:\s*[\"']?([^\"'\n#]+)", text, re.M)
            return m.group(1).strip() if m else default

        return {
            "browser": {"debug_port": int(grab("debug_port", "9222"))},
            "output": {
                "dir": grab("dir", str(ROOT / "data")),
                "db": grab("db", str(ROOT / "data" / "alibaba.db")),
            },
        }


CFG = _read_config()
DB_PATH = Path(CFG.get("output", {}).get("db", ROOT / "data" / "alibaba.db"))
OUT_DIR = Path(CFG.get("output", {}).get("dir", ROOT / "data"))
DEBUG_PORT = int(CFG.get("browser", {}).get("debug_port", 9222))

MANAGER = TaskManager()

# ---------------- 排序白名单（绝不拼用户输入）----------------

# 商家表：前端传的 sort -> SQL 表达式
SUPPLIER_SORT = {
    "contact_phone": "contact_phone",
    "contact_email": "contact_email",
    "contact_status": "contact_status",
    "supplier_name": "supplier_name",
    "keyword": "keyword",
    "product_count": "CAST(COALESCE(NULLIF(product_count,''),'0') AS INTEGER)",
}
PRODUCT_SORT = {
    "title": "title",
    "price": "price",
    "supplier_name": "supplier_name",
    "keyword": "keyword",
    "contact_status": "contact_status",
    "sold_count": "CAST(COALESCE(NULLIF(sold_count,''),'0') AS INTEGER)",
}
DEFAULT_SIZE = 20
MAX_SIZE = 200


def db_connect() -> sqlite3.Connection:
    if not DB_PATH.exists():
        raise FileNotFoundError(f"数据库不存在: {DB_PATH}")
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def order_clause(expr: str, order: str) -> str:
    """空值固定排最后；同值用 rowid 兜底，保证翻页不重不漏。"""
    direction = "DESC" if order == "desc" else "ASC"
    return (
        f"ORDER BY CASE WHEN ({expr}) IS NULL OR ({expr})='' THEN 1 ELSE 0 END ASC, "
        f"{expr} {direction}, rowid {direction}"
    )


# ---------------- 查询 ----------------


def query_suppliers(params: dict, export_mode: bool = False) -> dict:
    keyword = (params.get("keyword") or "").strip()
    status = (params.get("status") or "").strip()
    q = (params.get("q") or "").strip()
    sort = (params.get("sort") or "time").strip()
    order = "asc" if (params.get("order") or "desc").lower() == "asc" else "desc"
    page = max(1, int(params.get("page") or 1))
    size = max(1, min(int(params.get("size") or DEFAULT_SIZE), MAX_SIZE))

    conn = db_connect()
    try:
        cols = table_columns(conn, "suppliers")
        has_contact_at = "contact_at" in cols
        time_expr = (
            "COALESCE(NULLIF(contact_at,''), NULLIF(crawled_at,''), '')"
            if has_contact_at
            else "COALESCE(NULLIF(crawled_at,''), '')"
        )
        sort_expr = time_expr if sort in ("time", "crawled_at", "contact_at") else SUPPLIER_SORT.get(sort)
        effective_sort = sort
        if sort_expr is None:
            sort_expr = time_expr
            effective_sort = "time"

        where, args = [], []
        if keyword:
            where.append("keyword = ?")
            args.append(keyword)
        if status:
            if status == "未采集":
                where.append("(contact_status IS NULL OR contact_status = '' OR contact_status = '未采集')")
            else:
                where.append("contact_status = ?")
                args.append(status)
        if q:
            where.append(
                "(supplier_name LIKE ? OR contact_email LIKE ? OR contact_phone LIKE ? OR supplier_url LIKE ?)"
            )
            args.extend([f"%{q}%"] * 4)
        where_sql = f"WHERE {' AND '.join(where)}" if where else ""

        total = conn.execute(f"SELECT COUNT(*) FROM suppliers {where_sql}", args).fetchone()[0]
        select_cols = [
            "supplier_name",
            "supplier_url",
            "keyword",
            "contact_email",
            "contact_phone",
            "contact_status",
            "product_count",
            "supplier_location",
            "supplier_years",
            "crawled_at",
        ]
        if has_contact_at:
            select_cols.append("contact_at")
        # 导出模式取全部列（含 supplier_id 等页面不显示的字段），页面模式只取用到的列
        select_sql = "*" if export_mode else f"{', '.join(select_cols)}, {time_expr} AS time_display"
        sql = f"SELECT {select_sql} FROM suppliers {where_sql} {order_clause(sort_expr, order)}"
        if export_mode:
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        else:
            rows = [dict(r) for r in conn.execute(
                sql + " LIMIT ? OFFSET ?", [*args, size, (page - 1) * size]).fetchall()]
        for row in rows:
            row.setdefault("contact_at", "")
            # 只有库里有 contact_at 列时才判断「仅列表」。
            # 正式库还没迁移（下次跑任务才自动加列）时，这一列不存在，
            # 这时候时间一律是列表时间，不能因为「没有 contact_at」就误标成「仅列表」——
            # 那些行其实早就采到联系方式了。
            row["time_list_only"] = bool(
                has_contact_at and row.get("time_display") and not (row.get("contact_at") or "")
            )
    finally:
        conn.close()

    return {
        "rows": rows,
        "total": total,
        "page": page,
        "size": size,
        "sort": effective_sort,
        "order": order,
        "has_contact_at": has_contact_at,
    }


def query_products(params: dict, export_mode: bool = False) -> dict:
    keyword = (params.get("keyword") or "").strip()
    q = (params.get("q") or "").strip()
    sort = (params.get("sort") or "crawled_at").strip()
    order = "asc" if (params.get("order") or "desc").lower() == "asc" else "desc"
    page = max(1, int(params.get("page") or 1))
    size = max(1, min(int(params.get("size") or DEFAULT_SIZE), MAX_SIZE))

    sort_expr = PRODUCT_SORT.get(sort, "crawled_at")
    where, args = [], []
    if keyword:
        where.append("keyword = ?")
        args.append(keyword)
    if q:
        where.append("(title LIKE ? OR supplier_name LIKE ? OR product_id LIKE ?)")
        args.extend([f"%{q}%"] * 3)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    conn = db_connect()
    try:
        total = conn.execute(f"SELECT COUNT(*) FROM products {where_sql}", args).fetchone()[0]
        select_sql = (
            "*" if export_mode else
            "product_id, title, price, moq, sold_count, supplier_name, supplier_url, "
            "keyword, contact_status, detail_url, crawled_at"
        )
        sql = f"SELECT {select_sql} FROM products {where_sql} {order_clause(sort_expr, order)}"
        if export_mode:
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        else:
            rows = [dict(r) for r in conn.execute(
                sql + " LIMIT ? OFFSET ?", [*args, size, (page - 1) * size]).fetchall()]
    finally:
        conn.close()
    return {"rows": rows, "total": total, "page": page, "size": size, "sort": sort, "order": order}


def keyword_last_task_at() -> dict[str, str]:
    """关键词 → 该关键词**最近一次任务的创建时间**（没有任务的历史关键词不在里面）。

    2026-12-12 用户要求：筛选下拉按任务创建的先后顺序**倒序**（最新建的排最前），
    原来按产品数降序，导致刚建的「儿童手表」被排到最后。
    """
    latest: dict[str, str] = {}
    for task in MANAGER.list_tasks():
        kw = (task.get("keyword") or "").strip()
        created = task.get("created_at") or ""
        if kw and created > latest.get(kw, ""):
            latest[kw] = created
    return latest


_BROWSER_CACHE = {"at": 0.0, "alive": False}
_BROWSER_LOCK = threading.Lock()


def browser_alive() -> bool:
    """专用 Chrome（调试端口）是否存活。

    2026-12-12：原来每次请求都同步探测、超时 2 秒 —— 专用 Chrome 没开时，
    `/api/status` 和 `/api/tasks` 每次都白等 2 秒（实测固定 2.02s），
    页面首屏要等两个请求串行跑完，约 4 秒才出任务列表。
    现在超时降到 0.6 秒 + 结果缓存 5 秒（轮询间隔 2 秒，缓存不会让状态明显滞后）。
    """
    now = time.time()
    with _BROWSER_LOCK:
        if now - _BROWSER_CACHE["at"] < 5:
            return _BROWSER_CACHE["alive"]
    alive = False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{DEBUG_PORT}/json/version", timeout=0.6):
            alive = True
    except Exception:  # noqa: BLE001
        alive = False
    with _BROWSER_LOCK:
        _BROWSER_CACHE["at"] = time.time()
        _BROWSER_CACHE["alive"] = alive
    return alive


def collect_stats() -> dict:
    """各关键词的数据量 + 总计 + 浏览器是否存活。"""
    stats = {"keywords": [], "products": 0, "suppliers": 0, "contacted": 0, "has_contact_at": False}
    try:
        conn = db_connect()
    except Exception as exc:  # noqa: BLE001
        stats["error"] = str(exc)[:200]
        return stats
    try:
        stats["has_contact_at"] = "contact_at" in table_columns(conn, "suppliers")
        prod = {r["keyword"]: r["n"] for r in conn.execute(
            "SELECT keyword, COUNT(*) n FROM products GROUP BY keyword")}
        sup_rows = conn.execute(
            "SELECT keyword, COUNT(*) n, "
            "SUM(CASE WHEN contact_status IN ('成功','无联系方式') THEN 1 ELSE 0 END) ok "
            "FROM suppliers GROUP BY keyword"
        ).fetchall()
        sup = {r["keyword"]: (r["n"], r["ok"] or 0) for r in sup_rows}

        all_kw = set(prod) | set(sup)
        task_at = keyword_last_task_at()
        # 排序：建过任务的按任务创建时间倒序（最新在前）；没建过任务的历史关键词排后面，
        # 内部仍按产品数降序，避免一堆老数据挤在前面挡住最近的任务
        with_task = sorted((k for k in all_kw if k in task_at), key=lambda k: task_at[k], reverse=True)
        without_task = sorted((k for k in all_kw if k not in task_at), key=lambda k: -prod.get(k, 0))
        for kw in with_task + without_task:
            n_sup, n_ok = sup.get(kw, (0, 0))
            stats["keywords"].append(
                {
                    "keyword": kw,
                    "products": prod.get(kw, 0),
                    "suppliers": n_sup,
                    "contacted": n_ok,
                    "task_created_at": task_at.get(kw, ""),
                }
            )
        stats["products"] = sum(prod.values())
        stats["suppliers"] = sum(v[0] for v in sup.values())
        stats["contacted"] = sum(v[1] for v in sup.values())
    finally:
        conn.close()

    stats["browser_alive"] = browser_alive()
    return stats

def task_progress(task: dict, stats: dict) -> dict:
    for item in stats.get("keywords", []):
        if item["keyword"] == task.get("keyword"):
            return item
    return {"keyword": task.get("keyword", ""), "products": 0, "suppliers": 0, "contacted": 0}


def find_excel(keyword: str) -> Path | None:
    folder = OUT_DIR / safe_keyword(keyword)
    if not folder.is_dir():
        return None
    files = [p for p in folder.glob("alibaba_*.xlsx") if not p.name.startswith("~$")]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


# ---------------- 按当前筛选结果导出 Excel ----------------


def build_filtered_excel(params: dict) -> bytes:
    """按页面的筛选条件（关键词/状态/搜索/排序）导出全部匹配行。

    2026-12-12 用户要求：导出不再强制选关键词，而是「所见即所得」——
    页面上筛出什么就导出什么。导出的是**全部匹配行**（不受当前分页 20 条限制），
    排序也跟随页面当前选择。商家 / 产品各一个 sheet，与采集时生成的 Excel 结构一致。

    生成到内存字节流，不落盘：避免文件锁、临时文件残留，也不污染 data/ 目录。
    """
    import io  # noqa: PLC0415

    from openpyxl import Workbook  # noqa: PLC0415

    from core.store import (  # noqa: PLC0415
        COLUMNS,
        SUPPLIER_EXPORT_COLUMNS,
        Store,
    )

    sup = query_suppliers(params, export_mode=True)
    prod = query_products(params, export_mode=True)

    wb = Workbook()
    ws = wb.active
    ws.title = "商家汇总"
    Store._fill_sheet(ws, sup["rows"], SUPPLIER_EXPORT_COLUMNS, widths={
        "supplier_name": 34, "supplier_url": 46, "keyword": 18,
        "contact_email": 30, "contact_phone": 20, "contact_status": 16,
        "product_count": 10, "supplier_id": 16, "supplier_location": 14,
        "supplier_years": 12, "crawled_at": 20, "contact_at": 20,
    })

    ws2 = wb.create_sheet("产品明细")
    Store._fill_sheet(ws2, prod["rows"], COLUMNS, widths={
        "product_id": 18, "title": 55, "price": 14, "moq": 12,
        "sold_count": 12, "supplier_name": 30, "supplier_url": 40,
        "detail_url": 40, "keyword": 16,
    })

    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def export_filename(params: dict) -> str:
    keyword = (params.get("keyword") or "").strip()
    tab = (params.get("tab") or "suppliers").strip()
    parts = ["alibaba", keyword or "全部", tab, time.strftime("%Y%m%d_%H%M%S")]
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in "_".join(parts))
    return safe[:120] + ".xlsx"


# ---------------- HTTP ----------------


class Handler(BaseHTTPRequestHandler):
    server_version = "AliCollectorUI/1.0"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return  # 控制台别刷屏

    # ---- 响应工具 ----

    def _send_json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, data: bytes, content_type: str, download_name: str = "") -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if download_name:
            quoted = urllib.parse.quote(download_name)
            self.send_header(
                "Content-Disposition",
                f"attachment; filename*=UTF-8''{quoted}",
            )
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, path: Path, content_type: str, download_name: str = "") -> None:
        self._send_bytes(path.read_bytes(), content_type, download_name)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    # ---- 路由 ----

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        try:
            if path in ("/", "/index.html"):
                self._send_file(UI_DIR / "index.html", "text/html; charset=utf-8")
                return
            if path == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
                return
            if path == "/api/status":
                stats = collect_stats()
                self._send_json({**stats, "running": MANAGER.running_task()})
                return
            if path == "/api/tasks":
                stats = collect_stats()
                tasks = []
                for t in MANAGER.list_tasks():
                    tasks.append({**t, "progress": task_progress(t, stats)})
                self._send_json({"tasks": tasks})
                return
            m = re.fullmatch(r"/api/tasks/([^/]+)/log", path)
            if m:
                task_id = urllib.parse.unquote(m.group(1))
                self._send_json(MANAGER.read_log(task_id, int(params.get("offset") or 0)))
                return
            if path == "/api/suppliers":
                self._send_json(query_suppliers(params))
                return
            if path == "/api/products":
                self._send_json(query_products(params))
                return
            if path == "/api/export":
                # 按当前筛选结果导出（不再强制选关键词，所见即所得）
                data = build_filtered_excel(params)
                if not data:
                    self._send_json({"error": "当前筛选条件下没有数据可导出"}, 404)
                    return
                self._send_bytes(
                    data,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    download_name=export_filename(params),
                )
                return
            self._send_json({"error": "not found"}, 404)
        except KeyError as exc:
            self._send_json({"error": f"任务不存在: {exc}"}, 404)
        except Exception as exc:  # noqa: BLE001
            self._send_json({"error": str(exc)[:300]}, 500)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_body()
        try:
            if path == "/api/tasks":
                keywords = body.get("keywords") or []
                if isinstance(keywords, str):
                    keywords = [k for k in re.split(r"[\r\n,，]+", keywords)]
                keywords = [k.strip() for k in keywords if k and k.strip()]
                if not keywords:
                    self._send_json({"error": "请至少填写一个关键词"}, 400)
                    return
                created = [
                    MANAGER.add(
                        kw,
                        int(body.get("max_items") or 500),
                        bool(body.get("contact", True)),
                        bool(body.get("unattended", True)),
                    )
                    for kw in keywords
                ]
                self._send_json({"tasks": created})
                return

            if path == "/api/check-login":
                if MANAGER.running_task():
                    self._send_json({"error": "有任务正在运行，不能同时检查登录态"}, 409)
                    return
                self._send_json(run_check_login())
                return

            if path == "/api/shutdown":
                # 页面上的「停止服务」按钮。必须先回响应，再在后台线程里关服务，
                # 否则这个连接自己会被掐掉（表现为前端收不到结果）。
                # 不杀正在跑的采集子进程 —— 它是独立进程，会继续跑完（和关窗口的行为一致）。
                running = MANAGER.running_task()
                self._send_json({"ok": True, "running": bool(running)})
                threading.Timer(0.6, self.server.shutdown).start()
                return

            m = re.fullmatch(r"/api/tasks/([^/]+)/(stop|retry)", path)
            if m:
                task_id, action = urllib.parse.unquote(m.group(1)), m.group(2)
                if action == "stop":
                    self._send_json({"task": MANAGER.stop(task_id)})
                else:
                    # force=true 来自「已完成」任务的「重采」按钮 → 加 --force-list 强制从头爬商品
                    force = bool(body.get("force", False))
                    self._send_json({"task": MANAGER.retry(task_id, force=force)})
                return
            self._send_json({"error": "not found"}, 404)
        except KeyError as exc:
            self._send_json({"error": f"任务不存在: {exc}"}, 404)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            self._send_json({"error": str(exc)[:300]}, 500)

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        m = re.fullmatch(r"/api/tasks/([^/]+)", parsed.path)
        try:
            if not m:
                self._send_json({"error": "not found"}, 404)
                return
            MANAGER.remove(urllib.parse.unquote(m.group(1)))
            self._send_json({"ok": True})
        except KeyError as exc:
            self._send_json({"error": f"任务不存在: {exc}"}, 404)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            self._send_json({"error": str(exc)[:300]}, 500)


def run_check_login(timeout: int = 240) -> dict:
    """跑一次 `main.py --check`（会拉起专用 Chrome + 自动登录）。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "main.py"), "--check", "--unattended"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            timeout=timeout,
        )
        out = (proc.stdout or b"").decode("utf-8", errors="replace") + (
            proc.stderr or b""
        ).decode("utf-8", errors="replace")
        tail = "\n".join(out.strip().splitlines()[-25:])
        return {"ok": proc.returncode == 0, "exit_code": proc.returncode, "output": tail}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"检查超时（超过 {timeout} 秒）"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:300]}


def main() -> int:
    port = 8765
    for i, arg in enumerate(sys.argv):
        if arg in ("--port", "-p") and i + 1 < len(sys.argv):
            port = int(sys.argv[i + 1])
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        print(f"端口 {port} 被占用或无法监听：{exc}")
        print("换一个端口：python ui/server.py --port 8766")
        return 1
    url = f"http://127.0.0.1:{port}/"
    print(f"采集控制台已启动：{url}")
    print("按 Ctrl+C 退出（正在跑的任务不会被杀，会继续跑完）")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在退出…")
    finally:
        MANAGER.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

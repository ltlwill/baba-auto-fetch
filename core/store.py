"""存储层：SQLite 增量去重 + Excel 导出（商家维度 + 产品维度两张表）。

设计要点：
  - products 表按 product_id 去重；suppliers 表按 (商家主页, 关键词) 去重
  - upsert 时**空值不覆盖旧值**：重复跑不会把已采到的邮件/电话/详情冲掉
  - Excel 第一个 sheet 是「商家汇总」，直接给出你要的 5 个核心字段：
    商家名称 / 商家主页 / 搜索关键词 / 邮件 / 公司电话
"""
from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

# 产品维度字段顺序（Excel「产品明细」表头）
COLUMNS = [
    ("product_id", "产品ID"),
    ("title", "标题"),
    ("price", "价格"),
    ("promo_price", "促销价"),
    ("discount", "折扣"),
    ("moq", "起订量"),
    ("sold_count", "销量"),
    ("rating", "评分"),
    ("review_count", "评价数"),
    ("star_level", "星级"),
    ("supplier_name", "商家名称"),
    ("supplier_url", "商家主页"),
    ("supplier_id", "供应商ID"),
    ("supplier_years", "经营年限"),
    ("supplier_location", "国家/地区"),
    ("image_url", "主图"),
    ("image_list", "多图"),
    ("detail_url", "详情链接"),
    ("detail_done", "详情已采"),
    ("contact_email", "邮件"),
    ("contact_phone", "公司电话"),
    ("contact_status", "联系方式状态"),
    ("keyword", "搜索关键词"),
    ("crawled_at", "采集时间"),
]

# 商家维度字段顺序（数据库表结构）
SUPPLIER_COLUMNS = [
    ("supplier_name", "商家名称"),
    ("supplier_url", "商家主页"),
    ("keyword", "搜索关键词"),
    ("contact_email", "邮件"),
    ("contact_phone", "公司电话"),
    ("contact_status", "联系方式状态"),
    ("product_count", "产品数"),
    ("supplier_id", "供应商ID"),
    ("supplier_location", "国家/地区"),
    ("supplier_years", "经营年限"),
    ("crawled_at", "采集时间"),
    # 2026-12-12 新增：区分两个时间，避免「重跑列表」把联系方式的采集时间冲掉。
    # crawled_at = 该行最后一次写入时间（列表阶段重新聚合商家时会刷新）
    # contact_at = 最近一次采联系方式的时间（只在真的采过联系方式时才写）
    ("contact_at", "联系方式采集时间"),
]

# Excel「商家汇总」的列顺序（2026-12-05 用户要求：最重要的 3 列放最前）
# 只影响导出顺序，不动数据库表结构
SUPPLIER_EXPORT_COLUMNS = [
    ("contact_phone", "公司电话"),
    ("contact_email", "邮件"),
    ("contact_status", "联系方式状态"),
] + [col for col in SUPPLIER_COLUMNS if col[0] not in {"contact_phone", "contact_email", "contact_status"}]

# 这些列每次运行都要覆盖成最新值，其余列「有值才覆盖」
ALWAYS_OVERWRITE = {"keyword", "crawled_at"}

# 视为「已经采过联系方式」的状态
CONTACT_DONE_STATUS = ("成功", "无联系方式")


def _merge_clause(table: str, cols: list[str], key_cols: set[str]) -> str:
    """生成 ON CONFLICT 的更新子句：空值不覆盖旧值。"""
    parts = []
    for col in cols:
        if col in key_cols:
            continue
        if col in ALWAYS_OVERWRITE:
            parts.append(f"{col}=excluded.{col}")
        else:
            parts.append(
                f"{col}=CASE WHEN excluded.{col}<>'' THEN excluded.{col} ELSE {table}.{col} END"
            )
    return ", ".join(parts)


class Store:
    def __init__(self, db_path: str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        product_fields = ", ".join(
            f"{name} TEXT PRIMARY KEY" if name == "product_id" else f"{name} TEXT"
            for name, _ in COLUMNS
        )
        supplier_fields = ", ".join(
            f"{name} TEXT NOT NULL" if name in ("supplier_url", "keyword") else f"{name} TEXT"
            for name, _ in SUPPLIER_COLUMNS
        )
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(f"CREATE TABLE IF NOT EXISTS products ({product_fields})")
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS suppliers (
                    {supplier_fields},
                    PRIMARY KEY (supplier_url, keyword)
                )
                """
            )
            # 字段扩充后自动补列，避免旧库报错
            for table, columns in (("products", COLUMNS), ("suppliers", SUPPLIER_COLUMNS)):
                existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                for name, _ in columns:
                    if name not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} TEXT")
                        logger.info(f"{table} 表新增字段: {name}")

            # 旧数据补齐 contact_at（2026-12-12 新增字段）：
            # 以前没有这个字段，而那一版里「采过联系方式的商家」crawled_at 就是联系方式采集时间，
            # 所以用 crawled_at 顶上。只补空值、只补真的采过的行（状态不是空/未采集），
            # 幂等 —— 重复启动不会覆盖后来写入的新值。
            conn.execute(
                """
                UPDATE suppliers
                   SET contact_at = crawled_at
                 WHERE (contact_at IS NULL OR contact_at = '')
                   AND crawled_at <> ''
                   AND contact_status NOT IN ('', '未采集')
                """
            )
            conn.commit()

    # ---------- 产品 ----------

    def upsert_many(self, records: list[dict[str, Any]]) -> int:
        """按 product_id 增量写入，重复的更新（空值不覆盖旧值）。"""
        if not records:
            return 0
        cols = [name for name, _ in COLUMNS]
        placeholders = ", ".join("?" for _ in cols)
        update_clause = _merge_clause("products", cols, {"product_id"})
        sql = f"""
            INSERT INTO products ({', '.join(cols)})
            VALUES ({placeholders})
            ON CONFLICT(product_id) DO UPDATE SET {update_clause}
        """
        rows = [[str(r.get(c, "") or "") for c in cols] for r in records]
        with sqlite3.connect(self.db_path) as conn:
            conn.executemany(sql, rows)
            conn.commit()
        logger.info(f"已写入数据库 products: {len(rows)} 条")
        return len(rows)

    def count_records(self, keyword: str | None = None) -> int:
        """库里该关键词的产品数（断点判断用：是否已达本次采集上限）。

        不传 keyword 则返回全库产品数。只走一次 COUNT(*)，不把记录读进内存。
        """
        with sqlite3.connect(self.db_path) as conn:
            if keyword:
                cur = conn.execute(
                    "SELECT COUNT(*) FROM products WHERE keyword = ?", (keyword,)
                )
            else:
                cur = conn.execute("SELECT COUNT(*) FROM products")
            return int(cur.fetchone()[0])

    def exists(self, product_id: str) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("SELECT 1 FROM products WHERE product_id = ?", (product_id,))
            return cur.fetchone() is not None

    def has_detail(self, product_id: str) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "SELECT detail_done FROM products WHERE product_id = ?", (product_id,)
            )
            row = cur.fetchone()
            return bool(row and row[0] == "1")

    def all_records(self, keyword: str | None = None) -> list[dict[str, Any]]:
        cols = [name for name, _ in COLUMNS]
        sql = f"SELECT {', '.join(cols)} FROM products"
        params: tuple = ()
        if keyword:
            sql += " WHERE keyword = ?"
            params = (keyword,)
        sql += " ORDER BY rowid"
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    # ---------- 商家 ----------

    def upsert_suppliers(self, records: list[dict[str, Any]], preserve_contact: bool = False) -> int:
        """按 (商家主页, 关键词) 增量写入商家联系方式。

        preserve_contact=True 时只更新基础信息，**不碰**已有的邮件/电话/状态
        （列表阶段重新聚合商家时用，避免把已采到的联系方式冲掉）。
        """
        records = [r for r in records if (r.get("supplier_url") or "").strip()]
        if not records:
            return 0
        cols = [name for name, _ in SUPPLIER_COLUMNS]
        placeholders = ", ".join("?" for _ in cols)
        key_cols = {"supplier_url", "keyword"}
        # contact_at 也算联系方式字段：列表阶段重新聚合商家时绝不能碰它，
        # 否则「重跑列表」会把真实的联系方式采集时间冲掉（这正是加这个字段的原因）
        contact_cols = {"contact_email", "contact_phone", "contact_status", "contact_at"}
        if preserve_contact:
            updatable = [c for c in cols if c not in key_cols and c not in contact_cols]
            update_clause = ", ".join(
                f"{c}=excluded.{c}" if c in ALWAYS_OVERWRITE
                else f"{c}=CASE WHEN excluded.{c}<>'' THEN excluded.{c} ELSE suppliers.{c} END"
                for c in updatable
            )
        else:
            update_clause = _merge_clause("suppliers", cols, key_cols)
        sql = f"""
            INSERT INTO suppliers ({', '.join(cols)})
            VALUES ({placeholders})
            ON CONFLICT(supplier_url, keyword) DO UPDATE SET {update_clause}
        """
        rows = [[str(r.get(c, "") or "") for c in cols] for r in records]
        with sqlite3.connect(self.db_path) as conn:
            conn.executemany(sql, rows)
            conn.commit()
        logger.debug(f"已写入数据库 suppliers: {len(rows)} 条")
        return len(rows)

    def supplier_has_contact(self, supplier_url: str, keyword: str) -> bool:
        """这个商家在这个关键词下是否已采过联系方式（断点续跑用）。"""
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "SELECT contact_status FROM suppliers WHERE supplier_url = ? AND keyword = ?",
                (supplier_url, keyword),
            )
            row = cur.fetchone()
            return bool(row and row[0] in CONTACT_DONE_STATUS)

    def backfill_suppliers_from_products(self) -> int:
        """把 products 表里已有的数据聚合进 suppliers 表。

        用于旧版本升级：之前的联系方式存在产品行里，
        聚合后重跑同一关键词时能直接跳过已采过的商家，不做重复劳动。
        """
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for rec in self.all_records():
            url = (rec.get("supplier_url") or "").strip()
            kw = (rec.get("keyword") or "").strip()
            if not url or not kw:
                continue
            groups.setdefault((url, kw), []).append(rec)

        records: list[dict[str, Any]] = []
        for (url, kw), recs in groups.items():
            # 同一商家多行时，优先取已经采到联系方式的那一行
            picked = next((r for r in recs if r.get("contact_status")), recs[0])
            records.append(
                {
                    "supplier_url": url,
                    "keyword": kw,
                    "supplier_name": picked.get("supplier_name", ""),
                    "supplier_id": picked.get("supplier_id", ""),
                    "supplier_location": picked.get("supplier_location", ""),
                    "supplier_years": picked.get("supplier_years", ""),
                    "product_count": str(len(recs)),
                    "contact_email": picked.get("contact_email", ""),
                    "contact_phone": picked.get("contact_phone", ""),
                    "contact_status": picked.get("contact_status", ""),
                    "crawled_at": picked.get("crawled_at", ""),
                    # products 表没有 contact_at，留空即可：合并规则是「空值不覆盖旧值」，
                    # 所以这里绝不会把 suppliers 表里已有的联系方式采集时间冲掉
                    "contact_at": "",
                }
            )
        return self.upsert_suppliers(records)

    def all_suppliers(self, keyword: str | None = None) -> list[dict[str, Any]]:
        cols = [name for name, _ in SUPPLIER_COLUMNS]
        sql = f"SELECT {', '.join(cols)} FROM suppliers"
        params: tuple = ()
        if keyword:
            sql += " WHERE keyword = ?"
            params = (keyword,)
        sql += " ORDER BY rowid"
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    # ---------- 导出 ----------

    def export_excel(
        self,
        out_dir: str,
        keyword: str | None = None,
        file_path: str | None = None,
        quiet: bool = False,
    ) -> str:
        """导出 Excel：sheet1 商家汇总（核心字段），sheet2 产品明细。

        输出路径：<out_dir>/<关键词>/alibaba_<关键词>_<时间戳>.xlsx
        （2026-12-05 用户要求：先按采集关键词建文件夹，再把 Excel 放进去）

        file_path 不为空时**复用同一个文件**（增量同步用）：采集到一个商家就重写一次，
        中途意外停止也不会丢数据。写入走「临时文件 + os.replace」保证原子性——
        就算写到一半被 kill，磁盘上那份也是完整的旧版本，不会出现损坏的 xlsx。

        目标文件被 Excel / WPS 占用时（Windows 文件锁），自动改存为带时间戳的新文件，
        并返回新路径，调用方应改用这个新路径继续增量同步。
        """
        suppliers = self.all_suppliers(keyword)
        products = self.all_records(keyword)
        if not suppliers and not products:
            logger.warning("没有可导出的数据")
            return ""

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if file_path:
            target = Path(file_path)
            target.parent.mkdir(parents=True, exist_ok=True)
        else:
            safe_kw = "".join(c if c.isalnum() else "_" for c in (keyword or "all"))[:40] or "all"
            out_path = Path(out_dir) / safe_kw
            out_path.mkdir(parents=True, exist_ok=True)
            target = out_path / f"alibaba_{safe_kw}_{stamp}.xlsx"

        wb = Workbook()
        # 第一个 sheet 留给商家汇总
        ws = wb.active
        ws.title = "商家汇总"
        self._fill_sheet(ws, suppliers, SUPPLIER_EXPORT_COLUMNS, widths={
            "supplier_name": 34,
            "supplier_url": 46,
            "keyword": 18,
            "contact_email": 30,
            "contact_phone": 20,
            "contact_status": 16,
            "product_count": 10,
            "supplier_id": 16,
            "supplier_location": 14,
            "supplier_years": 12,
            "crawled_at": 20,
            "contact_at": 20,
        })

        ws2 = wb.create_sheet("产品明细")
        self._fill_sheet(ws2, products, COLUMNS, widths={
            "product_id": 18,
            "title": 55,
            "price": 14,
            "promo_price": 14,
            "discount": 10,
            "moq": 20,
            "sold_count": 14,
            "rating": 10,
            "review_count": 10,
            "star_level": 10,
            "supplier_name": 34,
            "supplier_url": 46,
            "supplier_id": 16,
            "supplier_years": 12,
            "supplier_location": 14,
            "image_url": 40,
            "image_list": 60,
            "detail_url": 50,
            "detail_done": 10,
            "contact_email": 30,
            "contact_phone": 20,
            "contact_status": 16,
            "keyword": 18,
            "crawled_at": 20,
        })

        # 原子写入：先写临时文件，成功后再替换目标，避免中途被 kill 留下损坏的 xlsx
        tmp_path = target.with_name(f".{target.stem}.tmp.xlsx")
        wb.save(tmp_path)

        # 目标文件被占用时先重试：杀毒软件实时扫描 / 搜索索引 / 预览面板都只是**瞬时**持句柄，
        # 等几秒就能写进去。2026-12-05 实测 LED灯 就因为一次瞬时占用白留了一份过期文件。
        saved: Path | None = None
        for wait in (0, 1, 2, 3):
            if wait:
                time.sleep(wait)
            try:
                os.replace(tmp_path, target)
                saved = target
                break
            except PermissionError:
                logger.debug(f"目标文件被占用，{wait} 秒后重试: {target.name}")

        if saved is None:
            # 重试后仍被占用 = 真的被 Excel / WPS 打开了，只能改存新文件继续
            saved = target.with_name(f"{target.stem}_{stamp}.xlsx")
            try:
                os.replace(tmp_path, saved)
            except OSError:
                tmp_path.unlink(missing_ok=True)  # 别留下垃圾临时文件
                raise
            logger.warning(f"原文件被持续占用（可能在 Excel 中打开），已改存: {saved.name}")

            # 新文件是从数据库全量导出的，内容完全覆盖旧文件，删掉旧文件避免目录里留一份
            # 「只有列表、没有联系方式」的过期文件误导人。删不掉（仍被占用）就提示手动删。
            if target.exists() and target != saved:
                try:
                    target.unlink()
                    logger.info(f"已删除被占用的旧文件: {target.name}")
                except OSError as exc:
                    logger.warning(
                        f"旧文件 {target.name} 仍被占用，删除失败，请手动删除（数据已全部在新文件中）: {exc}"
                    )

        if quiet:
            logger.debug(f"Excel 已同步: {saved}（商家 {len(suppliers)} / 产品 {len(products)}）")
        else:
            logger.success(
                f"Excel 已导出: {saved}（商家 {len(suppliers)} 个 / 产品 {len(products)} 条）"
            )
        return str(saved)

    @staticmethod
    def _fill_sheet(ws, records: list[dict[str, Any]], columns, widths: dict[str, int]) -> None:
        header_fill = PatternFill("solid", fgColor="4472C4")
        header_font = Font(color="FFFFFF", bold=True, size=11)
        for idx, (_, label) in enumerate(columns, start=1):
            cell = ws.cell(row=1, column=idx, value=label)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

        for row_idx, record in enumerate(records, start=2):
            for col_idx, (name, _) in enumerate(columns, start=1):
                ws.cell(row=row_idx, column=col_idx, value=record.get(name, ""))

        for idx, (name, _) in enumerate(columns, start=1):
            ws.column_dimensions[get_column_letter(idx)].width = widths.get(name, 16)

        ws.freeze_panes = "A2"
        if records:
            ws.auto_filter.ref = ws.dimensions

"""数据提取：接口 JSON 拦截（优先）+ DOM 解析（兜底）双通道。

阿里的搜索结果由后端接口返回 JSON，直接拦截接口拿到的字段最干净、
也不怕页面改版。DOM 兜底用于接口结构变化时保证不空手而归。
"""
from __future__ import annotations

import json
import re
from typing import Any

from loguru import logger
from playwright.sync_api import Page

# 产品详情页链接里的产品 ID，例如 /product-detail/xxx_1601226043229.html
PRODUCT_ID_RE = re.compile(r"/product-detail/[^/]*?_(\d{10,})\.html")

# 需要重点关注的接口特征（用于自动发现数据接口）
API_HINTS = ("search", "product", "offer", "list", "query", "aggregation")


class ApiSniffer:
    """监听网络响应，捕获含产品数据的 JSON 接口。

    用法：在页面操作前 attach，脚本运行期间自动收集。
    """

    def __init__(self) -> None:
        self.hits: list[dict[str, Any]] = []
        self.urls: set[str] = set()

    def attach(self, page: Page) -> None:
        page.on("response", self._on_response)

    def clear(self) -> None:
        """清空已捕获的响应。翻页前调用，保证只拿当前页的数据。"""
        self.hits.clear()
        self.urls.clear()

    def _on_response(self, response) -> None:  # noqa: ANN001
        try:
            url = response.url
            if not url.startswith("http"):
                return
            ctype = (response.headers or {}).get("content-type", "")
            if "json" not in ctype.lower():
                return
            low = url.lower()
            if not any(h in low for h in API_HINTS):
                return
            if url in self.urls:
                return
            self.urls.add(url)
            body = response.json()
            self.hits.append({"url": url, "data": body})
            logger.debug(f"捕获 JSON 接口: {url[:120]}")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"解析响应失败: {exc}")

    def summary(self) -> None:
        """打印捕获到的接口，方便人工确认哪个是产品数据接口。"""
        logger.info(f"共捕获 {len(self.hits)} 个候选 JSON 接口")
        for i, hit in enumerate(self.hits[:15], 1):
            size = len(json.dumps(hit["data"], ensure_ascii=False))
            logger.info(f"  [{i}] {size:>8} 字节  {hit['url'][:130]}")

    def extract_products(self, log: bool = True) -> list[dict[str, Any]]:
        """从捕获的 JSON 里递归找出产品列表。

        先用严格规则（必须有 productId + 真实标题）；严格规则一条都没有时，
        才退回宽松规则（认 id / name），保证接口结构变化时不会空手而归。
        """
        products: list[dict[str, Any]] = []
        for hit in self.hits:
            for candidate in _walk_dicts(hit["data"]):
                if _looks_like_product(candidate, strict=True):
                    products.append(candidate)
        if not products:
            for hit in self.hits:
                for candidate in _walk_dicts(hit["data"]):
                    if _looks_like_product(candidate, strict=False):
                        products.append(candidate)
            if products and log:
                logger.warning("严格规则未匹配到产品，已退回宽松规则（可能混入非产品节点）")
        if log:
            logger.info(f"接口通道提取到 {len(products)} 条原始产品记录")
        return products


def _walk_dicts(node: Any, depth: int = 0) -> Any:
    """深度遍历 JSON，产出所有 dict 节点。"""
    if depth > 12:
        return
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_dicts(value, depth + 1)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_dicts(item, depth + 1)


def _looks_like_product(node: dict, strict: bool = True) -> bool:
    """启发式判断一个 dict 是否是产品记录。

    2026-12-12 收紧（儿童手表实测）：`wendingSearch` / `proTextSearch` 接口里除了真实
    商品，还混着「橱窗广告位」和 `factory_slogan` 工厂标语节点。旧规则只要求
    「有 id 类字段 + 有标题类字段」，于是这些节点被当成产品写进了库：
    product_id 是 UUID、标题是 factory_slogan_xxx / shoujishuma、没有商家主页，
    直接导致整批采不到联系方式。

    现在必须同时满足：
      1. 有产品 ID，且值是**纯数字**（阿里商品 ID 是 10–13 位数字）；
      2. 标题取自 title / subject / productTitle，去掉 HTML 标签后还有文字
         （广告位节点的 title 是一整段 <img> 标签）；
      3. 至少有一个指向商品详情页的链接（productUrl / detailUrl / action / landingPage
         里含 product-detail），或者本身就带 productId 字段。
    strict=False 是接口结构变化时的兜底：放宽到 id / name，且不校验数字和链接。
    """
    id_names = _LOOSE_ID_KEYS
    title_names = _STRICT_TITLE_KEYS if strict else _LOOSE_TITLE_KEYS

    raw_id = _pick(node, *id_names)
    if not str(raw_id or "").strip():
        return False
    if not _plain_text(_pick(node, *title_names)):
        return False
    if not strict:
        return True

    if not _NUMERIC_ID_RE.fullmatch(str(raw_id).strip()):
        return False
    lower_keys = {k.lower() for k in node}
    if any(name.lower() in lower_keys for name in _STRICT_ID_KEYS):
        return True
    return _has_product_link(node)


# 产品 ID / 标题的候选字段名（顺序即优先级）
_STRICT_ID_KEYS = ("productId", "offerId", "itemId", "product_id")
_STRICT_TITLE_KEYS = ("title", "subject", "productTitle", "product_title")
_LOOSE_ID_KEYS = _STRICT_ID_KEYS + ("id",)
_LOOSE_TITLE_KEYS = _STRICT_TITLE_KEYS + ("name",)

# 阿里商品 ID 是 10–13 位纯数字；UUID、广告位 ID 都不是
_NUMERIC_ID_RE = re.compile(r"\d{6,}")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_LINK_KEYS = ("productUrl", "detailUrl", "landingPage", "action", "url", "link")


def _has_product_link(node: dict) -> bool:
    """节点里是否有指向商品详情页的链接。"""
    for key in _LINK_KEYS:
        value = _pick(node, key)
        if isinstance(value, str) and "product-detail" in value:
            return True
    return False


def _plain_text(value: Any) -> str:
    """去掉 HTML 标签后的纯文本（广告位节点的 title 是一整段 <img> 标签）。"""
    text = _clean_text(value)
    if not text:
        return ""
    if "<" in text:
        text = _HTML_TAG_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _pick(node: dict, *names: str) -> Any:
    """从 dict 里按候选字段名取值（大小写不敏感）。"""
    lower_map = {k.lower(): v for k, v in node.items()}
    for name in names:
        if name.lower() in lower_map:
            return lower_map[name.lower()]
    return None


def normalize_api_product(raw: dict) -> dict[str, Any]:
    """把接口返回的原始产品记录规整成统一字段。

    字段名依据实测结构：
      - proTextSearch（2026-12-05 毛绒玩具）：productId / title / price / promotionPrice /
        discount / moq / soldOrder / multiImage / productUrl / companyName / companyId /
        goldSupplierYears / reviewScore / reviewCount / countryCode / supplierHref /
        supplierHomeHref / displayStarLevel
      - wendingSearch（2026-12-12 儿童手表）：id / productId / title / subject / price /
        minOrderQuality / moqDisplay / multiImage / detailUrl / action / landingPage /
        companyName / companyId / pcSupplierHomeHref
    商家主页字段两套接口不一样，必须都认，否则整批商家主页为空、联系方式阶段直接跳过。
    """
    product_id = _pick(raw, "productId", "offerId", "itemId", "id")
    title = _pick(raw, "title", "subject", "productTitle", "name")
    price = _pick(raw, "price", "priceText", "priceRange", "minPrice")
    promo_price = _pick(raw, "promotionPrice")
    discount = _pick(raw, "discount")
    moq = _pick(
        raw, "moq", "moqDisplay", "minOrderQuantity", "minOrderQuality", "minOrder", "tradeQuantity"
    )
    supplier = _pick(raw, "companyName", "supplierName", "sellerName", "supplier")
    supplier_id = _pick(raw, "companyId", "supplierId", "sellerId")
    sold = _pick(raw, "soldOrder", "soldCount", "sales", "tradeCount", "orderCount")
    review_score = _pick(raw, "reviewScore", "rating", "score")
    review_count = _pick(raw, "reviewCount", "reviewNum")
    years = _pick(raw, "goldSupplierYears", "years", "supplierYears")
    country = _pick(raw, "countryCode", "country")
    star = _pick(raw, "displayStarLevel", "starLevel")
    # 商家主页：company_profile 优先，其次店铺首页
    supplier_url = _pick(raw, "supplierHref", "supplierHomeHref", "pcSupplierHomeHref")
    url = _pick(raw, "productUrl", "detailUrl", "landingPage", "url", "link", "action")

    # multiImage 是数组，取第一张做主图，其余拼成多图字符串
    images = _pick(raw, "multiImage", "images", "imageList")
    main_image = ""
    image_list = ""
    if isinstance(images, list) and images:
        main_image = _clean_text(images[0])
        image_list = " | ".join(_clean_text(i) for i in images[:10])
    else:
        single = _pick(raw, "imageUrl", "mainImage", "imgUrl", "image")
        if isinstance(single, dict):
            single = _pick(single, "url", "src")
        main_image = _clean_text(single)

    if isinstance(supplier, dict):
        supplier = _pick(supplier, "name", "companyName")

    return {
        "product_id": str(product_id) if product_id else "",
        "title": _plain_text(title),
        "price": _clean_text(price),
        "promo_price": _clean_text(promo_price),
        "discount": _clean_text(discount),
        "moq": _clean_text(moq),
        "supplier_name": _clean_text(supplier),
        "supplier_id": str(supplier_id) if supplier_id else "",
        "supplier_years": _clean_text(years),
        "supplier_location": _clean_text(country),
        "supplier_url": _abs_url(supplier_url),
        "rating": _clean_text(review_score),
        "review_count": _clean_text(review_count),
        "star_level": _clean_text(star),
        "sold_count": _clean_text(sold),
        "image_url": main_image,
        "image_list": image_list,
        "detail_url": _abs_url(url),
    }


def _abs_url(value: Any) -> str:
    """补全协议头：阿里的 URL 常以 // 开头，Excel 里点不开。"""
    text = _clean_text(value)
    if not text:
        return ""
    if text.startswith("//"):
        return f"https:{text}"
    if text.startswith("/"):
        return f"https://www.alibaba.com{text}"
    return text


def _clean_text(value: Any) -> str:
    """统一转成干净的字符串。"""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)[:500]
    return re.sub(r"\s+", " ", str(value)).strip()


# ---------------- DOM 兜底通道 ----------------


def extract_links_from_dom(page: Page) -> list[dict[str, Any]]:
    """从搜索结果页 DOM 里抓产品链接（接口通道失败时使用）。"""
    try:
        anchors = page.locator("a[href*='product-detail']").all()
    except Exception as exc:  # noqa: BLE001
        logger.error(f"DOM 查询失败: {exc}")
        return []

    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for anchor in anchors:
        try:
            href = anchor.get_attribute("href") or ""
            match = PRODUCT_ID_RE.search(href)
            if not match:
                continue
            pid = match.group(1)
            if pid in seen:
                continue
            seen.add(pid)

            title = ""
            try:
                title = anchor.inner_text(timeout=1500).strip()
            except Exception:  # noqa: BLE001
                pass
            if not title:
                try:
                    title = (anchor.get_attribute("title") or "").strip()
                except Exception:  # noqa: BLE001
                    pass

            full_url = href if href.startswith("http") else f"https://www.alibaba.com{href}"
            items.append(
                {
                    "product_id": pid,
                    "title": _clean_text(title)[:300],
                    "price": "",
                    "moq": "",
                    "supplier_name": "",
                    "supplier_id": "",
                    "sold_count": "",
                    "image_url": "",
                    "detail_url": full_url.split("?")[0],
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"处理链接时跳过: {exc}")
            continue

    logger.info(f"DOM 通道提取到 {len(items)} 条产品链接")
    return items


# ---------------- 详情页 ----------------

# 详情页字段的候选选择器，按优先级尝试
DETAIL_FIELD_SELECTORS: dict[str, list[str]] = {
    "title": ["h1", "[class*='title'] h1", "div[class*='product-title']"],
    "price": ["[class*='price'] [class*='value']", "[class*='price-range']", "span[class*='price']"],
    "moq": ["[class*='moq']", "[class*='min-order']", "div:has-text('Min. order')"],
    "supplier_name": ["a[href*='.en.alibaba.com']", "[class*='company-name']", "[class*='supplier'] a"],
    "supplier_years": ["[class*='years']", "span:has-text('YRS')"],
    "supplier_location": ["[class*='location']", "[class*='address']"],
    "rating": ["[class*='rating']", "[class*='score']"],
    "sold_count": ["[class*='sold']", "[class*='sales']"],
}


def extract_detail(page: Page, product_id: str) -> dict[str, Any]:
    """打开详情页并提取补充字段。"""
    detail: dict[str, Any] = {"product_id": product_id}
    for field, selectors in DETAIL_FIELD_SELECTORS.items():
        value = ""
        for selector in selectors:
            try:
                loc = page.locator(selector).first
                if loc.count() > 0:
                    text = loc.inner_text(timeout=2000)
                    if text and text.strip():
                        value = _clean_text(text)[:300]
                        break
            except Exception:  # noqa: BLE001
                continue
        detail[field] = value
    return detail

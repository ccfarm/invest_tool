"""微盘股筛选模块。

=====================================================================
筛选逻辑设计（代码注释即设计文档）
=====================================================================

目标：每个交易日收盘后，分别选出科创板、创业板、中小板、主板中
总市值最低的 10 只"干净"股票，
并持久化快照，供页面按钮触发、历史下拉查看。

步骤：

1. 最近完整交易日（get_last_trade_date）
   - 用新浪日 K 线（sz000001）判断：有日 K 数据的日子即为交易日，
     天然覆盖周末与法定节假日，无需维护节假日表。
   - 若最后一根 K 线的日期 == 今天 且 当前时间 < 15:00（A 股收盘时间），
     说明今天的日 K 尚未完成，取倒数第二根 K 线的日期作为"最近完整交易日"；
     否则最后一根 K 线的日期即为最近完整交易日。

2. 拉取全 A 股列表（新浪行情接口，按市值排序分页）
   - 取代码、名称、现价及总市值；新浪市值单位为万元，转换为元。
   - 按股票代码过滤目标沪深板块，不含北交所。
   - 保留：沪市（600/601/603/605/688/689）、深市主板（000/001/002/003）、
     创业板（300/301）、科创板（688/689）——即覆盖四个目标板块。
   - 过滤：总市值缺失（"-"，多为已退市/PT 股）的直接跳过。

3. 基础排除（按名称）
   - 名称含 "ST" / "*ST" / "退" / "PT" 的股票直接排除，并写入黑名单
     （reason = "ST/退市名称"）。

4. 黑名单（百年内不需要重复判断）
   - microcap_blacklist 表按 code 唯一，含 reason 与入库时间。
   - 每次筛选先取黑名单集合，黑名单股票直接跳过，
     不再查公告、不再重复判断；"百年"= 永久生效（人工删除才解除）。

5. ST 风险评估（公告排查）
   - 对市值最低的候选池（默认前 100 只）逐只拉取最近 200 条公告
     （巨潮资讯公告接口），只匹配标题关键词：
       · 退市风险警示 / 其他风险警示 / 实施风险警示
       · 被立案调查 / 立案调查
       · 无法表示意见 / 保留意见（审计意见异常）
       · 可能被实施 / 存在退市风险 / 终止上市 / 退市整理
       · 净资产为负 / 连续亏损 / 扣非净利润为负
       · 股价低于面值 / 面值退市 / 重大违法
   - 命中任一关键词 → 加入黑名单（reason = "公告风险:<关键词>"），从候选移除。
   - 说明：公告标题匹配是"风险提示"近似方案，存在漏报可能；
     后续可扩展为读取公告正文或接入交易所风险名单。

6. 取结果与快照
   - 剩余候选按板块分组、总市值升序，每个板块取前 10 只。
   - 对入选股票计算截至快照日近 20 个交易日涨跌幅，并从同花顺 F10
     获取常规概念和其他概念列表。
   - 快照按 trade_date 唯一写入 microcap_snapshots；
     同一天再次触发时直接复用已有快照，不重复计算（refresh_microcap 检查）。

7. 历史缺失补记（backfill_microcap）
   - 每 6 小时定时任务会检查近 10 个交易日是否有缺失快照；
   - 有缺失时按【历史市值】补齐：历史市值 = 当日收盘价（日K）× 总股本
     （总股本用当前值近似），对候选池逐日重算后每板取最低 10 只；
   - 保证历史下拉里的市值是"该交易日"的市值，而不是当前市值。
=====================================================================
"""
from __future__ import annotations

import html
import json
import logging
import time as time_mod
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

from .config import (
    MICROCAP_BACKFILL_DAYS,
    MICROCAP_BACKFILL_POOL,
    MICROCAP_TOP_N_PER_BOARD,
)
from .crawler import USER_AGENT
from .db import (
    add_blacklist,
    get_blacklisted_codes,
    get_latest_microcap_snapshot,
    get_microcap_snapshot,
    save_microcap_snapshot,
)

logger = logging.getLogger(__name__)

KLINE_URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
CLIST_URL = "https://push2delay.eastmoney.com/api/qt/clist/get"
CNINFO_URL = "https://www.cninfo.com.cn/"
THS_CONCEPT_URL = "https://basic.10jqka.com.cn/{code}/concept.html"
CLOSE_HOUR = 15  # A 股收盘时间（Asia/Shanghai）
MONTH_TRADING_DAYS = 20

# 公告标题风险关键词（见模块头设计说明）
RISK_KEYWORDS = (
    "退市风险警示",
    "其他风险警示",
    "实施风险警示",
    "立案告知书",
    "立案通知书",
    "无法在法定期限内披露",
    "被立案调查",
    "立案调查",
    "无法表示意见",
    "保留意见",
    "可能被实施",
    "存在退市风险",
    "终止上市",
    "退市整理",
    "净资产为负",
    "连续亏损",
    "扣非净利润为负",
    "股价低于面值",
    "面值退市",
    "重大违法",
)


def _get(url: str, timeout: int = 30, retries: int = 3) -> str:
    """带重试的 GET：新浪限流（456/429）与临时错误时指数退避重试。"""
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": "https://finance.sina.com.cn/",
    }
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="ignore").lstrip("\ufeff")
        except urllib.error.HTTPError as exc:
            if exc.code in (456, 429, 500, 502, 503, 504) and attempt < retries - 1:
                time_mod.sleep(2**attempt)
                continue
            raise
        except OSError:
            if attempt < retries - 1:
                time_mod.sleep(2**attempt)
                continue
            raise


def fetch_kline(symbol: str = "sz000001", datalen: int = 5) -> list[dict]:
    """新浪日 K 线（升序）。"""
    params = {"symbol": symbol, "scale": 240, "ma": "no", "datalen": datalen}
    url = f"{KLINE_URL}?{urllib.parse.urlencode(params)}"
    return json.loads(_get(url)) or []


def get_last_trade_date(now: datetime | None = None) -> str:
    """最近一个完整交易日（YYYY-MM-DD）。"""
    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    bars = fetch_kline(datalen=5)
    if not bars:
        raise RuntimeError("无法获取交易日历（新浪日 K 无数据）")
    last = bars[-1]
    today = now.date().isoformat()
    if last["day"] == today and now.time() < time(CLOSE_HOUR, 0):
        # 今日未收盘，日 K 未完成，取上一个交易日
        return bars[-2]["day"]
    return last["day"]


def fetch_market_stocks_with_cap() -> list[dict]:
    """从新浪获取沪深股票；市值由万元换算为元。"""
    # 延迟导入以避免 valuecap 与本模块之间的循环导入。
    from .valuecap import fetch_market_candidates

    rows = fetch_market_candidates()
    if not rows:
        raise RuntimeError("新浪行情未返回股票，拒绝生成空快照")
    stocks = []
    for row in rows:
        code, cap = row["code"], row["mktcap"]
        if not board_for_code(code) or cap is None or cap <= 0:
            continue
        stocks.append({
            "code": code,
            "name": row["name"],
            "market": "SH" if code.startswith("6") else "SZ",
            "mktcap": cap,
            "price": row["price"] if row["price"] and row["price"] > 0 else None,
        })
    if not stocks:
        raise RuntimeError("新浪行情没有有效的沪深股票，拒绝生成空快照")
    return sorted(stocks, key=lambda stock: stock["mktcap"])


def fetch_daily_closes(code: str, datalen: int = 20) -> dict[str, float]:
    """某股票最近日 K 收盘价：{日期: 收盘价}。"""
    prefix = "sh" if code.startswith(("6", "9")) else "sz"
    bars = fetch_kline(symbol=f"{prefix}{code}", datalen=datalen)
    return {b["day"]: float(b["close"]) for b in bars}


def calculate_month_change(
    closes: dict[str, float],
    trade_date: str,
) -> float | None:
    """截至 trade_date 的近 20 个交易日涨跌幅；数据不足时返回 None。"""
    ordered = sorted((day, close) for day, close in closes.items() if day <= trade_date)
    if len(ordered) <= MONTH_TRADING_DAYS:
        return None
    latest = ordered[-1][1]
    baseline = ordered[-(MONTH_TRADING_DAYS + 1)][1]
    if baseline == 0:
        return None
    return round((latest / baseline - 1) * 100, 2)


class _ThsConceptParser(HTMLParser):
    """提取同花顺 F10 页面中的常规概念与其他概念名称。"""

    def __init__(self) -> None:
        super().__init__()
        self._capturing = False
        self._parts: list[str] = []
        self.concepts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "td":
            return
        classes = dict(attrs).get("class", "") or ""
        if {"gnName", "gnStockList"}.intersection(classes.split()):
            self._capturing = True
            self._parts = []

    def handle_data(self, data: str) -> None:
        if self._capturing:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "td" or not self._capturing:
            return
        name = " ".join("".join(self._parts).split())
        if name and name not in self.concepts:
            self.concepts.append(name)
        self._capturing = False
        self._parts = []


def _get_ths_concept_page(code: str, timeout: int = 30) -> str:
    """读取同花顺 F10 概念页（页面编码为 GB18030）。"""
    req = urllib.request.Request(
        THS_CONCEPT_URL.format(code=code),
        headers={
            "User-Agent": USER_AGENT,
            "Referer": f"https://basic.10jqka.com.cn/{code}/",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("gb18030", errors="ignore")


def fetch_ths_concepts(code: str) -> list[str]:
    """获取股票的同花顺概念列表（常规概念 + 其他概念）。"""
    parser = _ThsConceptParser()
    parser.feed(_get_ths_concept_page(code))
    return parser.concepts


def enrich_microcap_items(items: list[dict], trade_date: str) -> list[dict]:
    """为已入选股票补充月涨跌幅及同花顺概念；单股失败不影响整个快照。"""
    for item in items:
        try:
            closes = fetch_daily_closes(item["code"], datalen=MONTH_TRADING_DAYS + 5)
            item["month_change_pct"] = calculate_month_change(closes, trade_date)
        except (OSError, ValueError, KeyError):
            logger.warning("月涨跌幅拉取失败：%s", item["code"])
            item["month_change_pct"] = None

        try:
            concepts = fetch_ths_concepts(item["code"])
            item["ths_concepts"] = concepts
            item["ths_concept_count"] = len(concepts)
        except (OSError, ValueError):
            logger.warning("同花顺概念拉取失败：%s", item["code"])
            item["ths_concepts"] = []
            item["ths_concept_count"] = None
    return items


def _cninfo_post(path: str, params: dict) -> object:
    """请求巨潮资讯；异常或无效响应由调用方按查询失败处理。"""
    request = urllib.request.Request(
        CNINFO_URL + path,
        data=urllib.parse.urlencode(params).encode(),
        headers={"User-Agent": USER_AGENT, "Referer": CNINFO_URL},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def check_announcement_risk(code: str) -> str | None:
    """从巨潮查询最近 200 条公告标题，失败时抛出异常。"""
    matches = _cninfo_post("new/information/topSearch/query", {
        "keyWord": code, "maxNum": 10,
    })
    if not isinstance(matches, list):
        raise ValueError("巨潮证券查询响应无效")  # noqa: TRY004
    orgs = [item.get("orgId") for item in matches
            if isinstance(item, dict) and item.get("code") == code and item.get("orgId")]
    if len(set(orgs)) != 1:
        raise ValueError(f"无法确定巨潮证券机构编号：{code}")
    seen = 0
    page = 1
    while seen < 200:
        data = _cninfo_post("new/hisAnnouncement/query", {
            "pageNum": page, "pageSize": 30,
            "column": "sse" if code.startswith("6") else "szse",
            "stock": f"{code},{orgs[0]}", "tabName": "fulltext",
        })
        if not isinstance(data, dict) or not isinstance(data.get("totalAnnouncement"), int):
            raise ValueError("巨潮公告查询响应无效")  # noqa: TRY004
        total = data["totalAnnouncement"]
        announcements = data.get("announcements")
        if total == 0 and not announcements and page == 1:
            return None
        if not isinstance(announcements, list) or not announcements:
            raise ValueError("巨潮公告分页不完整")
        for ann in announcements[:200 - seen]:
            if not isinstance(ann, dict) or ann.get("secCode") != code:
                raise ValueError("巨潮公告证券代码不匹配")
            title = ann.get("announcementTitle")
            if not isinstance(title, str) or not title:
                raise ValueError("巨潮公告标题缺失")
            title = html.unescape(title)
            for keyword in RISK_KEYWORDS:
                if keyword in title:
                    return keyword
        seen += len(announcements)
        if seen >= total:
            return None
        page += 1
    return None


BOARD_ORDER = ("科创板", "创业板", "中小板", "主板")


def board_for_code(code: str) -> str | None:
    """按股票代码归入页面展示板块；中小板按页面约定收纳 000/001/002/003，主板仅含沪市。"""
    if code.startswith(("688", "689")):
        return "科创板"
    if code.startswith(("300", "301")):
        return "创业板"
    if code.startswith(("000", "001", "002", "003")):
        return "中小板"
    if code.startswith(("600", "601", "603", "605")):
        return "主板"
    return None


def screen_microcap(
    pool_size: int = 100,
    top_n: int = MICROCAP_TOP_N_PER_BOARD,
) -> dict:
    """执行筛选（步骤 2~6），返回 {trade_date, items, blacklisted}。"""
    trade_date = get_last_trade_date()
    items, newly_blacklisted = _screen_items(pool_size, top_n)
    enrich_microcap_items(items, trade_date)
    save_microcap_snapshot(trade_date, items)
    return {
        "trade_date": trade_date,
        "items": items,
        "blacklisted": newly_blacklisted,
    }


def _screen_items(
    pool_size: int = 100,
    top_n: int = MICROCAP_TOP_N_PER_BOARD,
) -> tuple[list[dict], list[dict]]:
    """筛选管线（不含交易日判定），返回 (items, newly_blacklisted)。"""
    stocks = fetch_market_stocks_with_cap()
    blacklist = get_blacklisted_codes()
    newly_blacklisted: list[dict] = []

    def exclude(code: str, name: str, reason: str) -> None:
        add_blacklist(code, name, reason)
        blacklist.add(code)
        newly_blacklisted.append({"code": code, "name": name, "reason": reason})

    candidates: list[dict] = []
    for s in stocks:
        if s["market"] == "BJ":
            continue  # 不含北交所
        if s["code"] in blacklist:
            continue  # 黑名单：百年内不重复判断
        if "ST" in s["name"].upper() or "退" in s["name"] or "PT" in s["name"].upper():
            exclude(s["code"], s["name"], "ST/退市名称")
            continue
        candidates.append(s)

    grouped = {board: [] for board in BOARD_ORDER}
    for stock in candidates:
        board = board_for_code(stock["code"])
        if board:
            grouped[board].append(stock)

    items: list[dict] = []
    announcement_failures = 0
    for board in BOARD_ORDER:
        winners: list[dict] = []
        for stock in sorted(grouped[board], key=lambda s: s["mktcap"])[:pool_size]:
            if stock["code"] in blacklist:
                continue
            try:
                keyword = check_announcement_risk(stock["code"])
            except (OSError, ValueError):
                logger.warning("公告排查失败：%s，暂不纳入榜单", stock["code"])
                announcement_failures += 1
                if announcement_failures >= 5:
                    raise RuntimeError("公告接口连续失败过多，保留已有快照")
                continue
            if keyword:
                exclude(stock["code"], stock["name"], f"公告风险:{keyword}")
                continue
            winners.append(stock)
            if len(winners) >= top_n:
                break
        items.extend(
            {
                "rank": index + 1,
                "screen_version": 2,
                "board": board,
                "code": stock["code"],
                "name": stock["name"],
                "mktcap_yi": round(stock["mktcap"] / 1e8, 2),
            }
            for index, stock in enumerate(winners)
        )
    return items, newly_blacklisted


def backfill_microcap(
    days: int = MICROCAP_BACKFILL_DAYS,
    pool_size: int = MICROCAP_BACKFILL_POOL,
) -> dict:
    """近 N 个交易日缺失检测：缺失则按【历史市值】补齐。

    历史市值 = 当日收盘价 × 总股本（总股本用当前值近似，短窗口内基本稳定）。
    流程：
    1. 每板取当前市值最低的前 pool_size 只作为候选池；
    2. 逐只拉取最近日 K 收盘价；
    3. 对每个缺失交易日，用当日收盘价×总股本计算历史市值，
       排除黑名单 / ST / 退 / PT 后按板块各取最低 10 只，存入该交易日快照。
    说明：ST 状态、股本与同花顺概念按当前值近似；同日已存在则不覆盖。
    """
    bars = fetch_kline(datalen=days + 5)
    trade_dates = [b["day"] for b in bars][-days:]
    missing = [d for d in trade_dates if get_microcap_snapshot(d) is None]
    if not missing:
        return {"missing": [], "filled": []}

    stocks = fetch_market_stocks_with_cap()
    grouped = {board: [] for board in BOARD_ORDER}
    for stock in stocks:
        board = board_for_code(stock["code"])
        if board and stock["price"]:
            grouped[board].append(stock)
    candidates = [
        stock
        for board in BOARD_ORDER
        for stock in sorted(grouped[board], key=lambda s: s["mktcap"])[:pool_size]
    ]
    blacklist = get_blacklisted_codes()

    closes_by_code: dict[str, dict[str, float]] = {}
    for s in candidates:
        try:
            closes_by_code[s["code"]] = fetch_daily_closes(
                s["code"], datalen=days + MONTH_TRADING_DAYS + 5
            )
        except (OSError, ValueError):
            continue

    filled: list[str] = []
    concepts_by_code: dict[str, list[str] | None] = {}
    for d in missing:
        rows: list[dict] = []
        for s in candidates:
            if s["market"] == "BJ":
                continue  # 不含北交所
            close = closes_by_code.get(s["code"], {}).get(d)
            if close is None or s["code"] in blacklist:
                continue
            if "ST" in s["name"].upper() or "退" in s["name"] or "PT" in s["name"].upper():
                continue
            # 总股本 ≈ 当前总市值 / 当前价；历史市值 = 当日收盘价 × 总股本
            shares = s["mktcap"] / s["price"]
            rows.append({
                "board": board_for_code(s["code"]),
                "code": s["code"],
                "name": s["name"],
                "hist_cap": close * shares,
            })
        items = []
        for board in BOARD_ORDER:
            board_rows = sorted(
                (row for row in rows if row["board"] == board),
                key=lambda row: row["hist_cap"],
            )[:MICROCAP_TOP_N_PER_BOARD]
            items.extend(
                {
                    "rank": index + 1,
                    "board": board,
                    "code": row["code"],
                    "name": row["name"],
                    "mktcap_yi": round(row["hist_cap"] / 1e8, 2),
                }
                for index, row in enumerate(board_rows)
            )
        for item in items:
            closes = closes_by_code.get(item["code"], {})
            item["month_change_pct"] = calculate_month_change(closes, d)
            code = item["code"]
            if code not in concepts_by_code:
                try:
                    concepts_by_code[code] = fetch_ths_concepts(code)
                except (OSError, ValueError):
                    concepts_by_code[code] = None
            concepts = concepts_by_code[code]
            if concepts is None:
                item["ths_concepts"] = []
                item["ths_concept_count"] = None
            else:
                item["ths_concepts"] = concepts
                item["ths_concept_count"] = len(concepts)
        save_microcap_snapshot(d, items)
        filled.append(d)
    logger.info("微盘股按历史市值补齐 %d 个缺失交易日：%s", len(filled), missing)
    return {"missing": missing, "filled": filled, "pool": len(candidates)}


def scheduled_microcap() -> dict:
    """每 6 小时定时任务：刷新最近完整交易日 + 补齐近 N 个交易日缺失。"""
    refreshed = refresh_microcap()
    backfilled = backfill_microcap()
    return {"refreshed": refreshed, "backfill": backfilled}


def refresh_microcap(force: bool = False) -> dict:
    """触发刷新：同日快照直接复用，旧版快照先补齐新增指标，否则重新筛选。"""
    trade_date = get_last_trade_date()
    existing = get_microcap_snapshot(trade_date)
    if existing and not force and all(
        item.get("screen_version") == 2 for item in existing["items"]
    ) and not any(
        item.get("board") is not None
        and item["board"] != board_for_code(item["code"])
        for item in existing["items"]
    ):
        items = existing["items"]
        needs_enrichment = any(
            "month_change_pct" not in item or "ths_concept_count" not in item
            for item in items
        )
        if needs_enrichment:
            enrich_microcap_items(items, trade_date)
            save_microcap_snapshot(trade_date, items)
        return {
            "trade_date": trade_date,
            "reused": True,
            "items": items,
            "blacklisted": [],
        }
    result = screen_microcap()
    save_microcap_snapshot(trade_date, result["items"])
    result["reused"] = False
    return result


def latest_microcap() -> dict | None:
    return get_latest_microcap_snapshot()

"""Public market data collection for the stock screener."""
from bisect import bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.cookiejar import CookieJar
import json
import math
from pathlib import Path
import re
import tempfile
from threading import local
from time import sleep
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

try:
    import requests
except ImportError:
    requests = None

ROOT = Path(__file__).resolve().parent
SNAPSHOT = ROOT / "行情快照.json"
CST = timezone(timedelta(hours=8))
WEB = "https://datacenter-web.eastmoney.com/api/data/v1/get"
HKF10 = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
BOND = "https://yield.chinabond.com.cn/cbweb-pbc-web/pbc/historyQuery"
FX = "https://api.frankfurter.dev/v1"
DIVIDEND_BASIS = "annual_cash_over_latest_market_cap"
WORKERS = 6
HTTP = local()


def current_time():
    return datetime.now(CST)


def number(value):
    try:
        val = float(value)
        return val if math.isfinite(val) else None
    except (ValueError, TypeError):
        return None


def date_string(value):
    return str(value or "").strip()[:10].replace("/", "-")


def get_bytes(url, params=None, referer=None, retries=3):
    if params:
        url += "?" + urlencode(params)
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "*/*",
    }
    if referer:
        headers["Referer"] = referer
    for attempt in range(retries):
        try:
            if requests is not None:
                session = getattr(HTTP, "session", None)
                if session is None:
                    session = HTTP.session = requests.Session()
                with session.get(url, headers=headers, timeout=12) as response:
                    response.raise_for_status()
                    media = response.headers.get("Content-Type", "")
                    match = re.search(r"charset\s*=\s*[\"']?([\w-]+)", media, re.I)
                    return response.content, match[1] if match else None
            opener = build_opener(HTTPCookieProcessor(CookieJar()))
            with opener.open(Request(url, headers=headers), timeout=12) as response:
                return response.read(), response.headers.get_content_charset()
        except OSError as exc:
            if attempt == retries - 1:
                raise RuntimeError(f"{url.split('?')[0]}：{exc}") from exc
            sleep(0.5)


def get_text(url, params=None, referer=None, retries=3, encoding=None):
    raw, charset = get_bytes(url, params, referer, retries)
    return raw.decode(encoding or charset or "utf-8")


def get_json(url, params=None, referer=None, retries=3):
    raw = get_text(url, params, referer=referer, retries=retries).strip()
    start = raw.find("{")
    if start == -1:
        raise ValueError(f"{url} 返回了无法读取的数据")
    return json.loads(raw[start:raw.rfind("}") + 1])


def pages(pool, fetch, tasks, update, label):
    results = [None] * len(tasks)
    futures = {pool.submit(fetch, task): index for index, task in enumerate(tasks)}
    for done, future in enumerate(as_completed(futures), 1):
        results[futures[future]] = future.result()
        if done == len(tasks) or done % 10 == 0:
            update(f"{label} {done}/{len(tasks)}", done, len(tasks))
    return results


def table_page(spec, page):
    url, name, columns, filters, order = spec
    params = dict(reportName=name, columns=columns, filter=filters,
                  pageSize=500, pageNumber=page, sortColumns=order,
                  sortTypes=",".join("1" for _ in order.split(",")),
                  source="F10" if url == HKF10 else "WEB", client="PC" if url == HKF10 else "WEB")
    response = get_json(url, params)
    result = response.get("result")
    if result is None:
        message = response.get("message") or ""
        if response.get("success") or "没有相关数据" in message or "无数据" in message or response.get("code") == 9201:
            return 0, 0, []
        raise RuntimeError(f"{name}：{message or '数据源无返回'}")
    return int(result["pages"]), int(result["count"]), result.get("data") or []


def tables(pool, specs, update, label):
    first = pages(pool, lambda spec: table_page(spec, 1), specs, update, label)
    tasks = [(index, page) for index, (count, _, _) in enumerate(first)
             for page in range(2, count + 1)]
    rest = pages(pool, lambda task: table_page(specs[task[0]], task[1]),
                 tasks, update, label)
    counts = [len(rows) for _, _, rows in first]
    for (index, _), (_, _, rows) in zip(tasks, rest):
        counts[index] += len(rows)
    if any(actual != head[1] for actual, head in zip(counts, first)):
        raise RuntimeError(f"{label}分页不完整，请重新同步")
    return [row for _, _, rows in first + rest for row in rows]


class TableReader(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th"):
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            if self.row is not None:
                self.row.append("".join(self.cell).replace("\xa0", "").strip())
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def treasury(today):
    query = dict(startDate=today - timedelta(days=15), endDate=today,
                 gjqx=0, qxId="ycqx", locale="cn_ZH")
    html = TableReader()
    html.feed(get_text(BOND, query))
    points = []
    for row in html.rows:
        if len(row) >= 10 and row[0] == "中债国债收益率曲线":
            value = number(row[8])
            if value is not None and row[1] <= today.isoformat():
                points.append((row[1], value))
    if not points:
        raise RuntimeError("中债未返回十年期国债收益率")
    day, value = max(points)
    return {"date": day, "yield": value, "source": "中债国债收益率曲线"}


def attach_financials(stocks, annual_a, debt_a, hk, today):
    reports = {}
    key_date = today.isoformat()
    for row in annual_a:
        code, day = row.get("SECUCODE"), date_string(row.get("REPORTDATE"))
        notice = date_string(row.get("NOTICE_DATE"))
        if code not in stocks or not day or (notice and notice > key_date):
            continue
        key = (code, day)
        version = date_string(row.get("UPDATE_DATE")) or notice
        record = {"date": day, "gross": number(row.get("XSMLL")), "roe": number(row.get("WEIGHTAVG_ROE"))}
        if key not in reports or version > reports[key][0]:
            reports[key] = version, record
    for row in debt_a:
        code, day = row.get("SECUCODE"), date_string(row.get("REPORT_DATE"))
        notice = date_string(row.get("NOTICE_DATE"))
        if code in stocks and day and (not notice or notice <= key_date):
            stock = stocks[code]
            if day > (stock["debt_date"] or ""):
                stock["debt"], stock["debt_date"] = number(row.get("DEBT_ASSET_RATIO")), day
    for row in hk:
        code, day = row.get("SECUCODE"), date_string(row.get("REPORT_DATE"))
        if code not in stocks or not day or day > key_date:
            continue
        stock = stocks[code]
        if day > (stock["debt_date"] or ""):
            stock["debt"], stock["debt_date"] = number(row.get("DEBT_ASSET_RATIO")), day
        if row.get("DATE_TYPE_CODE") == "001":
            reports[(code, day)] = "", {"date": day, "gross": number(row.get("GROSS_PROFIT_RATIO")),
                                        "roe": number(row.get("ROE_AVG"))}
    for (code, _), (_, report) in sorted(reports.items(), reverse=True):
        if len(stocks[code]["annual"]) < 3:
            stocks[code]["annual"].append(report)


HKD = r"(?:港币|港幣|港元|港仙|港分|HKD|HK\$)"
CURRENCIES = {
    "HKD": HKD, "CNY": r"(?:人民币|人民幣|CNY|RMB)", "USD": r"(?:美元|美仙|美分|USD|US\$)",
    "GBP": r"(?:英镑|英便士|GBP)", "EUR": r"(?:欧元|欧分|EUR)",
    "SGD": r"(?:新加坡元|新元|SGD)", "AUD": r"(?:澳元|AUD)", "JPY": r"(?:日元|JPY)",
}
LONG_NUMBER = r"(\d[\d,]*(?:\.\d+)?)"
NONCASH_PAYOUT = re.compile(
    r"^每(?:持有)?[\d,.一二三四五六七八九十百千万]+股.*(?:派送|分派|获发|转)"
    r"[\d,.一二三四五六七八九十百千万]+(?:股|份).*"
)


def parse_payout(description):
    text = re.sub(r"\s+", "", str(description or ""))
    text = re.sub(r"^特殊说明[:：]", "", text)
    if not text or re.search(r"不派|无分派|无股息", text):
        return (0, "HKD") if text else None
    if NONCASH_PAYOUT.match(re.split(r"[（(]", text, maxsplit=1)[0]):
        return 0, "HKD"
    if not text.startswith(("每股派", "每份合订单位派")):
        return None
    main = re.split(r"[（(]", text, maxsplit=1)[0]
    # Use the issuer's HKD equivalent when it is included in the announcement.
    for area, currencies in ((text, {"HKD": HKD}), (main, CURRENCIES)):
        for unit, pattern in currencies.items():
            for template in (pattern + LONG_NUMBER, LONG_NUMBER + pattern):
                match = re.search(template, area, flags=re.I)
                if match:
                    val = float(match[1].replace(",", ""))
                    if re.search(r"仙|分|便士", match[0]):
                        val /= 100
                    return val, unit
    return None


def fx_rates(years):
    data = get_json(f"{FX}/{min(years)}-01-01..{max(years)}-12-31", {
        "base": "HKD", "symbols": ",".join(code for code in CURRENCIES if code != "HKD"),
    }).get("rates") or {}
    return sorted(data), data


def cash_totals(stocks, a_rows, hk_rows, years, fx, hk_shares):
    by_stock = {}
    fx_dates, rates = fx
    seen = set()
    for row in a_rows + hk_rows:
        code, day = row.get("SECUCODE"), date_string(row.get("EX_DIVIDEND_DATE"))
        if code not in stocks or day[:4] not in years:
            continue
        if stocks[code]["market"] == "HK":
            desc = row.get("PLAN_EXPLAIN")
            payout = parse_payout(desc)
            signature = code, day, desc
            if payout:
                val, currency = payout
                if val and currency != "HKD":
                    index = bisect_right(fx_dates, day) - 1
                    rate = number(rates[fx_dates[index]].get(currency)) if index >= 0 else None
                    val = val / rate if rate and rate > 0 else None
                if val:
                    dates, quantities = hk_shares.get(code, ([], []))
                    index = bisect_right(dates, day) - 1
                    val = val * quantities[index] if index >= 0 else None
            else:
                val = None
        else:
            if row.get("ASSIGN_PROGRESS") != "实施分配":
                continue
            raw = number(row.get("PRETAX_BONUS_RMB"))
            shares = number(row.get("TOTAL_SHARES"))
            plan = str(row.get("IMPL_PLAN_PROFILE") or "")
            noncash = bool(re.search(r"不派|不分配现金|不进行现金分红", plan)) or (
                not re.search(r"派|现金", plan) and bool(re.search(r"(?:送|转(?:增)?)\s*\d", plan))
            )
            if raw == 0 or (raw is None and noncash):
                val = 0
            else:
                val = raw * shares / 10 if raw is not None and shares is not None and shares > 0 else None
            signature = code, day, raw, shares
        if signature in seen:
            continue
        seen.add(signature)
        key = code, day[:4]
        prior = by_stock.get(key, 0)
        by_stock[key] = prior + val if prior is not None and val is not None else None
    return by_stock


def h_share_history(pool, stocks, cash_rows, years, update):
    earliest_dividend = {}
    for row in cash_rows:
        code, day = row.get("SECUCODE"), date_string(row.get("EX_DIVIDEND_DATE"))
        if code in stocks and day[:4] in years:
            earliest_dividend[code] = min(day, earliest_dividend.get(code, day))
    if not earliest_dividend:
        return {}

    def spec(filters):
        return (HKF10, "RPT_HKF10_INFO_EQUITY", "SECUCODE,CHANGE_DATE,NOTICE_DATE,TOTAL_SHARES",
                filters, "SECUCODE,CHANGE_DATE,NOTICE_DATE")

    start = f"{int(min(years)) - 1}-01-01"
    end = f"{max(years)}-12-31"
    date_filter = f"(CHANGE_DATE>='{start}')(CHANGE_DATE<='{end}')"
    rows = tables(pool, [spec(date_filter)], update, "读取港股历史股本")
    anchored = {row["SECUCODE"] for row in rows if row["SECUCODE"] in earliest_dividend
                and date_string(row["CHANGE_DATE"]) <= earliest_dividend[row["SECUCODE"]]
                and (number(row["TOTAL_SHARES"]) or 0) > 0}
    unanchored = sorted(earliest_dividend.keys() - anchored)
    older_specs = []
    for index in range(0, len(unanchored), 40):
        codes = ",".join(f'"{code}"' for code in unanchored[index:index + 40])
        older_specs.append(spec(f'(SECUCODE in ({codes}))(CHANGE_DATE<\'{start}\')'))
    rows.extend(tables(pool, older_specs, update, "补齐港股早期股本"))

    by_date = defaultdict(dict)
    for row in rows:
        code = row["SECUCODE"]
        shares = number(row["TOTAL_SHARES"])
        if code not in earliest_dividend or shares is None or shares <= 0:
            continue
        day, notice = date_string(row["CHANGE_DATE"]), date_string(row["NOTICE_DATE"])
        if day:
            by_date[code][day] = max(by_date[code].get(day, ("", 0)), (notice, shares))
    histories = {}
    for code, history in by_date.items():
        days = sorted(history)
        histories[code] = days, [history[day][1] for day in days]
    return histories


def update_dividends(pool, stocks, years, warnings, update):
    year = int(max(years)) + 1
    a_specs = [
        (WEB, "RPT_SHAREBONUS_DET",
         "SECUCODE,EX_DIVIDEND_DATE,PRETAX_BONUS_RMB,ASSIGN_PROGRESS,TOTAL_SHARES,IMPL_PLAN_PROFILE",
         f"(EX_DIVIDEND_DATE>='{y}-01-01')(EX_DIVIDEND_DATE<='{y}-12-31')", "EX_DIVIDEND_DATE,SECURITY_CODE")
        for y in years
    ]
    hk_specs = [
        (HKF10, "RPT_HKF10_MAIN_DIVBASIC", "SECUCODE,EX_DIVIDEND_DATE,PLAN_EXPLAIN,NOTICE_DATE",
         f"(NOTICE_DATE>='{int(min(years)) - 1}-01-01')(NOTICE_DATE<'{year}-01-01')(IS_BFP=\"0\")",
         "SECURITY_CODE,NOTICE_DATE")
    ]
    try:
        a_cash = tables(pool, a_specs, update, "读取 A 股现金分红")
    except (RuntimeError, ValueError) as exc:
        a_cash = None
        warnings.append(f"A 股分红数据未能更新（{exc}）。")
    try:
        hk_cash = tables(pool, hk_specs, update, "读取港股现金分红")
    except (RuntimeError, ValueError) as exc:
        hk_cash = None
        warnings.append(f"港股分红数据未能更新（{exc}）。")

    fx = ([], {})
    hk_shares = {}
    if hk_cash:
        try:
            fx = fx_rates(years)
        except (RuntimeError, ValueError):
            warnings.append("外汇数据暂不可用，无法折算的非港币分红按资料不足处理。")
        try:
            hk_shares = h_share_history(pool, stocks, hk_cash, years, update)
        except (RuntimeError, ValueError) as exc:
            warnings.append(f"港股历史股本未能更新（{exc}）。")
    cash = cash_totals(stocks, a_cash or [], hk_cash or [], years, fx, hk_shares)
    for code, stock in stocks.items():
        ready = hk_cash is not None if stock["market"] == "HK" else a_cash is not None
        cap = stock.get("market_cap")
        stock["dividends"] = []
        for year in years:
            amount = cash.get((code, year), 0) if ready else None
            stock["dividends"].append({
                "year": year, "total_cash": amount,
                "yield": amount / cap * 100 if amount is not None and cap is not None and cap > 0 else None,
            })


def load_snapshot(path=SNAPSHOT):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"stocks": [], "bond": None, "updated": None, "warnings": [], "dividend_years": []}


def sync(update, snapshot_path=SNAPSHOT):
    from exchange_data import all_listings, attach_quotes

    now = current_time()
    today = now.date()
    year = today.year
    years = [str(year - i) for i in (1, 2, 3)]
    warnings = []
    saved = load_snapshot(snapshot_path)
    update("读取市场名单和国债收益率", 0, 0)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        bond_task = pool.submit(treasury, today)
        stocks = all_listings(pool, update)
        missed = attach_quotes(pool, stocks, update)
        if missed:
            warnings.append(f"有 {missed} 只股票暂未返回腾讯行情，PB 和总市值视为资料不足。")

        annual_specs = [
            (WEB, "RPT_LICO_FN_CPD", "SECUCODE,REPORTDATE,NOTICE_DATE,UPDATE_DATE,XSMLL,WEIGHTAVG_ROE",
             f"(REPORTDATE='{y}-12-31')", "SECUCODE,UPDATE_DATE")
            for y in range(year - 4, year + 1) if f"{y}-12-31" <= today.isoformat()
        ]
        end_dates = [f"{y}-{period}" for y in (year - 1, year)
                     for period in ("03-31", "06-30", "09-30", "12-31")
                     if f"{y}-{period}" < today.isoformat()]
        debt_specs = [
            (WEB, "RPT_DMSK_FN_BALANCE", "SECUCODE,REPORT_DATE,NOTICE_DATE,DEBT_ASSET_RATIO",
             f"(REPORT_DATE='{day}')", "SECUCODE")
            for day in end_dates[-5:]
        ]
        hk_specs = [
            (HKF10, "RPT_HKF10_FN_MAININDICATOR",
             "SECUCODE,REPORT_DATE,STD_REPORT_DATE,DATE_TYPE_CODE,DEBT_ASSET_RATIO,GROSS_PROFIT_RATIO,ROE_AVG",
             f"(STD_REPORT_DATE>='{year-4}-01-01')(STD_REPORT_DATE<='{today}')", "SECUCODE,STD_REPORT_DATE")
        ]
        annual = tables(pool, annual_specs, update, "读取 A 股年报")
        debt = tables(pool, debt_specs, update, "读取 A 股资产负债率")
        hk = tables(pool, hk_specs, update, "读取港股通财务指标")
        attach_financials(stocks, annual, debt, hk, today)

        try:
            bond = bond_task.result()
        except (RuntimeError, ValueError) as exc:
            bond = saved.get("bond")
            warnings.append(f"国债收益率更新失败（{exc}）。")
        update_dividends(pool, stocks, years, warnings, update)

    snapshot = {"updated": now.isoformat(timespec="seconds"), "bond": bond,
                "dividend_basis": DIVIDEND_BASIS, "dividend_years": years,
                "stocks": list(stocks.values()), "warnings": warnings}
    save_snapshot(snapshot, snapshot_path)
    return snapshot


def save_snapshot(snapshot, destination=SNAPSHOT):
    with tempfile.NamedTemporaryFile(dir=destination.parent, mode="w", encoding="utf-8", delete=False) as output:
        path = Path(output.name)
        json.dump(snapshot, output, ensure_ascii=False, separators=(",", ":"))
    try:
        path.replace(destination)
    finally:
        path.unlink(missing_ok=True)

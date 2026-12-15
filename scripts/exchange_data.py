"""Mainland exchange listings, Southbound eligibility and Tencent quotes."""
from io import BytesIO
import json
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from market_data import get_bytes, get_json, get_text, number, pages

SSE = "https://query.sse.com.cn/sseQuery/commonQuery.do"
SZSE = "https://www.szse.cn/api/report/ShowReport"
BSE = "https://www.bse.cn/nqxxController/nqxxCnzq.do"
TENCENT_QUOTE = "https://qt.gtimg.cn/q="
SSE_LIST = "https://www.sse.com.cn/assortment/stock/list/share/"
SSE_HK = "https://www.sse.com.cn/services/hkexsc/disclo/eligible/"
SZSE_HK = "https://www.szse.cn/szhk/hkbussiness/underlylist/"


def xlsx_rows(data):
    namespace = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with ZipFile(BytesIO(data)) as workbook:
        shared = []
        if "xl/sharedStrings.xml" in workbook.namelist():
            xml = ET.fromstring(workbook.read("xl/sharedStrings.xml"))
            shared = ["".join(node.itertext()) for node in xml]
        xml = ET.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
        rows = []
        for row in xml.iter(namespace + "row"):
            cells = {}
            for cell in row:
                address = re.match(r"[A-Z]+", cell.get("r", ""))
                val = cell.findtext(namespace + "v")
                if cell.get("t") == "s" and val is not None:
                    val = shared[int(val)]
                elif cell.get("t") == "inlineStr":
                    val = "".join(node.text or "" for node in cell.iter(namespace + "t"))
                if address and val is not None:
                    cells[address[0]] = val.strip()
            if cells:
                rows.append(cells)
    headings = rows[0]
    return [{headings.get(column, column): value for column, value in row.items()} for row in rows[1:]]


def sse_rows(params, referer):
    query = dict(params, isPagination="true", **{
        "pageHelp.pageSize": "10000", "pageHelp.pageNo": "1", "pageHelp.beginPage": "1",
        "pageHelp.endPage": "1", "pageHelp.cacheSize": "1",
    })
    response = get_json(SSE, query, referer)
    rows = response.get("result") or []
    if not rows or len(rows) != int((response.get("pageHelp") or {}).get("total", -1)):
        raise RuntimeError("上交所名单分页不完整")
    return rows


def shanghai(board):
    params = dict(STOCK_TYPE=board, REG_PROVINCE="", CSRC_CODE="", STOCK_CODE="",
                  sqlId="COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L", COMPANY_STATUS="2,4,5,7,8", type="inParams")
    return [(item.get("A_STOCK_CODE"), item.get("SEC_NAME_CN"), "SH")
            for item in sse_rows(params, SSE_LIST)]


def shenzhen(catalog, referer):
    data, _ = get_bytes(SZSE, dict(SHOWTYPE="xlsx", CATALOGID=catalog, TABKEY="tab1"), referer)
    return xlsx_rows(data)


def beijing(page):
    params = {"page": page, "typejb": "T", "xxfcbj[]": 2,
              "xxzqdm": "", "sortfield": "xxzqdm", "sorttype": "asc"}
    raw = get_text(BSE, params, "https://www.bse.cn/nq/listedcompany.html")
    start, end = raw.find("["), raw.rfind("]")
    if start < 0 or end < start:
        raise ValueError("北交所名单返回异常")
    return json.loads(raw[start:end + 1])[0]


def all_listings(pool, update):
    sh_main = pool.submit(shanghai, "1")
    sh_star = pool.submit(shanghai, "8")
    sz = pool.submit(shenzhen, "1110", "https://www.szse.cn/market/product/stock/list/index.html")
    bj = pool.submit(beijing, 0)
    hk_sh = pool.submit(sse_rows, dict(sqlId="COMMON_SSE_JYFW_HGT_XXPL_BDZQQD_L", keyword=""), SSE_HK)
    hk_sz = pool.submit(shenzhen, "SGT_GGTBDQD", SZSE_HK)
    initial = bj.result()
    bj_rows = [initial] + pages(pool, beijing, list(range(1, initial["totalPages"])),
                                update, "读取北交所名单")
    bj_stocks = [(item.get("xxzqdm"), item.get("xxzqjc"), "BJ")
                 for block in bj_rows for item in block["content"]]
    mainland = sh_main.result() + sh_star.result() + bj_stocks
    mainland += [(item.get("A股代码"), item.get("A股简称"), "SZ") for item in sz.result()]

    sh_connect = hk_sh.result()
    excluded = {str(item["SECURITY_CODE"]).zfill(5) for item in sh_connect
                if item.get("SECURITY_TYPE") != "股票"}
    hongkong = [(item["SECURITY_CODE"], item["ABBR_CN"], "HK") for item in sh_connect
                if item.get("SECURITY_TYPE") == "股票"]
    for item in hk_sz.result():
        code = str(item.get("证券代码", "")).zfill(5)
        name = item.get("中文简称") or item.get("英文简称") or ""
        if code not in excluded and "ETF" not in (name + item.get("英文简称", "")).upper():
            hongkong.append((code, name, "HK"))

    result = {}
    for raw_code, raw_name, market in mainland + hongkong:
        digits = str(raw_code or "").strip()
        length = 5 if market == "HK" else 6
        if not digits.isdigit() or len(digits) > length or int(digits) == 0:
            continue
        code = digits.zfill(length)
        result[f"{code}.{market}"] = {
            "code": code, "name": str(raw_name or code).strip(), "market": market,
            "pb": None, "quote_date": None, "market_cap": None, "debt": None, "debt_date": None,
            "annual": [], "dividends": [],
        }
    if sum(row["market"] == "HK" for row in result.values()) < 300 or len(result) < 4500:
        raise RuntimeError("交易所股票名单数量异常")
    return result


def quote_chunk(symbols):
    body = get_text(TENCENT_QUOTE + ",".join(symbols), referer="https://gu.qq.com/", encoding="gb18030")
    result = {}
    for line in body.split(";"):
        match = re.search(r'v_([a-z]{2}\d{5,6})="([^"]*)"', line)
        if not match:
            continue
        symbol, fields = match[1], match[2].split("~")
        hongkong = symbol.startswith("hk")
        pb_index = 58 if hongkong else 46
        if len(fields) <= pb_index:
            continue
        digits = re.sub(r"\D", "", fields[30])[:8]
        quote_day = f"{digits[:4]}-{digits[4:6]}-{digits[6:]}" if len(digits) == 8 else None
        # Tencent quotes market capitalization in hundreds of millions of quote currency.
        cap = number(fields[45])
        if hongkong and (len(fields) <= 75 or fields[75] != "HKD"):
            cap = None
        result[symbol] = {
            "pb": number(fields[pb_index]), "quote_date": quote_day, "name": fields[1].strip(),
            "market_cap": cap * 100_000_000 if cap is not None and cap > 0 and quote_day else None,
            "kind": fields[63] if len(fields) > 63 else "",
        }
    return result


def attach_quotes(pool, stocks, update):
    symbols = [row["market"].lower() + row["code"] for row in stocks.values()]
    chunks = [symbols[index:index + 80] for index in range(0, len(symbols), 80)]

    def fetch(symbols):
        try:
            return quote_chunk(symbols)
        except (RuntimeError, ValueError):
            return {}

    grouped = pages(pool, fetch, chunks, update, "读取市净率和总市值")
    quotes = {symbol: data for group in grouped for symbol, data in group.items()}
    if len(quotes) < 0.75 * len(stocks):
        raise RuntimeError(f"腾讯行情返回不完整（{len(quotes)} / {len(stocks)} 只）")
    excluded = []
    for code, row in stocks.items():
        symbol = row["market"].lower() + row["code"]
        quote = quotes.get(symbol)
        if not quote:
            continue
        if row["market"] == "HK" and (quote["kind"] in {"ETF", "JJ", "FUND"} or "ETF" in quote["name"].upper()):
            excluded.append(code)
            continue
        row.update(pb=quote["pb"], quote_date=quote["quote_date"],
                   market_cap=quote["market_cap"], name=quote["name"] or row["name"])
    for code in excluded:
        stocks.pop(code)
    return len(symbols) - len(quotes)

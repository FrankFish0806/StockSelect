"""Prepare the Pages snapshot without replacing a working release with invalid data."""

import argparse
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from market_data import DIVIDEND_BASIS, save_snapshot, sync

PAGES_DIR = Path(__file__).resolve().parents[1] / "docs"
PUBLISHED_SNAPSHOT = "https://frankfish0806.github.io/StockSelect/snapshot.json"


def validate_snapshot(snapshot):
    if snapshot["dividend_basis"] != DIVIDEND_BASIS:
        raise ValueError("行情快照的股息率口径不匹配")
    updated = datetime.fromisoformat(snapshot["updated"])
    if updated.tzinfo is None:
        raise ValueError("行情快照缺少更新时间的时区")
    if snapshot["bond"]["yield"] is None or not snapshot["bond"]["date"]:
        raise ValueError("行情快照缺少十年期国债收益率")
    years = snapshot["dividend_years"]
    if len(years) != 3 or len(set(years)) != 3:
        raise ValueError("行情快照缺少三个分红年份")
    market_dates = {}
    for market in ("A", "HK"):
        stocks = [row for row in snapshot["stocks"] if (row["market"] == "HK") == (market == "HK")]
        quote_dates = [row["quote_date"] for row in stocks if row.get("quote_date") and row.get("market_cap")]
        if not quote_dates or not any(
            (item.get("total_cash") or 0) > 0 for stock in stocks for item in stock["dividends"]
        ):
            raise ValueError(f"{market} 市场缺少可用的市值或现金分红")
        market_dates[market] = max(quote_dates)
    return updated, market_dates


def read_published():
    request = Request(PUBLISHED_SNAPSHOT, headers={
        "User-Agent": "StockSelect Pages data update",
        "Cache-Control": "no-cache",
    })
    try:
        with urlopen(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        return None


def prepare_snapshot(destination, refresh):
    seed = json.loads(destination.read_text(encoding="utf-8"))
    published = read_published()
    candidates = [seed] if published is None else [seed, published]
    previous = max(candidates, key=lambda snapshot: validate_snapshot(snapshot)[0])
    previous_updated, previous_dates = validate_snapshot(previous)
    if not refresh:
        save_snapshot(previous, destination)
        return previous

    with TemporaryDirectory() as temporary_dir:
        temp_snapshot = Path(temporary_dir) / "snapshot.json"
        save_snapshot(previous, temp_snapshot)
        fresh = sync(lambda message, *_: print(message, flush=True), temp_snapshot)

    fresh_updated, fresh_dates = validate_snapshot(fresh)
    if fresh_updated < previous_updated or any(fresh_dates[market] < day for market, day in previous_dates.items()):
        raise ValueError("本次采集的更新时间或行情日期早于已发布快照")
    save_snapshot(fresh, destination)
    return fresh


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="从公开数据源重新采集行情和财报")
    args = parser.parse_args()
    snapshot = prepare_snapshot(PAGES_DIR / "snapshot.json", args.refresh)
    print(f"快照 {snapshot['updated']}，共 {len(snapshot['stocks'])} 只股票", flush=True)


if __name__ == "__main__":
    main()

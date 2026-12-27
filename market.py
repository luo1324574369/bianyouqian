import csv
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from io import StringIO
import json
import os
import ssl
from threading import Event, Lock, Thread
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import truststore

from ledger import LOCAL, now


ECB = "https://data-api.ecb.europa.eu/service/data/EXR/D.CNY+HKD+USD.EUR.SP00.A"
TUSHARE = "https://api.tushare.pro"
DAILY = {"cn": "daily", "etf": "fund_daily", "fund": "fund_nav", "hk": "hk_daily", "us": "us_daily"}
INTRADAY = {"cn": "rt_k", "etf": "rt_etf_k", "hk": "rt_hk_k"}
BRUSSELS = ZoneInfo("Europe/Brussels")
NEW_YORK = ZoneInfo("America/New_York")
TLS_CONTEXT = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


class MarketError(RuntimeError):
    pass


def request_text(url, provider, payload=None):
    request = Request(url, data=payload, headers={"User-Agent": "BianYouQian/1.0",
                                                  "Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=12, context=TLS_CONTEXT) as response:
            return response.read().decode("utf-8-sig")
    except HTTPError as error:
        raise MarketError(f"{provider} 返回 HTTP {error.code}") from None
    except (URLError, OSError, UnicodeError):
        raise MarketError(f"暂时无法连接 {provider}") from None


def positive(value):
    try:
        result = Decimal(str(value))
    except (ValueError, InvalidOperation):
        return None
    return result if result.is_finite() and 0 < result <= 10**15 else None


def exchange_rates(start):
    query = urlencode({"startPeriod": start.isoformat(), "format": "csvdata"})
    data = request_text(f"{ECB}?{query}", "欧洲央行")
    by_date = defaultdict(dict)
    for row in csv.DictReader(StringIO(data)):
        rate = positive(row.get("OBS_VALUE"))
        if rate is not None and row.get("CURRENCY") in {"CNY", "HKD", "USD"}:
            by_date[row["TIME_PERIOD"]][row["CURRENCY"]] = rate
    rates = []
    for day_text, currency_rates in by_date.items():
        if not {"CNY", "HKD", "USD"} <= currency_rates.keys():
            continue
        day = date.fromisoformat(day_text)
        at = datetime.combine(day, time(16), BRUSSELS).astimezone(LOCAL)
        for currency in ("HKD", "USD"):
            rate = currency_rates["CNY"] / currency_rates[currency]
            rates.append((currency, day_text, at.isoformat(), str(rate), "欧洲央行"))
    if not rates:
        raise MarketError("欧洲央行未返回同日汇率")
    return rates


class Tushare:
    def __init__(self, token):
        self.token = token

    def fetch(self, api_name, params):
        payload = json.dumps({"api_name": api_name, "token": self.token, "params": params}).encode()
        try:
            response = json.loads(request_text(TUSHARE, "Tushare", payload), parse_float=Decimal)
            if response["code"] != 0:
                message = str(response.get("msg", ""))
                if any(word in message for word in ("权限", "积分", "token", "Token")):
                    raise MarketError(f"Tushare {api_name} 未授权或额度不足")
                raise MarketError(f"Tushare {api_name} 请求未成功")
            data = response["data"]
            return [dict(zip(data["fields"], row)) for row in data["items"]]
        except (KeyError, ValueError, TypeError):
            raise MarketError(f"Tushare {api_name} 响应格式不完整") from None

    def history(self, kind, code, start, end):
        prices = []
        observed = now()
        cursor = start
        while cursor <= end:
            until = min(end, cursor + timedelta(days=1460))
            rows = self.fetch(DAILY[kind], {
                "ts_code": code, "start_date": cursor.strftime("%Y%m%d"), "end_date": until.strftime("%Y%m%d"),
            })
            for row in rows:
                fund = kind == "fund"
                price = positive(row.get("unit_nav" if fund else "close"))
                trade_day = provider_date(row.get("nav_date" if fund else "trade_date"))
                if price is None or trade_day is None:
                    continue
                if fund:
                    published = provider_date(row.get("ann_date")) or trade_day
                    at = datetime.combine(published, time(20, 30), LOCAL)
                    if published == observed.date():
                        at = min(at, observed)
                    status = f"正式净值 · {trade_day.isoformat()}"
                else:
                    zone = NEW_YORK if kind == "us" else LOCAL
                    close_time = time(16) if kind in {"us", "hk"} else time(15)
                    at = datetime.combine(trade_day, close_time, zone).astimezone(LOCAL)
                    status = "close"
                if at <= observed:
                    prices.append((kind, code, at.isoformat(), str(price), "Tushare", status, observed.isoformat()))
            cursor = until + timedelta(days=1)
        return prices

    def intraday(self, kind, code):
        observed = now()
        rows = self.fetch(INTRADAY[kind], {"ts_code": code})
        for row in rows:
            value = positive(row.get("close"))
            if value is not None:
                return [(kind, code, observed.isoformat(), str(value), "Tushare", "fetched", observed.isoformat())]
        return []


def provider_date(value):
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except (ValueError, TypeError):
        return None


def open_for_intraday(kind, at):
    hour = at.time()
    morning_end = time(12) if kind == "hk" else time(11, 30)
    afternoon_end = time(16) if kind == "hk" else time(15)
    return at.weekday() < 5 and (
        time(9, 30) <= hour <= morning_end or time(13) <= hour <= afternoon_end
    )


class MarketSync:
    def __init__(self, store, enabled=True):
        self.store = store
        self.token = os.environ.get("TUSHARE_TOKEN", "").strip()
        self.use_intraday = os.environ.get("TUSHARE_INTRADAY", "") == "1"
        self.enabled = enabled
        self.state = {"running": False, "last": None, "issues": [], "quotes": 0, "rates": 0}
        self.lock = Lock()
        self.wakeup = Event()
        if enabled:
            Thread(target=self.loop, name="market-sync", daemon=True).start()

    def status(self):
        with self.lock:
            return {**self.state, "configured": bool(self.token), "enabled": self.enabled}

    def trigger(self):
        if self.enabled:
            self.wakeup.set()

    def loop(self):
        last_full = None
        while True:
            requested = self.wakeup.is_set()
            self.wakeup.clear()
            today = now()
            full = requested or last_full is None or today - last_full >= timedelta(minutes=60)
            if full or self.use_intraday:
                self.refresh(full)
                if full:
                    last_full = today
            self.wakeup.wait(300 if self.use_intraday else 3600)

    def refresh(self, full):
        with self.lock:
            self.state["running"] = True
        issues = []
        quote_count, rate_count = 0, 0
        try:
            projection = self.store.projection()
            today = now().date()
            if full:
                first = date.fromisoformat(projection.first) if projection.first else today
                start = max(date(1999, 1, 4), first - timedelta(days=14))
                existing = projection.rates[("USD",)]
                if existing and date.fromisoformat(existing[0]["day"]) <= first:
                    start = max(start, date.fromisoformat(existing[-1]["day"]) - timedelta(days=7))
                try:
                    rates = exchange_rates(start)
                    self.store.persist_market_data(rates=rates)
                    rate_count = len(rates)
                except MarketError as error:
                    issues.append(str(error))
            if self.token:
                provider = Tushare(self.token)
                watched = {}
                for key, asset in projection.assets.items():
                    if not asset["code"] or not projection.position_days[key]:
                        continue
                    security = (asset["kind"], asset["code"])
                    listed = date.fromisoformat(projection.position_days[key][0])
                    if security not in watched or watched[security] > listed:
                        watched[security] = listed
                for (kind, code), listed in watched.items():
                    if full:
                        existing = [row for row in projection.quotes[(kind, code)]
                                    if row["source"] == "Tushare" and row["status"] != "fetched"]
                        start = max(date(1900, 1, 1), listed - timedelta(days=14))
                        if existing and datetime.fromisoformat(existing[0]["at"]).date() <= listed:
                            start = max(start, datetime.fromisoformat(existing[-1]["at"]).date() - timedelta(days=7))
                        try:
                            quotes = provider.history(kind, code, start, today)
                            self.store.persist_market_data(quotes=quotes)
                            quote_count += len(quotes)
                            if not quotes:
                                issues.append(f"{code} 尚无可同步的历史报价")
                        except MarketError as error:
                            issues.append(f"{code} · {error}")
                    if self.use_intraday and kind in INTRADAY and open_for_intraday(kind, now()):
                        try:
                            quotes = provider.intraday(kind, code)
                            self.store.persist_market_data(quotes=quotes)
                            quote_count += len(quotes)
                        except MarketError as error:
                            issues.append(f"{code} · {error}")
        except (OSError, ValueError, KeyError):
            issues.append("行情同步遇到异常，请稍后重试")
        finally:
            with self.lock:
                if full:
                    self.state.update(rates=rate_count, quotes=quote_count, issues=issues)
                elif issues:
                    self.state["issues"] = list(dict.fromkeys([*self.state["issues"], *issues]))
                self.state.update(running=False, last=now().isoformat())

from bisect import bisect_right
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import re
import sqlite3
from zoneinfo import ZoneInfo


LOCAL = ZoneInfo("Asia/Shanghai")
CURRENCIES = ("CNY", "HKD", "USD")
CATEGORIES = {
    "cash": ("存款与现金", None),
    "cn": ("A 股", "CNY"),
    "hk": ("港股", "HKD"),
    "us": ("美股", "USD"),
    "etf": ("场内基金", "CNY"),
    "fund": ("场外基金", "CNY"),
    "retirement": ("养老金与公积金", None),
    "fixed": ("其他固收", None),
}
EVENTS = {
    "opening": "录入期初资产",
    "external": "外部出入金",
    "transfer": "内部转账",
    "rebalance": "基金换仓",
    "buy": "买入",
    "sell": "卖出",
    "income": "分红或利息",
    "split": "拆股或份额调整",
    "correction": "更正余额或数量",
    "rename": "修改资产名称",
    "identifier": "维护证券编号",
    "category": "调整资产分类",
}
ZERO = Decimal(0)


class LedgerError(ValueError):
    pass


def now():
    return datetime.now(LOCAL)


def day_end(day):
    return datetime.combine(day, time.max, LOCAL)


def calendar_day(value):
    try:
        result = date.fromisoformat(value)
    except (ValueError, TypeError):
        raise LedgerError("请选择有效日期") from None
    if result < date(1900, 1, 1) or result > now().date():
        raise LedgerError("日期须在 1900 年至今天之间")
    return result


def amount(value, label, positive=False):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise LedgerError(f"请输入有效的{label}") from None
    if (
        not result.is_finite() or result < 0 or result > Decimal("1000000000000000")
        or result.as_tuple().exponent < -12 or (positive and not result)
    ):
        raise LedgerError(f"{label}须为有效的{'正数' if positive else '非负数'}，最多支持 12 位小数")
    return result


def name_text(value):
    name = value.strip() if isinstance(value, str) else ""
    if not name or len(name) > 80:
        raise LedgerError("资产名称须为 1 到 80 个字符")
    return name


def security_code(kind, value):
    code = value.strip().upper() if isinstance(value, str) else ""
    if kind in {"cn", "etf"}:
        match = re.fullmatch(r"([0-9]{6})(?:\.(SH|SZ|BJ))?", code)
        if match:
            number, market = match.groups()
            if not market:
                market = "SH" if number.startswith(("5", "6", "9")) else "SZ"
                if kind == "cn" and number.startswith(("4", "8", "92")):
                    market = "BJ"
            return f"{number}.{market}"
    if kind == "hk":
        match = re.fullmatch(r"([0-9]{1,5})(?:\.HK)?", code)
        if match:
            return f"{match[1].zfill(5)}.HK"
    if kind == "us" and re.fullmatch(r"[A-Z][A-Z0-9]*(?:[.\-][A-Z0-9]+)?", code) and len(code) <= 16:
        return code
    if kind == "fund":
        match = re.fullmatch(r"([0-9]{6})(?:\.(OF|SH|SZ))?", code)
        if match:
            return f"{match[1]}.{match[2] or 'OF'}"
    raise LedgerError("证券或基金编号格式不正确")


class Store:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=10)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS assets (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    kind TEXT NOT NULL, currency TEXT NOT NULL, code TEXT,
                    created_at TEXT NOT NULL, reference_code TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, day TEXT NOT NULL, created_at TEXT NOT NULL,
                    kind TEXT NOT NULL, note TEXT NOT NULL, metadata TEXT
                );
                CREATE TABLE IF NOT EXISTS legs (
                    event_id INTEGER NOT NULL REFERENCES events(id),
                    asset_id INTEGER NOT NULL REFERENCES assets(id),
                    delta TEXT NOT NULL,
                    PRIMARY KEY (event_id, asset_id)
                );
                CREATE INDEX IF NOT EXISTS legs_asset ON legs(asset_id, event_id);
                CREATE INDEX IF NOT EXISTS event_day ON events(day, id);
                CREATE TABLE IF NOT EXISTS quotes (
                    kind TEXT NOT NULL, code TEXT NOT NULL, at TEXT NOT NULL,
                    price TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL,
                    observed_at TEXT NOT NULL, PRIMARY KEY (kind, code, at, source, observed_at)
                );
                CREATE TABLE IF NOT EXISTS rates (
                    currency TEXT NOT NULL, day TEXT NOT NULL, at TEXT NOT NULL,
                    rate TEXT NOT NULL, source TEXT NOT NULL,
                    PRIMARY KEY (currency, day, source)
                );
            """)
        with self.connect(write=True) as db:
            if "reference_code" not in {column["name"] for column in db.execute("PRAGMA table_info(assets)")}:
                db.execute("ALTER TABLE assets ADD COLUMN reference_code TEXT")

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def projection(self):
        with self.connect() as db:
            return Projection(db)

    def create_asset(self, data):
        name = name_text(data.get("name"))
        kind = data.get("kind")
        if not isinstance(kind, str) or kind not in CATEGORIES:
            raise LedgerError("请选择资产类型")
        market_currency = CATEGORIES[kind][1]
        mode = data.get("mode", "quote" if market_currency else "manual")
        if mode not in ("quote", "manual") or (mode == "quote" and not market_currency):
            raise LedgerError("请选择有效的估值方式")
        currency = market_currency if mode == "quote" else data.get("currency")
        if currency not in CURRENCIES:
            raise LedgerError("请选择币种")
        code = security_code(kind, data.get("code")) if mode == "quote" else None
        initial = amount(data.get("initial"), "持仓数量" if code else "初始金额")
        day = calendar_day(data.get("day"))
        reason = data.get("reason", "opening")
        if reason not in ("opening", "external") or (reason == "external" and kind != "cash"):
            raise LedgerError("请选择正确的初始余额来源")
        with self.connect(write=True) as db:
            asset_id = db.execute(
                "INSERT INTO assets(name, kind, currency, code, created_at) VALUES (?, ?, ?, ?, ?)",
                (name, kind, currency, code, now().isoformat()),
            ).lastrowid
            self.add_event(db, day, reason, data.get("note"), {asset_id: initial})
            if code and data.get("price") not in (None, ""):
                self.add_manual_quote(db, kind, code, day, data["price"])
        return asset_id

    def replace_manual_funds(self, source_ids, name, code, current_value, note=None):
        name = name_text(name)
        market_code = security_code("fund", code)
        reference_code = market_code.removesuffix(".OF")
        value = amount(current_value, "换入基金市值", positive=True)
        if not source_ids or len(set(source_ids)) != len(source_ids):
            raise LedgerError("请选择不同的换出基金")
        day = now().date()
        with self.connect(write=True) as db:
            if db.execute(
                "SELECT 1 FROM assets WHERE kind='fund' AND (reference_code=? OR code=?)",
                (reference_code, market_code),
            ).fetchone():
                raise LedgerError("换入基金已存在")
            event_legs = {}
            for asset_id in source_ids:
                asset = self.find_asset(db, asset_id)
                balance = self.balance_at(db, asset_id, day)
                if (asset["kind"], asset["currency"], asset["code"]) != ("fund", "CNY", None) or balance <= 0:
                    raise LedgerError("请选择有余额且按金额估值的人民币场外基金")
                event_legs[asset_id] = -balance
            asset_id = db.execute(
                "INSERT INTO assets(name, kind, currency, reference_code, created_at) VALUES (?, 'fund', 'CNY', ?, ?)",
                (name, reference_code, now().isoformat()),
            ).lastrowid
            event_legs[asset_id] = value
            self.add_event(db, day, "rebalance", note, event_legs)
        return asset_id

    def record(self, data):
        kind = data.get("kind")
        if not isinstance(kind, str) or kind not in EVENTS or kind in {"opening", "rebalance"}:
            raise LedgerError("请选择操作类型")
        day = calendar_day(data.get("day"))
        with self.connect(write=True) as db:
            asset = self.find_asset(db, data.get("asset_id"))
            asset_id = asset["id"]
            cash_operation = kind in {"external", "income", "transfer"}
            if cash_operation and asset["kind"] != "cash":
                raise LedgerError("请选择现金账户")
            if kind == "rename":
                new_name = name_text(data.get("name"))
                if new_name == asset["name"]:
                    raise LedgerError("名称未变化")
                db.execute("UPDATE assets SET name=? WHERE id=?", (new_name, asset_id))
                return self.add_event(db, day, kind, data.get("note"), {asset_id: ZERO},
                                      f'{asset["name"]} → {new_name}')
            if kind == "identifier":
                if asset["code"] or not CATEGORIES[asset["kind"]][1]:
                    raise LedgerError("请选择按金额估值的证券或基金")
                value = data.get("reference_code")
                market = asset["kind"]
                if market == "etf":
                    market = {"HKD": "hk", "USD": "us"}.get(asset["currency"], market)
                code = security_code(market, value).removesuffix(".OF") if value not in ("", None) else None
                previous = asset["reference_code"]
                if previous == code:
                    raise LedgerError("编号未变化")
                db.execute("UPDATE assets SET reference_code=? WHERE id=?", (code, asset_id))
                return self.add_event(db, day, kind, data.get("note"), {asset_id: ZERO},
                                      f'{previous or "空"} → {code or "空"}')
            if kind == "category":
                category = data.get("category")
                if not isinstance(category, str) or category not in CATEGORIES:
                    raise LedgerError("请选择有效的资产分类")
                if asset["code"] or asset["reference_code"]:
                    raise LedgerError("请为没有证券编号的手工估值资产调整分类")
                if category == asset["kind"]:
                    raise LedgerError("分类未变化")
                db.execute("UPDATE assets SET kind=? WHERE id=?", (category, asset_id))
                labels = f'{CATEGORIES[asset["kind"]][0]} → {CATEGORIES[category][0]}'
                return self.add_event(db, day, kind, data.get("note"), {asset_id: ZERO}, labels)
            if kind == "transfer":
                target = self.find_asset(db, data.get("other_id"))
                if target["kind"] != "cash" or target["id"] == asset_id:
                    raise LedgerError("请选择另一个现金账户")
                sent = amount(data.get("amount"), "转出金额", positive=True)
                received = (sent if asset["currency"] == target["currency"] else
                            amount(data.get("received"), "到账金额", positive=True))
                event_legs = {asset_id: -sent, target["id"]: received}
            elif kind in {"buy", "sell"}:
                cash = self.find_asset(db, data.get("other_id"))
                if not asset["code"] or cash["kind"] != "cash" or cash["currency"] != asset["currency"]:
                    raise LedgerError("交易需使用与证券同币种的现金账户")
                quantity = amount(data.get("quantity"), "成交数量", positive=True)
                gross = amount(data.get("amount"), "成交总额", positive=True)
                fee = amount(data.get("fee") or 0, "手续费")
                if kind == "sell" and fee > gross:
                    raise LedgerError("手续费不能超过卖出金额")
                event_legs = {asset_id: quantity if kind == "buy" else -quantity,
                              cash["id"]: -gross - fee if kind == "buy" else gross - fee}
            elif kind in {"correction", "split"}:
                if kind == "split" and not asset["code"]:
                    raise LedgerError("请选择证券或基金")
                before = self.balance_at(db, asset_id, day)
                after = amount(data.get("amount"), "更正后的余额或数量")
                if before == after:
                    raise LedgerError("余额或数量未变化")
                event_legs = {asset_id: after - before}
            else:
                delta = amount(data.get("amount"), "变动金额", positive=True)
                if kind == "external":
                    if data.get("direction") not in ("in", "out"):
                        raise LedgerError("请选择入金或出金")
                    if data["direction"] == "out":
                        delta = -delta
                event_legs = {asset_id: delta}
            for related in event_legs:
                first = db.execute(
                    """SELECT min(events.day) FROM events JOIN legs ON events.id=legs.event_id
                    WHERE legs.asset_id=?""", (related,),
                ).fetchone()[0]
                if first and day.isoformat() < first:
                    raise LedgerError(f"变动日期不能早于资产的起始日期 {first}")
            event = self.add_event(db, day, kind, data.get("note"), event_legs)
            for related in event_legs:
                self.ensure_nonnegative(db, related)
            return event

    @staticmethod
    def find_asset(db, asset_id):
        if type(asset_id) is not int:
            raise LedgerError("请选择有效资产")
        asset = db.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
        if asset is None:
            raise LedgerError("找不到该资产")
        return asset

    @staticmethod
    def add_event(db, day, kind, note, event_legs, metadata=None):
        note = note.strip() if isinstance(note, str) else ""
        if len(note) > 500:
            raise LedgerError("备注不能超过 500 个字符")
        event_id = db.execute(
            "INSERT INTO events(day, created_at, kind, note, metadata) VALUES (?, ?, ?, ?, ?)",
            (day.isoformat(), now().isoformat(), kind, note, metadata),
        ).lastrowid
        db.executemany("INSERT INTO legs VALUES(?, ?, ?)",
                       [(event_id, asset_id, str(delta)) for asset_id, delta in event_legs.items()])
        return event_id

    @staticmethod
    def balance_at(db, asset_id, day):
        rows = db.execute(
            """SELECT delta FROM legs JOIN events ON events.id=legs.event_id
            WHERE asset_id=? AND day<=?""", (asset_id, day.isoformat()),
        )
        return sum((Decimal(row["delta"]) for row in rows), ZERO)

    @staticmethod
    def ensure_nonnegative(db, asset_id):
        rows = db.execute(
            """SELECT day, delta FROM legs JOIN events ON events.id=legs.event_id
            WHERE asset_id=? ORDER BY day, event_id""", (asset_id,),
        )
        balance = ZERO
        for row in rows:
            balance += Decimal(row["delta"])
            if balance < 0:
                raise LedgerError(f"{row['day']} 的余额或持仓将变为负数，变动未保存")

    def manual_quote(self, asset_id, data):
        day = calendar_day(data.get("day"))
        with self.connect(write=True) as db:
            asset = self.find_asset(db, asset_id)
            if not asset["code"]:
                raise LedgerError("手工估值资产请直接调整金额")
            self.add_manual_quote(db, asset["kind"], asset["code"], day, data.get("price"))

    @staticmethod
    def add_manual_quote(db, kind, code, day, price):
        value = amount(price, "报价", positive=True)
        observed = now()
        at = min(day_end(day), observed)
        db.execute(
            "INSERT INTO quotes VALUES (?, ?, ?, ?, ?, ?, ?)",
            (kind, code, at.isoformat(), str(value), "手动录入", "manual", observed.isoformat()),
        )

    def persist_market_data(self, quotes=(), rates=()):
        with self.connect(write=True) as db:
            db.executemany(
                """INSERT INTO quotes
                SELECT ?, ?, ?, ?, ?, ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM quotes WHERE kind=? AND code=? AND at=? AND price=? AND source=? AND status=?
                )""", [(*quote, *quote[:6]) for quote in quotes],
            )
            db.executemany("INSERT OR REPLACE INTO rates VALUES (?, ?, ?, ?, ?)", rates)

    def backup(self, path):
        source = sqlite3.connect(self.path)
        destination = sqlite3.connect(path)
        try:
            source.backup(destination)
            destination.execute("PRAGMA journal_mode=DELETE")
        finally:
            destination.close()
            source.close()


class Projection:
    def __init__(self, db):
        self.assets = {row["id"]: dict(row) for row in db.execute("SELECT * FROM assets ORDER BY id")}
        self.events = {}
        self.positions = defaultdict(list)
        self.position_days = defaultdict(list)
        balances = defaultdict(lambda: ZERO)
        for row in db.execute("""
            SELECT events.*, legs.asset_id, legs.delta FROM events
            JOIN legs ON events.id=legs.event_id ORDER BY events.day, events.id, asset_id
        """):
            key = row["asset_id"]
            delta = Decimal(row["delta"])
            event = self.events.setdefault(row["id"], {
                **{field: row[field] for field in ("id", "day", "kind", "created_at", "note", "metadata")},
                "label": EVENTS[row["kind"]], "legs": [],
            })
            event["legs"].append({
                "asset_id": key, "name": self.assets[key]["name"], "kind": self.assets[key]["kind"],
                "currency": self.assets[key]["currency"], "priced": bool(self.assets[key]["code"]),
                "before": balances[key], "delta": delta,
                "after": balances[key] + delta,
            })
            balances[key] += delta
            self.positions[key].append(balances[key])
            self.position_days[key].append(row["day"])
        self.quotes, self.quote_times = self.index_rows(
            db.execute("SELECT * FROM quotes ORDER BY at, observed_at"), ("kind", "code"), "at",
        )
        self.rates, self.rate_times = self.index_rows(
            db.execute("SELECT * FROM rates ORDER BY at"), ("currency",), "at",
        )
        self.first = next(iter(self.events.values()))["day"] if self.events else None
        self.current = now()

    @staticmethod
    def index_rows(rows, keys, timeline):
        entries, times = defaultdict(list), defaultdict(list)
        for row in rows:
            key = tuple(row[field] for field in keys)
            entries[key].append(dict(row))
            times[key].append(datetime.fromisoformat(row[timeline]))
        return entries, times

    @staticmethod
    def latest(entries, times, key, cutoff):
        index = bisect_right(times[key], cutoff) - 1
        return entries[key][index] if index >= 0 else None

    def fx(self, currency, cutoff):
        if currency == "CNY":
            return Decimal(1), None
        row = self.latest(self.rates, self.rate_times, (currency,), cutoff)
        return (Decimal(row["rate"]), row) if row else (None, None)

    def valuation(self, asset, quantity, cutoff):
        quote = None
        if asset["code"]:
            quote = self.latest(self.quotes, self.quote_times, (asset["kind"], asset["code"]), cutoff)
        price = Decimal(quote["price"]) if quote else (None if asset["code"] else Decimal(1))
        native = quantity * price if price is not None else (None if quantity else ZERO)
        rate, fx_entry = self.fx(asset["currency"], cutoff)
        value = native * rate if native is not None and rate is not None else (None if quantity else ZERO)
        return {**asset, "quantity": quantity, "native": native, "value": value,
                "quote": quote, "fx": fx_entry}

    def snapshot(self, day, opening=False):
        cutoff = min(day_end(day), self.current)
        day_text = day.isoformat()
        values = {kind: ZERO for kind in CATEGORIES}
        assets = []
        openings = {}
        if opening:
            openings = {leg["asset_id"]: leg["delta"] for event in self.events.values()
                        if event["kind"] == "opening" and event["day"] == day_text for leg in event["legs"]}
        for key, asset in self.assets.items():
            index = bisect_right(self.position_days[key], day_text) - 1
            if index < 0 or (opening and key not in openings):
                continue
            quantity = openings[key] if opening else self.positions[key][index]
            value = self.valuation(asset, quantity, cutoff)
            assets.append(value)
            if value["value"] is not None:
                values[asset["kind"]] += value["value"]
        missing = sum(item["value"] is None for item in assets)
        covered = bool(self.first and day_text >= self.first)
        return {"day": day_text, "total": sum(values.values(), ZERO) if covered else None,
                "values": values if covered else None, "assets": assets, "missing": missing,
                "count": sum(bool(item["quantity"]) for item in assets)}

    def period(self, start, end):
        close = self.snapshot(end)
        if self.first is None or end.isoformat() < self.first:
            return {"start": start.isoformat(), "end": end.isoformat(), "opening": None, "closing": None,
                    "change": None, "net": None, "profit": None, "missing": 0, "operations": 0}
        actual_start = max(start, date.fromisoformat(self.first))
        first_period = actual_start.isoformat() == self.first
        opening = self.snapshot(actual_start, opening=True) if first_period else self.snapshot(start - timedelta(days=1))
        net, missing_flows, operations = ZERO, 0, 0
        for event in self.events.values():
            if not actual_start.isoformat() <= event["day"] <= end.isoformat():
                continue
            operations += 1
            if event["kind"] not in {"external", "opening"} or (first_period and event["day"] == self.first and event["kind"] == "opening"):
                continue
            for leg in event["legs"]:
                if not leg["delta"]:
                    continue
                day = date.fromisoformat(event["day"])
                value = self.valuation(self.assets[leg["asset_id"]], leg["delta"], min(day_end(day), self.current))
                if value["value"] is None:
                    missing_flows += 1
                else:
                    net += value["value"]
        missing = opening["missing"] + close["missing"] + missing_flows
        change = close["total"] - opening["total"] if not (opening["missing"] or close["missing"]) else None
        return {"start": actual_start.isoformat(), "end": end.isoformat(), "opening": opening["total"],
                "closing": close["total"], "change": change, "net": net if not missing_flows else None,
                "profit": change - net if change is not None and not missing_flows else None,
                "missing": missing, "operations": operations,
                "opening_values": opening["values"]}

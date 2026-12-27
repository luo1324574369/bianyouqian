from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app import create_app
from ledger import Store, now
from market import Tushare, exchange_rates


class WealthTest(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "test.sqlite3"
        self.client = create_app(self.path, sync_enabled=False).test_client()

    def asset(self, name, initial, kind="cash", day="2025-01-01", **fields):
        data = dict(name=name, initial=initial, kind=kind, day=day, currency="CNY")
        data.update(fields)
        result = self.client.post("/api/assets", json=data)
        self.assertEqual(result.status_code, 201, result.get_json())
        return result.get_json()["id"]

    def event(self, kind, asset, day="2025-01-05", expected=201, **fields):
        response = self.client.post("/api/events", json={
            "kind": kind, "asset_id": asset, "day": day, **fields,
        })
        self.assertEqual(response.status_code, expected, response.get_json())
        return response.get_json()

    def dashboard(self, month="2025-01"):
        response = self.client.get(f"/api/dashboard?month={month}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_monthly_profit_and_transfer_rollback(self):
        cash = self.asset("主账户", 100000)
        savings = self.asset("储蓄", 0)
        self.event("external", cash, direction="in", amount=20000)
        self.event("income", cash, amount=5000)
        self.event("transfer", cash, other_id=savings, amount=10000)
        error = self.event("transfer", cash, other_id=savings, amount=120000, expected=400)
        self.assertIn("负数", error["error"])
        data = self.dashboard()
        self.assertEqual([data["report"][key] for key in ("opening", "closing", "change", "net", "profit")],
                         ["100000", "125000", "25000", "20000", "5000"])
        self.assertEqual([a["quantity"] for a in data["current"]["assets"]], ["115000", "10000"])
        self.assertEqual(len(data["history"]), 5)

    def test_history_and_costs_for_buy_sell_and_backdated_price(self):
        cash = self.asset("现金", 1000)
        stock = self.asset("公司", 10, kind="cn", code="600000", price="12")
        self.event("buy", stock, other_id=cash, quantity=2, amount=25, fee=1)
        self.event("sell", stock, other_id=cash, quantity=1, amount=15, fee=1)
        self.event("correction", stock, day="2025-01-04", amount=20)
        for price in ("15", "16"):
            response = self.client.post(f"/api/assets/{stock}/quotes", json={"price": price, "day": "2025-01-31"})
            self.assertEqual(response.status_code, 201)
        data = self.dashboard()
        self.assertEqual(data["report"]["profit"], "204")
        self.assertEqual(data["current"]["assets"][1]["quantity"], "21")
        detail = self.client.get(f"/api/assets/{stock}").get_json()
        self.assertEqual([row["price"] for row in detail["quotes"]], ["16", "15", "12"])
        self.assertEqual(detail["history"][0]["legs"][-1]["after"], "21")

    def test_currency_conversion_and_prompt_privacy(self):
        savings = self.asset("我的私密账户", 1000, currency="USD")
        self.event("income", savings, amount=10, note="我的私密备注")
        self.event("external", savings, amount=100, direction="in")
        Store(self.path).persist_market_data(rates=[
            ("USD", "2025-01-01", "2025-01-01T20:00:00+08:00", "7.10", "测试"),
            ("USD", "2025-01-31", "2025-01-31T20:00:00+08:00", "7.20", "测试"),
        ])
        report = self.dashboard()["report"]
        self.assertEqual(report["net"], "710.00")
        self.assertEqual(report["profit"], "182.00")
        prompt = self.client.post("/api/prompt", json={
            "start": "2025-01-01", "end": "2025-01-31", "percent": True,
        }).get_json()["text"]
        self.assertIn("USD：100.0%", prompt)
        self.assertIn("资产名称：现金账户 1（USD）", prompt)
        for text in ("我的私密", "¥", "1000"):
            self.assertNotIn(text, prompt)

    def test_unavailable_valuation_does_not_create_false_profit(self):
        self.asset("港股", 100, kind="hk", code="700", price="12.30")
        data = self.dashboard()
        self.assertEqual(data["current"]["assets"][0]["native"], "1230.00")
        self.assertEqual(data["current"]["missing"], 1)
        self.assertIsNone(data["report"]["profit"])
        self.assertEqual(data["current"]["assets"][0]["code"], "00700.HK")

    def test_manual_foreign_fund_preserves_category_and_currency(self):
        asset = self.asset("港币场内基金", "1250", kind="etf", currency="HKD", mode="manual")
        Store(self.path).persist_market_data(rates=[
            ("HKD", "2025-01-01", "2025-01-01T20:00:00+08:00", "0.90", "测试"),
        ])
        self.event("correction", asset, amount="1300")
        data = self.dashboard()
        self.assertEqual(data["current"]["values"]["etf"], "1170.00")
        self.assertEqual(data["current"]["assets"][0]["currency"], "HKD")
        self.assertIsNone(data["current"]["assets"][0]["code"])
        self.assertFalse(data["history"][0]["legs"][0]["priced"])
        self.assertEqual(self.client.post(f"/api/assets/{asset}/quotes", json={
            "price": "1", "day": "2025-01-31",
        }).status_code, 400)

    def test_reference_identifier_is_audited_without_changing_valuation(self):
        fund = self.asset("黄金基金 份额金额", "2500.25", kind="fund", mode="manual")
        before = self.dashboard()
        self.event("identifier", fund, reference_code="100001", note="核对基金档案")
        after = self.dashboard()
        asset = after["current"]["assets"][0]
        self.assertEqual(asset["reference_code"], "100001")
        self.assertIsNone(asset["code"])
        self.assertEqual(after["current"]["total"], before["current"]["total"])
        self.assertEqual(after["report"]["profit"], before["report"]["profit"])
        self.assertEqual(after["history"][0]["metadata"], "空 → 100001")
        interval = {"start": "2025-01-01", "end": "2025-01-31"}
        self.assertNotIn("100001", self.client.post("/api/prompt", json=interval).get_json()["text"])
        self.assertIn("100001", self.client.post("/api/prompt", json={
            **interval, "include_codes": True,
        }).get_json()["text"])

    def test_reclassification_preserves_balance_and_records_category_change(self):
        fixed_income = self.asset("人工估值固收", "1200", kind="fixed")
        self.event("category", fixed_income, category="cash")
        data = self.dashboard()
        self.assertEqual(data["current"]["values"]["cash"], "1200")
        self.assertEqual(data["current"]["values"]["fixed"], "0")
        self.assertEqual(data["report"]["profit"], "0")
        self.assertEqual(data["history"][0]["metadata"], "其他固收 → 存款与现金")

    def test_fund_rebalance_uses_one_event_and_preserves_opening_valuation(self):
        today = now().date().isoformat()
        first = self.asset("甲基金", "1234.56", kind="fund", mode="manual", day=today)
        second = self.asset("乙基金", "789.10", kind="fund", mode="manual", day=today)
        target = Store(self.path).replace_manual_funds(
            [first, second], "换入基金", "100002", "2000.00",
        )
        data = self.dashboard(today[:7])
        assets = {item["id"]: item for item in data["current"]["assets"]}
        self.assertEqual([assets[first]["native"], assets[second]["native"]], ["0.00", "0.00"])
        self.assertEqual(assets[target]["reference_code"], "100002")
        self.assertEqual(assets[target]["native"], "2000.00")
        self.assertEqual(data["report"]["opening"], "2023.66")
        self.assertEqual(data["report"]["net"], "0")
        self.assertEqual(data["report"]["profit"], "-23.66")
        self.assertEqual(data["history"][0]["kind"], "rebalance")
        self.assertEqual(len(data["history"][0]["legs"]), 3)
        interval = {"start": today, "end": today}
        prompt = self.client.post("/api/prompt", json=interval).get_json()["text"]
        self.assertIn("财务规划师", prompt)
        self.assertIn("## 资产明细", prompt)
        self.assertIn("## 市场环境", prompt)
        self.assertIn("## 输出要求", prompt)
        self.assertIn("短期行动（未来 0–3 个月）", prompt)
        self.assertIn("长期行动（未来 1–5 年）", prompt)
        self.assertIn("请用简体中文回答", prompt)
        self.assertIn("资产名称：换入基金，类型：场外基金，金额：¥2,000.00", prompt)
        self.assertIn("基金换仓 1 次", prompt)
        self.assertIn("减少 甲基金（CNY 1,234.56）", prompt)
        self.assertIn("减少 乙基金（CNY 789.10）", prompt)
        self.assertIn("增加 换入基金（CNY 2,000.00）", prompt)
        self.assertNotIn("录入期初资产", prompt)
        private = self.client.post("/api/prompt", json={**interval, "percent": True}).get_json()["text"]
        self.assertIn("增加 换入基金", private)
        self.assertNotIn("2,000.00", private)

    def test_backup_contains_committed_operations(self):
        self.asset("留存", 100)
        response = self.client.get("/api/backup")
        self.assertEqual(response.status_code, 200)
        clone = sqlite3.connect(":memory:")
        self.addCleanup(clone.close)
        if hasattr(clone, "deserialize"):
            clone.deserialize(BytesIO(response.data).read())
            self.assertEqual(clone.execute("SELECT count(*) FROM events").fetchone()[0], 1)


class ProviderTest(TestCase):
    def test_reference_rate_uses_matching_dates(self):
        with patch("market.request_text", return_value=(
            "TIME_PERIOD,CURRENCY,OBS_VALUE\n2025-01-02,CNY,7.20\n"
            "2025-01-02,HKD,8\n2025-01-02,USD,1.0\n2025-01-03,USD,1.2\n"
        )):
            rates = exchange_rates(date(2025, 1, 1))
        self.assertEqual([(row[0], Decimal(row[3])) for row in rates],
                         [("HKD", Decimal("0.9")), ("USD", Decimal("7.2"))])

    def test_us_close_is_available_on_following_shanghai_day(self):
        provider = Tushare("fixture")
        with patch.object(provider, "fetch", return_value=[{"trade_date": "20250102", "close": "20.50"}]):
            prices = provider.history("us", "AAPL", date(2025, 1, 2), date(2025, 1, 2))
        self.assertEqual(prices[0][2:6], ("2025-01-03T05:00:00+08:00", "20.50", "Tushare", "close"))

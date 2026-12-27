import argparse
from collections import Counter
from datetime import date, timedelta
from io import BytesIO
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from flask import Flask, abort, jsonify, render_template, request, send_file

from ledger import CATEGORIES, CURRENCIES, LedgerError, Store, ZERO, calendar_day, now
from market import MarketSync


BASE = Path(__file__).resolve().parent

PLANNING_REQUIREMENTS = """## 市场环境
- 使用可核实的公开数据分析与当前组合相关的市场环境。说明利率、通胀、汇率和估值等关键数据的日期及来源。缺少最新数据时，按不同情景给出有条件的判断。

## 输出要求
1. 资产配置建议
   - 先判断整体配置是否合适，再给出各类资产的目标比例区间。说明调整理由，考虑资金用途、投资期限、风险承受能力、流动性、集中度、重复持仓和汇率风险。
   - 区分随时可用的现金和受限资产。根据可核实的底层资产判断基金的实际敞口。

2. 投资策略建议
   - 短期行动（未来 0–3 个月）。优先处理现金储备、近期支出和最有价值的配置或操作改进，明确先做什么、用多少资金、满足什么条件再执行、何时复盘。
   - 长期行动（未来 1–5 年）。提出定期投入计划、目标配置区间和再平衡规则，明确什么情况下需要修订计划。
   - 两个阶段都结合资金流向和实际操作记录。区分外部出入金、内部换仓、记账更正和估值变化。缺少成交明细时，将换仓前后的金额差作为账面估值差分析。

3. 金融产品与替代方案
   - 比较保留现有持仓、合并重复配置和换成其他合适产品的取舍。重点比较风险、流动性、分散程度、费率、税务影响和换仓成本。
   - 产品适配性和当前条款可核实时，给出具体示例、优缺点和买入前检查项。信息不足时，给出可替代的产品类型和筛选标准。单项持仓用于支持组合层面的判断。

4. 财务规划建议
   - 评估现金流、应急资金和退休准备。结合已确认的个人情况，指出保险保障缺口和税务规划事项。
   - 收入、支出、负债、税收居民身份或保障情况缺失时，说明假设并按条件给出建议。

5. 主要风险与注意事项
   - 说明可能改变计划的市场风险、政策变化和个人情况，给出可执行的风险控制措施，并简要提示投资风险。

6. 其他考虑
   - 在与本组合或目标相关时，分析经济周期、跨市场相关性、环境社会与公司治理因素或数字资产的影响。
   - 最后列出最优先的 3–5 项行动，以及最多 3 个会实质影响计划的待确认问题。

请用简体中文回答，依据本报告的资产和金额，并注明关键假设。"""


def shift_month(day, offset):
    index = day.year * 12 + day.month - 1 + offset
    return date(index // 12, index % 12 + 1, 1)


def selected_month(value, today):
    if value:
        if len(value) != 7:
            raise LedgerError("请选择有效月份")
        return calendar_day(value + "-01")
    return today.replace(day=1)


def points(projection, span, today):
    if span == "month":
        dates = [min(shift_month(today, offset + 1) - timedelta(days=1), today) for offset in range(-11, 1)]
    else:
        sunday = today + timedelta(days=6 - today.weekday())
        dates = [min(sunday + timedelta(weeks=offset), today) for offset in range(-11, 1)]
    result = []
    for day in dates:
        snapshot = projection.snapshot(day)
        result.append({key: snapshot[key] for key in ("day", "values", "total", "missing")})
    return result


def make_prompt(projection, data):
    start, end = calendar_day(data.get("start")), calendar_day(data.get("end"))
    if start > end:
        raise LedgerError("开始日期须早于或等于结束日期")
    period = projection.period(start, end)
    snapshot = projection.snapshot(end)
    total = snapshot["total"]
    if total is None:
        raise LedgerError("这个区间还没有资产数据")
    percent = data.get("percent") is True
    include_codes = data.get("include_codes") is True

    def formatted(value):
        if value is None:
            return "数据不足"
        if percent:
            return f"{value / total:.2%}" if total else "期末总资产为零"
        return f"¥{value:,.2f}"

    def share(value, denominator):
        return f"{value / denominator:.1%}" if denominator else "—"

    lines = [
        "请以一名具有财富管理和市场分析经验的财务规划师身份，结合我的资产配置、现金流、近期操作和当前市场环境，"
        "提供个性化建议。重点判断整体配置是否适合我的资金需求，有哪些产品或配置可以替代，以及短期和长期应该采取哪些行动。",
        "",
        "## 资产明细",
        f"- 总资产：{'金额已隐藏，仅展示占比' if percent else formatted(total)}",
        f"- 统计区间：{period['start']} 至 {period['end']}",
        "- 计价币种：人民币（CNY）",
        "- 金额以期末已估值资产的占比表示。" if percent else
        "- 资产金额统一以人民币展示，操作金额和份额在记录中单独注明。",
        f"- 期初资产：{formatted(period['opening'])}",
        f"- 总资产变动：{formatted(period['change'])}",
        f"- 外部净入金：{formatted(period['net'])}",
        f"- 扣除外部净入金后的盈亏：{formatted(period['profit'])}",
        f"- 估值数据缺失：区间 {period['missing']} 项，期末 {snapshot['missing']} 项",
        "- 账本未记录流动性、风险评级和标签。请确认会影响建议的缺失信息。",
        "",
        "- 当前资产配置",
    ]
    asset_names = {
        asset["id"]: " ".join(asset["name"].split())
        for asset in snapshot["assets"] if asset["kind"] != "cash"
    }
    cash_accounts = [asset for asset in snapshot["assets"] if asset["kind"] == "cash"]
    for number, asset in enumerate(cash_accounts, start=1):
        asset_names[asset["id"]] = f"现金账户 {number}（{asset['currency']}）"
    amount_label = "占比" if percent else "金额"
    for asset in snapshot["assets"]:
        code = asset["code"] or asset["reference_code"]
        code_info = f"，编号：{code}" if include_codes and code else ""
        lines.append(
            f"  - 资产名称：{asset_names[asset['id']]}，类型：{CATEGORIES[asset['kind']][0]}，"
            f"{amount_label}：{formatted(asset['value'])}{code_info}"
        )

    lines.extend(("", "- 各类资产占比（期初 → 期末）"))
    for kind, end_value in snapshot["values"].items():
        start_value = period["opening_values"][kind]
        if start_value or end_value:
            allocation = f"{share(start_value, period['opening'])} → {share(end_value, total)}"
            lines.append(f"  - {CATEGORIES[kind][0]}：{allocation}")
    lines.append("- 期末持仓币种分布（按人民币价值计算）")
    for currency in CURRENCIES:
        value = sum(
            (asset["value"] for asset in snapshot["assets"]
             if asset["currency"] == currency and asset["value"] is not None), ZERO,
        )
        if value:
            lines.append(f"  - {currency}：{share(value, total)}")

    bookkeeping = {"opening", "rename", "identifier", "category"}
    events = [
        event for event in projection.events.values()
        if period["start"] <= event["day"] <= period["end"] and event["kind"] not in bookkeeping
    ]
    lines.extend(("", "## 近期操作"))
    if events:
        counts = Counter(event["label"] for event in events)
        lines.append("- 区间操作汇总：" + "，".join(
            f"{label} {count} 次" for label, count in counts.items()
        ))
        lines.append("- 近期操作明细")
        for event in events[-8:]:
            lines.append(f"  - {event['day']} {event['label']}")
            for leg in event["legs"]:
                delta = leg["delta"]
                if not delta:
                    continue
                direction = "增加" if delta > 0 else "减少"
                detail = f"    - {direction} {asset_names[leg['asset_id']]}"
                if not percent:
                    if leg["priced"]:
                        detail += f"（{abs(delta).normalize():,f} 股或份）"
                    else:
                        detail += f"（{leg['currency']} {abs(delta):,.2f}）"
                lines.append(detail)
    else:
        lines.append("- 统计区间内暂无资金操作记录。")
    lines.extend(("", PLANNING_REQUIREMENTS))
    return "\n".join(lines)


def create_app(db_path=None, sync_enabled=True):
    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=200_000, TRUSTED_HOSTS=["127.0.0.1", "localhost", "[::1]"])
    path = Path(db_path or os.environ.get("BIANYOUQIAN_DB", BASE / "data" / "wealth.sqlite3"))
    store = Store(path)
    sync = MarketSync(store, enabled=sync_enabled)

    @app.before_request
    def same_origin():
        if request.method == "POST":
            origin = request.headers.get("Origin") or request.headers.get("Referer")
            if origin:
                parsed = urlsplit(origin)
                if parsed.netloc != request.host or parsed.scheme != request.scheme:
                    abort(403)

    @app.after_request
    def response_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        )
        if not request.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(LedgerError)
    def invalid(error):
        return jsonify(error=str(error)), 400

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(413)
    @app.errorhandler(415)
    def bad_request(error):
        return jsonify(error="请求格式无效，或请求来源不是当前本地网页"), error.code

    def payload():
        data = request.get_json()
        if not isinstance(data, dict):
            raise LedgerError("请提交有效的表单")
        return data

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/dashboard")
    def dashboard():
        projection = store.projection()
        today = projection.current.date()
        month = selected_month(request.args.get("month"), today)
        end = min(shift_month(month, 1) - timedelta(days=1), today)
        span = request.args.get("span", "month")
        if span not in ("week", "month"):
            raise LedgerError("请选择周度或月度趋势")
        return jsonify({
            "today": today.isoformat(),
            "first": projection.first,
            "categories": {kind: label for kind, (label, _) in CATEGORIES.items()},
            "current": projection.snapshot(today),
            "report": projection.period(month, end),
            "series": points(projection, span, today),
            "history": list(reversed(projection.events.values())),
            "sync": sync.status(),
        })

    @app.get("/api/assets/<int:asset_id>")
    def asset_detail(asset_id):
        projection = store.projection()
        if asset_id not in projection.assets:
            raise LedgerError("找不到该资产")
        asset = projection.assets[asset_id]
        return jsonify({
            "asset": asset,
            "quotes": list(reversed(projection.quotes[(asset["kind"], asset["code"])])),
            "history": [event for event in reversed(projection.events.values())
                        if any(leg["asset_id"] == asset_id for leg in event["legs"])],
        })

    @app.post("/api/assets")
    def create_asset():
        asset_id = store.create_asset(payload())
        sync.trigger()
        return jsonify(id=asset_id), 201

    @app.post("/api/events")
    def record():
        event_id = store.record(payload())
        return jsonify(id=event_id), 201

    @app.post("/api/assets/<int:asset_id>/quotes")
    def manual_quote(asset_id):
        store.manual_quote(asset_id, payload())
        return jsonify(ok=True), 201

    @app.route("/api/sync", methods=["GET", "POST"])
    def sync_market():
        if request.method == "POST":
            payload()
            sync.trigger()
        return jsonify(sync.status())

    @app.post("/api/prompt")
    def prompt():
        return jsonify(text=make_prompt(store.projection(), payload()))

    @app.get("/api/backup")
    def backup():
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "wealth.sqlite3"
            store.backup(path)
            content = BytesIO(path.read_bytes())
        return send_file(content, mimetype="application/vnd.sqlite3", as_attachment=True,
                         download_name=f"变有钱-{now().date().isoformat()}.sqlite3")

    return app


def main():
    parser = argparse.ArgumentParser(description="启动变有钱本地个人财富应用")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--offline", action="store_true", help="关闭后台行情和汇率同步")
    args = parser.parse_args()
    app = create_app(args.db, not args.offline)
    app.run(host="127.0.0.1", port=args.port, use_reloader=False)


if __name__ == "__main__":
    main()

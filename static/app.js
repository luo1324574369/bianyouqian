"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const colors = {total: "#216342", cash: "#438975", cn: "#889c55", hk: "#b48446",
  us: "#6484a1", etf: "#9d7c9e", fund: "#c76f56", retirement: "#706d9c", fixed: "#8b704e"};
const kinds = {cash: "存款与现金", cn: "A 股", hk: "港股", us: "美股", etf: "场内基金", fund: "场外基金",
  retirement: "养老金与公积金", fixed: "其他固收"};
const currencies = {cn: "CNY", hk: "HKD", us: "USD", etf: "CNY", fund: "CNY"};
const operations = {external: "外部出入金", transfer: "内部转账或换汇", buy: "买入", sell: "卖出",
  income: "分红或利息", split: "拆股或份额调整", correction: "更正余额或数量", rename: "修改资产名称"};
const state = {data: null, span: "month", view: "dashboard", lines: new Set(["total"]), hover: null};
const cashFmt = new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const unitsFmt = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 8});
const dateFmt = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
});

function escape(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) =>
    ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[char]);
}

function icon(name) {
  return `<svg aria-hidden="true"><use href="#i-${name}"/></svg>`;
}

function currency(value, signed = false) {
  if (value == null) return "—";
  const number = Number(value);
  const sign = number < 0 ? "−" : (number > 0 && signed ? "+" : "");
  return `${sign}¥${cashFmt.format(Math.abs(number))}`;
}

function native(value, code) {
  return value == null ? "—" : `${code} ${unitsFmt.format(Number(value))}`;
}

function quoteStatus(quote) {
  if (!quote) return "待同步";
  const labels = {manual: "手动报价", close: "收盘价", fetched: "同步报价 · 时间为获取时间"};
  return labels[quote.status] ?? quote.status;
}

function timestamp(value) {
  return value ? dateFmt.format(new Date(value)) : "—";
}

function options(values, chosen) {
  return Object.entries(values).map(([key, label]) =>
    `<option value="${escape(key)}"${String(key) === String(chosen) ? " selected" : ""}>${escape(label)}</option>`).join("");
}

async function api(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "操作未完成，请重试");
  return result;
}

function toast(message) {
  const element = $("#toast");
  element.textContent = message;
  element.hidden = false;
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => { element.hidden = true; }, 3100);
}

function addError(message) {
  const banner = $("#load-error");
  banner.textContent = message;
  banner.hidden = !message;
}

async function refresh() {
  const query = new URLSearchParams({span: state.span, month: $("#report-month").value});
  const version = (state.refreshVersion ?? 0) + 1;
  state.refreshVersion = version;
  try {
    const data = await api("/api/dashboard?" + query);
    if (version !== state.refreshVersion) return;
    addError("");
    if (!state.data) {
      $("#report-month").value = data.today.slice(0, 7);
      $("#report-month").max = data.today.slice(0, 7);
      const form = $("#prompt-form");
      form.elements.start.value = data.today.slice(0, 7) + "-01";
      form.elements.end.value = data.today;
      form.elements.start.max = data.today;
      form.elements.end.max = data.today;
      $("#asset-filter").innerHTML = '<option value="">全部类别</option>' + options(kinds);
    }
    state.data = data;
    render();
  } catch (error) {
    if (version === state.refreshVersion) addError(error.message);
  }
}

function navigate() {
  const name = location.hash.slice(1);
  state.view = ["dashboard", "assets", "history", "insights"].includes(name) ? name : "dashboard";
  $$("[data-page]").forEach((element) => { element.hidden = element.dataset.page !== state.view; });
  $$("[data-view]").forEach((element) => {
    if (element.dataset.view === state.view) element.setAttribute("aria-current", "page");
    else element.removeAttribute("aria-current");
  });
  render();
}

function metric(selector, value) {
  const element = $(selector);
  element.textContent = currency(value, true);
  element.classList.toggle("positive", Number(value) > 0);
  element.classList.toggle("negative", Number(value) < 0);
}

function allocation(snapshot) {
  const items = Object.entries(snapshot.values ?? {}).filter(([, value]) => Number(value) > 0);
  const denominator = Number(snapshot.total);
  let offset = 0;
  const stops = [];
  for (const [kind, value] of items) {
    const end = offset + Number(value) / denominator * 100;
    stops.push(`${colors[kind]} ${offset}% ${end}%`);
    offset = end;
  }
  $("#donut").style.setProperty("--donut", stops.length ? `conic-gradient(${stops.join(",")})` : "#edf1eb");
  $("#donut").setAttribute("aria-label", items.length ?
    items.map(([kind, value]) => `${kinds[kind]} ${(Number(value) / denominator * 100).toFixed(1)}%`).join("，") : "暂无资产配置");
  $("#allocation-count").textContent = items.length;
  $("#allocation-legend").innerHTML = items.length ? items.map(([kind, value]) =>
    `<div class="allocation-row"><i class="swatch" style="--swatch:${colors[kind]}"></i><span>${kinds[kind]}</span>
      <strong class="num">${currency(value)}</strong><span class="percent">${(Number(value) / denominator * 100).toFixed(1)}%</span></div>`
  ).join("") : '<p class="allocation-empty">暂无可用于分配的估值</p>';
}

function trendValue(point, key) {
  if (point.missing) return null;
  const value = key === "total" ? point.total : point.values?.[key];
  return value == null ? null : Number(value);
}

function drawTrend() {
  const canvas = $("#trend-canvas");
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height || !state.data) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  const series = state.data.series;
  const selectedLines = [...state.lines];
  const visible = series.flatMap((point) => selectedLines.map((key) => trendValue(point, key)).filter((value) => value != null));
  const maximum = Math.max(0, ...visible);
  const magnitude = maximum > 0 ? 10 ** Math.floor(Math.log10(maximum / 4)) : 1;
  const step = Math.max(1, Math.ceil(maximum / 4 / magnitude) * magnitude);
  const top = 13, bottom = height - 24, left = 50, right = width - 12;
  const x = (index) => left + (right - left) * index / Math.max(series.length - 1, 1);
  const y = (value) => bottom - (bottom - top) * value / (step * 4);
  ctx.font = "10px -apple-system, sans-serif";
  ctx.lineWidth = 1;
  for (let tick = 0; tick <= 4; tick++) {
    const value = step * tick;
    const axis = value >= 1e8 ? (value / 1e8).toLocaleString("zh-CN", {maximumFractionDigits: 1}) + "亿" :
      value >= 10000 ? (value / 10000).toLocaleString("zh-CN", {maximumFractionDigits: 1}) + "万" : unitsFmt.format(value);
    ctx.strokeStyle = "#e9eee6";
    ctx.beginPath();
    ctx.moveTo(left, y(value));
    ctx.lineTo(right, y(value));
    ctx.stroke();
    ctx.fillStyle = "#647468";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    ctx.fillText("¥" + axis, left - 6, y(value));
  }
  const tickEvery = width > 490 ? 2 : 3;
  series.forEach((point, index) => {
    if (index % tickEvery !== 0 && index !== series.length - 1) return;
    if (index % tickEvery === 0 && index === series.length - 2 && width < 360) return;
    const label = state.span === "week" ? point.day.slice(5).replace("-", "/") : Number(point.day.slice(5, 7)) + "月";
    ctx.fillStyle = "#647468";
    ctx.textAlign = index === series.length - 1 ? "right" : "center";
    ctx.fillText(label, x(index), height - 8);
  });
  const hover = state.hover;
  for (const key of selectedLines) {
    ctx.strokeStyle = colors[key];
    ctx.fillStyle = colors[key];
    ctx.lineWidth = key === "total" ? 2.6 : 1.8;
    let previous = null;
    series.forEach((point, index) => {
      const value = trendValue(point, key);
      if (value == null) {
        previous = null;
        return;
      }
      const current = [x(index), y(value)];
      if (previous) {
        ctx.beginPath();
        ctx.moveTo(...previous);
        ctx.lineTo(...current);
        ctx.stroke();
      }
      previous = current;
      ctx.beginPath();
      ctx.arc(...current, index === hover ? 4 : 2.4, 0, Math.PI * 2);
      ctx.fill();
    });
  }
  const empty = $("#trend-empty");
  empty.hidden = !!visible.length;
  if (!visible.length && state.data.current.assets.length) empty.textContent = "估值未齐的日期会在折线图中留空。";
  else empty.textContent = "录入资产后，这里将显示每期资产价值。";
  const tooltip = $("#chart-tooltip");
  tooltip.hidden = hover == null || !visible.length;
  if (!tooltip.hidden) {
    const point = series[hover];
    if (!point) return;
    tooltip.textContent = [point.day, ...selectedLines.map((kind) =>
      `${kind === "total" ? "总资产" : kinds[kind]} ${currency(trendValue(point, kind))}`)].join("\n");
    tooltip.style.left = Math.max(3, Math.min(x(hover) - 30, width - tooltip.offsetWidth - 3)) + "px";
    tooltip.style.top = "4px";
  }
}

function renderTrend() {
  const present = new Set(state.data.current.assets.map((asset) => asset.kind));
  for (const point of state.data.series) {
    for (const [kind, value] of Object.entries(point.values ?? {})) {
      if (Number(value)) present.add(kind);
    }
  }
  const legend = {total: "总资产", ...Object.fromEntries(Object.entries(kinds).filter(([kind]) => present.has(kind)))};
  $("#trend-legend").innerHTML = Object.entries(legend).map(([key, label]) =>
    `<button class="legend-button" data-line="${key}" aria-pressed="${state.lines.has(key)}">
      <i class="swatch" style="--swatch:${colors[key]}"></i>${label}</button>`).join("");
  drawTrend();
}

function assetTable(assets, showingAll) {
  if (!assets.length) return `<div class="empty">暂无资产${showingAll && $("#asset-filter").value ? "" :
    `<br><button type="button" class="button subtle" data-action="new">${icon("plus")} 录入第一项资产</button>`}</div>`;
  return `<div class="table-scroll"><table>
    <thead><tr><th scope="col">资产</th><th scope="col">类型</th><th class="num" scope="col">原币价值</th>
    <th class="num" scope="col">人民币价值</th><th scope="col">报价与汇率</th><th class="actions-cell" scope="col">操作</th></tr></thead>
    <tbody>${assets.map((asset) => {
      const quote = asset.quote;
      const source = asset.code ? quoteStatus(quote) : asset.kind === "cash" ? "手工余额" : "手工估值";
      const quoteTime = quote ? timestamp(quote.at) : "";
      return `<tr>
        <td class="asset-cell"><button class="asset-name" data-action="detail" data-id="${asset.id}">
          <i class="swatch" style="--swatch:${colors[asset.kind]}"></i>${escape(asset.name)}</button>
          <small>${asset.code ? escape(asset.code) + " · " + unitsFmt.format(Number(asset.quantity)) + " 份" :
            [asset.reference_code, asset.currency].filter(Boolean).map(escape).join(" · ")}</small></td>
        <td>${kinds[asset.kind]}</td><td class="num">${native(asset.native, asset.currency)}</td>
        <td class="num"><strong>${asset.value == null ? "待估值" : currency(asset.value)}</strong></td>
        <td>${escape(source)}<small>${escape(quoteTime)}${asset.fx ? " · 汇率 " + escape(asset.fx.day) : ""}</small></td>
        <td class="actions-cell"><button class="mini" data-action="event" data-id="${asset.id}">记变动</button></td>
      </tr>`;
    }).join("")}</tbody></table></div>`;
}

function eventTable(events) {
  if (!events.length) return '<div class="empty">暂无变动记录</div>';
  return `<div class="table-scroll"><table><thead><tr><th scope="col">生效日期</th><th scope="col">操作</th>
    <th scope="col">资产</th><th class="num" scope="col">变更前 → 后</th><th scope="col">备注与录入时间</th></tr></thead>
    <tbody>${events.map((event) => `<tr>
      <td>${escape(event.day)}</td><td><strong>${escape(event.label)}</strong></td>
      <td><span class="stacked">${event.legs.map((leg) => `<span>${escape(leg.name)}</span>`).join("")}</span></td>
      <td class="num"><span class="stacked">${event.legs.map((leg) => {
        if (["rename", "identifier", "category"].includes(event.kind)) return `<span>${escape(event.metadata)}</span>`;
        const unit = leg.priced ? "份" : leg.currency;
        return `<span>${unitsFmt.format(Number(leg.before))} → ${unitsFmt.format(Number(leg.after))} ${unit}</span>`;
      }).join("")}</span></td>
      <td>${escape(event.note)}<small>${escape(timestamp(event.created_at))}</small></td></tr>`).join("")}</tbody></table></div>`;
}

function render() {
  if (!state.data) return;
  const {current, report, today} = state.data;
  const assetFilter = $("#asset-filter").value;
  const historyFilter = $("#history-filter").value;
  $("#today-label").textContent = today.replaceAll("-", "/");
  $("#portfolio-total").textContent = currency(current.total);
  $("#portfolio-caption").textContent = current.assets.length ?
    `已估值 ${current.count - current.missing} 项${current.missing ? ` · 待估值 ${current.missing} 项` : ""}` :
    "录入后开始跟踪资产";
  metric("#metric-profit", report.profit);
  metric("#metric-change", report.change);
  metric("#metric-net", report.net);
  $("#profit-note").textContent = report.missing ? "区间估值数据未齐" :
    (report.opening == null ? "扣除外部净入金" : `${report.start.slice(5)} 至 ${report.end.slice(5)} · 扣除外部净入金`);
  $(".metric-name").textContent = $("#report-month").value === today.slice(0, 7) ? "本月盈亏" : "月度盈亏";
  $("#overview-assets").innerHTML = assetTable(current.assets.slice(0, 5), false);
  $("#all-assets").innerHTML = assetTable(current.assets.filter((asset) => !assetFilter || asset.kind === assetFilter), true);
  $("#history-filter").innerHTML = '<option value="">全部资产</option>' + current.assets.map((asset) =>
    `<option value="${asset.id}">${escape(asset.name)}</option>`).join("");
  $("#history-filter").value = historyFilter;
  $("#history-list").innerHTML = eventTable(state.data.history.filter((event) =>
    !historyFilter || event.legs.some((leg) => String(leg.asset_id) === historyFilter)));
  allocation(current);
  renderTrend();
}

function openDialog(title, body, wide = false) {
  const dlg = $("#dialog");
  $("#dialog-title").textContent = title;
  $("#dialog-content").innerHTML = body;
  dlg.classList.toggle("wide", wide);
  if (!dlg.open) dlg.showModal();
  return $("#dialog-content");
}

function formFrame(fields, caption = "保存") {
  return `<form class="dialog-form">${fields}<p class="error" role="alert" hidden></p>
    <div class="dialog-foot"><button type="button" class="button subtle" data-action="close">取消</button>
    <button class="button primary" type="submit">${caption}</button></div></form>`;
}

function dateField(label = "生效日期") {
  return `<label>${label}<input name="day" type="date" value="${state.data.today}" max="${state.data.today}" required></label>`;
}

function numberField(name, label, optional = false) {
  return `<label>${label}<input name="${name}" type="number" inputmode="decimal" min="0" step="any" ${optional ? "" : "required"}></label>`;
}

function bindSave(form, url, success, transform = (data) => data) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("button[type=submit]", form);
    const error = $(".error", form);
    error.hidden = true;
    button.disabled = true;
    try {
      await api(url, transform(Object.fromEntries(new FormData(form))));
      $("#dialog").close();
      toast(success);
      await refresh();
    } catch (exception) {
      error.textContent = exception.message;
      error.hidden = false;
    } finally {
      button.disabled = false;
    }
  });
}

function newAsset() {
  const form = $("form", openDialog("录入资产", formFrame(`
    <label>资产名称<input name="name" maxlength="80" placeholder="例如 工资卡或标普 500 ETF" required></label>
    <div class="row"><label>资产类型<select name="kind">${options(kinds, "cash")}</select></label>${dateField("起始日期")}</div>
    <div class="valuation-mode"></div><div class="asset-fields"></div>
    <label>备注 <input name="note" maxlength="500" placeholder="选填"></label>`)));
  const fields = $(".asset-fields", form);
  const mode = $(".valuation-mode", form);
  function assetFields() {
    const kind = form.elements.kind.value;
    const manual = !currencies[kind] || form.elements.mode.value === "manual";
    const currencyChoice = {CNY: "人民币 CNY", HKD: "港币 HKD", USD: "美元 USD"};
    fields.innerHTML = manual ?
      `<div class="row"><label>原币<select name="currency">${options(currencyChoice, currencies[kind] ?? "CNY")}</select></label>
        ${numberField("initial", "初始金额")}</div>
        ${kind === "cash" ? '<label>资金来源<select name="reason"><option value="opening">已有存量资产</option><option value="external">本次外部入金</option></select></label>' : ""}` :
      `<div class="row"><label>证券或基金编号<input name="code" maxlength="20" placeholder="${{cn: "600519", hk: "00700", us: "AAPL", etf: "510300", fund: "000001"}[kind]}" required></label>
        ${numberField("initial", "持有数量")}</div>
        <label>交易币种<input value="${currencyChoice[currencies[kind]]}" readonly></label>
        ${numberField("price", "初始报价（选填，原币）", true)}`;
  }
  function valuationFields() {
    mode.innerHTML = currencies[form.elements.kind.value] ?
      '<label>估值方式<select name="mode"><option value="quote">按代码与份额估值</option><option value="manual">手工填写金额</option></select></label>' : "";
    mode.hidden = !form.elements.mode;
    form.elements.mode?.addEventListener("change", assetFields);
    assetFields();
  }
  form.elements.kind.addEventListener("change", valuationFields);
  valuationFields();
  bindSave(form, "/api/assets", "资产已录入");
}

function recordEvent(assetId) {
  const assets = state.data.current.assets;
  if (!assets.length) {
    toast("请先录入资产");
    newAsset();
    return;
  }
  const form = $("form", openDialog("记录资产变动", formFrame(`
    <div class="row"><label>操作<select name="kind">${options(operations, assetId ? "correction" : "external")}</select></label>
    ${dateField()}</div><div class="event-assets"></div><div class="event-fields"></div>
    <label>备注<input name="note" placeholder="选填" maxlength="500"></label>`)));
  const assetBox = $(".event-assets", form);
  const fields = $(".event-fields", form);
  let selected = assetId;
  const assetNames = (items) => Object.fromEntries(items.map((asset) => [asset.id, asset.name + " · " + asset.currency]));
  function dependentFields() {
    const kind = form.elements.kind.value;
    const asset = assets.find((item) => String(item.id) === form.elements.asset_id.value);
    if (!asset) {
      fields.innerHTML = '<p class="dialog-copy">请先录入适用于此操作的资产。</p>';
      $("button[type=submit]", form).disabled = true;
      return;
    }
    $("button[type=submit]", form).disabled = false;
    if (kind === "external") {
      fields.innerHTML = `<div class="row"><label>方向<select name="direction"><option value="in">入金</option><option value="out">出金</option></select></label>
      ${numberField("amount", "金额 · " + asset.currency)}</div>`;
    } else if (kind === "transfer" || kind === "buy" || kind === "sell") {
      const isTransfer = kind === "transfer";
      const accounts = assets.filter((item) => item.kind === "cash" &&
        (isTransfer ? asset.id !== item.id : asset.currency === item.currency));
      if (!accounts.length) {
        fields.innerHTML = `<p class="dialog-copy">${isTransfer ? "请先录入另一笔现金资产。" : "请先录入同币种的现金账户。"} </p>`;
        $("button[type=submit]", form).disabled = true;
        return;
      }
      fields.innerHTML = `<label>${isTransfer ? "转入账户" : "结算账户"}<select name="other_id">${options(assetNames(accounts))}</select></label>
        ${isTransfer ? `<div class="row">${numberField("amount", "转出金额 · " + asset.currency)}<div class="received"></div></div>` :
        `<div class="row">${numberField("quantity", "成交份额")}${numberField("amount", "成交总额 · " + asset.currency)}</div>
          ${numberField("fee", "手续费（选填）", true)}`}`;
      if (isTransfer) {
        const inbound = () => {
          const account = accounts.find((item) => String(item.id) === form.elements.other_id.value);
          $(".received", form).innerHTML = account.currency === asset.currency ? "" :
            numberField("received", "实际到账 · " + account.currency);
        };
        form.elements.other_id.addEventListener("change", inbound);
        inbound();
      }
    } else if (kind === "rename") {
      fields.innerHTML = `<label>新名称<input name="name" maxlength="80" value="${escape(asset.name)}" required></label>`;
    } else {
      const label = kind === "income" ? "分红或利息 · " + asset.currency :
        asset.code ? "调整后的持有数量" : "更正后的金额 · " + asset.currency;
      fields.innerHTML = numberField("amount", label);
    }
  }
  function eventAssets() {
    const kind = form.elements.kind.value;
    const cashOnly = ["external", "income", "transfer"].includes(kind);
    const securityOnly = ["buy", "sell", "split"].includes(kind);
    const available = assets.filter((asset) => (!cashOnly || asset.kind === "cash") && (!securityOnly || asset.code));
    assetBox.innerHTML = `<label>${kind === "transfer" ? "转出账户" : "资产"}<select name="asset_id" required>${options(assetNames(available), selected)}</select></label>`;
    form.elements.asset_id.addEventListener("change", () => {
      selected = form.elements.asset_id.value;
      dependentFields();
    });
    dependentFields();
  }
  form.elements.kind.addEventListener("change", eventAssets);
  eventAssets();
  bindSave(form, "/api/events", "变动已记录", (data) => {
    data.asset_id = Number(data.asset_id);
    if (data.other_id) data.other_id = Number(data.other_id);
    return data;
  });
}

function manualQuote(assetId) {
  const form = $("form", openDialog("记录手动报价", formFrame(`
    <p class="dialog-copy">输入该日的原币单价或单位净值，历史报价可以在资产详情查看。</p>
    <div class="row">${dateField("报价日期")}${numberField("price", "原币单价或单位净值")}</div>`)));
  bindSave(form, `/api/assets/${assetId}/quotes`, "报价已记录");
}

async function detail(assetId) {
  try {
    const {asset, history, quotes} = await api(`/api/assets/${assetId}`);
    const quoteList = quotes.length ? `<div class="detail-table table-scroll"><table><thead>
      <tr><th scope="col">报价时间</th><th class="num" scope="col">原币单价</th><th scope="col">来源与时效</th></tr>
      </thead><tbody>${quotes.map((quote) => `<tr><td>${escape(quote.at.slice(0, 10))} · ${escape(timestamp(quote.at))}</td>
        <td class="num">${native(quote.price, asset.currency)}</td><td>${escape(quote.source)} · ${escape(quoteStatus(quote))}</td></tr>`).join("")}</tbody></table></div>` :
      '<div class="empty">暂无报价</div>';
    const code = asset.code || asset.reference_code;
    openDialog(asset.name, `<p class="dialog-copy">${kinds[asset.kind]} · ${asset.currency}${code ? " · " + escape(code) : ""}</p>
      <button class="button subtle" data-action="event" data-id="${assetId}">${icon("plus")}记录变动</button>
      ${!asset.code && currencies[asset.kind] ? `<button class="button subtle" data-action="identifier" data-id="${assetId}">${code ? "修改编号" : "补充编号"}</button>` : ""}
      ${asset.code ? `<button class="button subtle" data-action="quote" data-id="${assetId}">录入报价</button>
        <section class="detail-section"><h3>历史报价</h3>${quoteList}</section>` : ""}
      <section class="detail-section"><h3>操作记录</h3>${eventTable(history)}</section>`, true);
  } catch (error) {
    toast(error.message);
  }
}

function editIdentifier(assetId) {
  const asset = state.data.current.assets.find((item) => item.id === assetId);
  const form = $("form", openDialog("维护证券编号", formFrame(`
    <p class="dialog-copy">${escape(asset.name)} · 继续按账本里的原币金额估值。</p>
    <label>证券或基金编号<input name="reference_code" maxlength="20" value="${escape(asset.reference_code)}"></label>
    <label>核对来源<input name="note" maxlength="500" placeholder="选填"></label>`)));
  bindSave(form, "/api/events", "编号已更新", (data) => ({
    ...data, asset_id: assetId, kind: "identifier", day: state.data.today,
  }));
}

async function syncDialog() {
  try {
    const status = await api("/api/sync");
    openDialog("行情与汇率", `<p class="dialog-copy">${status.configured ?
      "已配置 Tushare。显示账号允许的最新报价和原始报价时间。" :
      "汇率由欧洲央行自动同步。配置 TUSHARE_TOKEN 后可自动同步证券行情，资产详情也可录入手动报价。"}</p>
      <p class="dialog-copy">${status.last ? "上次同步 " + escape(timestamp(status.last)) : "等待首次同步"}</p>
      ${status.issues.length ? `<ul class="error">${status.issues.map((issue) => "<li>" + escape(issue) + "</li>").join("")}</ul>` : ""}
      <div class="dialog-foot"><button type="button" class="button primary" data-action="sync" ${!status.enabled ? "disabled" : ""}>
      ${icon("sync")}${status.running ? "同步中 · 查看状态" : "立即同步"}</button></div>`);
  } catch (error) {
    toast(error.message);
  }
}

async function requestSync() {
  try {
    const status = await api("/api/sync");
    if (!status.running) {
      await api("/api/sync", {});
      toast("正在同步行情与汇率");
    }
    $("#dialog").close();
    setTimeout(refresh, 1800);
  } catch (error) {
    toast(error.message);
  }
}

document.addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.dataset.span) {
    state.span = button.dataset.span;
    $$("[data-span]").forEach((item) => item.setAttribute("aria-pressed", item === button));
    refresh();
  }
  if (button.dataset.line) {
    const key = button.dataset.line;
    if (state.lines.has(key) && state.lines.size === 1) return;
    if (state.lines.has(key)) state.lines.delete(key);
    else state.lines.add(key);
    renderTrend();
  }
  if (button.dataset.action === "close") $("#dialog").close();
  if (!state.data) return;
  const assetId = Number(button.dataset.id);
  const actions = {new: newAsset, event: () => recordEvent(assetId), detail: () => detail(assetId),
    quote: () => manualQuote(assetId), identifier: () => editIdentifier(assetId), sync: requestSync};
  if (Object.hasOwn(actions, button.dataset.action)) actions[button.dataset.action]();
});

$("#report-month").addEventListener("change", refresh);
$("#asset-filter").addEventListener("change", render);
$("#history-filter").addEventListener("change", render);
$("#sync-button").addEventListener("click", syncDialog);
$("#prompt-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.target));
  const button = $("button[type=submit]", event.target);
  button.disabled = true;
  try {
    const result = await api("/api/prompt", {...data, percent: data.percent === "on", include_codes: data.include_codes === "on"});
    $("#prompt-output").value = result.text;
    $("#copy-prompt").disabled = false;
  } catch (error) {
    toast(error.message);
  } finally {
    button.disabled = false;
  }
});
$("#copy-prompt").addEventListener("click", async () => {
  const preview = $("#prompt-output");
  try {
    await navigator.clipboard.writeText(preview.value);
    toast("提示词已复制");
  } catch {
    preview.focus();
    preview.select();
    const copied = document.execCommand("copy");
    toast(copied ? "提示词已复制" : "已选中提示词，可手动复制");
  }
});
$("#trend-canvas").addEventListener("pointermove", (event) => {
  const width = event.currentTarget.clientWidth;
  const length = state.data?.series.length ?? 1;
  state.hover = Math.max(0, Math.min(length - 1, Math.round((event.offsetX - 50) / (width - 62) * (length - 1))));
  drawTrend();
});
$("#trend-canvas").addEventListener("pointerleave", () => { state.hover = null; drawTrend(); });
new ResizeObserver(drawTrend).observe($("#trend-canvas"));
window.addEventListener("hashchange", navigate);
navigate();
refresh();
setInterval(() => { if (!document.hidden && !$("#dialog").open) refresh(); }, 25000);

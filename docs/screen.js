"use strict";

const el = (id) => document.getElementById(id);
const publishedSnapshot = document.documentElement.dataset.snapshot;
const pageSize = 20;
const dividendBasis = "annual_cash_over_latest_market_cap";
const labels = { pass: "符合条件", fail: "不符合", unknown: "资料不足" };
const exchanges = { SH: "上交所", SZ: "深交所", BJ: "北交所", HK: "港股通" };
const formatter = Intl.NumberFormat("zh-CN");
let snapshot = { stocks: [], bond: null, warnings: [], updated: null, dividend_years: [] };
let evaluated = [];
let viewed = [];
let market = "all";
let page = 1;
let sort = { key: "code", direction: 1 };
let polling;
let pendingRefresh = false;
let loadError = "";

const finite = (value) => typeof value === "number" && Number.isFinite(value);
const pct = (value, precision = 2) => finite(value) ? value.toFixed(precision) + "%" : "—";
const size = (value) => formatter.format(value);
const decimals = (value, precision = 2) => finite(value) ? value.toFixed(precision) : "—";
const currencyOf = (stock) => stock.market === "HK" ? "港币" : "人民币";
const escapeHTML = (value) => String(value ?? "").replace(/[&<>"']/g, (character) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[character]));

function dividendThreshold(bond) {
  return finite(bond?.yield) ? Math.round((bond.yield + 3) * 10000) / 10000 : null;
}

function amountLabel(value) {
  if (!finite(value)) return "—";
  if (value >= 100_000_000) return decimals(value / 100_000_000) + " 亿";
  if (value >= 10_000) return decimals(value / 10_000) + " 万";
  return formatter.format(value);
}

function evaluateStock(stock, limit) {
  const issues = [];
  let fail = false;
  let unknown = false;

  function verify(value, test, label) {
    if (!finite(value)) {
      unknown = true;
      issues.push(label + "缺少数据");
    } else if (!test(value)) {
      fail = true;
      issues.push(label + "未达标（" + value + "%）");
    }
  }

  const annual = stock.annual;
  const years = annual.map((row) => Number(row.date.slice(0, 4)));
  const consecutive = years.length === 3 && years.every((year, index) => year === years[0] - index);
  verify(stock.debt, (value) => value <= 70, "资产负债率");
  if (!consecutive) {
    unknown = true;
    issues.push("缺少三个连续财年的年报数据");
  }
  for (const row of annual) {
    verify(row.gross, (value) => value >= 30, row.date + " 毛利率");
  }
  if (!finite(stock.pb)) {
    unknown = true;
    issues.push("当前 PB 缺少数据");
  }
  if (stock.pb > 3) {
    for (const row of annual) {
      verify(row.roe, (value) => value > 15, row.date + " ROE");
    }
  }
  const hasCap = finite(stock.market_cap) && stock.market_cap > 0;
  if (!hasCap) {
    unknown = true;
    issues.push("最近交易日总市值缺少数据");
  }
  if (!finite(limit)) {
    unknown = true;
    issues.push("缺少十年期国债收益率");
  }
  if (stock.dividends.length !== 3) {
    unknown = true;
    issues.push("缺少最近三个自然年的股息数据");
  }
  for (const row of stock.dividends) {
    if (!finite(row.total_cash)) {
      unknown = true;
      issues.push(row.year + " 年现金分红总额缺少数据");
    } else if (hasCap && finite(limit)) {
      verify(row.yield, (value) => value >= limit - 1e-10, row.year + " 年股息率");
    }
  }
  return { status: fail ? "fail" : unknown ? "unknown" : "pass", issues };
}

function completeMin(rows, key) {
  return rows.length === 3 && rows.every((row) => finite(row[key]))
    ? Math.min(...rows.map((row) => row[key])) : null;
}

function applyRules() {
  const limit = dividendThreshold(snapshot.bond);
  evaluated = snapshot.stocks.map((stock, id) => ({
    ...stock, id, ...evaluateStock(stock, limit),
    gross: completeMin(stock.annual, "gross"), roe: completeMin(stock.annual, "roe"),
    dividend: completeMin(stock.dividends, "yield"),
  }));
  const hk = evaluated.filter((stock) => stock.market === "HK").length;
  const match = evaluated.filter((stock) => stock.status === "pass").length;
  const unknown = evaluated.filter((stock) => stock.status === "unknown").length;
  const bond = snapshot.bond;
  el("bond-rate").textContent = pct(bond?.yield, 4);
  el("bond-date").textContent = bond ? "中债 · " + bond.date : "等待中债数据";
  el("required-dividend").textContent = pct(limit, 4);
  el("sidebar-dividend").textContent = finite(limit) ? "≥ " + pct(limit, 4) : "国债 + 3%";
  el("universe-count").textContent = snapshot.updated ? size(evaluated.length) : "—";
  el("universe-split").textContent = snapshot.updated
    ? "A 股 " + size(evaluated.length - hk) + " · 港股通 " + size(hk) : "A 股与港股通";
  el("matched-count").textContent = snapshot.updated ? size(match) : "—";
  el("unknown-count").textContent = snapshot.updated ? size(unknown) + " 只资料不足" : "等待筛选";
  renderTable();
}

function sortStocks(left, right) {
  const a = left[sort.key];
  const b = right[sort.key];
  if (sort.key === "code") return a.localeCompare(b) * sort.direction;
  if (a === null && b === null) return left.code.localeCompare(right.code);
  if (a === null) return 1;
  if (b === null) return -1;
  return (a - b) * sort.direction || left.code.localeCompare(right.code);
}

function renderTable() {
  const status = el("status-filter").value;
  const query = el("query").value.trim().toLowerCase();
  viewed = evaluated.filter((stock) =>
    (market === "all" || (market === "HK") === (stock.market === "HK"))
    && (status === "all" || stock.status === status)
    && (!query || (stock.code + "." + stock.market).toLowerCase().includes(query)
       || stock.name.toLowerCase().includes(query))
  ).sort(sortStocks);
  const pageCount = Math.max(1, Math.ceil(viewed.length / pageSize));
  page = Math.max(1, Math.min(page, pageCount));
  const start = (page - 1) * pageSize;
  const end = Math.min(start + pageSize, viewed.length);
  el("result-count").textContent = size(viewed.length);
  el("stock-rows").innerHTML = viewed.slice(start, end).map((stock) =>
    '<tr><td><button type="button" class="stock-link" data-stock="' + stock.id + '"><strong>'
    + escapeHTML(stock.name) + "</strong><span>" + escapeHTML(stock.code) + " · " + exchanges[stock.market]
    + "</span></button></td><td>" + decimals(stock.pb) + "</td><td>" + pct(stock.debt)
    + "</td><td>" + pct(stock.gross) + "</td><td>" + pct(stock.roe)
    + "</td><td>" + pct(stock.dividend) + '</td><td><span class="pill ' + stock.status + '">'
    + labels[stock.status] + "</span></td></tr>"
  ).join("");
  el("empty").hidden = viewed.length > 0;
  if (!viewed.length) {
    el("empty-title").textContent = snapshot.updated ? "当前条件下没有股票" : "暂无行情快照";
    el("empty-text").textContent = snapshot.updated
      ? "可调整市场、状态或搜索条件。"
      : publishedSnapshot ? "当前无法加载已发布的行情，可点击「刷新快照」重试。"
      : "点击右上角的「同步数据」获取股票、财报和国债收益率。";
  }
  el("page-description").textContent = viewed.length
    ? "第 " + size(start + 1) + "–" + size(end) + " 条，共 " + size(viewed.length) + " 条" : "0 条记录";
  el("page-number").textContent = page + " / " + pageCount;
  el("prev").disabled = page <= 1;
  el("next").disabled = page >= pageCount;
  el("export").disabled = !viewed.length;
  for (const button of document.querySelectorAll("[data-sort]")) {
    const active = button.dataset.sort === sort.key;
    const header = button.closest("th");
    if (active) header.setAttribute("aria-sort", sort.direction > 0 ? "ascending" : "descending");
    else header.removeAttribute("aria-sort");
    button.querySelector("span").textContent = active ? (sort.direction > 0 ? "↑" : "↓") : "↕";
  }
}

function showDetail(id) {
  const stock = evaluated[id];
  if (!stock) return;
  const label = labels[stock.status];
  el("detail-title").textContent = stock.name;
  el("detail-code").textContent = stock.code + " · " + exchanges[stock.market];
  const financial = stock.annual.map((row) =>
    "<tr><td>" + escapeHTML(row.date) + "</td><td>" + pct(row.gross, 4) + "</td><td>" + pct(row.roe, 4) + "</td></tr>"
  ).join("");
  const dividends = stock.dividends.map((row) =>
    "<tr><td>" + escapeHTML(row.year) + "</td><td>" + amountLabel(row.total_cash)
    + "</td><td>" + pct(row.yield, 4) + "</td></tr>"
  ).join("");
  el("detail-body").innerHTML =
    '<span class="pill ' + stock.status + '">' + label + "</span>"
    + '<p class="detail-overview">PB ' + decimals(stock.pb) + " 倍"
    + (stock.quote_date ? "（" + escapeHTML(stock.quote_date) + "）" : "")
    + " · 资产负债率 " + pct(stock.debt, 4)
    + (stock.debt_date ? "（" + escapeHTML(stock.debt_date) + "）" : "") + "</p>"
    + (stock.issues.length ? "<ul>" + stock.issues.map((issue) => "<li>" + escapeHTML(issue) + "</li>").join("") + "</ul>" : "")
    + '<h3>年度财务指标</h3><table class="detail-table"><thead><tr><th>财年截止日</th><th>毛利率</th><th>ROE</th></tr></thead><tbody>'
    + (financial || '<tr><td colspan="3">暂无年度数据</td></tr>') + "</tbody></table>"
    + '<h3>年度股息率</h3><p class="detail-note">最近交易日总市值 ' + amountLabel(stock.market_cap)
    + " " + currencyOf(stock) + (stock.quote_date ? "（" + escapeHTML(stock.quote_date) + "）" : "")
    + '</p><table class="detail-table"><thead><tr><th>自然年</th><th>现金分红总额（'
    + currencyOf(stock) + "）</th><th>股息率</th></tr></thead><tbody>" + dividends + "</tbody></table>";
  el("details").showModal();
}

function download() {
  const header = ["股票代码", "名称", "交易所或范围", "PB", "行情日期", "总市值(元)", "金额币种", "资产负债率(%)", "财报日期",
    "最近财年", "毛利率(%)", "ROE(%)", "上一财年", "毛利率(%)", "ROE(%)", "上两财年", "毛利率(%)", "ROE(%)",
    "最近自然年", "现金分红总额(元)", "股息率(%)", "上一自然年", "现金分红总额(元)", "股息率(%)",
    "上两自然年", "现金分红总额(元)", "股息率(%)",
    "国债收益率(%)", "国债收益率日期", "股息率门槛(%)", "股息率规则范围", "状态", "判定说明"];
  const data = viewed.map((stock) => [
    stock.code + "." + stock.market, stock.name, exchanges[stock.market], stock.pb, stock.quote_date,
    stock.market_cap, currencyOf(stock), stock.debt, stock.debt_date,
    ...[0, 1, 2].flatMap((index) => {
      const row = stock.annual[index];
      return [row?.date, row?.gross, row?.roe];
    }),
    ...[0, 1, 2].flatMap((index) => {
      const row = stock.dividends[index];
      return [row?.year, row?.total_cash, row?.yield];
    }),
    snapshot.bond?.yield, snapshot.bond?.date, dividendThreshold(snapshot.bond),
    "全部股票", labels[stock.status], stock.issues.join("；"),
  ]);
  const quote = (value) => {
    const raw = String(value ?? "");
    const safe = typeof value === "string" && /^[\s]*[=+\-@]/.test(raw) ? "'" + raw : raw;
    return '"' + safe.replaceAll('"', '""') + '"';
  };
  const csv = [header, ...data].map((row) => row.map(quote).join(",")).join("\r\n");
  const url = URL.createObjectURL(new Blob(["\uFEFF", csv], { type: "text/csv;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = "股票筛选_" + (snapshot.updated?.slice(0, 10) || "导出") + ".csv";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function api(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) throw new Error("HTTP " + response.status);
  return response.json();
}

async function readSnapshot() {
  try {
    snapshot = await api(publishedSnapshot || "/api/snapshot", { cache: "no-store" });
    loadError = "";
    if (snapshot.updated && snapshot.dividend_basis !== dividendBasis) {
      snapshot.stocks = snapshot.stocks.map((stock) => ({
        ...stock, market_cap: null,
        dividends: snapshot.dividend_years.map((year) => ({ year, total_cash: null, yield: null })),
      }));
      loadError = "此快照缺少新版公式所需的总市值和分红总额。";
    }
  } catch {
    loadError = publishedSnapshot ? "无法读取已发布的行情快照，请重试。"
      : "无法读取本地行情。请通过「启动选股网页.bat」打开页面。";
  }
  applyRules();
}

function showStatus(state) {
  const running = Boolean(state?.running);
  const notice = el("notice");
  const info = el("freshness");
  const updated = snapshot.updated;
  const date = updated ? updated.slice(0, 16).replace("T", " ") : "";
  const warnings = snapshot.warnings || [];
  let message = loadError || warnings.join(" ");
  if (running) message = state.message || (publishedSnapshot ? "正在读取已发布的行情快照" : "正在同步数据");
  else if (state?.error) message = "同步失败：" + state.error + (updated ? "。当前显示上次保存的快照。" : "。");
  el("refresh").disabled = running;
  el("refresh").lastElementChild.textContent = publishedSnapshot
    ? (running ? "刷新中" : "刷新快照") : (running ? "同步中" : "同步数据");
  info.className = "freshness" + (running ? " busy" : updated ? " ready" : "");
  info.lastElementChild.textContent = running ? "正在同步" : updated ? "快照 " + date : "尚未同步";
  notice.hidden = !message;
  notice.classList.toggle("syncing", running);
  notice.textContent = message;
}

async function poll() {
  try {
    const state = await api("/api/status");
    if (state.running) {
      pendingRefresh = true;
      showStatus(state);
      polling = setTimeout(poll, 1500);
    } else {
      if (pendingRefresh && !state.error) {
        pendingRefresh = false;
        await readSnapshot();
      }
      pendingRefresh = false;
      showStatus(state);
    }
  } catch {
    loadError = "无法连接本地服务，请重新打开启动文件。";
    showStatus();
  }
}

el("refresh").addEventListener("click", async () => {
  if (publishedSnapshot) {
    showStatus({ running: true });
    await readSnapshot();
    showStatus();
    return;
  }
  clearTimeout(polling);
  try {
    const state = await api("/api/refresh", { method: "POST" });
    pendingRefresh = true;
    showStatus(state);
    polling = setTimeout(poll, 800);
  } catch {
    loadError = "无法启动数据同步，请检查本地服务。";
    showStatus();
  }
});

el("market-controls").addEventListener("click", (event) => {
  const button = event.target.closest("[data-market]");
  if (!button) return;
  market = button.dataset.market;
  for (const control of document.querySelectorAll("[data-market]")) {
    control.setAttribute("aria-pressed", String(control === button));
  }
  page = 1;
  renderTable();
});

for (const id of ["query", "status-filter"]) {
  el(id).addEventListener("input", () => {
    page = 1;
    renderTable();
  });
}

for (const button of document.querySelectorAll("[data-sort]")) {
  button.addEventListener("click", () => {
    const key = button.dataset.sort;
    sort = { key, direction: sort.key === key ? -sort.direction : key === "code" ? 1 : -1 };
    page = 1;
    renderTable();
  });
}

el("prev").addEventListener("click", () => {
  page -= 1;
  renderTable();
});
el("next").addEventListener("click", () => {
  page += 1;
  renderTable();
});
el("stock-rows").addEventListener("click", (event) => {
  const button = event.target.closest("[data-stock]");
  if (button) showDetail(Number(button.dataset.stock));
});
el("export").addEventListener("click", download);
el("open-method").addEventListener("click", () => el("method").showModal());
for (const dialog of document.querySelectorAll("dialog")) {
  dialog.querySelector(".close").addEventListener("click", () => dialog.close());
}

readSnapshot().then(() => publishedSnapshot ? showStatus() : poll());

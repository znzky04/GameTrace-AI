(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const verdicts = {
    PASSED: ["通过", "pass"], FAILED: ["失败", "fail"],
    NOT_COVERED: ["未覆盖", "skip"], INCONCLUSIVE: ["证据不足", "uncertain"],
  };
  const builds = { normal: "正常版", bad: "故障版", fixed: "修复版" };
  const fmt = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
  const number = n => Number.isFinite(n) ? fmt.format(n) : "—";
  const percent = n => Number.isFinite(n) ? number(n * 100) + "%" : "—";
  const delta = n => n > 0 ? "+" + number(n) : number(n);
  const caption = c => `${c.id} · ${c.title}`;
  const buildName = k => builds[k] || k;
  const steps = (c, field) => c[field].join(c.id === "GT009" ? " ＋ " : " → ") || "无记录";
  let reports = [], selected = null, polling = null, pending = false;
  let enabled = false, running = false;

  // Keep all report data as text, including event fields and server-side messages.
  function element(tag, cls = "", ...children) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    node.append(...children);
    return node;
  }
  const note = text => element("p", "note", text);
  const code = s => element("code", "", s ?? "—");
  const heading = text => element("h2", "", text);
  function status(value) {
    const [name, cls] = verdicts[value] || ["未判定", "skip"];
    return element("span", "verdict " + cls, name);
  }

  function grid(headers, rows, label) {
    const region = element("div", "table-wrap");
    region.tabIndex = 0;
    region.setAttribute("role", "region");
    region.setAttribute("aria-label", label);
    const head = element("tr", "", ...headers.map(h => element("th", "", h)));
    const body = element("tbody");
    for (const cells of rows) {
      body.append(element("tr", "", ...cells.map(c => element("td", "", c ?? "—"))));
    }
    region.append(element("table", "", element("thead", "", head), body));
    return region;
  }

  function evidenceLink(c, content) {
    const link = element("a", "case-link", content);
    link.href = "#evidence/" + selected.cases.indexOf(c);
    link.setAttribute("aria-label", `${buildName(c.build)} ${caption(c)} · ${link.textContent}`);
    return link;
  }

  function overview(report) {
    const groups = new Map();
    for (const c of report.cases) {
      if (!groups.has(c.id)) groups.set(c.id, new Map());
      groups.get(c.id).set(c.build, c);
    }
    const keys = Object.keys(builds).filter(k => report.cases.some(c => c.build === k));
    const rows = Array.from(groups.values(), group => {
      const first = group.values().next().value;
      return [
        element("span", "case-name", code(first.id), first.title),
        ...keys.map(k => group.has(k)
          ? evidenceLink(group.get(k), status(group.get(k).verdict))
          : element("span", "missing", "无记录")),
      ];
    });
    const summary = element("div", "builds");
    for (const key of keys) {
      const cases = report.cases.filter(c => c.build === key);
      const stat = element("div", "build-stat");
      const bar = element("div", "distribution");
      bar.setAttribute("aria-hidden", "true");
      const legend = element("div", "legend");
      for (const [v, [name, cls]] of Object.entries(verdicts)) {
        const count = cases.filter(c => c.verdict === v).length;
        const segment = element("span", cls);
        segment.style.flexGrow = count;
        bar.append(segment);
        legend.append(element("span", cls, name + " " + count));
      }
      stat.append(element("h3", "", builds[key], element("small", "", cases.length + " 个用例")), bar, legend);
      summary.append(stat);
    }
    const content = [
      summary,
      note(report.plan_mode === "complete"
        ? "本次重新执行全部场景。GT011 和 GT012 完整发起领取与重试，GT013 保留服务事件。"
        : "修复版的 GT011–GT013 刻意省略步骤或日志。可在本机测试台选择「完整复验」，重新执行并核对缺失的证据。"),
      heading("逐例结果"),
      note("点击判定查看请求和入账流水。无记录表示这份报告没有收录该版本的用例。"),
      grid(["用例", ...keys.map(buildName)], rows, "按版本查看用例结果"),
    ];
    if (report.score) {
      const s = report.score;
      const row = (name, result) => [name, result.tp, result.fp, result.fn,
        percent(result.precision), percent(result.recall)];
      const scores = [row("日志规则", s)];
      if (s.sql) scores.push(row("SQL 查重", s.sql));
      content.push(heading("合成集 · 重复入账检测"),
        note(`共 ${number(s.instances)} 个领取实例，使用固定样例的变体，未做盲测。两种方法读取相同日志，与本次数据库回归分开统计。`),
        grid(["方法", "正确检出", "误报", "漏报", "精确率", "召回率"], scores, "合成样例实例评测"),
        note(`日志规则因缺少证据弃判 ${number(s.abstain)} 次。漏掉的正例已计入漏报。`));
    }
    return content;
  }

  function plan(report) {
    return [
      heading("用例计划"), note("按版本核对计划步骤和实际执行记录。金额单位为金币。"),
      grid(["用例", "版本", "计划步骤", "实际步骤", "预期增量", "判定"],
        report.cases.map(c => [
          element("span", "case-name", code(c.id), c.title), buildName(c.build),
          steps(c, "planned"), steps(c, "executed"),
          code(delta(c.expected)), evidenceLink(c, status(c.verdict)),
        ]), "计划与实际步骤"),
    ];
  }

  function evidence(report, index) {
    const c = report.cases[index] || report.cases.find(x => x.verdict === "FAILED") || report.cases[0];
    const picker = element("select");
    picker.setAttribute("aria-label", "选择用例和版本");
    for (const [i, item] of report.cases.entries()) {
      picker.add(new Option(`${buildName(item.build)} · ${caption(item)}`, i, false, item === c));
    }
    picker.onchange = () => { location.hash = "evidence/" + picker.value; };
    const fact = (label, value) => element("div", "", element("dt", "", label), element("dd", "", value));
    const facts = element("dl", "facts",
      fact("玩家", code(c.player_id)), fact("耗时（ms）", code(number(c.duration_ms))),
      fact("应增 / 实增", code(delta(c.expected) + " / " + delta(c.actual))),
      fact("应有 / 实际余额", code(number(c.expected_balance) + " / " + number(c.balance))));
    const section = (title, headers, rows) => [
      heading(title + " · " + rows.length),
      rows.length ? grid(headers, rows, title) : note("这份报告没有对应记录。"),
    ];
    const postings = (title, rows) => section(title, ["流水 ID", "请求 ID", "领取 ID", "活动日", "金额"],
      rows.map(r => [code(r.entry_id), code(r.request_id), r.claim_id, r.game_day, delta(r.amount)]));
    const snapshot = c.committed_before_retry;
    const concurrent = c.events.filter(e => e.attributes?.prior_seen != null);
    const rollback = c.events.find(e => e.attributes?.balance_before_rollback != null)?.attributes;
    const sqlResult = c.sql_duplicate == null ? "无记录" : c.sql_duplicate ? "命中" : "未命中";
    return [
      element("div", "picker", heading("执行与证据"), picker),
      element("div", "reason", status(c.verdict), element("span", "", c.reason)), facts,
      element("p", "steps", "计划　", steps(c, "planned")),
      element("p", "steps", "实际　", steps(c, "executed")),
      ...section("请求", ["步骤", "请求 ID", "HTTP / 超时", "响应状态", "金额", "余额", "耗时（ms）"],
        c.requests.map(r => [r.step, code(r.request_id), code(r.status), code(r.body?.status ?? r.body?.detail),
          delta(r.body?.amount), number(r.body?.balance), number(r.latency_ms)])),
      ...(snapshot ? [
        ...postings("重试前已提交流水", snapshot.ledger),
        note(`重试前余额 ${number(snapshot.balance)} 金币，已提交 ${number(snapshot.claims.length)} 条领取记录。`),
      ] : []),
      ...postings("入账流水", c.ledger),
      note(`SQL 查重${sqlResult}。仅核对同一玩家、活动和活动日是否有多个流水 ID，无法单独判断金额或执行覆盖。`),
      ...section("服务事件", ["事件类型", "决策", "请求 ID", "流水 ID", "活动日", "金额", "事件 ID"],
        c.events.map(({ attributes: a, ...r }) => [code(r.event_type), code(a?.decision), code(r.request_id),
          code(a?.entry_id), a?.claim_instance_id, delta(a?.amount), code(r.event_id)])),
      ...(rollback ? [
        heading("回滚前后"),
        note(`连接 ${rollback.connection_id} 在事务内读到领取记录 ${rollback.claim_id_before_rollback} 和余额 ${number(rollback.balance_before_rollback)}。请求结束后，独立连接读到余额 ${number(c.balance)}、${c.claims.length} 条领取记录及 ${c.ledger.length} 笔流水。`),
      ] : []),
      ...(concurrent.length ? [
        ...section("并发读取", ["连接 ID", "读取时已有领取记录（prior_seen）", "请求 ID", "决策"],
          concurrent.map(r => [r.attributes.connection_id, code(r.attributes.prior_seen),
            code(r.request_id), code(r.attributes.decision)])),
      ] : []),
    ];
  }

  function performance(report) {
    const items = report.performance || [];
    if (!items.length) return [heading("性能"), note("本次未收录压测结果。请选择包含性能数据的执行记录。")];
    const max = Math.max(1, ...items.map(x => x.p95_ms).filter(Number.isFinite));
    const latency = ms => {
      const cell = element("div", "latency", number(ms));
      if (Number.isFinite(ms)) cell.style.setProperty("--width", (100 * ms / max) + "%");
      return cell;
    };
    const modes = { hot: "同一权益", individual: "独立权益" };
    const group = r => [buildName(r.build), modes[r.mode] || r.mode, r.users];
    const picker = element("select");
    picker.id = "burst";
    picker.setAttribute("aria-label", "选择压测轮次");
    const detail = element("div", "wallet-check");
    for (const [i, item] of items.entries()) {
      picker.add(new Option(group(item).join(" · ") + " 用户", i));
    }
    // Recount postings and wallet differences from individual rows, ignoring the summary.
    function inspectBurst() {
      const rows = items[picker.selectedIndex].reconciliation;
      if (!rows?.length) {
        detail.replaceChildren(note("本轮没有逐玩家账本。"));
        return;
      }
      const checked = rows.map(r => {
        const total = r.ledger.reduce((sum, e) => sum + e.amount, 0);
        const unique = new Set(r.ledger.map(e => e.entry_id)).size;
        const diff = r.balance - r.opening;
        return [code(r.player_id), number(r.opening), number(r.balance), r.claims.length,
          unique, number(total), delta(diff - 100), diff === total ? "相符" : "不符"];
      });
      detail.replaceChildren(grid(["玩家", "期初", "期末", "领取数", "不同流水数", "流水合计", "超出应发", "账实核对"],
        checked, "逐玩家对账"));
    }
    picker.onchange = inspectBurst;
    picker.selectedIndex = Math.max(0, items.findIndex(r => r.build === "bad" && r.mode === "hot" && r.users === 100));
    inspectBurst();
    return [
      heading("性能与业务结果"),
      note("每名虚拟用户连续请求两次。同一权益场景共享一名玩家，独立权益场景每人使用一个账号。"),
      grid(["版本", "场景", "并发用户", "异常玩家 / 总玩家", "多发金币", "HTTP 失败", "响应校验失败", "请求数"],
        items.map(r => [...group(r), number(r.business_errors) + " / " + number(r.players_count),
          number(r.overpaid), r.http_failures, r.response_failures, r.requests]), "业务对账"),
      note("按玩家核对余额、领取记录和流水，每名异常玩家只计一次。多发金币按玩家累加，不抵扣少发金额。响应校验只检查 HTTP 成功的请求。"),
      element("div", "picker burst-picker", heading("逐玩家对账"), picker),
      note("按原始流水重新计数。账实相符仅表示余额增量等于流水之和，还需核对每人应得的 100 金币。"),
      detail,
      heading("请求耗时与吞吐"),
      note("横条以本次最高 P95 为基准。数据来自本机短时并发请求，不能据此推算线上容量。"),
      grid(["版本", "场景", "并发用户", "请求数", "请求/秒", "P50 (ms)", "P95 (ms)"],
        items.map(r => [...group(r), r.requests, number(r.rps), number(r.p50_ms), latency(r.p95_ms)]), "性能数据"),
    ];
  }

  function compare(report) {
    const changes = report.comparisons || [];
    if (!changes.length) return [heading("版本复验"), note("这份报告没有提供成对的版本结果。")];
    const link = (row, build, value) => {
      const c = report.cases.find(x => x.build === build && x.id === row.id && x.verdict === value);
      return c ? evidenceLink(c, status(value)) : status(value);
    };
    return [
      heading("版本复验"),
      note(`故障版失败 ${changes.filter(row => row.before === "FAILED").length} 项，其中 ${changes.filter(row => row.verified_fix).length} 项已在同条件下复验通过。未覆盖或证据不足时仍需复查。`),
      grid(["用例", "故障版", "修复版", "判定依据"],
        changes.map(row => [element("span", "case-name", code(row.id), row.title),
          link(row, "bad", row.before), link(row, "fixed", row.after), row.reason]), "故障版与修复版"),
    ];
  }

  const pages = { overview, plan, evidence, performance, compare };
  function draw() {
    const [path, index] = location.hash.slice(1).split("/");
    const key = Object.hasOwn(pages, path) ? path : "overview";
    for (const link of document.querySelectorAll(".lab-nav a")) {
      if (link.hash === "#" + key) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    const view = $("lab-view");
    if (!selected?.cases?.length) {
      const title = selected ? "本次没有用例记录" : "还没有执行记录";
      let help = "请在本机启用测试执行，或将已有报告载入服务后刷新。";
      if (running) help = "测试完成后会自动显示结果。";
      else if (enabled) help = "点击「执行测试」，测试台将请求本地奖励服务并核对入账结果。";
      view.replaceChildren(element("div", "blank", heading(title), note(help)));
      return;
    }
    try {
      view.replaceChildren(...pages[key](selected, index));
    } catch {
      view.replaceChildren(note("无法显示这份报告，请下载原始数据检查，或选择其他执行记录。"));
    }
  }

  function reportLabel(r) {
    const mode = r.plan_mode === "complete" ? "完整复验" : "反例对照";
    return mode + (r.performance?.length ? " · 含压测" : " · 仅功能");
  }

  function conclusion(report) {
    const box = $("candidate");
    const c = report?.candidate;
    box.hidden = !c;
    if (!c) return;
    box.className = ({ PASS: "pass", HOLD: "uncertain", FAIL: "fail" })[c.status] || "fail";
    const more = c.unresolved.length ? "　待复查 " + c.unresolved.join("、") : "";
    box.replaceChildren(
      element("strong", "", "修复版 " + c.status),
      element("span", "conclusion", c.reason),
      element("small", "", "功能通过 " + c.passed + " / " + c.total + "　同条件验证修复 " + c.verified_fixes + " 项" + more + "　仅限本次实验"),
    );
  }

  async function checkSaved(report, url) {
    const label = $("checked");
    label.textContent = report ? "正在核验证据…" : "";
    label.className = "";
    $("offline").hidden = true;
    conclusion(null);
    if (!report) return;
    try {
      const response = await fetch(url + "?verify=true", { cache: "no-store" });
      if (!response.ok) throw new Error();
      const result = await response.json();
      if (selected !== report) return;
      if (!result.valid) {
        label.textContent = "证据核验失败，请勿采信以下判定";
        label.className = "fail";
        return;
      }
      label.textContent = "报告核验通过";
      label.className = "pass";
      $("offline").href = url + "?html=true";
      $("offline").hidden = false;
      conclusion(report);
    } catch {
      if (selected === report) label.textContent = "未完成报告核验";
    }
  }

  async function checkFile(file) {
    if (!file) return;
    const result = $("check-result");
    result.hidden = false;
    result.className = "";
    result.textContent = "正在本机核验 " + file.name + "…";
    $("open-file").disabled = true;
    try {
      if (file.size > 4 * 1024 * 1024) throw new Error();
      const response = await fetch("/api/v1/lab/verify", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: file,
      });
      if (!response.ok) throw new Error();
      const { valid, cases } = await response.json();
      result.className = valid ? "pass" : "fail";
      result.textContent = file.name + (valid ? " · 核验通过，证据与预设实验一致。"
        : " · 核验失败，请检查标准报告的步骤、对账和汇总。" + (cases.length ? " 涉及 " + cases.join("、") : ""));
    } catch {
      result.className = "fail";
      result.textContent = "无法核验。请使用不超过 4 MiB 的标准 JSON 报告，并确认本机服务正常。";
    } finally {
      $("verify-file").value = "";
      $("open-file").disabled = false;
    }
  }

  function selectReport(id) {
    selected = reports.find(report => report.id === id) || reports[0] || null;
    $("history").value = selected?.id || "";
    $("export").hidden = !selected;
    if (selected) $("export").href = "/api/v1/lab/reports/" + encodeURIComponent(selected.id);
    $("report-info").textContent = selected ? reportLabel(selected) + " · " + selected.source : "";
    if ($("checked")) checkSaved(selected, $("export").href);
    else if ($("lab-archive")) conclusion(selected);
    draw();
  }

  function controls() {
    $("run-suite").disabled = pending || running || !enabled;
    $("refresh").disabled = pending;
    if ($("mode")) {
      $("mode").disabled = $("run-suite").disabled;
      $("load").disabled = $("run-suite").disabled || $("load").hasAttribute("data-fixed");
    }
    $("run-state").textContent = running ? "本机测试正在执行。完成后会自动载入新报告，期间请勿关闭启动窗口。"
      : !enabled ? "只读模式。请通过本机启动器启用测试。"
      : $("mode")?.value === "complete"
        ? "将重新执行全部 45 组功能测试，补齐修复版的领取、重试和服务事件。"
        : "将故意省略修复版的部分步骤或日志，检查系统能否识别证据缺口。";
  }

  function warning(text) {
    $("lab-error").hidden = !text;
    $("lab-error").textContent = text;
  }

  async function refresh(start = false) {
    if (pending) return;
    pending = true;
    clearTimeout(polling);
    controls();
    try {
      if (start) {
        const result = await fetch("/api/v1/lab/run", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify($("mode") ? { plan_mode: $("mode").value, load_enabled: $("load").checked } : {}),
        });
        if (result.status !== 202 && result.status !== 409) {
          enabled = false;
          warning("服务未接受执行请求，请检查本机测试配置后刷新。");
          return;
        }
        running = true;
      }
      if (running) {
        const status = await fetch("/api/v1/lab?status_only=true", { cache: "no-store" });
        if (!status.ok) throw new Error();
        if ((await status.json()).running) {
          polling = setTimeout(refresh, 1500);
          return;
        }
      }
      const response = await fetch("/api/v1/lab", { cache: "no-store" });
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (!Array.isArray(data.reports)) throw new Error();
      const completed = running && !data.running;
      enabled = data.enabled === true && ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
      running = data.running === true;
      warning(data.error ? "测试任务未完成。请检查本地服务和数据库连接，已有报告仍可查看。" : "");
      const ids = data.reports.map(r => r.id);
      if (!running || !selected || completed || JSON.stringify(ids) !== JSON.stringify(reports.map(r => r.id))) {
        reports = data.reports;
        const history = $("history");
        history.disabled = !reports.length;
        history.replaceChildren(...reports.map(r => {
          const time = new Date(r.created_at).toLocaleString("zh-CN", { hour12: false });
          return new Option(reportLabel(r) + " · " + time + " · " + r.id.slice(0, 8), r.id);
        }));
        if (!reports.length) history.add(new Option("暂无记录", ""));
        selectReport(completed && !data.error ? ids[0] : selected?.id);
      }
      if (running) polling = setTimeout(refresh, 1500);
    } catch {
      enabled = running = false;
      warning("未能读取测试状态。请检查本机服务，刷新后再确认本次执行结果。");
    } finally {
      pending = false;
      controls();
    }
  }

  if ($("mode")) $("mode").onchange = controls;
  if ($("open-file")) {
    $("open-file").onclick = () => $("verify-file").click();
    $("verify-file").onchange = () => checkFile($("verify-file").files[0]);
  }
  $("history").onchange = () => selectReport($("history").value);
  $("refresh").onclick = () => refresh();
  $("run-suite").onclick = () => { if (enabled && !running) refresh(true); };
  window.addEventListener("hashchange", () => {
    draw();
    $("lab-view").focus({ preventScroll: true });
    document.querySelector(".lab-nav").scrollIntoView({ block: "nearest" });
  });
  const archive = $("lab-archive");
  if (archive) {
    const report = JSON.parse(archive.textContent);
    reports = [report];
    $("history").replaceChildren(new Option(
      new Date(report.created_at).toLocaleString("zh-CN", { hour12: false }) + " · " + report.id,
      report.id));
    $("run-suite").hidden = $("refresh").hidden = true;
    $("run-state").textContent = "离线报告 · 显示已保存的实测结果。可切换视图并下载原始证据。";
    selectReport(report.id);
    $("export").href = URL.createObjectURL(new Blob([archive.textContent], { type: "application/json" }));
    $("export").download = "gametrace-" + report.id + ".json";
  } else {
    refresh();
  }
})();

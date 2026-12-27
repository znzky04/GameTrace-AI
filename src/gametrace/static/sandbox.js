(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const endpoint = "/api/v1/lab/sandbox";
  const builds = { bad: "故障版", fixed: "修复版", normal: "正常版" };
  const verdicts = { PASSED: "通过", FAILED: "失败", INCONCLUSIVE: "证据不足" };
  const buttons = [...document.querySelectorAll("#sandbox [data-action]")];
  const labels = new Map(buttons.map(b => [b.dataset.action, b.textContent]));
  const signed = value => Number.isFinite(value) ? (value > 0 ? "+" : "") + value : "—";
  let state = null, enabled = false, running = false, pending = false, polling;

  function message(value) {
    $("error").textContent = value;
    $("error").hidden = !value;
  }

  function controls(pendingMessage) {
    const canStart = enabled && !pending && !running;
    const switching = state && state.build !== $("build").value;
    const ended = state?.actions.length >= 20;
    $("reset").disabled = $("build").disabled = !canStart;
    $("refresh").disabled = pending;
    $("export").disabled = pending || !state;
    $("export-log").disabled = pending || !state?.events.length;
    for (const b of buttons) {
      const action = b.dataset.action;
      b.disabled = !canStart || !state || switching || ended ||
        (state.available_actions && !state.available_actions.includes(action)) ||
        (action === "retry" && !state.can_retry) ||
        (action === "next_day" && state.day >= "2026-12-31");
    }
    $("notice").textContent = pendingMessage ||
      (running ? "本机有任务正在执行，完成后会自动刷新。"
      : !enabled ? "手动操作不可用，请检查本机服务后刷新。"
      : !state ? "开新局会创建测试玩家，首次启动 MySQL 需等待几秒。"
      : switching ? "已选择" + builds[$("build").value] + "，开新局后生效。当前仍展示旧玩家的记录。"
      : ended ? "已用完 20 步，请先导出本局记录，再开新局。"
      : "本局使用" + builds[state.build] + "。每次开新局都会创建新玩家。");
  }

  // Every cell is text, including IDs, action labels and details supplied by the service.
  function node(tag, value) {
    const item = document.createElement(tag);
    if (value != null) item.textContent = value;
    return item;
  }

  function table(id, title, headers, rows) {
    const section = $(id);
    section.replaceChildren(node("h3", title + " · " + rows.length));
    if (!rows.length) {
      section.append(node("p", "暂无记录"));
      return;
    }
    const grid = node("table");
    grid.setAttribute("aria-label", title);
    const head = grid.createTHead().insertRow();
    for (const h of headers) head.append(node("th", h));
    const body = grid.createTBody();
    for (const values of rows) {
      const row = body.insertRow();
      values.forEach((v, i) => {
        const cell = row.insertCell();
        cell.dataset.label = headers[i];
        cell.append(node(headers[i].endsWith("ID") ? "code" : "span", v ?? "—"));
      });
    }
    section.append(grid);
  }

  function eventDetail(a) {
    const details = [];
    if (a.connection_id != null) details.push("连接 " + a.connection_id);
    if (a.prior_seen != null) details.push("prior_seen=" + a.prior_seen);
    if (a.balance_before_rollback != null) details.push("回滚前余额 " + a.balance_before_rollback);
    if (a.claim_id_before_rollback != null) details.push("回滚前领取 ID " + a.claim_id_before_rollback);
    if (a.amount != null) details.push("金额 " + signed(a.amount));
    return details.join(" · ") || "—";
  }

  function render(next) {
    if (next && !Object.hasOwn(builds, next.build)) throw new Error();
    const difference = Number.isFinite(next?.balance) && Number.isFinite(next.expected_balance)
      ? next.balance - next.expected_balance : null;
    $("build-name").textContent = builds[next?.build] || "尚未开局";
    $("steps").textContent = (next?.actions.length || 0) + " / 20 步";
    for (const key of ["day", "balance", "opening"]) $(key).textContent = next?.[key] ?? "—";
    $("player").textContent = next?.player_id ?? "—";
    $("expected").textContent = next?.expected_balance ?? "—";
    $("difference").textContent = signed(difference);
    $("difference").dataset.changed = String(Boolean(difference));
    $("verdict").textContent = next ? verdicts[next.verdict] || "未判定" : "等待开局";
    $("verdict").dataset.result = next?.verdict || "";
    $("reason").textContent = next?.reason || "选择版本并开新局，再尝试领取奖励。";
    table("actions", "操作与数据库快照", ["步骤", "操作", "活动日", "预期余额", "实际余额", "累计领取", "累计流水", "判定"],
      (next?.actions || []).map((action, i) => {
        const snap = next.snapshots?.[i];
        return [i + 1, labels.get(action) || action, snap?.day, snap?.expected_balance,
          snap?.balance, snap?.claims?.length, snap?.ledger?.length, verdicts[snap?.verdict]];
      }));
    table("ledger", "逐笔流水", ["活动日", "金币", "领取 ID", "流水 ID", "请求 ID"],
      (next?.ledger || []).map(r => [r.game_day, signed(r.amount), r.claim_id, r.entry_id, r.request_id]));
    table("requests", "请求与响应", ["步骤", "请求 ID", "HTTP / 超时", "响应状态", "金额", "耗时 (ms)"],
      (next?.requests || []).map(r => [r.action_index, r.request_id, r.status,
        r.body?.status || r.body?.detail, signed(r.body?.amount), r.latency_ms]));
    const eventStep = new Map();
    for (const step of next?.snapshots || []) {
      for (const id of step.event_ids || []) eventStep.set(id, step.action_index);
    }
    table("events", "服务事件", ["步骤", "事件类型", "决策", "关键证据", "请求 ID", "流水 ID"],
      (next?.events || []).map(e => [eventStep.get(e.event_id), e.event_type,
        e.attributes?.decision || e.attributes?.reason, eventDetail(e.attributes || {}),
        e.request_id, e.attributes?.entry_id]));
    state = next;
    if (next) $("build").value = next.build;
  }

  async function loadState() {
    const response = await fetch(endpoint, { cache: "no-store" });
    if (!response.ok) throw new Error();
    const data = await response.json();
    enabled = data.enabled === true && ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
    running = data.running === true;
    render(data.state);
    if (running) polling = setTimeout(() => run(), 1500);
  }

  async function run(action) {
    if (pending) return;
    pending = true;
    clearTimeout(polling);
    message("");
    controls(!action ? "正在读取本局状态…" : action === "reset"
      ? "正在准备 MySQL 和新玩家，请稍候…" : "正在执行「" + labels.get(action) + "」，并核对数据库…");
    try {
      if (!action) return await loadState();
      const payload = action === "reset" ? { action, build: $("build").value }
        : { action, player_id: state.player_id };
      const response = await fetch(endpoint, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
      if (response.ok) {
        render(await response.json());
      } else if (response.status === 409) {
        await loadState();
        message("本次操作未执行。其他任务正在运行或玩家已切换，请核对当前记录。");
      } else if (response.status === 403) {
        enabled = false;
        message("当前服务未启用本机手动测试。");
      } else if (response.status === 422) {
        message("当前步骤不可用。请核对活动日和已执行的操作，或刷新状态。");
      } else {
        enabled = false;
        message("本机测试服务未就绪，请检查 MySQL 和服务状态后刷新。");
      }
    } catch {
      enabled = running = false;
      message("未能确认最新状态，页面可能仍显示上一次记录。请先刷新，避免重复提交。");
    } finally {
      pending = false;
      controls();
    }
  }

  $("build").onchange = () => controls();
  $("reset").onclick = () => run("reset");
  $("refresh").onclick = () => run();
  for (const b of buttons) b.onclick = () => run(b.dataset.action);
  function save(logOnly) {
    if (!state || pending || (logOnly && !state.events.length)) return;
    const content = logOnly ? state.events.map(row => JSON.stringify(row)).join("\n") + "\n"
      : JSON.stringify(state, null, 2);
    const blob = new Blob([content], { type: logOnly ? "application/x-ndjson" : "application/json" });
    const link = node("a");
    link.download = `gametrace-${state.build}-${state.player_id}-${state.actions.length}.${logOnly ? "jsonl" : "json"}`;
    link.href = URL.createObjectURL(blob);
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }
  $("export").onclick = () => save(false);
  $("export-log").onclick = () => save(true);
  run();
})();

/* OpsCopilot local demo client. Dependency-free, offline, no analytics. */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const els = {
    chat: $("chatStream"),
    form: $("composerForm"),
    input: $("questionInput"),
    send: $("sendButton"),
    reset: $("resetButton"),
    charCount: $("charCount"),
    followup: $("followupRow"),
    traceList: $("traceList"),
    traceCounter: $("traceCounter"),
    guardSummary: $("guardSummary"),
    headerMode: $("headerMode"),
    scenarioButtons: Array.from(document.querySelectorAll(".scenario-btn")),
  };

  const welcomeMarkup = $("welcomeMessage") ? $("welcomeMessage").outerHTML : "";
  const emptyTraceMarkup = els.traceList.innerHTML;
  const state = {
    busy: false,
    composing: false,
    started: false,
    activeScenario: null,
    sessionId: newSessionId(),
    scenarios: {},
  };

  const TOOL_META = {
    get_service_health: { icon: "i-pulse", rowLabel: "覆盖服务" },
    search_logs: { icon: "i-search", rowLabel: "命中日志" },
    recent_changes: { icon: "i-git", rowLabel: "匹配发布" },
    query_readonly: { icon: "i-database", rowLabel: "返回行" },
  };
  const SEVERITY = {
    critical: { label: "严重异常", icon: "i-alert" },
    warning: { label: "需要关注", icon: "i-alert" },
    info: { label: "信息提示", icon: "i-info" },
    success: { label: "健康通过", icon: "i-check" },
  };

  function newSessionId() {
    try {
      if (window.crypto && typeof window.crypto.randomUUID === "function") {
        return "web-" + window.crypto.randomUUID().replace(/-/g, "").slice(0, 20);
      }
    } catch (_) { /* fall through */ }
    return "web-" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
  }

  function sleep(ms) {
    return new Promise((resolve) => window.setTimeout(resolve, ms));
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[ch]);
  }

  function richText(value) {
    return escapeHtml(value).replace(/\r?\n/g, "<br>");
  }

  function icon(id, extraClass) {
    return `<svg class="icon${extraClass ? " " + extraClass : ""}" aria-hidden="true"><use href="#${id}"></use></svg>`;
  }

  function scrollChat(smooth = true) {
    window.requestAnimationFrame(() => {
      els.chat.scrollTo({ top: els.chat.scrollHeight, behavior: smooth && !reduceMotion ? "smooth" : "auto" });
    });
  }

  function autoGrow() {
    els.input.style.height = "auto";
    els.input.style.height = Math.min(els.input.scrollHeight, 112) + "px";
  }

  function syncComposer() {
    autoGrow();
    const length = els.input.value.length;
    els.charCount.textContent = `${length} / 2000`;
    els.send.disabled = state.busy || !els.input.value.trim();
  }

  function setBusy(busy) {
    state.busy = busy;
    els.reset.disabled = busy;
    els.scenarioButtons.forEach((button) => { button.disabled = busy; });
    els.followup.querySelectorAll("button").forEach((button) => { button.disabled = busy; });
    syncComposer();
  }

  function setActiveScenario(id) {
    state.activeScenario = id;
    els.scenarioButtons.forEach((button) => {
      button.classList.toggle("active", button.dataset.scenario === id);
    });
  }

  function hideFollowups() {
    els.followup.hidden = true;
    els.followup.innerHTML = "";
  }

  function appendUserMessage(text) {
    const row = document.createElement("div");
    row.className = "message user";
    const bubble = document.createElement("div");
    bubble.className = "bubble-user";
    bubble.textContent = text;
    row.appendChild(bubble);
    els.chat.appendChild(row);
  }

  function appendTyping() {
    const row = document.createElement("div");
    row.className = "message bot typing-message";
    row.innerHTML = `
      <div class="avatar avatar-bot message-avatar">${icon("i-pulse")}</div>
      <div class="bubble bubble-bot typing-bubble">
        <span class="typing-dots"><i></i><i></i><i></i></span>
        <span>正在只读取证，校验证据链…</span>
      </div>`;
    els.chat.appendChild(row);
    scrollChat();
    return row;
  }

  function appendSimpleBot(html) {
    const row = document.createElement("div");
    row.className = "message bot";
    row.innerHTML = `<div class="avatar avatar-bot message-avatar">${icon("i-pulse")}</div>${html}`;
    els.chat.appendChild(row);
    scrollChat();
    return row;
  }

  function appendErrorBubble(message) {
    appendSimpleBot(`
      <div class="bubble bubble-bot guard-block-bubble">
        <span class="block-ico">${icon("i-alert")}</span>
        <div class="block-copy"><strong>本地演示服务暂时没有响应</strong><p>${escapeHtml(message)}</p><code>ERR_LOCAL_DEMO_UNAVAILABLE</code></div>
      </div>`);
  }

  function appendBlockedReply(data) {
    const accessDenied = data.reason_code === "not_allowlisted" || data.reason_code === "allowlist_unconfigured" || data.reason_code === "rate_limited" || data.reason_code === "daily_quota_exceeded";
    const title = accessDenied ? "访问控制已拒绝本次请求" : data.reason_code === "invalid_question" ? "问题格式不符合要求" : "入口护栏已拦截";
    appendSimpleBot(`
      <div class="bubble bubble-bot guard-block-bubble">
        <span class="block-ico">${icon(accessDenied ? "i-lock" : "i-shield")}</span>
        <div class="block-copy"><strong>${title}</strong><p>${escapeHtml(data.message || "请求未进入分析阶段。")}</p><code>${escapeHtml(data.reason_code || "GUARD_BLOCKED")}</code></div>
      </div>`);
  }

  /* ------------------------------------------------------------ trace panel */
  function setTraceLoading() {
    els.traceList.innerHTML = `
      <div class="trace-loading">
        <div class="loading-title"><span class="radar-pulse"></span><span>只读取证中 · 等待工具返回</span></div>
        <div class="skeleton-step"></div>
        <div class="skeleton-step"></div>
        <div class="skeleton-step"></div>
      </div>`;
    els.traceCounter.textContent = "…";
    els.traceCounter.classList.remove("has-steps");
  }

  function renderBlockedTrace(reasonCode) {
    const accessDenied = ["not_allowlisted", "allowlist_unconfigured", "rate_limited", "daily_quota_exceeded", "identity_missing"].includes(reasonCode);
    const title = accessDenied ? "访问控制在入口终止请求" : "护栏在取证前终止请求";
    const text = accessDenied
      ? "请求未进入调查代理，没有读取日志、数据库或任何模型输入。"
      : "模型与工具均未被调用。即使绕过入口，工具层也只返回脱敏后的只读数据。";
    els.traceList.innerHTML = `
      <div class="trace-empty blocked">
        <div class="orbit" aria-hidden="true">
          <span class="orbit-ring ring-one"></span><span class="orbit-ring ring-two"></span>
          <span class="orbit-core">${icon(accessDenied ? "i-lock" : "i-shield")}</span>
          <span class="orbit-spark spark-one"></span><span class="orbit-spark spark-two"></span>
        </div>
        <strong>${title}</strong><p>${text}</p>
      </div>`;
    els.traceCounter.textContent = "0 STEPS";
    els.traceCounter.classList.remove("has-steps");
  }

  function traceStepMarkup(step) {
    const meta = TOOL_META[step.tool] || { icon: "i-terminal", rowLabel: "返回条目" };
    const failed = step.status !== "ok";
    const badges = [];
    if (failed) {
      badges.push(`<span class="trace-badge err">${icon("i-alert")}执行失败</span>`);
    } else if (step.row_count != null) {
      badges.push(`<span class="trace-badge rows">${meta.rowLabel} ${escapeHtml(step.row_count)}</span>`);
    }
    if (step.redactions > 0) {
      badges.push(`<span class="trace-badge redacted">${icon("i-shield")}已脱敏 ${escapeHtml(step.redactions)} 处</span>`);
    }
    return `
      <div class="trace-step${failed ? " error" : ""}">
        <div class="trace-rail"><span class="trace-node">${String(step.step).padStart(2, "0")}</span><span class="trace-line"></span></div>
        <div class="trace-card">
          <div class="trace-head">
            <span class="trace-tool-ico">${icon(meta.icon)}</span>
            <strong>${escapeHtml(step.title)}</strong>
            <span class="trace-time">${escapeHtml(step.duration_ms)} ms</span>
          </div>
          <div class="trace-toolname">${escapeHtml(step.tool)}${failed ? " · error" : ""}</div>
          <p class="trace-summary">${richText(step.summary)}</p>
          ${badges.length ? `<div class="trace-badges">${badges.join("")}</div>` : ""}
        </div>
      </div>`;
  }

  async function animateTrace(steps) {
    els.traceList.innerHTML = "";
    els.traceCounter.classList.toggle("has-steps", steps.length > 0);
    if (!steps.length) {
      els.traceCounter.textContent = "0 STEPS";
      return;
    }
    for (let index = 0; index < steps.length; index += 1) {
      els.traceList.insertAdjacentHTML("beforeend", traceStepMarkup(steps[index]));
      els.traceCounter.textContent = `${index + 1} / ${steps.length} STEPS`;
      if (!reduceMotion && index < steps.length - 1) {
        await sleep(210);
      }
    }
    els.traceCounter.textContent = `${steps.length} STEPS`;
  }

  /* --------------------------------------------------------- guardrails UI */
  function setGuard(name, tone, text) {
    const row = document.querySelector(`[data-guard="${name}"]`);
    if (!row) return;
    row.classList.remove("pass", "warn", "block");
    if (tone) row.classList.add(tone);
    row.querySelector(".guard-state").textContent = text;
  }

  function resetGuards() {
    ["access", "input", "tools", "sql", "redaction"].forEach((name) => setGuard(name, "", "待命"));
    els.guardSummary.className = "guard-summary";
    els.guardSummary.textContent = "待命";
  }

  function updateGuards(guardrails, blocked) {
    if (!guardrails) return;
    const access = guardrails.access || {};
    const input = guardrails.input_firewall || {};
    const tools = guardrails.tool_scope || {};
    const sql = guardrails.sql_guard || {};
    const redaction = guardrails.redaction || {};

    if (access.status === "passed") setGuard("access", "pass", "通过");
    else { setGuard("access", "block", "已拒绝"); }

    if (input.status === "passed") setGuard("input", "pass", "通过");
    else if (input.status === "blocked") setGuard("input", "block", "已拦截");
    else setGuard("input", "", "未运行");

    if (tools.status === "enforced") setGuard("tools", "pass", "已约束");
    else setGuard("tools", "", "未触发");

    if (sql.status === "enforced") setGuard("sql", "pass", "已强制");
    else setGuard("sql", "", "未使用");

    if (redaction.count > 0) setGuard("redaction", "warn", `${redaction.count} 处已脱敏`);
    else if (tools.status === "enforced") setGuard("redaction", "pass", "检查通过");
    else setGuard("redaction", "", "未触发");

    if (blocked || access.status !== "passed" || input.status === "blocked") {
      els.guardSummary.className = "guard-summary blocked";
      els.guardSummary.textContent = "已阻断";
    } else {
      els.guardSummary.className = "guard-summary passed";
      els.guardSummary.textContent = redaction.count > 0 ? "全部生效 · 已脱敏" : "全部生效";
    }
  }

  /* -------------------------------------------------------------- card UI */
  function cardMarkup(card, response) {
    const severity = SEVERITY[card.severity] ? card.severity : "info";
    const sevMeta = SEVERITY[severity];
    const confidence = Math.max(0, Math.min(100, Number(card.confidence) || 0));
    const evidence = Array.isArray(card.evidence) ? card.evidence : [];
    const actions = Array.isArray(card.next_actions) ? card.next_actions : [];
    const caveats = Array.isArray(card.caveats) ? card.caveats : [];
    const evidenceHtml = evidence.length ? `
      <section class="evidence-section">
        <div class="section-label">${icon("i-file")}关键证据<span class="label-note">EVIDENCE · ${String(evidence.length).padStart(2, "0")}</span></div>
        <ol class="evidence-list">
          ${evidence.map((item, index) => `
            <li class="evidence-item">
              <span class="evidence-num">${String(index + 1).padStart(2, "0")}</span>
              <div class="evidence-copy"><div class="evidence-head"><span class="ev-source">${escapeHtml(item.source)}</span><strong>${escapeHtml(item.label)}</strong></div><p>${richText(item.detail)}</p></div>
            </li>`).join("")}
        </ol>
      </section>` : "";
    const actionsHtml = actions.length ? `
      <section class="actions-section">
        <div class="section-label">${icon("i-arrow-right")}建议的下一步<span class="label-note">PLAYBOOK</span></div>
        <ol class="action-list">
          ${actions.map((action, index) => `<li><span class="action-index">${index + 1}</span><span>${richText(action)}</span></li>`).join("")}
        </ol>
      </section>` : "";
    const caveatText = caveats.map((item) => String(item)).join(" ");
    const caveatHtml = caveatText ? `<div class="card-caveat">${icon("i-info")}<span>${escapeHtml(caveatText)}</span></div>` : "";
    return `
      <article class="incident-card severity-${severity}">
        <div class="card-top">
          <div class="sev-icon">${icon(sevMeta.icon)}</div>
          <div class="card-heading">
            <div class="card-kicker">
              <span class="sev-badge">${escapeHtml(sevMeta.label)}</span>
              <span class="meta-chip">${escapeHtml(card.service || "all services")}</span>
              <span class="meta-chip mono">#${escapeHtml(response.request_id || "")}</span>
            </div>
            <h3>${escapeHtml(card.title)}</h3>
          </div>
          <div class="confidence-dial" role="img" aria-label="置信度 ${confidence}%">
            <span class="dial-copy"><strong>${confidence}%</strong><small>置信度</small></span>
          </div>
        </div>
        <div class="card-body">
          <p class="card-summary">${richText(card.summary)}</p>
          <div class="insight-grid">
            <section class="insight-box root"><div class="section-label">${icon("i-pulse")}根因判断<span class="label-note">ROOT CAUSE</span></div><p>${richText(card.root_cause)}</p></section>
            <section class="insight-box impact"><div class="section-label">${icon("i-alert")}影响范围<span class="label-note">IMPACT</span></div><p>${richText(card.impact)}</p></section>
          </div>
          ${evidenceHtml}
          ${actionsHtml}
          ${caveatHtml}
        </div>
        <footer class="card-footer">
          <span class="footer-brand">OpsCopilot</span>
          <span>${escapeHtml(card.mode || response.mode || "demo")}</span>
          <span>${escapeHtml(card.duration_ms != null ? card.duration_ms : response.duration_ms)} ms</span>
          <span>${escapeHtml(card.tool_calls != null ? card.tool_calls : (response.steps || []).length)} 次只读调用</span>
          <span>${escapeHtml(response.redactions != null ? response.redactions : 0)} 处脱敏</span>
        </footer>
      </article>`;
  }

  function appendCard(card, response) {
    const row = document.createElement("div");
    row.className = "message bot";
    const avatar = `<div class="avatar avatar-bot message-avatar">${icon("i-pulse")}</div>`;
    row.innerHTML = avatar + cardMarkup(card, response);
    const answer = row.querySelector(".incident-card");
    const dial = answer.querySelector(".confidence-dial");
    const angle = Math.round(Math.max(0, Math.min(100, Number(card.confidence) || 0)) * 3.6);
    dial.style.setProperty("--angle", `${angle}deg`);
    els.chat.appendChild(row);
    // A verdict card can be taller than the chat viewport. Keep its title and
    // summary in view instead of jumping straight to the footer.
    window.requestAnimationFrame(() => {
      const top = row.getBoundingClientRect().top - els.chat.getBoundingClientRect().top + els.chat.scrollTop - 18;
      els.chat.scrollTo({ top: Math.max(0, top), behavior: reduceMotion ? "auto" : "smooth" });
    });
    return row;
  }

  function renderFollowups(card, response) {
    hideFollowups();
    const chips = [];
    if (card.service === "payment-worker") {
      chips.push({ label: "那要回滚吗？", prompt: "那要回滚吗？", scenario: "payment" });
      chips.push({ label: "通知重复又是怎么回事？", prompt: state.scenarios.notification ? state.scenarios.notification.prompt : "通知推送为什么重复？", scenario: "notification" });
    } else if (card.service === "notification-worker") {
      chips.push({ label: "那下一步先做什么？", prompt: "那下一步先做什么？", scenario: "notification" });
      chips.push({ label: "顺便看看支付回调", prompt: state.scenarios.payment ? state.scenarios.payment.prompt : "支付回调为什么超时？", scenario: "payment" });
    } else if (card.service === "all" && (response.mode || "").startsWith("demo")) {
      if (state.scenarios.payment) chips.push({ label: "先查支付回调超时", prompt: state.scenarios.payment.prompt, scenario: "payment" });
      if (state.scenarios.notification) chips.push({ label: "再查重复推送", prompt: state.scenarios.notification.prompt, scenario: "notification" });
    }
    if (!chips.length) return;
    els.followup.innerHTML = `<span class="followup-label">继续追问</span>` + chips.map((chip, index) =>
      `<button type="button" class="followup-chip" data-followup="${index}">${icon("i-spark")}${escapeHtml(chip.label)}</button>`).join("");
    els.followup.hidden = false;
    els.followup.querySelectorAll("button").forEach((button, index) => {
      button.addEventListener("click", () => {
        const chip = chips[index];
        setActiveScenario(chip.scenario);
        submitQuestion(chip.prompt, chip.scenario);
      });
    });
  }

  /* -------------------------------------------------------------- main flow */
  async function submitQuestion(rawText, scenarioId) {
    const question = String(rawText == null ? "" : rawText).trim();
    if (!question || state.busy) return;
    if (!scenarioId) setActiveScenario(null);
    else setActiveScenario(scenarioId);
    hideFollowups();
    if (!state.started) {
      const welcome = $("welcomeMessage");
      if (welcome) welcome.remove();
      state.started = true;
    }
    appendUserMessage(question);
    els.input.value = "";
    setBusy(true);
    setTraceLoading();
    const typing = appendTyping();
    const startedAt = performance.now();

    try {
      const response = await fetch("/api/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: question, session_id: state.sessionId }),
      });
      let data;
      try {
        data = await response.json();
      } catch (_) {
        throw new Error("服务返回了无法解析的响应。");
      }
      if (!response.ok) {
        throw new Error(data && data.message ? data.message : `服务返回 HTTP ${response.status}。`);
      }
      const elapsed = performance.now() - startedAt;
      if (elapsed < 520) await sleep(520 - elapsed);
      updateGuards(data.guardrails || {}, Boolean(data.blocked));
      if (data.blocked || !data.card) {
        renderBlockedTrace(data.reason_code || "blocked");
        typing.remove();
        appendBlockedReply(data);
        return;
      }
      await animateTrace(Array.isArray(data.steps) ? data.steps : []);
      typing.remove();
      appendCard(data.card, data);
      renderFollowups(data.card, data);
    } catch (error) {
      typing.remove();
      appendErrorBubble(error && error.message ? error.message : "请确认本地演示进程仍在运行后重试。");
      els.traceList.innerHTML = emptyTraceMarkup;
      els.traceCounter.classList.remove("has-steps");
      els.traceCounter.textContent = "0 STEPS";
      els.guardSummary.className = "guard-summary";
      els.guardSummary.textContent = "不可用";
    } finally {
      setBusy(false);
      els.input.focus();
    }
  }

  async function resetConversation() {
    if (state.busy) return;
    const oldSession = state.sessionId;
    state.sessionId = newSessionId();
    state.started = false;
    els.chat.innerHTML = welcomeMarkup;
    els.input.value = "";
    hideFollowups();
    els.traceList.innerHTML = emptyTraceMarkup;
    els.traceCounter.classList.remove("has-steps");
    els.traceCounter.textContent = "0 STEPS";
    resetGuards();
    setActiveScenario(null);
    syncComposer();
    els.input.focus();
    try {
      await fetch("/api/reset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: oldSession }),
      });
    } catch (_) { /* local UI reset already succeeded */ }
  }

  async function init() {
    els.scenarioButtons.forEach((button) => {
      button.addEventListener("click", async () => {
        if (state.busy) return;
        const id = button.dataset.scenario;
        let scenario = state.scenarios[id];
        if (!scenario) {
          await loadScenarios();
          scenario = state.scenarios[id];
        }
        if (!scenario) return;
        setActiveScenario(id);
        submitQuestion(scenario.prompt, id);
      });
    });
    els.form.addEventListener("submit", (event) => {
      event.preventDefault();
      submitQuestion(els.input.value, null);
    });
    els.input.addEventListener("input", syncComposer);
    els.input.addEventListener("compositionstart", () => { state.composing = true; });
    els.input.addEventListener("compositionend", () => { state.composing = false; });
    els.input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !state.composing && !event.isComposing) {
        event.preventDefault();
        submitQuestion(els.input.value, null);
      }
    });
    els.reset.addEventListener("click", resetConversation);
    syncComposer();
    await Promise.all([loadHealth(), loadScenarios()]);
  }

  async function loadHealth() {
    try {
      const response = await fetch("/api/health");
      if (!response.ok) return;
      const data = await response.json();
      if (data.mode && data.mode !== "demo-playbook") {
        if (data.mode === "claude-cli") els.headerMode.textContent = "Claude Code CLI · MCP";
        else if (data.mode === "openai-compatible") els.headerMode.textContent = "OpenAI 兼容模型 · 在线";
        else els.headerMode.textContent = data.mode;
      }
    } catch (_) { /* offline shell still renders */ }
  }

  async function loadScenarios() {
    try {
      const response = await fetch("/api/scenarios");
      if (!response.ok) return;
      const data = await response.json();
      (data.scenarios || []).forEach((scenario) => {
        state.scenarios[scenario.id] = scenario;
        const button = document.querySelector(`.scenario-btn[data-scenario="${scenario.id}"]`);
        if (button) {
          button.title = scenario.prompt;
          const label = button.querySelector(".scenario-copy strong");
          if (label) label.textContent = scenario.label;
        }
      });
    } catch (_) { /* buttons stay as static labels */ }
  }

  init();
})();

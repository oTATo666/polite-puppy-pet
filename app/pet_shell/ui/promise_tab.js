/* AG-4a · 诺言协同只读页（严格只用 textContent + createElement 渲染，零 HTML 字符串拼接） */
(() => {
  function getApi() {
    if (window.pywebview && window.pywebview.api) return window.pywebview.api;
    if (window.__ppnApi) return window.__ppnApi();
    return null;
  }

  function makeEl(tag, text, className) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function renderStatus(st) {
    const chk = document.getElementById("chk-promise-enabled");
    const badge = document.getElementById("promise-conn-badge");
    const meta = document.getElementById("promise-meta");
    const quotaBox = document.getElementById("promise-quota");
    const approvalsBox = document.getElementById("promise-approvals");
    const tasksBox = document.getElementById("promise-tasks");
    if (!chk || !badge || !meta) return;

    const enabled = Boolean(st && st.enabled);
    chk.checked = enabled;

    const state = (st && st.state) || "disabled";
    const stateTextMap = {
      disabled: "已关闭（零线程/零网络）",
      offline: "离线（诺言本地服务未运行）",
      online: "在线（只读感知中）",
      degraded: "在线（降级宽容模式）",
    };
    badge.className = "badge " + (state === "online" ? "ok" : "warn");
    badge.textContent = stateTextMap[state] || state;

    const snap = st && st.snapshot;
    meta.textContent =
      "本地地址：" + ((st && st.base_url) || "http://127.0.0.1:7100") +
      " ｜ 协议版本：" + ((snap && snap.protocol_version) || "—") +
      " ｜ 最近拉取：" + ((snap && snap.fetched_at) || "暂无");

    // 额度
    quotaBox.replaceChildren();
    if (!snap || !snap.online) {
      quotaBox.appendChild(makeEl("div", enabled ? "诺言本地服务未连通，暂无实时额度数据。" : "只读感知未开启；勾选上方开关即可启用。", "muted"));
    } else {
      const q = snap.quota || {};
      const est = q.has_estimated ? "（含估算）" : "";
      quotaBox.appendChild(makeEl("div", "状态：" + (q.pill_summary || "未知") + est + " ｜ 等级：" + (q.pill_severity || "unknown")));
      quotaBox.appendChild(makeEl("div", "今日 Tokens：" + String(q.total_tokens_today || 0) + " ｜ 约 $" + String(q.total_cost_usd_today || 0), "muted"));
    }

    // 待审批（纯只读展示，禁止在桌宠端审批）
    approvalsBox.replaceChildren();
    const cards = (snap && snap.pending_cards) || [];
    if (!cards.length) {
      approvalsBox.appendChild(makeEl("div", "暂无待审批卡片。", "muted"));
    } else {
      cards.forEach((c) => {
        const row = makeEl("div", null, "card");
        row.style.marginBottom = "8px";
        row.style.padding = "10px 12px";
        row.appendChild(makeEl("div", "[" + (c.risk_label || "R2") + "] " + (c.action || "") + " · " + (c.target_display || "")));
        row.appendChild(makeEl("div", "ID: " + (c.confirm_id || "") + " ｜ 摘要: " + (c.summary_sha256_8 || "") + " ｜ 截止: " + (c.expires_at || "未定"), "muted"));
        approvalsBox.appendChild(row);
      });
    }

    // 实时任务
    tasksBox.replaceChildren();
    const active = (snap && snap.active_tasks) || [];
    const recent = (snap && snap.recent_tasks) || [];
    if (!active.length && !recent.length) {
      tasksBox.appendChild(makeEl("div", "暂无运行中或近期任务。", "muted"));
    } else {
      active.concat(recent).forEach((t) => {
        const line = makeEl("div", "[" + (t.status || "unknown") + "] " + (t.title || ""), "muted");
        line.style.marginBottom = "4px";
        tasksBox.appendChild(line);
      });
    }
  }

  async function loadPromiseTab() {
    const api = getApi();
    if (!api) return;
    try {
      const st = await api.promise_status();
      renderStatus(st);
    } catch (_e) {}
  }

  function bindEvents() {
    const chk = document.getElementById("chk-promise-enabled");
    const btnRefresh = document.getElementById("btn-promise-refresh");
    const btnOpenWeb = document.getElementById("btn-promise-open-web");
    if (chk) {
      chk.addEventListener("change", async (e) => {
        const api = getApi();
        if (!api) return;
        const res = await api.promise_set_enabled(Boolean(e.target.checked));
        if (res && res.status) renderStatus(res.status);
      });
    }
    if (btnRefresh) {
      btnRefresh.addEventListener("click", async () => {
        const api = getApi();
        if (!api) return;
        const res = await api.promise_refresh();
        if (res && res.status) renderStatus(res.status);
      });
    }
    if (btnOpenWeb) {
      btnOpenWeb.addEventListener("click", async () => {
        const api = getApi();
        if (!api) return;
        await api.promise_open_workbench();
      });
    }
  }

  window.__ppnLoadPromiseTab = loadPromiseTab;
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindEvents);
  } else {
    bindEvents();
  }
})();

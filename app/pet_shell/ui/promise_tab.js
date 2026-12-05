/* AG-4a + AG-5 · 平台互联与诺言协同只读页（严格只用 textContent + createElement 渲染，零 HTML 拼接） */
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

  function renderHub(hub) {
    const onlineBadge = document.getElementById("hub-online-badge");
    const hubMeta = document.getElementById("hub-meta");
    const servicesBox = document.getElementById("hub-services-list");
    const linksRow = document.getElementById("hub-links-row");
    const chkApi = document.getElementById("chk-hub-status-api");
    const apiBadge = document.getElementById("hub-status-api-badge");
    const apiMeta = document.getElementById("hub-status-api-meta");
    if (!hub) return;

    const platforms = hub.platforms || {};
    const services = Array.isArray(platforms.services) ? platforms.services : [];
    const onlineCount = Number(platforms.online_count || 0);
    const totalCount = Number(platforms.total_count || services.length || 3);

    if (onlineBadge) {
      onlineBadge.className = "badge " + (onlineCount > 0 ? "ok" : "warn");
      onlineBadge.textContent = "在线 " + String(onlineCount) + " / " + String(totalCount);
    }
    if (hubMeta) {
      hubMeta.textContent =
        "本机回环只读探测 ｜ 最近刷新：" + (platforms.checked_at || "待探测");
    }

    if (servicesBox) {
      servicesBox.replaceChildren();
      if (!services.length) {
        servicesBox.appendChild(makeEl("div", "暂无已配置的平台探测项。", "muted"));
      } else {
        services.forEach((svc) => {
          const row = makeEl("div", null, "row");
          row.style.justifyContent = "space-between";
          row.style.padding = "8px 10px";
          row.style.border = "1px solid var(--line)";
          row.style.borderRadius = "8px";

          const left = makeEl("div");
          const title = makeEl("div", (svc.name || svc.id || "") + "  (" + (svc.url || "") + ")");
          title.style.fontWeight = "600";
          const detail = makeEl("div", svc.detail || (svc.online ? "在线" : "离线"), "muted");
          left.appendChild(title);
          left.appendChild(detail);

          const statusBadge = makeEl(
            "span",
            svc.online ? "online" : "offline",
            "badge " + (svc.online ? "ok" : "warn")
          );
          row.appendChild(left);
          row.appendChild(statusBadge);
          servicesBox.appendChild(row);
        });
      }
    }

    if (linksRow) {
      linksRow.replaceChildren();
      const links = Array.isArray(hub.links) ? hub.links : [];
      if (!links.length) {
        linksRow.appendChild(makeEl("span", "暂无可用快捷入口。", "muted"));
      } else {
        links.forEach((lnk) => {
          const btn = makeEl("button", (lnk.label || lnk.id || "打开") + " ↗", "btn");
          btn.title = String(lnk.url || "");
          btn.addEventListener("click", async () => {
            const api = getApi();
            if (!api || !api.hub_open_link) return;
            await api.hub_open_link(String(lnk.url || ""));
          });
          linksRow.appendChild(btn);
        });
      }
    }

    const statusApi = hub.status_api || {};
    const enabled = Boolean(statusApi.enabled);
    const running = Boolean(statusApi.running);
    if (chkApi) chkApi.checked = enabled;
    if (apiBadge) {
      apiBadge.className = "badge " + (running ? "ok" : "warn");
      apiBadge.textContent = running
        ? "监听中 :" + String(statusApi.port || 7205)
        : (enabled ? "启动失败" : "已关闭");
    }
    if (apiMeta) {
      const base = statusApi.base_url || ("http://127.0.0.1:" + String(statusApi.port || 7205));
      const errText = statusApi.last_error ? (" ｜ 异常：" + String(statusApi.last_error)) : "";
      apiMeta.textContent =
        "端点：" + base + "/healthz 与 " + base + "/api/puppy/status（仅版本/形态/健康态/日报日期/未处理承诺数，零敏感正文）" + errText;
    }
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

  let pendingModalItem = null;
  let submittingWrite = false;

  function setWriteFeedback(text, isErr) {
    const statusEl = document.getElementById("promise-write-status");
    if (!statusEl) return;
    statusEl.textContent = String(text || "");
    statusEl.style.color = isErr ? "#c62828" : "";
  }

  function closeConfirmModal() {
    pendingModalItem = null;
    const modal = document.getElementById("promise-confirm-modal");
    const reasonInput = document.getElementById("promise-confirm-reason");
    if (modal) modal.style.display = "none";
    if (reasonInput) reasonInput.value = "";
  }

  function openApproveModal(card) {
    pendingModalItem = card;
    const modal = document.getElementById("promise-confirm-modal");
    const summaryEl = document.getElementById("promise-confirm-summary");
    const reasonInput = document.getElementById("promise-confirm-reason");
    if (!modal || !summaryEl) return;
    summaryEl.textContent =
      "即将「确认放行」动作：" + (card.title || "待确认操作") +
      (card.target ? (" · " + card.target) : "") +
      "（confirm_id: " + (card.confirm_id || "") + "，风险等级: " + (card.risk_label || "R2") + "）";
    if (reasonInput) reasonInput.value = "";
    modal.style.display = "block";
  }

  async function doSubmitConfirmation(confirmId, decision, reason, triggerBtns) {
    const api = getApi();
    if (!api || !api.submit_promise_confirmation || submittingWrite) return;
    submittingWrite = true;
    (triggerBtns || []).forEach((b) => { if (b) b.disabled = true; });
    setWriteFeedback("提交中…", false);
    try {
      const res = await api.submit_promise_confirmation(confirmId, decision, reason || "");
      closeConfirmModal();
      if (res && res.ok) {
        setWriteFeedback(res.message || (decision === "approve" ? "已确认放行" : "已拒绝"), false);
      } else {
        setWriteFeedback((res && res.message) || "提交失败", true);
      }
      if (res && res.write_state) renderWriteState(res.write_state);
    } catch (_e) {
      setWriteFeedback("提交异常：Core 离线或接口不可用", true);
    } finally {
      submittingWrite = false;
      (triggerBtns || []).forEach((b) => { if (b) b.disabled = false; });
    }
  }

  function renderWriteState(ws) {
    const chk = document.getElementById("chk-promise-write-enabled");
    const badge = document.getElementById("promise-write-badge");
    const modeEl = document.getElementById("promise-write-mode");
    const listBox = document.getElementById("promise-write-list");
    if (!chk || !badge || !modeEl || !listBox) return;

    const unlocked = Boolean(ws && ws.promise_write_enabled);
    chk.checked = unlocked;
    badge.className = "badge " + (unlocked ? "ok" : "warn");
    badge.textContent = unlocked ? "已解锁（二次确认）" : "已锁定";
    modeEl.textContent = unlocked
      ? ("已解锁受控写操作 ｜ 目标：" + ((ws && ws.base_url) || "http://127.0.0.1:7100") + ((ws && ws.online) ? "（在线）" : "（离线）"))
      : "当前为只读安全模式";

    if (!unlocked) closeConfirmModal();

    listBox.replaceChildren();
    const cards = (ws && Array.isArray(ws.pending_confirms)) ? ws.pending_confirms : [];
    if (!cards.length) {
      const row = makeEl("div", null, "row");
      row.style.justifyContent = "space-between";
      row.appendChild(
        makeEl(
          "div",
          unlocked ? "暂无待确认任务卡片。" : "当前为只读安全模式，待确认审批操作已置灰锁定。",
          "muted"
        )
      );
      if (!unlocked) {
        const lockBtn = makeEl("button", "确认放行（只读锁定）", "btn");
        lockBtn.disabled = true;
        row.appendChild(lockBtn);
      }
      listBox.appendChild(row);
      return;
    }

    cards.forEach((c) => {
      const cardEl = makeEl("div", null, "card");
      cardEl.style.marginBottom = "0";
      cardEl.style.padding = "10px 12px";

      const head = makeEl("div", "[" + (c.risk_label || "R2") + "] " + (c.title || "待确认操作"));
      head.style.fontWeight = "600";
      cardEl.appendChild(head);

      const metaLine = makeEl(
        "div",
        "confirm_id: " + (c.confirm_id || "") + (c.target ? (" ｜ 目标: " + c.target) : ""),
        "muted"
      );
      metaLine.style.marginTop = "4px";
      cardEl.appendChild(metaLine);

      const btnRow = makeEl("div", null, "row");
      btnRow.style.marginTop = "8px";

      const btnApprove = makeEl("button", "确认放行", "btn primary");
      const btnReject = makeEl("button", "拒绝", "btn");
      btnApprove.disabled = !unlocked || submittingWrite;
      btnReject.disabled = !unlocked || submittingWrite;

      btnApprove.addEventListener("click", () => {
        if (!unlocked || submittingWrite) return;
        openApproveModal(c);
      });
      btnReject.addEventListener("click", async () => {
        if (!unlocked || submittingWrite) return;
        await doSubmitConfirmation(c.confirm_id || "", "reject", "", [btnApprove, btnReject]);
      });

      btnRow.appendChild(btnApprove);
      btnRow.appendChild(btnReject);
      cardEl.appendChild(btnRow);
      listBox.appendChild(cardEl);
    });
  }

  async function loadPromiseTab() {
    const api = getApi();
    if (!api) return;
    try {
      const st = await api.promise_status();
      renderStatus(st);
    } catch (_e) {}
    try {
      if (api.get_promise_write_state) {
        const ws = await api.get_promise_write_state();
        renderWriteState(ws);
      }
    } catch (_e) {}
    try {
      if (api.hub_status) {
        const hub = await api.hub_status();
        renderHub(hub);
      }
      if (api.hub_refresh) {
        const refreshed = await api.hub_refresh();
        if (refreshed && refreshed.hub) renderHub(refreshed.hub);
      }
    } catch (_e) {}
  }

  function bindEvents() {
    const chk = document.getElementById("chk-promise-enabled");
    const chkWrite = document.getElementById("chk-promise-write-enabled");
    const btnConfirmCancel = document.getElementById("btn-confirm-cancel");
    const btnConfirmSubmit = document.getElementById("btn-confirm-submit");
    const btnRefresh = document.getElementById("btn-promise-refresh");
    const btnOpenWeb = document.getElementById("btn-promise-open-web");
    const btnHubRefresh = document.getElementById("btn-hub-refresh");
    const chkHubApi = document.getElementById("chk-hub-status-api");

    if (chk) {
      chk.addEventListener("change", async (e) => {
        const api = getApi();
        if (!api) return;
        const res = await api.promise_set_enabled(Boolean(e.target.checked));
        if (res && res.status) renderStatus(res.status);
        if (api.get_promise_write_state) {
          const ws = await api.get_promise_write_state();
          renderWriteState(ws);
        }
      });
    }
    if (chkWrite) {
      chkWrite.addEventListener("change", async (e) => {
        const api = getApi();
        if (!api || !api.set_promise_write_enabled) return;
        const res = await api.set_promise_write_enabled(Boolean(e.target.checked));
        if (res && res.state) renderWriteState(res.state);
        if (res && res.message) setWriteFeedback(res.message, false);
      });
    }
    if (btnConfirmCancel) {
      btnConfirmCancel.addEventListener("click", () => closeConfirmModal());
    }
    if (btnConfirmSubmit) {
      btnConfirmSubmit.addEventListener("click", async () => {
        if (!pendingModalItem || submittingWrite) return;
        const reasonInput = document.getElementById("promise-confirm-reason");
        const reason = reasonInput ? String(reasonInput.value || "") : "";
        await doSubmitConfirmation(pendingModalItem.confirm_id || "", "approve", reason, [btnConfirmSubmit, btnConfirmCancel]);
      });
    }
    if (btnRefresh) {
      btnRefresh.addEventListener("click", async () => {
        const api = getApi();
        if (!api) return;
        const res = await api.promise_refresh();
        if (res && res.status) renderStatus(res.status);
        if (api.get_promise_write_state) {
          const ws = await api.get_promise_write_state();
          renderWriteState(ws);
        }
      });
    }
    if (btnOpenWeb) {
      btnOpenWeb.addEventListener("click", async () => {
        const api = getApi();
        if (!api) return;
        await api.promise_open_workbench();
      });
    }
    if (btnHubRefresh) {
      btnHubRefresh.addEventListener("click", async () => {
        const api = getApi();
        if (!api || !api.hub_refresh) return;
        btnHubRefresh.disabled = true;
        try {
          const res = await api.hub_refresh();
          if (res && res.hub) renderHub(res.hub);
        } finally {
          btnHubRefresh.disabled = false;
        }
      });
    }
    if (chkHubApi) {
      chkHubApi.addEventListener("change", async (e) => {
        const api = getApi();
        if (!api || !api.hub_set_status_api_enabled) return;
        const res = await api.hub_set_status_api_enabled(Boolean(e.target.checked));
        if (res && res.hub) renderHub(res.hub);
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

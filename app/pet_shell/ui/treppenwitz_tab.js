/* P4-B · Treppenwitz 台阶账本页（严格只用 textContent + createElement 渲染，零 HTML 拼接）
   全部操作经 PetBridge.tw_* → tw CLI 子进程完成；面板本身绝不接触 tw.db。 */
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

  function renderError(err) {
    const box = document.getElementById("tw-error");
    if (box) box.textContent = err ? String(err) : "";
  }

  // 未连接到桌面宿主（无 pywebview / __ppnApi）：给出明确提示，而不是永久停在「加载中…」
  function renderNoApi() {
    const avail = document.getElementById("tw-avail-badge");
    const ready = document.getElementById("tw-ready-badge");
    const count = document.getElementById("tw-approve-count");
    const stats = document.getElementById("tw-stats");
    const list = document.getElementById("tw-approve-list");
    const note = "未连接到桌面宿主，Treppenwitz 面板暂不可用（请从小狗面板打开此页）。";
    if (avail) {
      avail.className = "badge warn lg-optical";
      avail.textContent = "未连接到桌面宿主";
    }
    if (ready) {
      ready.className = "badge lg-optical";
      ready.textContent = "可批准 -";
    }
    if (stats) {
      stats.replaceChildren();
      stats.appendChild(makeEl("div", note, "muted"));
    }
    renderError("未连接到桌面宿主 / 暂不可用");
    if (list) {
      list.replaceChildren();
      list.appendChild(makeEl("div", note, "muted"));
    }
    if (count) count.textContent = "";
    renderEvents([], "暂不可用");
  }

  function restoreBtn(btn) {
    if (!btn) return;
    btn.disabled = false;
    if (btn.dataset && btn.dataset.label) {
      btn.textContent = btn.dataset.label;
      delete btn.dataset.label;
    }
  }

  function formatLocalTime(iso) {
    const raw = String(iso || "");
    if (!raw) return "";
    const d = new Date(raw);
    if (Number.isNaN(d.getTime())) {
      return raw.slice(0, 19).replace("T", " ");
    }
    const pad = (n) => String(n).padStart(2, "0");
    return (
      d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
      " " + pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds())
    );
  }

  function extractRuleLevel(rule, firstLine) {
    if (rule && rule.level) return String(rule.level);
    const m = String(firstLine || "").match(/(?:模式|mode)[：:]\s*([a-zA-Z0-9_-]+)/i);
    return m ? m[1] : "";
  }

  function armConfirm(btn, label) {
    if (btn.dataset.confirm === "1") {
      // 第二次点击 = 确认执行：立刻清掉回退定时器并复位标记，
      // 防止失败后跳过二次确认，也防止定时器在按钮进入禁用态后覆盖其文字
      clearTimeout(Number(btn.dataset.confirmTimer));
      delete btn.dataset.confirmTimer;
      btn.dataset.confirm = "";
      return true;
    }
    btn.dataset.confirm = "1";
    btn.dataset.label = btn.textContent;
    btn.textContent = label;
    btn.dataset.confirmTimer = String(setTimeout(() => {
      delete btn.dataset.confirmTimer;
      if (btn.isConnected && btn.dataset.confirm === "1") {
        btn.dataset.confirm = "";
        btn.textContent = btn.dataset.label || label;
      }
    }, 5000));
    return false;
  }

  // ---------------- 状态卡 + 近期账本 ----------------
  function renderStatus(res) {
    const avail = document.getElementById("tw-avail-badge");
    const ready = document.getElementById("tw-ready-badge");
    const stats = document.getElementById("tw-stats");
    if (!res || !res.ok) {
      const missing = Boolean(res && res.available === false);
      if (avail) {
        avail.className = "badge warn lg-optical";
        avail.textContent = missing ? "未安装" : "读取失败";
      }
      if (ready) {
        ready.className = "badge lg-optical";
        ready.textContent = "可批准 -";
      }
      renderError(res && res.error ? res.error : "tw status 读取失败");
      if (stats) {
        stats.replaceChildren();
        stats.appendChild(makeEl("div", missing
          ? "未找到 Treppenwitz 环境：可在 user_data/config.json 的 treppenwitz 字段或环境变量 TREPPENWITZ_PYTHON / TREPPENWITZ_ROOT 指定安装位置。"
          : "状态暂时读不到，稍后点「刷新」再试。", "muted"));
      }
      renderEvents([]);
      return;
    }
    renderError("");
    if (avail) {
      avail.className = "badge ok lg-optical";
      avail.textContent = "已连接";
    }
    const readyCount = Number(res.shadow_ready || 0);
    if (ready) {
      ready.className = "badge lg-optical " + (readyCount > 0 ? "ok" : "local");
      ready.textContent = "可批准 " + readyCount + " / 待审 " + Number(res.shadow_total || 0);
    }
    if (stats) {
      stats.replaceChildren();
      const byStatus = res.rules_by_status || {};
      Object.keys(byStatus).sort().forEach((k) => {
        stats.appendChild(makeEl("span", k + ": " + byStatus[k], "badge lg-optical"));
      });
      stats.appendChild(makeEl("span", "待处理 " + Number(res.pending_new || 0), "badge lg-optical"));
      const ferment = res.ferment || {};
      stats.appendChild(makeEl("span",
        "温室：新原料 " + Number(ferment.raw_new || 0) +
        " · 发酵中 " + Number(ferment.seeds_fermenting || 0) +
        " · 堆肥 " + Number(ferment.seeds_compost || 0), "badge lg-optical"));
      if (Array.isArray(res.allowed_roots)) {
        const roots = res.allowed_roots.map((x) => String(x)).filter(Boolean);
        const rootBadge = makeEl(
          "span",
          roots.length ? ("保护目录 " + roots.length + " 个") : "保护目录未配置（备份停用）",
          "badge lg-optical " + (roots.length ? "local" : "warn")
        );
        rootBadge.title = roots.length
          ? ("Treppenwitz 允许备份的目录范围：\n" + roots.join("\n"))
          : "allowed_roots 为空，所有 backup 规则将跳过备份";
        stats.appendChild(rootBadge);
      }
      if (res.config_warning) {
        const warnBox = makeEl("div", "配置告警：" + String(res.config_warning));
        warnBox.style.flex = "1 0 100%";
        warnBox.style.whiteSpace = "normal";
        warnBox.style.wordBreak = "break-word";
        warnBox.style.padding = "6px 10px";
        warnBox.style.borderRadius = "10px";
        warnBox.style.fontSize = "12px";
        warnBox.style.fontWeight = "600";
        warnBox.style.border = "1px solid var(--warn-border)";
        warnBox.style.background = "var(--warn-bg)";
        warnBox.style.color = "var(--warn-text)";
        stats.appendChild(warnBox);
      }
    }
    renderEvents(Array.isArray(res.recent_events) ? res.recent_events : []);
  }

  function renderEvents(events, emptyText) {
    const tbody = document.getElementById("tw-events-table");
    if (!tbody) return;
    tbody.replaceChildren();
    if (!events.length) {
      const tr = makeEl("tr");
      const td = makeEl("td", emptyText || "暂无事件", "muted");
      td.colSpan = 5;
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    events.forEach((ev) => {
      const tr = makeEl("tr");
      tr.appendChild(makeEl("td", String(ev.id)));
      tr.appendChild(makeEl("td", formatLocalTime(ev.ts)));
      tr.appendChild(makeEl("td", ev.rule_id === null || ev.rule_id === undefined ? "-" : "#" + String(ev.rule_id)));
      tr.appendChild(makeEl("td", String(ev.kind || "")));
      const tdOp = makeEl("td");
      if (ev.undoable) {
        const btn = makeEl("button", "撤销", "btn");
        btn.type = "button";
        btn.dataset.eid = String(ev.id);
        btn.title = "删除这次事件创建的备份副本（不可逆）";
        tdOp.appendChild(btn);
      } else {
        tdOp.appendChild(makeEl("span", "—", "muted"));
      }
      tr.appendChild(tdOp);
      tbody.appendChild(tr);
    });
  }

  // ---------------- 温室待审卡片 ----------------
  function renderApproveList(res) {
    const box = document.getElementById("tw-approve-list");
    const count = document.getElementById("tw-approve-count");
    if (!box) return;
    box.replaceChildren();
    if (!res || !res.ok) {
      if (count) count.textContent = "";
      box.appendChild(makeEl("div", (res && res.error) || "待审列表读取失败", "muted"));
      return;
    }
    const rules = Array.isArray(res.rules) ? res.rules : [];
    if (count) count.textContent = "共 " + rules.length + " 条";
    if (!rules.length) {
      box.appendChild(makeEl("div", "温室里暂时没有待审的规则。", "muted"));
      return;
    }
    rules.forEach((r) => {
      const card = makeEl("div", null, "row lg-frosted");
      card.style.justifyContent = "space-between";
      card.style.alignItems = "flex-start";
      card.style.padding = "10px 12px";
      card.style.borderRadius = "12px";

      const left = makeEl("div");
      left.style.flex = "1 1 280px";
      left.style.minWidth = "0";
      // 影子统计只用于决定按钮文案；卡片正文统一取 human_summary（已含影子统计 / 版本差异 / 灵感）
      const stats = r.shadow_stats || {};
      const lines = String(r.human_summary || "").split("\n");
      const level = extractRuleLevel(r, lines[0]);
      const titleRow = makeEl("div", null, "row");
      titleRow.style.gap = "6px";
      const title = makeEl("span");
      title.style.fontWeight = "600";
      title.textContent = "规则 #" + String(r.id) + " · v" + String(r.version) +
        (r.parent_id === null || r.parent_id === undefined ? "" : "（升级自 #" + String(r.parent_id) + "）") +
        " · 来源 " + String(r.source || "");
      titleRow.appendChild(title);
      if (level) {
        const low = level.toLowerCase();
        const modeText = low === "silent" ? "静默 (silent)" : (low === "hint" ? "提醒 (hint)" : level);
        titleRow.appendChild(makeEl("span", modeText, "badge lg-optical " + (low === "silent" ? "ok" : "local")));
      }
      left.appendChild(titleRow);

      const summary = makeEl("div", lines.slice(1).join("\n") || lines[0] || "", "muted");
      summary.style.whiteSpace = "pre-wrap";
      summary.style.wordBreak = "break-word";
      left.appendChild(summary);

      const ops = makeEl("div", null, "row");
      ops.style.flex = "0 0 auto";
      const btnApprove = makeEl("button", stats.ready ? "批准" : "强制批准…", stats.ready ? "btn primary" : "btn");
      btnApprove.type = "button";
      btnApprove.dataset.rid = String(r.id);
      btnApprove.dataset.act = "approve";
      btnApprove.dataset.force = stats.ready ? "0" : "1";
      if (!stats.ready) btnApprove.title = "尚未达到影子门槛，再点一次确认强制批准";
      ops.appendChild(btnApprove);

      const btnReject = makeEl("button", "拒绝", "btn");
      btnReject.type = "button";
      btnReject.dataset.rid = String(r.id);
      btnReject.dataset.act = "reject";
      btnReject.dataset.force = "0";
      btnReject.title = "拒绝后该规则进入 rejected，关联灵感回流堆肥";
      ops.appendChild(btnReject);

      card.appendChild(left);
      card.appendChild(ops);
      box.appendChild(card);
    });
  }

  // ---------------- 加载与操作 ----------------
  // loadSeq：递增请求序号。任何更晚发出的刷新都会让它作废，过期响应绝不覆盖新结果。
  let loadSeq = 0;
  let pendingReload = false;  // 加载期间又有刷新请求：结束后补刷一次，绝不丢失写操作后的刷新
  let loading = false;

  async function loadStatus(seq) {
    const api = getApi();
    if (!api || !api.tw_status) {
      renderNoApi();
      return null;
    }
    if (seq === undefined) seq = ++loadSeq;
    let res;
    try {
      res = await api.tw_status();
    } catch (e) {
      res = { ok: false, available: true, error: "tw_status 调用失败：" + (e && e.message ? e.message : e) };
    }
    if (seq !== loadSeq) return null;  // 已被更新的请求取代，丢弃过期响应
    renderStatus(res);
    return res;
  }

  async function loadApproveList(seq) {
    const api = getApi();
    if (!api || !api.tw_approve_list) {
      renderNoApi();
      return;
    }
    if (seq === undefined) seq = ++loadSeq;
    let res;
    try {
      res = await api.tw_approve_list();
    } catch (e) {
      res = { ok: false, error: "tw_approve_list 调用失败：" + (e && e.message ? e.message : e) };
    }
    if (seq !== loadSeq) return;  // 已被更新的请求取代，丢弃过期响应
    renderApproveList(res);
  }

  async function loadTab() {
    if (loading) {
      pendingReload = true;
      return;
    }
    const api = getApi();
    if (!api) {
      renderNoApi();
      return;
    }
    loading = true;
    const btn = document.getElementById("btn-tw-refresh");
    if (btn) btn.disabled = true;
    const seq = ++loadSeq;
    try {
      await Promise.all([loadStatus(seq), loadApproveList(seq)]);
    } finally {
      loading = false;
      if (btn) btn.disabled = false;
      if (pendingReload) {
        pendingReload = false;
        loadTab();
      }
    }
  }

  async function submitText(kind) {
    const input = document.getElementById("tw-input");
    const feedback = document.getElementById("tw-input-feedback");
    const btnLog = document.getElementById("btn-tw-log");
    const btnSpark = document.getElementById("btn-tw-spark");
    const text = input ? String(input.value || "").trim() : "";
    if (!text) {
      if (feedback) feedback.textContent = "先写点什么再提交～";
      return;
    }
    const api = getApi();
    const fn = api ? (kind === "log" ? api.tw_log : api.tw_spark) : null;
    if (!fn) {
      renderNoApi();
      return;
    }
    if (feedback) feedback.textContent = "提交中…";
    // 两个提交按钮在请求期间一起禁用，杜绝重复/交叉提交
    if (btnLog) btnLog.disabled = true;
    if (btnSpark) btnSpark.disabled = true;
    try {
      const res = await fn.call(api, text);
      if (res && res.ok) {
        input.value = "";
        if (feedback) {
          feedback.textContent = kind === "log"
            ? ("已倾诉，待处理 #" + String(res.pending_id))
            : ("灵感已入池，原料 #" + String(res.raw_id));
        }
        // 写操作后的刷新统一走 loadTab()：若正有一次加载在途，会经 pendingReload 挂起并补刷
        await loadTab();
      } else {
        const msg = (res && res.error) || "提交失败";
        if (feedback) feedback.textContent = msg;
        renderError(msg);
      }
    } catch (e) {
      const msg = "提交失败：" + (e && e.message ? e.message : e);
      if (feedback) feedback.textContent = msg;
      renderError(msg);
    } finally {
      if (btnLog) btnLog.disabled = false;
      if (btnSpark) btnSpark.disabled = false;
    }
  }

  async function approveAction(rid, act, force, btn) {
    const api = getApi();
    if (!api || !api.tw_approve_action) {
      renderNoApi();
      restoreBtn(btn);
      return;
    }
    btn.disabled = true;
    try {
      const res = await api.tw_approve_action(Number(rid), act, Boolean(force), null);
      if (res && res.ok) {
        renderError("");
        await loadTab();
      } else {
        renderError((res && res.error) || "操作失败");
        restoreBtn(btn);
      }
    } catch (e) {
      renderError("操作失败：" + (e && e.message ? e.message : e));
      restoreBtn(btn);
    }
  }

  async function undoEvent(eid, btn) {
    const api = getApi();
    if (!api || !api.tw_undo) {
      renderNoApi();
      restoreBtn(btn);
      return;
    }
    btn.disabled = true;
    try {
      const res = await api.tw_undo(Number(eid));
      if (res && res.ok) {
        renderError("");
        await loadTab();
      } else {
        renderError((res && res.error) || "撤销失败");
        restoreBtn(btn);
      }
    } catch (e) {
      renderError("撤销失败：" + (e && e.message ? e.message : e));
      restoreBtn(btn);
    }
  }

  function bindEvents() {
    const btnRefresh = document.getElementById("btn-tw-refresh");
    if (btnRefresh) btnRefresh.addEventListener("click", () => { loadTab(); });

    const btnLog = document.getElementById("btn-tw-log");
    if (btnLog) btnLog.addEventListener("click", () => { submitText("log"); });
    const btnSpark = document.getElementById("btn-tw-spark");
    if (btnSpark) btnSpark.addEventListener("click", () => { submitText("spark"); });

    const approveList = document.getElementById("tw-approve-list");
    if (approveList) {
      approveList.addEventListener("click", (e) => {
        const btn = e.target.closest("button[data-rid]");
        if (!btn) return;
        const force = btn.dataset.force === "1";
        // 强制批准需二次点击确认（按钮 5 秒内变为「确认强制批准？」）
        if (force && !armConfirm(btn, "确认强制批准？")) return;
        approveAction(btn.dataset.rid, btn.dataset.act, force, btn);
      });
    }

    const eventsTable = document.getElementById("tw-events-table");
    if (eventsTable) {
      eventsTable.addEventListener("click", (e) => {
        const btn = e.target.closest("button[data-eid]");
        if (!btn) return;
        // 撤销不可逆：第一次点击只武装，第二次才真正执行
        if (!armConfirm(btn, "确认撤销？")) return;
        undoEvent(btn.dataset.eid, btn);
      });
    }
  }

  window.__ppnLoadTreppenwitzTab = loadTab;
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindEvents);
  } else {
    bindEvents();
  }
})();

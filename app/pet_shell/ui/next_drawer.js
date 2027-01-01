/* AG-1C · 零侵入挂载脚本：
 * 1) 默认收起旧版 index.html 内的 v2ShowStage 小舞台，避免屏幕同时出现两只小狗；
 * 2) 在窗口 B 右上角挂载「Next 副驾」抽屉（iframe 加载同源 Next 本地 HTTP 服务的 panel.html），
 *    彻底避开跨端口 iframe 无法读取 window.pywebview.api 的限制。
 */
(() => {
  if (window.__ppnDrawerInstalled) return;
  window.__ppnDrawerInstalled = true;

  const drawerUrl = window.__PPN_DRAWER_URL || "";
  const alertFlag = Boolean(window.__PPN_HEALTH_ALERT);
  if (!drawerUrl) return;

  // 1. 默认收起旧版内嵌小舞台（用户若想看仍可在设置里手动重新勾选）
  function collapseLegacyStage() {
    try {
      const chk = document.getElementById("v2ShowStage");
      if (chk && chk.checked) {
        chk.checked = false;
        chk.dispatchEvent(new Event("change", { bubbles: true }));
      }
    } catch (_e) {}
  }
  collapseLegacyStage();
  setTimeout(collapseLegacyStage, 500);
  setTimeout(collapseLegacyStage, 1500);

  // 2. 注入极简样式（全用 ppn- 前缀，绝不污染旧版 CSS）
  const style = document.createElement("style");
  style.textContent = `
    #ppn-next-fab {
      position: fixed; top: 10px; left: 168px; z-index: 99990;
      display: inline-flex; align-items: center; gap: 6px;
      padding: 5px 11px; border-radius: 999px;
      background: rgba(24, 30, 44, 0.92); color: #fff;
      border: 1px solid rgba(255,255,255,0.18);
      box-shadow: 0 4px 14px rgba(0,0,0,0.22);
      font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
      font-size: 12px; font-weight: 600; cursor: pointer;
      transition: transform 0.12s ease, background 0.15s ease;
    }
    #ppn-next-fab:hover { background: #1d4ed8; transform: translateY(-1px); }
    #ppn-next-dot {
      width: 8px; height: 8px; border-radius: 50%;
      background: ${alertFlag ? "#f59e0b" : "#22c55e"};
      display: inline-block;
    }
    #ppn-next-backdrop {
      position: fixed; inset: 0; z-index: 99991;
      background: rgba(15, 23, 42, 0.28);
      display: none;
    }
    #ppn-next-backdrop.open { display: block; }
    #ppn-next-drawer {
      position: fixed; top: 0; right: 0; bottom: 0; width: min(760px, 86vw);
      z-index: 99992; background: #f6f7fb;
      box-shadow: -8px 0 32px rgba(0,0,0,0.25);
      transform: translateX(100%); transition: transform 0.2s ease;
      display: flex; flex-direction: column;
    }
    #ppn-next-drawer.open { transform: translateX(0); }
    #ppn-next-drawer-bar {
      display: flex; align-items: center; justify-content: space-between;
      padding: 8px 14px; background: #1e293b; color: #fff;
      font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif; font-size: 13px;
    }
    #ppn-next-close {
      border: none; background: rgba(255,255,255,0.14); color: #fff;
      border-radius: 6px; padding: 3px 10px; cursor: pointer; font-size: 12.5px;
    }
    #ppn-next-close:hover { background: rgba(255,255,255,0.26); }
    #ppn-next-frame {
      flex: 1; width: 100%; border: none; background: #f6f7fb;
    }
  `;
  document.head.appendChild(style);

  const fab = document.createElement("button");
  fab.id = "ppn-next-fab";
  fab.innerHTML = '<span id="ppn-next-dot"></span><span>🐶 Next 副驾</span>';

  const backdrop = document.createElement("div");
  backdrop.id = "ppn-next-backdrop";

  const drawer = document.createElement("div");
  drawer.id = "ppn-next-drawer";
  drawer.innerHTML = `
    <div id="ppn-next-drawer-bar">
      <span>🐶 礼貌小狗 Next · 日报 / 验包 / 谱系 / 承诺 / 账本 / 双皮</span>
      <button id="ppn-next-close">收起 ✕</button>
    </div>
    <iframe id="ppn-next-frame" src="${drawerUrl}"></iframe>
  `;

  document.body.appendChild(fab);
  document.body.appendChild(backdrop);
  document.body.appendChild(drawer);

  const frame = drawer.querySelector("#ppn-next-frame");
  const closeBtn = drawer.querySelector("#ppn-next-close");
  let frameLoaded = false;
  let pendingTab = "";

  function sendSwitchTab(tab) {
    if (!tab || !frame || !frame.contentWindow) return;
    try {
      frame.contentWindow.postMessage({ type: "ppn:switchTab", tab: String(tab) }, "*");
    } catch (_e) {}
  }

  if (frame) {
    frame.addEventListener("load", () => {
      frameLoaded = true;
      if (pendingTab) {
        const target = pendingTab;
        pendingTab = "";
        sendSwitchTab(target);
      }
    });
  }

  function openDrawer(tab) {
    backdrop.classList.add("open");
    drawer.classList.add("open");
    if (tab) {
      pendingTab = String(tab);
      if (frameLoaded) {
        pendingTab = "";
        sendSwitchTab(tab);
      } else {
        sendSwitchTab(tab);
      }
    }
  }
  function closeDrawer() {
    backdrop.classList.remove("open");
    drawer.classList.remove("open");
  }

  fab.addEventListener("click", () => {
    if (drawer.classList.contains("open")) closeDrawer();
    else openDrawer("today");
  });
  backdrop.addEventListener("click", closeDrawer);
  closeBtn.addEventListener("click", closeDrawer);

  window.__ppnOpenDrawer = openDrawer;
  window.__ppnCloseDrawer = closeDrawer;
})();

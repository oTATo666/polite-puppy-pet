/* ============================================================
 * 礼貌小狗 UI 4.0（流光炫丽·低耗版）运行时
 * 聊天窗与立绘窗共用；零逐帧 JS 动画；无外部资源依赖。
 * ============================================================ */
(function (global) {
  "use strict";

  var PP_CONST = JSON.parse(
    '{"skins":["academy","miko","slugger"],"themes":["day","night"],"fx":["soft","calm"],"motions":["","full","reduced"],"defaults":{"skin":"academy","theme":"day","fx":"soft","motion":"","classic":false,"autoForm":false},"limits":{"maxKeyframes":2,"maxFxNodes":3,"maxCanvasPx":512,"maxWillChange":2},"timing":{"breatheS":12,"breatheSteps":48,"blurPauseS":10,"idlePauseS":60,"switchFxMs":400,"crossfadeMs":250},"skinsMeta":[{"id":"academy","name":"时迁","role":"长文与多模态","main":"#2F6F57","accent":"#E0B578"},{"id":"miko","name":"玖曦","role":"复杂攻坚","main":"#D4374A","accent":"#F0BC54"},{"id":"slugger","name":"妙然","role":"日常守护","main":"#2A4380","accent":"#D6455A"}]}'
  );
  global.PP_CONST = PP_CONST;

  function mulberry32(seed) {
    var a = seed >>> 0;
    return function () {
      a |= 0;
      a = (a + 0x6D2B79F5) | 0;
      var t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  function skinAccentHex(skin) {
    var list = PP_CONST.skinsMeta || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === skin) return list[i].accent;
    }
    return "#E0B578";
  }

  var _cache = {};
  var _urls = [];

  function canvasToUrl(cv, cb) {
    if (cv.toBlob && global.URL && global.URL.createObjectURL) {
      cv.toBlob(function (blob) {
        if (!blob) {
          cb(cv.toDataURL("image/png"));
          return;
        }
        var u = global.URL.createObjectURL(blob);
        _urls.push(u);
        cb(u);
      }, "image/png");
    } else {
      cb(cv.toDataURL("image/png"));
    }
  }

  function _drawSparkle(ctx, x, y, r, color) {
    ctx.save();
    ctx.translate(x, y);
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.moveTo(0, -r);
    ctx.quadraticCurveTo(r * 0.18, -r * 0.18, r, 0);
    ctx.quadraticCurveTo(r * 0.18, r * 0.18, 0, r);
    ctx.quadraticCurveTo(-r * 0.18, r * 0.18, -r, 0);
    ctx.quadraticCurveTo(-r * 0.18, -r * 0.18, 0, -r);
    ctx.closePath();
    ctx.fill();
    ctx.restore();
  }

  // 1) 纸感微粒：128x128
  function bakeGrain(cb) {
    if (_cache.grain) { cb(_cache.grain); return; }
    var size = 128;
    var cv = document.createElement("canvas");
    cv.width = size;
    cv.height = size;
    var ctx = cv.getContext("2d");
    var img = ctx.createImageData(size, size);
    var rnd = mulberry32(20261122);
    var d = img.data;
    for (var i = 0; i < d.length; i += 4) {
      var v = Math.floor(rnd() * 255);
      d[i] = v;
      d[i + 1] = v;
      d[i + 2] = v;
      d[i + 3] = 255;
    }
    ctx.putImageData(img, 0, 0);
    canvasToUrl(cv, function (u) {
      _cache.grain = u;
      cb(u);
    });
  }

  // 2) 流光星云与散景光斑：512x512（严守 <= maxCanvasPx，仅 1 张烘焙图）
  function bakeLight(skin, theme, cb) {
    var key = "light:" + skin + ":" + theme;
    if (_cache[key]) { cb(_cache[key]); return; }
    var size = Math.min(512, PP_CONST.limits.maxCanvasPx);
    var cv = document.createElement("canvas");
    cv.width = size;
    cv.height = size;
    var ctx = cv.getContext("2d");
    var rnd = mulberry32(skin.charCodeAt(0) * 1009 + (theme === "night" ? 97 : 13));

    if (theme === "night") {
      var nightPal = {
        academy: [[74, 186, 144], [244, 170, 192], [238, 206, 138]],
        miko: [[235, 72, 96], [248, 196, 88], [255, 136, 152]],
        slugger: [[86, 136, 245], [228, 86, 114], [134, 214, 168]]
      };
      var pals = nightPal[skin] || nightPal.academy;
      // 7 团宝石色流光星云
      for (var i = 0; i < 7; i++) {
        var cx = size * (0.12 + rnd() * 0.76);
        var cy = size * (0.10 + rnd() * 0.76);
        var r = size * (0.24 + rnd() * 0.24);
        var col = pals[i % pals.length];
        var a = 0.22 + rnd() * 0.14;
        var g = ctx.createRadialGradient(cx, cy, 0, cx, cy, r);
        g.addColorStop(0, "rgba(" + col[0] + "," + col[1] + "," + col[2] + "," + a.toFixed(3) + ")");
        g.addColorStop(0.55, "rgba(" + col[0] + "," + col[1] + "," + col[2] + "," + (a * 0.4).toFixed(3) + ")");
        g.addColorStop(1, "rgba(" + col[0] + "," + col[1] + "," + col[2] + ",0)");
        ctx.fillStyle = g;
        ctx.fillRect(0, 0, size, size);
      }
      // 柔和星光散景 + 四角星芒
      for (var s = 0; s < 14; s++) {
        var sx = size * (0.10 + rnd() * 0.80);
        var sy = size * (0.10 + rnd() * 0.80);
        var sr = 3 + rnd() * 7;
        _drawSparkle(ctx, sx, sy, sr, "rgba(255,248,232,0.88)");
      }
    } else {
      var dayPal = {
        academy: [[92, 196, 152], [255, 178, 196], [250, 216, 142]],
        miko: [[246, 108, 126], [255, 206, 110], [255, 178, 190]],
        slugger: [[108, 152, 245], [244, 118, 142], [255, 218, 146]]
      };
      var dp = dayPal[skin] || dayPal.academy;
      // 斜向流光光束
      var lg = ctx.createLinearGradient(0, 0, size, size);
      lg.addColorStop(0, "rgba(" + dp[2][0] + "," + dp[2][1] + "," + dp[2][2] + ",0.06)");
      lg.addColorStop(0.35, "rgba(" + dp[0][0] + "," + dp[0][1] + "," + dp[0][2] + ",0.34)");
      lg.addColorStop(0.68, "rgba(" + dp[1][0] + "," + dp[1][1] + "," + dp[1][2] + ",0.32)");
      lg.addColorStop(1, "rgba(255,248,236,0)");
      ctx.fillStyle = lg;
      ctx.fillRect(0, 0, size, size);

      // 8 颗柔焦梦幻散景光球（烘焙在同一张图，零额外动画开销）
      for (var b = 0; b < 8; b++) {
        var bx = size * (0.12 + rnd() * 0.76);
        var by = size * (0.10 + rnd() * 0.78);
        var br = size * (0.07 + rnd() * 0.13);
        var bc = dp[b % dp.length];
        var bg = ctx.createRadialGradient(bx, by, 0, bx, by, br);
        bg.addColorStop(0, "rgba(255,255,255,0.55)");
        bg.addColorStop(0.45, "rgba(" + bc[0] + "," + bc[1] + "," + bc[2] + ",0.28)");
        bg.addColorStop(1, "rgba(" + bc[0] + "," + bc[1] + "," + bc[2] + ",0)");
        ctx.fillStyle = bg;
        ctx.fillRect(0, 0, size, size);
      }

      // 10 颗精致星芒高光
      for (var k = 0; k < 10; k++) {
        var kx = size * (0.12 + rnd() * 0.76);
        var ky = size * (0.10 + rnd() * 0.78);
        var kr = 4 + rnd() * 7;
        _drawSparkle(ctx, kx, ky, kr, "rgba(255,252,240,0.85)");
      }
    }

    // 四周径向蒙版渐隐，避免贴图硬边
    ctx.globalCompositeOperation = "destination-in";
    var mask = ctx.createRadialGradient(size * 0.5, size * 0.48, size * 0.12, size * 0.5, size * 0.5, size * 0.52);
    mask.addColorStop(0, "rgba(0,0,0,1)");
    mask.addColorStop(0.75, "rgba(0,0,0,0.82)");
    mask.addColorStop(1, "rgba(0,0,0,0)");
    ctx.fillStyle = mask;
    ctx.fillRect(0, 0, size, size);
    ctx.globalCompositeOperation = "source-over";

    canvasToUrl(cv, function (u) {
      _cache[key] = u;
      cb(u);
    });
  }

  // 3) 切换细环：64x64
  function bakeRing(skin, cb) {
    var key = "ring:" + skin;
    if (_cache[key]) { cb(_cache[key]); return; }
    var size = 64;
    var cv = document.createElement("canvas");
    cv.width = size;
    cv.height = size;
    var ctx = cv.getContext("2d");
    ctx.strokeStyle = skinAccentHex(skin);
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.arc(size / 2, size / 2, size / 2 - 4, 0, Math.PI * 2);
    ctx.stroke();
    canvasToUrl(cv, function (u) {
      _cache[key] = u;
      cb(u);
    });
  }

  var _state = {
    inited: false,
    mode: "chat",
    container: null,
    prefs: {
      skin: PP_CONST.defaults.skin,
      theme: PP_CONST.defaults.theme,
      fx: PP_CONST.defaults.fx,
      motion: PP_CONST.defaults.motion,
      classic: PP_CONST.defaults.classic
    },
    pausedReasons: { hidden: false, blur: false, idle: false },
    blurTimer: null,
    idleTimer: null,
    lastActivityTs: 0,
    listeners: []
  };

  function _effectiveMotion(m) {
    if (m === "full" || m === "reduced") return m;
    var reduced = global.matchMedia && global.matchMedia("(prefers-reduced-motion: reduce)").matches;
    return reduced ? "reduced" : "full";
  }

  function _syncPauseClass() {
    if (!_state.container) return;
    var p = _state.pausedReasons;
    var paused = !!(p.hidden || p.blur || p.idle);
    if (paused) _state.container.classList.add("paused");
    else _state.container.classList.remove("paused");
  }

  function _resetIdleTimer() {
    var now = Date.now();
    if (now - _state.lastActivityTs < 1000) return;
    _state.lastActivityTs = now;
    if (_state.pausedReasons.idle) {
      _state.pausedReasons.idle = false;
      _syncPauseClass();
    }
    if (_state.idleTimer) clearTimeout(_state.idleTimer);
    _state.idleTimer = setTimeout(function () {
      _state.pausedReasons.idle = true;
      _syncPauseClass();
    }, PP_CONST.timing.idlePauseS * 1000);
  }

  function _bindPowerListeners() {
    if (_state.listeners.length) return;
    function add(target, ev, fn, opts) {
      target.addEventListener(ev, fn, opts);
      _state.listeners.push([target, ev, fn, opts]);
    }
    add(document, "visibilitychange", function () {
      _state.pausedReasons.hidden = !!document.hidden;
      _syncPauseClass();
    }, false);

    if (_state.mode === "chat") {
      add(global, "blur", function () {
        if (_state.blurTimer) clearTimeout(_state.blurTimer);
        _state.blurTimer = setTimeout(function () {
          _state.pausedReasons.blur = true;
          _syncPauseClass();
        }, PP_CONST.timing.blurPauseS * 1000);
      }, false);
      add(global, "focus", function () {
        if (_state.blurTimer) { clearTimeout(_state.blurTimer); _state.blurTimer = null; }
        _state.pausedReasons.blur = false;
        _syncPauseClass();
      }, false);
    }

    var passiveOpt = { passive: true };
    add(document, "mousemove", _resetIdleTimer, passiveOpt);
    add(document, "keydown", _resetIdleTimer, passiveOpt);
    add(document, "touchstart", _resetIdleTimer, passiveOpt);
    _resetIdleTimer();
  }

  function _renderLayers() {
    var box = _state.container;
    if (!box) return;
    var p = _state.prefs;
    var ui4 = !p.classic;
    var fx = ui4 ? p.fx : "calm";

    if (_state.mode === "chat") {
      var grainEl = box.querySelector("#pp-grain");
      if (grainEl && ui4) {
        bakeGrain(function (u) {
          grainEl.style.backgroundImage = "url(" + u + ")";
        });
      }
      var lightEl = box.querySelector("#pp-light");
      if (ui4 && fx === "soft") {
        if (!lightEl) {
          lightEl = document.createElement("img");
          lightEl.id = "pp-light";
          lightEl.alt = "";
          box.appendChild(lightEl);
        }
        bakeLight(p.skin, p.theme, function (u) {
          if (lightEl) lightEl.src = u;
        });
      } else if (lightEl && lightEl.parentNode) {
        lightEl.parentNode.removeChild(lightEl);
      }
    } else {
      var petLight = box.querySelector("#pp-light");
      if (ui4 && fx === "soft") {
        if (!petLight) {
          petLight = document.createElement("img");
          petLight.id = "pp-light";
          petLight.alt = "";
          box.appendChild(petLight);
        }
        bakeLight(p.skin, p.theme, function (u) {
          if (petLight) petLight.src = u;
        });
      } else if (petLight && petLight.parentNode) {
        petLight.parentNode.removeChild(petLight);
      }
    }
    _syncPauseClass();
  }

  var _lastSwitchSkin = "";
  function switchFx(skin) {
    var root = document.documentElement;
    if (root.getAttribute("data-ui4") === "off") return;
    if (root.getAttribute("data-motion") === "reduced") return;
    if (root.getAttribute("data-fx") === "calm") return;
    var host = _state.mode === "pet" ? document.getElementById("stage") : _state.container;
    if (!host) return;
    var s = PP_CONST.skins.indexOf(skin) >= 0 ? skin : _state.prefs.skin;
    if (s === _lastSwitchSkin) return;
    _lastSwitchSkin = s;
    bakeRing(s, function (u) {
      var el = document.createElement("img");
      el.className = "pp-ring-fx";
      el.alt = "";
      el.src = u;
      host.appendChild(el);
      setTimeout(function () {
        if (el.parentNode) el.parentNode.removeChild(el);
      }, PP_CONST.timing.switchFxMs + 60);
    });
  }

  function apply(prefs) {
    prefs = prefs || {};
    var prevSkin = _state.prefs.skin;
    var prevTheme = _state.prefs.theme;

    if (PP_CONST.skins.indexOf(prefs.skin) >= 0) _state.prefs.skin = prefs.skin;
    if (PP_CONST.themes.indexOf(prefs.theme) >= 0) _state.prefs.theme = prefs.theme;
    if (PP_CONST.fx.indexOf(prefs.fx) >= 0) _state.prefs.fx = prefs.fx;
    if (typeof prefs.motion === "string" && PP_CONST.motions.indexOf(prefs.motion) >= 0) {
      _state.prefs.motion = prefs.motion;
    }
    if (typeof prefs.classic === "boolean") _state.prefs.classic = prefs.classic;

    var root = document.documentElement;
    var ui4 = _state.prefs.classic ? "off" : "on";
    var fx = _state.prefs.classic ? "calm" : _state.prefs.fx;
    root.setAttribute("data-skin", _state.prefs.skin);
    root.setAttribute("data-theme", _state.prefs.theme);
    root.setAttribute("data-fx", fx);
    root.setAttribute("data-ui4", ui4);
    root.setAttribute("data-motion", _effectiveMotion(_state.prefs.motion));

    _renderLayers();

    if (_state.inited && _state.mode === "pet" && (prevSkin !== _state.prefs.skin || prevTheme !== _state.prefs.theme)) {
      switchFx(_state.prefs.skin);
    }
  }

  function setLevel(level) {
    if (PP_CONST.fx.indexOf(level) < 0) return;
    apply({ fx: level });
  }

  function init(opts) {
    opts = opts || {};
    _state.mode = opts.mode === "pet" ? "pet" : "chat";
    _state.container = opts.container || document.getElementById(_state.mode === "pet" ? "bg" : "pp-fx");
    _bindPowerListeners();
    apply(opts.prefs || {});
    _state.inited = true;
  }

  function destroy() {
    for (var i = 0; i < _state.listeners.length; i++) {
      var item = _state.listeners[i];
      item[0].removeEventListener(item[1], item[2], item[3]);
    }
    _state.listeners = [];
    if (_state.blurTimer) { clearTimeout(_state.blurTimer); _state.blurTimer = null; }
    if (_state.idleTimer) { clearTimeout(_state.idleTimer); _state.idleTimer = null; }
    if (global.URL && global.URL.revokeObjectURL) {
      for (var j = 0; j < _urls.length; j++) {
        try { global.URL.revokeObjectURL(_urls[j]); } catch (e) { }
      }
    }
    _urls = [];
    _cache = {};
    _state.inited = false;
  }

  global.PuppyFX = {
    init: init,
    apply: apply,
    destroy: destroy,
    setLevel: setLevel,
    switchFx: switchFx,
    bakeGrain: bakeGrain,
    bakeLight: bakeLight,
    bakeRing: bakeRing
  };
})(typeof window !== "undefined" ? window : globalThis);

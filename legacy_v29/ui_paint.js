/* 礼貌小狗 UI 6.2+ · Starlight Spatial 动态笔触与空间光场引擎（<=300行 | 零写死色 | 零 rAF） */
(function (global) {
  "use strict";
  var STATIC_DPR = 1.0, DYN_DPR = 1.0, FADE_MS = 500, OFFSCREEN_MAX = 384;
  function makeRng(seed) {
    var s = seed >>> 0;
    return function () { s = (s * 1664525 + 1013904223) >>> 0; return s / 4294967296; };
  }
  function readTokens() {
    var cs = global.getComputedStyle(document.documentElement), g = function (k) { return String(cs.getPropertyValue(k) || "").trim(); };
    return { bg: g("--pp-bg"), p1: g("--pp-p1"), p2: g("--pp-p2"), p3: g("--pp-p3"), p4: g("--pp-p4") };
  }
  function strokePressure(ctx, x, y, len, w, ang, color, alpha, split) {
    ctx.save(); ctx.translate(x, y); ctx.rotate(ang); ctx.globalAlpha = alpha; ctx.fillStyle = color;
    var hl = len * 0.5, hw = w * 0.5;
    ctx.beginPath(); ctx.moveTo(-hl, 0); ctx.quadraticCurveTo(0, -hw * 1.45, hl, 0); ctx.quadraticCurveTo(0, hw * 1.45, -hl, 0); ctx.fill();
    if (split) {
      ctx.globalAlpha = alpha * 0.55; ctx.beginPath();
      ctx.moveTo(-hl * 0.78, hw * 0.85); ctx.quadraticCurveTo(0, hw * 0.35, hl * 0.82, hw * 0.95); ctx.quadraticCurveTo(0, hw * 1.25, -hl * 0.78, hw * 0.85); ctx.fill();
    }
    ctx.restore();
  }
  function drawStarCross(ctx, x, y, r, color, alpha) {
    ctx.save(); ctx.translate(x, y); ctx.globalAlpha = alpha; ctx.strokeStyle = color; ctx.lineWidth = 1.1;
    ctx.beginPath(); ctx.moveTo(-r, 0); ctx.lineTo(r, 0); ctx.moveTo(0, -r); ctx.lineTo(0, r); ctx.stroke(); ctx.restore();
  }
  function inQuietZone(nx, ny) { var dx = (nx - 0.19) / 0.16, dy = (ny - 0.52) / 0.30; return (dx * dx + dy * dy) < 1.0; }
  function paintPaperGrain(ctx, w, h, ink, rng) {
    ctx.save(); ctx.fillStyle = ink;
    for (var i = 0; i < 400; i++) { ctx.globalAlpha = 0.02 + rng() * 0.024; ctx.fillRect(rng() * w, rng() * h, 1 + rng() * 2, 1); }
    ctx.restore();
  }
  function flowAngle(skin, nx, ny) {
    if (skin === "academy") { var dx = nx - 0.64, dy = ny - 0.32; return Math.atan2(dy, dx) + Math.PI * 0.52 - 0.22 * Math.exp(-(dx * dx + dy * dy) * 5); }
    if (skin === "slugger") return Math.atan2(ny - 0.30, nx - 0.72);
    return (ny < 0.45 && nx > 0.45) ? -0.18 : 0.05;
  }
  function buildStaticPair(skin, theme, w, h, tok) {
    var sc = Math.min(STATIC_DPR, OFFSCREEN_MAX / Math.max(1, w, h));
    var sw = Math.max(192, Math.min(OFFSCREEN_MAX, Math.round(w * sc))), sh = Math.max(192, Math.min(OFFSCREEN_MAX, Math.round(h * sc)));
    var farC = document.createElement("canvas"), nearC = document.createElement("canvas");
    farC.width = nearC.width = sw; farC.height = nearC.height = sh;
    var fctx = farC.getContext("2d"), nctx = nearC.getContext("2d");
    fctx.scale(sw / Math.max(1, w), sh / Math.max(1, h)); nctx.scale(sw / Math.max(1, w), sh / Math.max(1, h));
    var rng = makeRng((skin === "academy" ? 101 : skin === "miko" ? 202 : 303) + (theme === "day" ? 999 : 0));
    var isDay = theme === "day", cols = [tok.p1, tok.p2, tok.p3, tok.p4], impasto = [];
    if (isDay) paintPaperGrain(fctx, w, h, tok.p1, rng);
    [[0.22, 0.18, tok.p2, 0.56], [0.80, 0.78, tok.p4, 0.52]].forEach(function (pl) {
      var dg = fctx.createRadialGradient(w * pl[0], h * pl[1], 8, w * pl[0], h * pl[1], Math.max(w, h) * pl[3]);
      dg.addColorStop(0, pl[2]); dg.addColorStop(1, "transparent");
      fctx.save(); fctx.globalAlpha = isDay ? 0.11 : 0.22; fctx.fillStyle = dg; fctx.fillRect(0, 0, w, h); fctx.restore();
    });
    if (skin === "miko") {
      [[0.84, 0.16, 130], [0.72, 0.28, 95], [0.60, 0.40, 70]].forEach(function (pt) {
        var g = fctx.createRadialGradient(w * pt[0], h * pt[1], 4, w * pt[0], h * pt[1], pt[2]);
        g.addColorStop(0, tok.p2); g.addColorStop(1, "transparent");
        fctx.save(); fctx.globalAlpha = isDay ? 0.09 : 0.22; fctx.fillStyle = g; fctx.fillRect(0, 0, w, h); fctx.restore();
      });
    } else if (skin === "slugger") {
      var sg = fctx.createRadialGradient(w * 0.72, h * 0.30, 10, w * 0.72, h * 0.30, 170);
      sg.addColorStop(0, tok.p1); sg.addColorStop(0.45, tok.p2); sg.addColorStop(1, "transparent");
      fctx.save(); fctx.globalAlpha = isDay ? 0.08 : 0.24; fctx.fillStyle = sg; fctx.fillRect(0, 0, w, h); fctx.restore();
    }
    var farN = isDay ? 120 : 210, midN = isDay ? 80 : 150, nearN = isDay ? 36 : 68, i, nx, ny, ang, col, dist;
    for (i = 0; i < farN; i++) {
      nx = rng(); ny = rng(); if (inQuietZone(nx, ny) && rng() > 0.15) continue;
      strokePressure(fctx, nx * w, ny * h, 18 + rng() * 26, 2.2 + rng() * 2.2, flowAngle(skin, nx, ny) + (rng() - 0.5) * 0.26, cols[0], isDay ? 0.07 : 0.18, false);
    }
    for (i = 0; i < midN; i++) {
      nx = rng(); ny = rng(); if (inQuietZone(nx, ny) && rng() > 0.14) continue;
      ang = flowAngle(skin, nx, ny) + (rng() - 0.5) * 0.18; col = cols[1]; var a = isDay ? 0.11 : 0.28;
      if (skin === "academy") {
        dist = Math.hypot(nx - 0.64, ny - 0.32);
        if (Math.abs(dist - 0.18) < 0.035 || Math.abs(dist - 0.34) < 0.035) { col = cols[2]; a = isDay ? 0.15 : 0.42; }
      } else if (skin === "miko" && nx < 0.46 && ny > 0.48) col = cols[0];
      strokePressure(fctx, nx * w, ny * h, 22 + rng() * 32, 3.6 + rng() * 3.4, ang, col, a, rng() < 0.28);
    }
    for (i = 0; i < nearN; i++) {
      nx = rng(); ny = rng(); if (inQuietZone(nx, ny) && rng() > 0.10) continue;
      ang = flowAngle(skin, nx, ny) + (rng() - 0.5) * 0.16; var isDab = rng() < 0.32, lx = nx * w, ly = ny * h;
      col = isDab ? cols[2] : cols[rng() < 0.5 ? 1 : 3];
      var len = isDab ? (10 + rng() * 12) : (26 + rng() * 26), wd = isDab ? (4.8 + rng() * 3.2) : (4.5 + rng() * 3.8);
      strokePressure(nctx, lx, ly, len, wd, ang, col, isDay ? 0.14 : (isDab ? 0.52 : 0.34), !isDab && rng() < 0.35);
      if (isDab) impasto.push({ x: lx, y: ly, len: len, w: wd, ang: ang, col: col });
    }
    return { far: farC, near: nearC, impasto: impasto, bytes: sw * sh * 4 * 2 };
  }
  function createEngine(canvas, stageEl, onMetrics) {
    var ctx = canvas.getContext("2d"), W = 900, H = 640, lastW = 0, lastH = 0;
    var cache = {}, curKey = "", prevLayer = null, fadeStart = 0;
    var state = { skin: "academy", theme: "night", fx: "soft", reduced: false, sleeping: false, mx: 0.5, my: 0.5, px: -99, py: -99, active: false };
    var particles = [], ripples = [], trail = [], sparks = [], sprites = {}, loopId = 0, resizeId = 0, hidden = false;
    var perfSum = 0, perfN = 0, perfMax = 0, tickPhase = 0;
    function getSprite(col) {
      if (sprites[col]) return sprites[col];
      var c = document.createElement("canvas"); c.width = c.height = 24;
      var o = c.getContext("2d"), g = o.createRadialGradient(12, 12, 0.5, 12, 12, 12);
      g.addColorStop(0, col); g.addColorStop(0.45, col); g.addColorStop(1, "transparent");
      o.fillStyle = g; o.fillRect(0, 0, 24, 24);
      return (sprites[col] = c);
    }
    function ensureParticles() {
      if (particles.length) return;
      for (var i = 0; i < 72; i++) {
        var z = i < 28 ? 0.34 : i < 54 ? 0.65 : 0.94;
        particles.push({ x: Math.random() * W, y: Math.random() * H, vx: 0, vy: 0, z: z, r: 2.2 + z * 4.8, ph: Math.random() * 6.28, ci: i % 3 });
      }
    }
    function drawLiveAtmosphere(tok, dScale, nxO, nyO) {
      if (state.fx === "calm" || state.sleeping) return;
      var t = tickPhase;
      if (state.skin === "academy") {
        var cx = W * 0.64 + nxO * 0.4, cy = H * 0.34 + nyO * 0.4;
        [[240, 82, -0.26, tok.p2], [165, 56, 0.22, tok.p3]].forEach(function (o, idx) {
          ctx.save(); ctx.translate(cx, cy); ctx.rotate(o[2]);
          ctx.strokeStyle = o[3]; ctx.globalAlpha = 0.22 * dScale; ctx.lineWidth = 1.1;
          ctx.beginPath(); ctx.ellipse(0, 0, o[0], o[1], 0, 0, Math.PI * 2); ctx.stroke();
          var a = t * (idx ? -0.9 : 0.65) + idx * 2.1;
          for (var s = 0; s < 6; s++) {
            var sa = a - s * 0.08, sx = Math.cos(sa) * o[0], sy = Math.sin(sa) * o[1], sz = 12 - s * 1.4;
            ctx.globalAlpha = (0.75 - s * 0.11) * dScale;
            ctx.drawImage(getSprite(o[3]), sx - sz * 0.5, sy - sz * 0.5, sz, sz);
          }
          ctx.restore();
        });
      } else if (state.skin === "slugger") {
        var gx = W * 0.72 + nxO * 0.4, gy = H * 0.30 + nyO * 0.4;
        for (var k = 0; k < 2; k++) {
          var prog = (t * 0.16 + k * 0.5) % 1;
          ctx.beginPath(); ctx.arc(gx, gy, 36 + prog * 230, 0, Math.PI * 2);
          ctx.strokeStyle = k ? tok.p3 : tok.p2; ctx.globalAlpha = Math.sin(prog * Math.PI) * 0.30 * dScale;
          ctx.lineWidth = 1.3; ctx.stroke();
        }
      } else {
        [[0.84, 0.16], [0.72, 0.28], [0.60, 0.40]].forEach(function (pt, idx) {
          var pulse = 0.45 + 0.55 * Math.sin(t * 0.75 + idx * 2.1);
          var lx = W * pt[0] + nxO * 0.35, ly = H * pt[1] + nyO * 0.35, sz = 36 + pulse * 26;
          ctx.globalAlpha = (0.28 + pulse * 0.38) * dScale;
          ctx.drawImage(getSprite(tok.p3), lx - sz * 0.5, ly - sz * 0.5, sz, sz);
          drawStarCross(ctx, lx, ly, 4 + pulse * 4, tok.p3, (0.3 + pulse * 0.45) * dScale);
        });
      }
    }
    function drawFrame() {
      var nowFn = function () { return global.performance ? global.performance.now() : Date.now(); };
      var t0 = nowFn();
      ctx.clearRect(0, 0, W, H);
      var key = state.skin + "|" + state.theme, tok = readTokens();
      if (!cache[key]) cache[key] = buildStaticPair(state.skin, state.theme, W, H, tok);
      var layer = cache[key], fade = prevLayer ? Math.min(1, (t0 - fadeStart) / FADE_MS) : 1;
      if (fade >= 1) prevLayer = null;
      if (!state.reduced) tickPhase += state.sleeping ? 0.025 : 0.04;
      var baseA = state.fx === "calm" ? 0.16 : 1.0;
      if (state.sleeping) baseA *= 0.42 + 0.14 * Math.sin(tickPhase);
      var fxO = state.reduced ? 0 : (state.mx - 0.5) * -12, fyO = state.reduced ? 0 : (state.my - 0.5) * -8;
      var nxO = state.reduced ? 0 : (state.mx - 0.5) * -26, nyO = state.reduced ? 0 : (state.my - 0.5) * -18;
      if (prevLayer && fade < 1) {
        ctx.globalAlpha = baseA * (1 - fade);
        ctx.drawImage(prevLayer.far, fxO, fyO, W, H); ctx.drawImage(prevLayer.near, nxO, nyO, W, H);
      }
      ctx.globalAlpha = baseA * fade;
      ctx.drawImage(layer.far, fxO, fyO, W, H); ctx.drawImage(layer.near, nxO, nyO, W, H);
      var dScale = state.theme === "day" ? 0.48 : 0.92;
      drawLiveAtmosphere(tok, dScale, nxO, nyO);
      if (!state.reduced && !state.sleeping && trail.length > 1) {
        for (var ti = trail.length - 1; ti >= 0; ti--) {
          trail[ti].a *= 0.87;
          if (trail[ti].a < 0.03) { trail.splice(ti, 1); continue; }
          var tr = trail[ti], tsz = 8 + tr.a * 12;
          ctx.globalAlpha = tr.a * 0.45 * dScale;
          ctx.drawImage(getSprite(tok.p3), tr.x - tsz * 0.5, tr.y - tsz * 0.5, tsz, tsz);
        }
      }
      for (var ri = ripples.length - 1; ri >= 0; ri--) {
        var rp = ripples[ri]; rp.r += 5.2; rp.a *= 0.94;
        if (rp.a < 0.02 || rp.r > rp.maxR) { ripples.splice(ri, 1); continue; }
        ctx.beginPath(); ctx.arc(rp.x, rp.y, rp.r, 0, Math.PI * 2);
        ctx.strokeStyle = tok.p2; ctx.globalAlpha = rp.a * dScale; ctx.lineWidth = 1.4; ctx.stroke();
        for (var k = 0; k < layer.impasto.length; k++) {
          var im = layer.impasto[k];
          if (Math.abs(Math.hypot(im.x - rp.x, im.y - rp.y) - rp.r) < 38) {
            strokePressure(ctx, im.x + nxO, im.y + nyO, im.len * 1.18, im.w * 1.18, im.ang, tok.p3, rp.a * 0.9, false);
          }
        }
      }
      for (var si = sparks.length - 1; si >= 0; si--) {
        var sp = sparks[si]; sp.x += sp.vx; sp.y += sp.vy; sp.vx *= 0.96; sp.vy *= 0.96; sp.a -= 0.024;
        if (sp.a <= 0) { sparks.splice(si, 1); continue; }
        var ssz = sp.r * 2.6; ctx.globalAlpha = sp.a * dScale;
        ctx.drawImage(getSprite(sp.col), sp.x - ssz * 0.5, sp.y - ssz * 0.5, ssz, ssz);
      }
      if (state.fx !== "calm" && !state.sleeping) {
        var pals = [tok.p2, tok.p3, tok.p4];
        for (var i = 0; i < particles.length; i++) {
          var p = particles[i];
          if (!state.reduced) {
            p.ph += 0.036 * p.z;
            var ang = flowAngle(state.skin, p.x / W, p.y / H);
            p.vx = p.vx * 0.92 + Math.cos(ang) * 0.06 * p.z; p.vy = p.vy * 0.92 + Math.sin(ang) * 0.06 * p.z;
            if (state.active && state.px > 0) {
              var pdx = p.x - state.px, pdy = p.y - state.py, pd = Math.hypot(pdx, pdy);
              if (pd > 6 && pd < 120) {
                var f = (1 - pd / 120) * 0.42 * p.z;
                p.vx += (-pdy / pd) * f + (pdx / pd) * f * 0.35; p.vy += (pdx / pd) * f + (pdy / pd) * f * 0.35;
              }
            }
            p.x += p.vx; p.y += p.vy;
            if (p.x < -12) p.x = W + 12; if (p.x > W + 12) p.x = -12;
            if (p.y < -12) p.y = H + 12; if (p.y > H + 12) p.y = -12;
          }
          var tw = 0.45 + 0.55 * Math.sin(p.ph), sz = p.r * 2.3;
          var dx = p.x + nxO * p.z * 0.55, dy = p.y + nyO * p.z * 0.55;
          ctx.globalAlpha = tw * 0.78 * dScale;
          ctx.drawImage(getSprite(pals[p.ci]), dx - sz * 0.5, dy - sz * 0.5, sz, sz);
          if (p.z > 0.85 && tw > 0.92) drawStarCross(ctx, dx, dy, 4.5, tok.p3, 0.55 * dScale);
        }
      }
      ctx.globalAlpha = 1;
      var dt = nowFn() - t0; perfSum += dt; perfN += 1; if (dt > perfMax) perfMax = dt;
      if (onMetrics && (perfN === 1 || perfN % 12 === 0 || fade < 1)) {
        onMetrics({
          avgMs: perfSum / perfN, maxMs: perfMax,
          staticMiB: (Object.keys(cache).length * layer.bytes) / 1048576,
          dynMiB: (W * H * 4 * DYN_DPR * DYN_DPR) / 1048576, cachedCount: Object.keys(cache).length,
          fps: (hidden || state.reduced) ? 0 : (state.sleeping ? 12 : (state.active || ripples.length || sparks.length || prevLayer ? 60 : 30))
        });
      }
    }
    function tick() {
      clearTimeout(loopId); drawFrame();
      if (hidden || (state.reduced && !prevLayer)) return;
      loopId = setTimeout(tick, state.sleeping ? 85 : ((state.active || ripples.length || sparks.length || prevLayer) ? 17 : 33));
    }
    function resize(force) {
      var r = stageEl.getBoundingClientRect();
      W = Math.max(320, Math.round(r.width)); H = Math.max(360, Math.round(r.height));
      canvas.width = Math.round(W * DYN_DPR); canvas.height = Math.round(H * DYN_DPR);
      if (force || Math.abs(W - lastW) > 40 || Math.abs(H - lastH) > 40) { cache = {}; lastW = W; lastH = H; }
      ensureParticles(); tick();
    }
    return {
      update: function (next) {
        var nk = next.skin + "|" + next.theme;
        if (curKey && curKey !== nk && cache[curKey]) { prevLayer = cache[curKey]; fadeStart = global.performance ? global.performance.now() : Date.now(); }
        curKey = nk; for (var k in next) state[k] = next[k]; if (next.clearCache) cache = {}; tick();
      },
      pointer: function (mx, my, px, py, active) {
        state.mx = mx; state.my = my; state.px = px; state.py = py; state.active = active;
        if (active && !state.reduced && !state.sleeping && px > 0) { trail.push({ x: px, y: py, a: 0.9 }); if (trail.length > 14) trail.shift(); }
        if (active && !hidden) tick();
      },
      wave: function (x, y, withSparks) {
        ripples.push({ x: x, y: y, r: 10, maxR: Math.min(W, H) * 0.56, a: 0.78 });
        if (withSparks && !state.reduced) {
          var tok = readTokens(), cols = [tok.p2, tok.p3, tok.p4];
          for (var i = 0; i < 12; i++) {
            var a = (Math.PI * 2 * i) / 12 + Math.random() * 0.35, spd = 1.6 + Math.random() * 2.0;
            sparks.push({ x: x, y: y, vx: Math.cos(a) * spd, vy: Math.sin(a) * spd - 0.5, r: 3.2 + Math.random() * 2.4, a: 0.95, col: cols[i % 3] });
          }
        }
        tick();
      },
      resizeDebounced: function () { clearTimeout(resizeId); resizeId = setTimeout(function () { resize(false); }, 180); },
      setHidden: function (h) { hidden = !!h; tick(); },
      mount: function () { resize(true); }
    };
  }
  /* 自动挂载到桌宠 #pp-fx（保持静态 HTML 3 节点不变，同步皮肤/主题/休眠/减少动态） */
  function autoMount() {
    var fx = document.getElementById("pp-fx");
    if (!fx || document.getElementById("pp-paint-canvas")) return;
    var c = document.createElement("canvas"); c.id = "pp-paint-canvas"; c.setAttribute("aria-hidden", "true");
    fx.appendChild(c);
    var stage = fx.parentElement || document.body;
    var eng = createEngine(c, stage, null);
    function sync() {
      var r = document.documentElement, slp = document.getElementById("sleepBanner");
      eng.update({
        skin: r.getAttribute("data-skin") || "academy",
        theme: r.getAttribute("data-theme") || "night",
        fx: r.getAttribute("data-fx") || "soft",
        reduced: r.getAttribute("data-motion") === "reduced",
        sleeping: !!(slp && slp.style.display && slp.style.display !== "none")
      });
    }
    eng.mount(); sync();
    new MutationObserver(sync).observe(document.documentElement, { attributes: true, attributeFilter: ["data-skin", "data-theme", "data-fx", "data-motion"] });
    var idleT = 0;
    document.addEventListener("mousemove", function (e) {
      var r = stage.getBoundingClientRect();
      eng.pointer((e.clientX - r.left) / Math.max(1, r.width), (e.clientY - r.top) / Math.max(1, r.height), e.clientX - r.left, e.clientY - r.top, true);
      clearTimeout(idleT); idleT = setTimeout(function () { eng.pointer(0.5, 0.5, -99, -99, false); }, 1500);
    }, { passive: true });
    document.addEventListener("visibilitychange", function () { eng.setHidden(document.hidden); });
    window.addEventListener("resize", function () { eng.resizeDebounced(); }, { passive: true });
    global.PP_PAINT_INSTANCE = eng;
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", autoMount); else autoMount();
  global.PP_PAINT = { createEngine: createEngine, STATIC_DPR: STATIC_DPR, DYN_DPR: DYN_DPR };
})(window);

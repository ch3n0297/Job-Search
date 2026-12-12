// 小夥伴：站在帶 data-plat 的元素上緣，只橫向走，換立足點用跳的；依頁面與使用者的動作換動作。
// 對外：window.Pet = { say(text, ms), act(name, ms) }；點它會發出 "pet:click" 事件。
(() => {
  const el = document.getElementById("pet");
  const svg = document.getElementById("pet-svg");
  if (!el || !svg) return;

  const W = 56, H = 36, FOOT = 3, MIN_WIDTH = 700;
  const SLEEP_MS = Number(new URLSearchParams(location.search).get("pet-sleep")) || 30000;
  const bubble = el.querySelector(".pet-bubble");
  const vis = (n) => n && n.offsetParent !== null;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  function drawPet() {
    const r = (x, y, w, h, extra = "") => `<rect x="${x}" y="${y}" width="${w}" height="${h}" ${extra}/>`;
    const ink = "#1f2933";
    const conf = [["#E0689A", -6, -7], ["#D9A520", -3, -9], ["#3D8FE0", 0, -10], ["#8E7CE0", 3, -9],
      ["#2FA98C", 6, -7], ["#E0689A", 8, -4], ["#3D8FE0", -8, -4]];
    svg.innerHTML =
      '<g class="prop prop-paper">' + r(12.6, -1, 5, 6.6, 'fill="#fff" stroke="#94a3b8" stroke-width=".3"')
        + r(13.3, -0.2, 2.2, 0.8, `fill="${ink}"`)
        + [1.4, 2.4, 3.4, 4.4].map((y) => r(13.3, y, y === 4.4 ? 2.4 : 3.6, 0.4, 'fill="#94a3b8"')).join("") + "</g>"
      // 教鞭：從左手往左下指，畫在身體後面
      + '<g class="prop prop-stick"><line x1="1" y1="4.2" x2="-6.5" y2="11.5" stroke="#8B5A2B" stroke-width=".7" stroke-linecap="round"/><circle cx="-6.5" cy="11.5" r=".8" fill="#dc2626"/></g>'
      + '<g fill="currentColor">' + r(2, 0, 10, 7) + r(0, 3, 2, 2, 'class="arm-l"') + r(12, 3, 2, 2, 'class="arm-r"')
      + r(2, 7, 1, 2, 'class="leg-a"') + r(4, 7, 1, 2, 'class="leg-b"') + r(9, 7, 1, 2, 'class="leg-a"') + r(11, 7, 1, 2, 'class="leg-b"') + "</g>"
      + '<g class="prop prop-glasses" fill="#fff" fill-opacity=".45" stroke="' + ink + '" stroke-width=".6">'
        + r(2.1, 1.1, 2.8, 3.8) + r(9.1, 1.1, 2.8, 3.8) + '<line x1="4.9" y1="2.4" x2="9.1" y2="2.4"/></g>'
      + r(3, 2, 1, 2, `class="eye" fill="${ink}"`) + r(10, 2, 1, 2, `class="eye" fill="${ink}"`)
      // 書：攤在右邊的平台上（平台線在 y=8.25）
      + '<g class="prop prop-book">' + r(14.6, 7.5, 7.4, 0.9, 'fill="#7A4B2A"') + r(15, 6.8, 3.3, 1.5, 'fill="#fff"')
        + r(18.3, 6.8, 3.3, 1.5, 'fill="#fff"')
        + [7.2, 7.7].map((y) => r(15.4, y, 2.5, 0.25, 'fill="#94a3b8"') + r(18.7, y, 2.5, 0.25, 'fill="#94a3b8"')).join("")
        + r(18.3, 6.8, 3.3, 1.5, 'class="page-turn" fill="#e2e8f0"') + r(18.2, 6.8, 0.2, 1.5, 'fill="#94a3b8"') + "</g>"
      + '<g class="prop prop-yes"><polyline points="4.5,-3.5 6.3,-1.7 9.8,-5.2" fill="none" stroke="#16a34a" stroke-width="1.2"/></g>'
      + '<g class="prop prop-no"><path d="M5,-5.2 L9,-1.6 M9,-5.2 L5,-1.6" fill="none" stroke="#dc2626" stroke-width="1.2"/></g>'
      + '<g class="prop prop-cheer">'
        + conf.map(([c, dx, dy], i) => r(6.5, -1, 1, 1, `fill="${c}" style="--dx:${dx}px;--dy:${dy}px;animation-delay:${i * 0.12}s"`)).join("") + "</g>"
      + '<g class="prop prop-sleep" fill="currentColor" font-family="monospace" font-weight="700"><text x="11" y="-1" font-size="3">z</text><text x="13" y="-3" font-size="2.2" style="animation-delay:.8s">z</text></g>'
      + '<g class="prop prop-think" fill="currentColor">' + [4, 6.5, 9].map((x, i) => r(x, -3, 1, 1, `style="animation-delay:${i * 0.2}s"`)).join("") + "</g>";
  }

  // ---- 動作怎麼決定 ----
  let temp = null;              // 暫時的動作：{name, until}
  let lastActive = performance.now();
  let bubbleTimer = 0;

  function act(name, ms) {
    temp = { name, until: ms === undefined ? Infinity : performance.now() + ms };
  }

  function say(text, ms = 3500) {
    bubble.textContent = text;
    bubble.hidden = false;
    clearTimeout(bubbleTimer);
    bubbleTimer = setTimeout(() => { bubble.hidden = true; }, ms);
  }

  function pageAct() {
    const page = document.body.dataset.page;
    if (page === "application") {
      if (!document.getElementById("edits")) return "paper";
      const todo = [...document.querySelectorAll("[data-pet=todo]")].find(vis);
      if (!todo) return "cheer";
      return todo.querySelector(".banner.warn, .banner.error") ? "point" : "paper";
    }
    return page === "resume" ? "paper" : "book";
  }

  function currentAct(now) {
    if (temp && now < temp.until) return temp.name;
    if (document.querySelector(".match-toggle[aria-expanded=true]")) return "glasses";
    if (now - lastActive > SLEEP_MS) return "sleep";
    return pageAct();
  }

  // 申請頁被導回 #edit-<id>：剛決定的那張卡閃一下，小夥伴跟著開心或搖頭
  const decided = /^#edit-(.+)$/.exec(location.hash);
  if (decided) {
    const tag = document.querySelector(`#edit-${CSS.escape(decided[1])} .tag`);
    if (tag && tag.classList.contains("accepted")) act("yes", 2000);
    if (tag && tag.classList.contains("rejected")) act("no", 2000);
  }
  document.addEventListener("submit", (event) => {
    if (event.target.dataset && event.target.dataset.busyText) act("think");
  });
  for (const type of ["mousemove", "mousedown", "keydown", "wheel", "touchstart", "click"]) {
    document.addEventListener(type, () => { lastActive = performance.now(); }, { passive: true });
  }
  window.addEventListener("scroll", () => { lastActive = performance.now(); }, { passive: true, capture: true });

  // 小夥伴本體不接收滑鼠（永遠 pointer-events: none），不會擋住底下的按鈕。
  // 滑鼠點擊改在 document 上依座標判斷：底下是可以點的元素就讓它處理，否則點在本體矩形內就算點到小夥伴。
  // 鍵盤（Tab 到本體按 Enter／空白鍵）走本體自己的 click；它的目標是 button，document 這邊會略過，不會觸發兩次。
  const CLICKABLE = "a[href], button, input, select, textarea, summary, label, [role=button]";
  const body = el.querySelector("button");

  function poke() {
    const handled = !document.dispatchEvent(new CustomEvent("pet:click", { cancelable: true }));
    if (!handled) say("我在這裡陪你。");
  }

  // 這個滑鼠事件是不是點在小夥伴本體上（不含底下是可以點的元素的情況）
  function onPetBody(event) {
    if (innerWidth < MIN_WIDTH || (event.target.closest && event.target.closest(CLICKABLE))) return false;
    const r = body.getBoundingClientRect();
    return event.clientX >= r.left && event.clientX < r.right && event.clientY >= r.top && event.clientY < r.bottom;
  }

  body.addEventListener("click", poke);
  document.addEventListener("click", (event) => { if (onPetBody(event)) poke(); });
  document.addEventListener("mousemove", (event) => {
    document.documentElement.classList.toggle("pet-hover", onPetBody(event));
  }, { passive: true });

  window.Pet = { say, act };

  // ---- 立足點與移動 ----
  // 站著時位置跟著平台（捲動時一起動），只橫向走；目標在別的平台、或腳下的平台離開可站的範圍時，
  // 用拋物線跳到下一個立足點。睡著時不走也不追目標。
  drawPet();
  const header = document.querySelector("header");
  let cur = "ground", rel = 0, x = innerWidth - 160, y = innerHeight - 130;
  let jump = null, landedAt = 0, wanderAt = 0, wanderFrac = 0.5, last = performance.now();

  function scene(goalNode) {
    const hb = header.getBoundingClientRect().bottom;
    const st = [...document.querySelectorAll("[data-plat-sticky]")].find(vis);
    const sb = st ? st.getBoundingClientRect().bottom : hb;
    const floor = innerHeight;
    const ps = [...document.querySelectorAll("[data-plat]")].filter(vis).map((n) => {
      const r = n.getBoundingClientRect(), sticky = n.hasAttribute("data-plat-sticky");
      const lo = Math.max(4, r.left + (+n.dataset.platFrom || 0) * r.width), hi = Math.min(innerWidth - W - 4, r.right - W);
      const ok = n.hasAttribute("data-plat-always") || (hi >= lo && (!n.hasAttribute("data-plat-goal-only") || n === goalNode)
        && r.top - H + FOOT >= (sticky ? hb - H - 2 : sb + 2) && r.top <= floor - 4);
      return { n, r, lo, hi, ok };
    });
    return { ps, floor };
  }

  function anchor() {
    const review = document.body.dataset.page === "application" && document.getElementById("edits");
    const sels = review ? ["[data-pet=todo]", "[data-pet=next]"] : ["[data-pet=focus]", "[data-pet=default]"];
    for (const s of sels) {
      const a = [...document.querySelectorAll(s)].find(vis);
      if (a) return a;
    }
    return null;
  }

  function goal(a, ps) {
    if (!a) return null;
    const n = a.closest("[data-plat]"), p = ps.find((q) => q.n === n), ar = a.getBoundingClientRect();
    return { p, top: p ? p.r.top : ar.top, anchorX: a === n || ar.width > 400 ? null : ar.left + (ar.width - W) / 2 };
  }

  const spot = (p, wantX) => ({ x: clamp(wantX, p.lo, p.hi), y: p.r.top - H + FOOT });

  function startJump(to, g, floor) {
    let wantX = x;
    if (to !== "ground" && g && g.p === to && g.anchorX != null) wantX = g.anchorX;
    const end = to === "ground" ? { x, y: floor - H } : spot(to, wantX), dist = Math.hypot(end.x - x, end.y - y);
    jump = {
      to: to === "ground" ? "ground" : to.n, wantX, sx: x, sy: y, t: 0,
      dur: clamp(0.3 + dist / 1500, 0.3, 0.7), h: Math.min(110, 26 + dist * 0.18), lx: end.x, ly: end.y,
    };
  }

  // 往目的地的方向，先跳到中間最近的立足點；沒有中間的就直接跳到目的地
  function pickHop(cp, dest, usable, floor) {
    if (!dest) return null;
    const cy = cp ? cp.r.top : (cur === "ground" ? floor : y + H), dir = Math.sign(dest.r.top - cy) || 1;
    const mids = usable.filter((p) => p.n !== cur && p !== dest && (p.r.top - cy) * dir > 8 && (dest.r.top - p.r.top) * dir > 8)
      .sort((a, b) => (a.r.top - b.r.top) * dir);
    return mids[0] || dest;
  }

  // 減少動態：不走不跳，固定站在頁首的站台
  function standOnPerch() {
    const perch = document.querySelector("[data-plat=perch]");
    if (!vis(perch)) return null;
    const r = perch.getBoundingClientRect();
    cur = perch; jump = null;
    x = clamp(r.left, 4, innerWidth - W - 4); y = r.top - H + FOOT; rel = x - r.left;
    return "idle";
  }

  function move(now, dt) {
    if (reduceMotion.matches) return { frame: standOnPerch() || "idle", tilt: 0 };
    const a = anchor(), { ps, floor } = scene(a && a.closest("[data-plat]")), g = goal(a, ps);
    const usable = ps.filter((p) => p.ok), sleeping = currentAct(now) === "sleep";
    let dest = null, frame = "idle", tilt = 0;
    if (g) dest = g.p && g.p.ok ? g.p : usable.slice().sort((p, q) => Math.abs(p.r.top - g.top) - Math.abs(q.r.top - g.top))[0] || null;
    else dest = usable[0] || null;

    if (jump) {
      const tp = jump.to === "ground" ? null : ps.find((q) => q.n === jump.to);
      const end = jump.to === "ground" ? { x: jump.lx, y: floor - H } : (tp ? spot(tp, jump.wantX) : { x: jump.lx, y: jump.ly });
      jump.lx = end.x; jump.ly = end.y; jump.t += dt / jump.dur;
      const t = Math.min(1, jump.t);
      x = jump.sx + (end.x - jump.sx) * t; y = jump.sy + (end.y - jump.sy) * t - jump.h * 4 * t * (1 - t);
      frame = "jump"; tilt = clamp((end.x - jump.sx) / 40, -8, 8);
      if (t >= 1) {
        cur = jump.to; if (tp) rel = x - tp.r.left; jump = null; landedAt = now; frame = "idle"; tilt = 0;
        svg.classList.add("land"); setTimeout(() => svg.classList.remove("land"), 230);
      }
      return { frame, tilt };
    }
    const cp = cur === "ground" ? null : ps.find((q) => q.n === cur);
    if (cp) { const s = spot(cp, cp.r.left + rel); x = s.x; y = s.y; rel = x - cp.r.left; }
    else if (cur === "ground") { y = floor - H; x = clamp(x, 4, innerWidth - W - 4); }
    const curOk = cur === "ground" ? !dest : !!(cp && cp.ok);
    if (!curOk) {
      // 腳下沒有立足點了：馬上跳走
      if (now - landedAt > 120) startJump(pickHop(cp, dest, usable, floor) || "ground", g, floor);
    } else if (sleeping) {
      // 睡著：待在原地
    } else if (dest && dest.n !== cur && now - landedAt > 180) {
      startJump(pickHop(cp, dest, usable, floor), g, floor);
    } else if (cp && dest && dest.n === cur) {
      let wantX;
      if (g && g.p === cp && g.anchorX != null) wantX = g.anchorX;
      else {
        if (now > wanderAt) { wanderFrac = Math.random(); wanderAt = now + 3500 + Math.random() * 4500; }
        wantX = cp.lo + (cp.hi - cp.lo) * wanderFrac;
      }
      const dx = clamp(wantX, cp.lo, cp.hi) - x;
      if (Math.abs(dx) > 1.5) {
        x += Math.sign(dx) * Math.min(Math.abs(dx), 80 * dt); rel = x - cp.r.left;
        frame = Math.floor(now / 110) % 2 ? "a" : "b"; tilt = dx > 0 ? 6 : -6;
      }
    }
    return { frame, tilt };
  }

  function tick(now) {
    const dt = Math.min(0.05, (now - last) / 1000); last = now;
    if (innerWidth >= MIN_WIDTH) {
      const { frame, tilt } = move(now, dt);
      const name = currentAct(now);
      svg.dataset.act = name;
      svg.dataset.mood = name === "yes" || name === "cheer" ? "happy" : "";
      svg.dataset.frame = frame; svg.style.rotate = tilt + "deg";
      el.style.transform = `translate(${x}px, ${y}px)`;
      el.classList.toggle("pet-flip", x > innerWidth - 260);
      el.classList.toggle("pet-below", !bubble.hidden && y < bubble.offsetHeight + 40);
      el.dataset.x = Math.round(x); el.dataset.y = Math.round(y);
      el.dataset.mode = jump ? "jump" : (frame === "idle" ? "stand" : "walk");
      el.dataset.on = cur === "ground" ? "ground" : (cur.dataset.plat || "");
    }
    requestAnimationFrame(tick);
  }
  requestAnimationFrame(tick);
})();

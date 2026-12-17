// 導覽與小夥伴的語錄：第一次打開的七頁說明、小夥伴什麼時候說哪一句。
// 文字都集中在最上面，之後改話只改這裡。對外：window.Companion = { NICK, SIGN, GUIDE, LINES }。
const NICK = "涵涵";
const SIGN = "丞丞";

const GUIDE = [
  {title: '嗨 {nick}，我是丞丞', body: ['這個小工具是我做給你的，想讓投履歷這件事輕鬆一點。', '它會幫你找適合的職缺、建議履歷怎麼調、再幫你把申請表填好。履歷和申請紀錄都存在你自己的電腦裡；要請模型幫忙看的時候，履歷和職缺的文字會送去給 Anthropic 的模型。每一步都是你說了算。', '花一分鐘，我帶你看一遍。']},
  {title: '放進你的履歷', body: ['把現有的履歷 PDF 拖進來就好。', '它會整理成文字，順便抓出姓名、Email、電話這些基本資料。抓錯的地方直接改，改完按儲存。', '這一步只要做一次。']},
  {title: '找職缺', body: ['按「找適合我的職缺」，它會去各家公司的徵才頁抓職缺，一則一則對照你的履歷打分數。', '這一步要等一兩分鐘，可以先去倒杯水。']},
  {title: '確認修改', body: ['分數夠高的職缺，它會建議履歷怎麼調，一條一條給你看。', '你按「接受」才會改，沒按的都不會動。', '有黃色標籤的，是它用了你履歷裡原本沒有的詞，記得多看一眼。']},
  {title: '產生 PDF', body: ['都確認完，按下一步，就會得到一份為這個職缺調過的履歷 PDF。', '你原本那份履歷不會被改掉。']},
  {title: '填申請表', body: ['它會打開那個職缺的申請頁，幫你把基本資料和履歷填上去。', '它只填不送：最後送出的按鈕，一定留給你自己按。']},
  {title: '還有一隻小傢伙', body: ['畫面上那隻小傢伙會一路陪你。牠會站在你現在該看的地方，點牠可以看牠想說什麼。', '卡住的時候，看牠在哪就對了。之後想再看一次這份說明，按右上角的「?」。', '{nick}，有問題隨時問我。']},
];

const LINES = {
  chat: [
    '遇事不決問丞丞。',
    '今天我代替丞丞來跟你說，他有點想你，但找工作更重要。',
    '丞丞說你認真的樣子很好看。我也這樣覺得。',
    '偷偷跟你說，這個網站是丞丞熬夜做的。他叫我不要講。',
    '丞丞交代我盯著你喝水。{nick}，喝了嗎？',
    '累了就休息一下。職缺不會跑，丞丞也不會。',
    '丞丞說，不管哪間公司錄取你，都是他們賺到。',
    '我只是一隻小傢伙，但我跟丞丞一樣，站你這邊。',
    '投完這一份，叫丞丞請你喝飲料。就說是我說的。',
    '丞丞問我你今天有沒有笑。我說有，你不要害我說謊。',
    '履歷可以改，你不用改。這句是丞丞要我背的。',
    '{nick}，丞丞說想你的時候就來看我有沒有好好工作。他今天看了八次。',
  ],
  bug: ['看來遇到 Bug 了，先打給丞丞。', '這不是你的問題，是丞丞的。截圖傳給他，順便叫他請吃飯。'],
  wait: ['我在努力看職缺，你可以趁現在回丞丞訊息。', '要等一下下。丞丞說等待的時候可以想他，但不強迫。'],
  blocked: ['沒過的這幾間是沒眼光，不是你不好。丞丞也這樣說。'],
  done: ['都看完了，{nick}好棒！可以按「下一步」了。丞丞說晚點要聽你講今天的進度。'],
  reject: ['好，聽你的。丞丞說你的判斷通常是對的。', '好，這條保留原文。'],
  wake: ['啊，我醒著！…不要跟丞丞說我偷睡。'],
  night: ['很晚了，丞丞說該睡了。履歷明天還在，我也還在，他也是。'],
  accept: ['收到，這條會改。'],
  undo: ['改回待確認了。'],
  acceptAll: ['全部收下！'],
  start: ['{nick}，我們開始吧！'],
  results: ['{nick}，我看完 {n} 則了，有 {m} 則適合你。從分數最高的開始看吧！'],
  review: ['還有 {n} 條等你決定。黃色標籤是公版履歷沒有的詞，那幾條看仔細一點。'],
};

window.Companion = { NICK, SIGN, GUIDE, LINES };

(() => {
  const SEEN_KEY = "guide-seen", SAY_KEY = "companion-say", LAST_KEY = "companion-last";
  const CHAT_MS = 5000, BUG_MS = 6000, WAIT_MS = 10 * 60 * 1000;
  const params = new URLSearchParams(location.search);
  const fill = (text, vars = {}) => text.replace(/\{(\w+)\}/g, (_, k) => (k === "nick" ? NICK : vars[k] ?? ""));

  // 存不進去（無痕模式之類）也不能讓頁面壞掉
  const store = (area) => ({
    get(key) { try { return area.getItem(key); } catch (error) { return null; } },
    set(key, value) { try { area.setItem(key, value); } catch (error) { /* 這次瀏覽仍然有效 */ } },
    remove(key) { try { area.removeItem(key); } catch (error) { /* 同上 */ } },
  });
  const local = store(localStorage), session = store(sessionStorage);

  // ---- 導覽 ----
  const guideEl = document.getElementById("guide");
  let guideOpen = false, step = 0, opener = null;

  const show = (node, on) => { if (node) node.classList.toggle("hidden", !on); };

  function renderStep() {
    const last = GUIDE.length - 1, entry = GUIDE[step];
    const badge = guideEl.querySelector("[data-g=badge]");
    badge.textContent = `${step}/${last - 1}`;
    show(badge, step > 0 && step < last);
    guideEl.querySelector("[data-g=title]").textContent = fill(entry.title);
    const body = guideEl.querySelector("[data-g=body]");
    body.replaceChildren(...entry.body.map((text) => {
      const p = document.createElement("p");
      p.textContent = fill(text);
      return p;
    }));
    show(guideEl.querySelector("[data-g=sign]"), step === last);
    guideEl.querySelectorAll("[data-g=dots] button").forEach((dot, i) => {
      dot.className = "h-2 rounded-full transition-all duration-300 " + (i === step ? "w-6 bg-primary" : "w-2 bg-base-300");
    });
    show(guideEl.querySelector("[data-g=prev]"), step > 0);
    const next = guideEl.querySelector("[data-g=next]");
    next.textContent = step === 0 ? "帶我看一遍" : "下一步";
    show(next, step < last);
    show(guideEl.querySelector("[data-g=done]"), step === last);
  }

  function openGuide() {
    opener = document.activeElement;
    step = 0;
    guideOpen = true;
    renderStep();
    guideEl.classList.remove("hidden");
    guideEl.classList.add("flex");
    guideEl.querySelector(".card").focus();
  }

  function closeGuide() {
    if (!guideOpen) return;
    guideOpen = false;
    guideEl.classList.add("hidden");
    guideEl.classList.remove("flex");
    local.set(SEEN_KEY, "1");
    if (opener && opener.focus) opener.focus();
    speak("start");
  }

  function setUpGuide() {
    const dots = guideEl.querySelector("[data-g=dots]");
    dots.replaceChildren(...GUIDE.map((_, i) => {
      const dot = document.createElement("button");
      dot.type = "button";
      dot.setAttribute("aria-label", `第 ${i + 1} 頁`);
      dot.addEventListener("click", () => { step = i; renderStep(); });
      return dot;
    }));
    guideEl.querySelector("[data-g=prev]").addEventListener("click", () => { step -= 1; renderStep(); });
    guideEl.querySelector("[data-g=next]").addEventListener("click", () => { step += 1; renderStep(); });
    guideEl.querySelector("[data-g=done]").addEventListener("click", closeGuide);
    guideEl.querySelector("[data-g=close]").addEventListener("click", closeGuide);
    guideEl.addEventListener("click", (event) => { if (event.target === guideEl) closeGuide(); });
    document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeGuide(); });
    const help = document.getElementById("guide-help");
    if (help) help.addEventListener("click", openGuide);
    if (!local.get(SEEN_KEY)) openGuide();
  }

  // ---- 說話 ----
  // 同一類連續兩次不說同一句（記在 sessionStorage，換頁也算）
  function pick(kind) {
    const list = LINES[kind];
    const last = session.get(`${LAST_KEY}-${kind}`);
    const fresh = list.length > 1 ? list.filter((line) => line !== last) : list;
    const line = fresh[Math.floor(Math.random() * fresh.length)];
    session.set(`${LAST_KEY}-${kind}`, line);
    return line;
  }

  function say(text, ms) {
    if (guideOpen || !window.Pet) return;
    window.Pet.say(text, ms);
  }

  function speak(kind, vars, ms = CHAT_MS) {
    say(fill(pick(kind), vars), ms);
  }

  function chat() {
    const hour = new Date().getHours();
    const night = hour >= 23 || hour < 5;
    speak(night && Math.random() < 0.4 ? "night" : "chat");
  }

  // ---- 什麼時候說 ----
  const pet = document.getElementById("pet");
  const petSvg = document.getElementById("pet-svg");
  const bubble = pet ? pet.querySelector(".pet-bubble") : null;

  document.addEventListener("pet:click", (event) => {
    event.preventDefault();
    if (!guideOpen) chat();
  });

  // 閒著：約 50 到 90 秒一次；睡著、導覽開著、正在說話時不說
  const chatMs = Number(params.get("pet-chat")) || 0;
  const nextChat = () => chatMs || 50000 + Math.random() * 40000;
  function idleChat() {
    const asleep = petSvg && petSvg.dataset.act === "sleep";
    if (!guideOpen && !asleep && bubble && bubble.hidden) chat();
    setTimeout(idleChat, nextChat());
  }

  // 睡著後被吵醒
  function watchWake() {
    if (!petSvg) return;
    let was = petSvg.dataset.act;
    new MutationObserver(() => {
      const now = petSvg.dataset.act;
      if (was === "sleep" && now !== "sleep") speak("wake");
      was = now;
    }).observe(petSvg, { attributes: true, attributeFilter: ["data-act"] });
  }

  // 操作之後要說的話：送出表單時記下種類，下一頁載入時取出來說一次
  function kindOfForm(form) {
    const action = new URL(form.action, location.href).pathname;
    if (action.endsWith("/accept-clean")) return "acceptAll";
    const status = form.querySelector("input[name=status]");
    if (!status || !/\/edits\/[^/]+$/.test(action)) return null;
    return { accepted: "accept", rejected: "reject", pending: "undo" }[status.value] || null;
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!form.dataset) return;
    if (form.dataset.busyText) {
      speak("wait", {}, WAIT_MS);
      return;
    }
    const kind = kindOfForm(form);
    if (kind) session.set(SAY_KEY, kind);
  });

  function onArrival() {
    const queued = session.get(SAY_KEY);
    session.remove(SAY_KEY);
    if (document.querySelector("main > .banner.error")) {
      speak("bug", {}, BUG_MS);
      if (window.Pet) window.Pet.act("no", 2000);
      return;
    }
    if (queued && LINES[queued]) {
      speak(queued);
      if (queued === "acceptAll" && window.Pet) window.Pet.act("yes", 2000);
      return;
    }
    if (document.getElementById("edits") && document.querySelector(".edit")) {
      const pending = document.querySelectorAll(".edit.pending").length;
      if (pending) speak("review", { n: pending });
      else speak("done");
      return;
    }
    const stat = (name) => {
      const node = document.querySelector(`#run-done [data-stat=${name}] .stat-value`);
      return node ? node.textContent.trim() : "";
    };
    if (document.getElementById("run-done")) {
      speak("results", { n: stat("shortlisted"), m: stat("passed") });
    }
  }

  const blocked = document.getElementById("blocked");
  if (blocked) {
    blocked.addEventListener("toggle", () => {
      if (blocked.open && !blocked.dataset.spoken) {
        blocked.dataset.spoken = "1";
        speak("blocked");
      }
    });
  }

  if (guideEl) setUpGuide();
  watchWake();
  onArrival();
  setTimeout(idleChat, nextChat());
})();

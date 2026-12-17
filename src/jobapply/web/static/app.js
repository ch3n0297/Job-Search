// 會呼叫模型或開瀏覽器的表單：送出後停用按鈕並顯示處理中的字樣。
document.addEventListener("submit", (event) => {
  const form = event.target;
  const text = form.dataset ? form.dataset.busyText : null;
  if (!text) return;
  form.querySelectorAll("button[type=submit]").forEach((button) => {
    button.textContent = text;
    // 等這一輪送出完成後再停用，避免停用的按鈕影響表單內容
    setTimeout(() => { button.disabled = true; }, 0);
  });
});

// 拖放區：把拖進來的 PDF 放進原本的檔案欄位；不自動送出，要使用者自己按按鈕。
function isPdf(file) {
  return file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf");
}

document.querySelectorAll("[data-dropzone]").forEach((zone) => {
  const input = zone.querySelector("input[type=file]");
  const label = zone.querySelector("[data-dropzone-name]");
  const showChosen = () => {
    if (input.files.length) label.textContent = "已選擇：" + input.files[0].name;
  };
  zone.addEventListener("dragover", (event) => {
    event.preventDefault();
    zone.classList.add("dragover");
  });
  zone.addEventListener("dragleave", () => zone.classList.remove("dragover"));
  zone.addEventListener("drop", (event) => {
    event.preventDefault();
    zone.classList.remove("dragover");
    const files = event.dataTransfer.files;
    if (files.length === 1 && isPdf(files[0])) {
      input.files = files;
      showChosen();    } else {
      label.textContent = "只接受一個 PDF 檔。";
    }
  });
  input.addEventListener("change", showChosen);
});

// 亮暗開關：按下換主題並記住；沒有記住的選擇時，現在的樣子跟著系統。
const themeSwitch = document.querySelector(".theme-switch");
if (themeSwitch) {
  const root = document.documentElement;
  const isDark = () => (root.dataset.theme
    ? root.dataset.theme === "dim"
    : window.matchMedia("(prefers-color-scheme: dark)").matches);
  const showState = () => {
    themeSwitch.setAttribute("aria-checked", String(isDark()));
    themeSwitch.setAttribute("aria-label", isDark() ? "切換成亮色" : "切換成暗色");
  };
  themeSwitch.addEventListener("click", () => {
    const next = isDark() ? "silk" : "dim";
    root.dataset.theme = next;
    try {
      localStorage.setItem("theme", next);
    } catch (error) {
      // 存不下來也沒關係，這次瀏覽仍然有效
    }
    showState();
  });
  showState();
}

// 黏住的進度列要貼在頁首下方：頁首窄的時候會變成兩行，所以量高度寫進 CSS 變數。
function measureStickies() {
  const root = document.documentElement.style;
  const header = document.querySelector("body > header");
  const bar = document.querySelector(".edits-bar");
  if (header) root.setProperty("--header-h", header.offsetHeight + "px");
  if (bar) root.setProperty("--bar-h", bar.offsetHeight + "px");
}
measureStickies();
window.addEventListener("resize", measureStickies);

// 從瀏覽器的「上一頁」回來時，把處理中的狀態重置。
window.addEventListener("pageshow", (event) => {
  if (event.persisted) window.location.reload();
});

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

// 從瀏覽器的「上一頁」回來時，把處理中的狀態重置。
window.addEventListener("pageshow", (event) => {
  if (event.persisted) window.location.reload();
});

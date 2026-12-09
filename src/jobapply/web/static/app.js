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

// 從瀏覽器的「上一頁」回來時，把處理中的狀態重置。
window.addEventListener("pageshow", (event) => {
  if (event.persisted) window.location.reload();
});

// 在畫面出現前套用記住的主題，避免先亮後暗地閃一下。沒有記住的選擇就不設，由 CSS 跟著系統。
try {
  const theme = localStorage.getItem("theme");
  if (theme === "silk" || theme === "dim") document.documentElement.dataset.theme = theme;
} catch (error) {
  // 讀不到 localStorage（例如被瀏覽器擋住）就跟著系統
}

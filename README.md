# jobapply

本機求職工具：整理職缺、依職缺客製化履歷、輔助投遞。

## 安裝

需要 [uv](https://docs.astral.sh/uv/) 與 Python 3.13。

```bash
uv sync
uv run playwright install chromium
```

## 啟動

```bash
uv run jobapply serve
```

打開 <http://127.0.0.1:8765>。服務只綁在本機，資料放在 `./data/`（已加入 `.gitignore`）。

選項：

- `--port 8765`：連接埠。
- `--data ./data`：資料夾（資料庫、上傳的 PDF、產生的履歷都在這裡）。
- `--llm auto|api|cli|fake`：模型後端。`auto` 有 `ANTHROPIC_API_KEY` 就用 API，否則用本機的 `claude` 指令；`fake` 是不用模型的示範資料。

## 五個步驟

1. **公版履歷**：上傳現有的履歷 PDF，由模型整理成 Markdown；校對後按「儲存公版履歷」。也可以直接貼 Markdown。
2. **職缺**：從看板清單找（可只看加州、包含美國遠端、需要簽證贊助），或直接貼上一則職缺；在職缺旁按「針對這則改履歷」。
3. **確認修改**：模型提出小幅修改。每一條都過事實守衛，加進履歷沒有的內容的修改不能接受。逐條接受或拒絕，或按「接受所有沒問題的」。
4. **產生 PDF**：只套用你接受的修改，可以在頁面上預覽。
5. **填申請表**：工具開瀏覽器視窗、填好欄位並附上履歷，然後停下來。視窗上會有「解除保護」的提示列；檢查後由你自己解除保護、按網站的送出鍵。工具不會替你送出申請。做完關掉視窗，頁面會顯示結果。

## e2e 測試

`tests/e2e/` 用 headless Chromium 操作真的本機服務（模型與職缺來源是假的，PDF 與填表是真的，填表只對測試自己開的假申請表），隨 `uv run pytest` 一起跑，約十秒。單獨跑：

```bash
uv run pytest tests/e2e --no-cov
```

## 真實流程紀錄

`scripts/real_run.py` 用瀏覽器操作介面走完五步，每步截圖並寫 `transcript.md`（匯入警告、選中的職缺、每條修改與違規、PDF 前 300 字、填了哪些欄位、假申請表的 POST 計數）。

```bash
# 真的：真履歷 PDF、真的看板端點、真的模型（每次模型呼叫可能要 10 到 60 秒）
uv run python scripts/real_run.py --resume 履歷.pdf --out runs/first
# 離線：假模型、假看板、自產履歷，不連網路
uv run python scripts/real_run.py --offline --out /tmp/real-run-demo
```

選項：`--llm auto|api|cli|fake`、`--boards ashby:replit,greenhouse:vercel`（預設取預設清單的前 3 個）、`--keyword engineer`（選職稱含這個詞的第一則）、`--headed`（開有畫面的瀏覽器）。填表的對象只有腳本自己在本機開的假申請表，不會送出，也不會按「解除保護」。離開碼：0 成功、1 某一步失敗（原因與失敗截圖在輸出資料夾）、3 假申請表收到了 POST。

## 檢查

```bash
bash scripts/check.sh
```

依序跑 ruff 檢查、格式檢查、測試與覆蓋率門檻（90%）。離開碼 0 代表通過。

# slack-antigravity-bot

以 **Slack Socket Mode** 橋接 **Antigravity CLI (`agy`)** 的個人雲端助手，專為部署於 **GCP Compute Engine `e2-micro`（Always Free）** 設計，支援在同一個 Slack Thread 與 **Meta Muse** 接力協作。

## 特色

- **零公網埠**：使用 Slack Socket Mode（主動向外連 WebSocket），不需設定網域、SSL 憑證或 Nginx。
- **沿用個人 `agy` 額度**：直接呼叫透過 Remote SSH OAuth 登入的 `agy` CLI（headless `-p` + `--output-format json`）。
- **安全隔離**：
  - `ALLOWED_USER_IDS` 白名單採 Fail-Closed（未設定拒絕啟動），並自動忽略所有 Bot 訊息防止無限互叫。
  - 工作目錄限定在 `~/workspace`，預設開啟 `agy` `auto` 模式與 `--sandbox`。
- **Thread 記憶＋Muse 協作喚醒**：
  - SQLite（`data/state.db`）記住每個 Slack Thread 對應的 `agy` `conversation_id`。
  - 每次被 `@Antigravity` 喚醒時，自動抓取該 Thread 上次之後新增的其他人或 Muse 回覆作為上下文。
  - 可選用 **Muse Mail (`@muse.ai`)** 喚醒橋接（支援 Google Apps Script HTTPS Webhook，避開 GCP `e2-micro` SMTP 限制，也提供 SMTP 備援），在 Slack 直接用 `!muse`、`!discuss [2|3] <題目>` 叫醒 Muse 進行 2～3 回合自動交叉討論與最終總結。
- **長文保護**：超過 3,500 字自動安全分段（不截斷 Markdown 程式碼區塊），超過 12,000 字自動附上 `response.md`。

## 快速開始

完整雲端架設教學請直接閱讀 [**deploy/DEPLOY_GCP.md**](deploy/DEPLOY_GCP.md)。

### 本機開發與測試

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate  |  Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
```

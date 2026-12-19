# GCP `e2-micro` + Slack 部署與操作指南

這份指南帶你從零在 **Google Cloud Compute Engine `e2-micro`（Always Free 永久免費機型）** 上架設 **Antigravity Slack Bot**，並和頻道裡的 **Meta Muse** 在同一個 Thread 協作。

---

## 一、建立 GCP `e2-micro` 免費雲端主機

1. 前往 [Google Cloud Console → Compute Engine → VM instances](https://console.cloud.google.com/compute/instances)。
2. 點擊 **建立執行個體（Create Instance）**，務必符合 Always Free 條件：
   - **地區（Region）**：僅限 **`us-west1`（奧勒岡）**、**`us-central1`（愛荷華）** 或 **`us-east1`（南卡羅來納）**。
   - **機器類型（Machine type）**：`e2-micro`（2 vCPU shared, 1 GB memory）。
   - **開機磁碟（Boot disk）**：**Ubuntu 24.04 LTS**（`x86_64`）、**標準永久磁碟（Standard persistent disk）**、大小 **30 GB**。
   - **防火牆**：不用開任何對外連接埠（因為我們走 Slack Socket Mode，由 VM 主動往外連 WebSocket）。
3. 建立完成後，點右側 **SSH** 按鈕（或用本機 `gcloud compute ssh`）連進 VM。

---

## 二、建立 Slack App 並取得 Token

1. 打開 [Slack API Apps](https://api.slack.com/apps) → **Create New App** → **From a manifest**。
2. 選擇你的 Workspace → 切換到 **YAML** 分頁 → 貼上專案根目錄的 [`slack-app-manifest.yaml`](../slack-app-manifest.yaml) → **Create**。
3. 取得兩個 Token：
   - **App-Level Token（`xapp-...`）**：左側 **Basic Information** → **App-Level Tokens** → **Generate Token and scopes** → 名字取 `socket-mode`、勾選 **`connections:write`** → Generate，複製 `xapp-...`。
   - **Bot User OAuth Token（`xoxb-...`）**：左側 **OAuth & Permissions** → **Install to Workspace** → Allow，複製 `xoxb-...`。
4. 取得你自己的 **Slack User ID**：
   - 在 Slack 點自己頭像 → **個人檔案（Profile）** → 右上 **`...`** → **複製成員 ID（Copy member ID）**（格式如 `U0123456789`）。
5. 把機器人邀進頻道：在 Slack 頻道輸入 `/invite @Antigravity`（若要在同頻道跟 Muse 協作，確認 Muse 的 Slack Connector 也能讀到這個頻道）。

---

## 三、把專案傳到 GCP VM

任選一種方式：

### 方式 A：透過 Private GitHub Repo（推薦，日後更新最快）
1. 在 GitHub 建立一個 **Private** Repo（例如 `slack-antigravity-bot`）。
2. 在本機專案資料夾推送上去（`.gitignore` 已排除 `.env`、`.venv` 與資料庫）：
   ```bash
   git add .
   git commit -m "Initial slack-antigravity-bot"
   git remote add origin https://github.com/<你的帳號>/slack-antigravity-bot.git
   git push -u origin main
   ```
3. 在 GCP VM 裡 clone 到家目錄：
   ```bash
   cd ~
   git clone https://github.com/<你的帳號>/slack-antigravity-bot.git
   cd ~/slack-antigravity-bot
   ```

### 方式 B：不用 GitHub，直接從本機上傳（`gcloud compute scp`）
在自己電腦（排除 `.venv` 後）直接傳到 VM：
```powershell
gcloud compute scp --recurse C:\Users\louis\.gemini\antigravity\scratch\slack-antigravity-bot <你的VM名稱>:~/slack-antigravity-bot --zone=<你的Zone>
```

---

## 四、在 GCP VM 執行安裝腳本與 OAuth 登入

1. 執行一鍵安裝腳本（會自動建 2 GB Swap、裝 `agy` CLI、建 `~/workspace` 並設為信任工作區、建立 `.venv` 與 `systemd --user` 服務）：
   ```bash
   cd ~/slack-antigravity-bot
   bash deploy/setup_gcp_vm.sh
   ```
2. 讓目前 shell 抓到剛裝好的 `agy`：
   ```bash
   source ~/.bashrc
   ```
3. **完成 `agy` Remote SSH OAuth 登入**：
   ```bash
   agy
   ```
   - 選擇 **Google OAuth**（個人 Google 帳號）。
   - `agy` 偵測到 SSH 環境後會印出一段登入網址 → 複製到你本機電腦的瀏覽器打開登入 → 把瀏覽器顯示的授權碼貼回 SSH 終端機。
   - 登入成功後輸入 `/exit` 離開 TUI。
4. **驗證 headless 模式可正常運作**：
   ```bash
   agy -p "Reply with OK" --output-format json --sandbox
   ```
   確認輸出 JSON 內含 `"status":"SUCCESS"`。

---

## 五、設定 `.env` 並啟動 24/7 常駐服務

1. 複製並編輯 `.env`：
   ```bash
   cd ~/slack-antigravity-bot
   cp .env.example .env
   nano .env
   ```
   至少填入這三個必填欄位：
   ```dotenv
   SLACK_BOT_TOKEN=xoxb-你的Token
   SLACK_APP_TOKEN=xapp-你的Token
   ALLOWED_USER_IDS=U你的SlackUserID
   ```
   *(安全保護：若 `ALLOWED_USER_IDS` 留空，Bot 會拒絕啟動。)*

2. 啟動背景常駐服務：
   ```bash
   systemctl --user enable --now slack-agy-bot
   ```

3. 檢查服務狀態與即時日誌：
   ```bash
   systemctl --user status slack-agy-bot
   journalctl --user -u slack-agy-bot -f
   ```
   看到 `Connected to Slack as user_id=...` 即代表已成功上線！

---

## 六、在 Slack 指揮 `@Antigravity`（與 Muse 協作）

- **頻道呼叫**：`@Antigravity 幫我在 workspace 建一個 FastAPI 範例`
- **私訊（DM）**：直接到 Slack 左側 Apps 找 **Antigravity** 傳訊息，不需打 `@Antigravity`。
- **同 Thread 接力 Muse**：
  1. 先讓 **Muse** 在同一個 Thread 回覆規劃或摘要。
  2. 接著在同一個 Thread 輸入 `@Antigravity 根據上面 Muse 的方案實作測試`。
  3. Bot 會自動擷取上次之後的新訊息（含 `[Muse]` 回覆）並透過 `--conversation` 接續原對話。
- **內建快捷指令**：
  - `@Antigravity !help`：列出所有 Antigravity 與 Muse 協作指令。
  - `@Antigravity !status`：查看目前 `agy` 版本、工作目錄、`sandbox` 狀態、額度、本 Thread 的 `conversation_id` 與 Muse 喚醒狀態。
  - `@Antigravity !reset`（或 `!new`）：清除這個 Thread 的記憶，下次提問重開新對話。
  - `@Antigravity !muse <指令或問題>`：透過 Muse Mail 喚醒 Muse 到這個 Thread 回覆（例如 `!muse !status`、`!muse !critique`）。
  - `@Antigravity !discuss [2|3] <題目>`：Antigravity × Muse 自動來回交叉討論（預設 2 回合，最多 3 回合，含最終結案總結；過程中可點按鈕或打 `!stop` 中止）。

### 選配：設定 Google Apps Script 喚醒 Meta Muse（2 分鐘）
GCP `e2-micro` 預設會擋對外 SMTP（25 / 465 / 587），因此推薦用專案內建的 [`deploy/muse_mail_bridge.gs`](./muse_mail_bridge.gs) 透過 HTTPS（443）請你已驗證的 Gmail 寄信到 `@muse.ai`（內建 `@muse.ai` 收件人限制與 `MUSE_WEBHOOK_SECRET` 驗證，防止被當成開放中繼）：
1. 前往 [script.google.com](https://script.google.com) 建立新專案，貼上 `deploy/muse_mail_bridge.gs` 內容。
2. 左側 **專案設定 → 指令碼屬性** 新增 `MUSE_WEBHOOK_SECRET`（填入一段隨機密鑰）。
3. 右上 **部署 → 新增部署作業 → 網頁應用程式**：
   - 執行身分：**我**
   - 誰可以存取：**所有人**
4. 複製部署後的 Web App URL（結尾為 `/exec`），填入 `.env` 後重啟服務：
   ```dotenv
   MUSE_EMAIL_TO=你的@muse.ai
   MUSE_WEBHOOK_URL=https://script.google.com/macros/s/你的部署ID/exec
   MUSE_WEBHOOK_SECRET=同一組隨機密鑰
   # 選填：若未開放 channels:read scope，可設定預設頻道名稱方便寫入信件標題
   MUSE_DEFAULT_CHANNEL_NAME=你的頻道名稱
   ```
   ```bash
   systemctl --user restart slack-agy-bot
   ```
   之後在 Slack 輸入 `@Antigravity !status` 看到「Muse 喚醒：已啟用（`webhook` → ...）」即完成。

---

## 七、日後更新與故障排查

### 更新程式碼（使用 GitHub 時）
```bash
cd ~/slack-antigravity-bot
git pull
.venv/bin/pip install -e .
systemctl --user restart slack-agy-bot
```

### 排查 Keyring / `authentication required` 錯誤
若在日誌看到 `secret keyring is locked` 或 `authentication required`：
1. 確認已完成 `sudo loginctl enable-linger "$USER"`。
2. 檢查 D-Bus user session 是否正常：`systemctl --user status dbus`（若沒有，先 `sudo apt-get install -y dbus-user-session gnome-keyring` 後重新連線 SSH 再跑一次 `agy` 登入）。
3. 若仍遇到無介面環境 keyring 限制，可改在 `.env` 與 `~/.gemini/antigravity-cli/settings.json` 切換為 `GEMINI_API_KEY`（詳見官方文件 [Authenticate](https://antigravity.google/docs/install)）。

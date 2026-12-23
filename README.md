# DNS Monitor & Family Protector 🛡️

這是一套專為 macOS 環境（iMac / MacBook Intel 與 Apple Silicon）設計的家庭 DNS 監控與使用時間控管系統。整合 **CoreDNS** 進行請求解析與萬用字元 `NXDOMAIN` 封鎖、**Python** 背景監測與統計分析、**SQLite WAL 域名時間配額引擎**、**Telegram Bot 互動加時**，並可與 [about-me](https://github.com/liuchangli0107-dev/about-me) Web 控管面板與 Google Cloud Run 雲端後端無縫整合。

## 📖 目錄
- [核心功能概覽](#🌟-核心功能概覽)
- [系統架構詳解](#🛡️-系統架構詳解)
- [域名使用時間控管與封鎖機制](#⏱️-域名使用時間控管與封鎖機制)
- [安裝與初始化](#🛠️-安裝與初始化)
- [服務管理 (Launchd)](#⚙️-服務管理-launchd)
- [常用指令速查](#⚡-常用指令速查)
- [日誌維護](#🧹-日誌維護)
- [雲端與 Web 面板整合](#☁️-雲端與-web-面板整合)
- [功能更新紀錄](#📈-功能更新紀錄)

---

### 🌟 核心功能概覽

* **智能 DNS 過濾與萬用字元封鎖**：透過 CoreDNS 結合靜態黑名單與動態時間配額，支援 `template ANY ANY <domain> { rcode NXDOMAIN }` 攔截所有子網域與 `A` / `AAAA` / `HTTPS` 查詢。
* **域名使用時間控管（SQLite WAL）**：依查詢間隔估算每日連續使用分鐘數，區分平日／假日額度，支援全域總開關、單一群組開關、`自動計時 / 立即封鎖 / 今日放行` 三種模式。
* **Telegram Bot 互動加時與報表**：超時自動推播通知，可直接於手機點擊 `+10 / +30 / +60 分鐘` 或 `維持封鎖`，同時提供 Top 20 網域圓餅圖／長條圖與課表時段報表。
* **Web 視覺化控管整合**：與 [about-me](https://github.com/liuchangli0107-dev/about-me) 本機端「⏱️ 時間控管」頁籤共享同一份 `dns_monitor.db`（WAL 模式），零同步延遲。
* **雲端數據加密同步**：以 RSA-2048 加密 10 分鐘統計數據並同步至 Cloud Run 後端 API，支援跨設備檢視與歷史明細匯出。
* **自動化排程與自我修復**：`scheduler.py` 支援斷點續傳補發缺失報表，並自動清理過期圖表檔案。

---

### 🛡️ 系統架構詳解

* **DNS 核心服務（CoreDNS / `Corefile`）**：
  * 作為本機 DNS 伺服器（`127.0.0.1:53`），將所有查詢寫入 `dns_query.log`。
  * 透過 `import active_block.conf` 載入動態萬用字元 `NXDOMAIN` 封鎖規則，並以單一 `hosts active_block.hosts { reload 5s; fallthrough }` 合併載入 `my_blacklist.txt` 與動態封鎖清單（每 5～10 秒自動熱重載）。
* **日誌監測與資料攝入（`watcher.py`）**：
  * 持續監聽 `dns_query.log`，解析客戶端 IP 與網域並寫入 `dns_monitor.db` 的 `dns_logs` 表，同時自動維護 `devices` 設備表。
* **域名時間控管引擎（`quota_enforcer.py`）**：
  * 每分鐘執行一次（由 `launchd` `com.charlie.dns-quota-enforcer` 或 `crontab` 觸發，亦可由 Web 面板即時觸發）。
  * 讀取 `dns_monitor.db` 內的 `quota_settings`、`quota_groups`、`quota_extensions`、`quota_notifications`，計算今日各群組已用時間，並以原子寫入（atomic replace）更新 `active_block.hosts`（IPv4 `0.0.0.0` + IPv6 `::`）與 `active_block.conf`（`NXDOMAIN`）。
* **數據分析與報表（`analyzer.py` / `bar_chart.py` / `pie_chart.py`）**：
  * 依 `config.py` 的 `WHITELIST_PATTERNS` 過濾背景雜訊、`DOMAIN_GROUPS` 進行網域歸類，產出 Top 20 文字與圖表報表並推送至 Telegram。
* **自動排程與雲端同步（`scheduler.py` / `sync_agent.py`）**：
  * 依每日與課表時段自動觸發分析，具備 20 分鐘超時補發與重複發報攔截；`sync_agent.py` 將 `dns_10m_stats` 以 RSA 加密上傳至雲端後端。
* **Telegram Bot（`bot_handler.py`）**：
  * 支援 `/report`、`/search`、`/gemini`、`/help` 指令，並處理配額超時訊息的互動按鈕（`extend:<group>:<mins>` / `deny:<group>:0`），即時寫入 `quota_extensions`。
* **網域稽核工具（`list_domains.py`）**：
  * 篩選白名單與既有分類以外的未歸類網域，支援天數與日期過濾，方便持續迭代分類規則。
* **資料庫初始化（`init_db.py`）**：
  * 冪等建立並升級 `dns_monitor.db` 所有資料表（含 SQLite `WAL` 模式）：`devices`、`dns_logs`、`schedule_status`、`dns_10m_stats`、`system_status`、`quota_settings`、`quota_groups`、`quota_extensions`、`quota_notifications`。

---

### ⏱️ 域名使用時間控管與封鎖機制

#### 1. 核心資料表（存於 `dns_monitor.db`）
| 資料表 | 用途 |
| :--- | :--- |
| `quota_settings` | 全域開關（`global_enabled`）、預設連續判定間隔（`default_gap_threshold`）、Telegram 通知開關（`telegram_notify_enabled`） |
| `quota_groups` | 群組名稱、啟用開關（`enabled`）、平日／假日上限（分鐘）、連續間隔、網域清單 JSON、`force_mode`（`auto` / `force_block` / `force_allow`） |
| `quota_extensions` | 當日臨時延長／扣減分鐘數（Web 面板與 Telegram 按鈕共用） |
| `quota_notifications` | 當日已推播超時通知的上限去重紀錄 |

*(首次啟動時若 `quota_groups` 為空，會自動從 `quota_config.json` 匯入既有規則。)*

#### 2. `Corefile` 封鎖掛載設定
`Corefile` 為各機本機設定（不納入 Git），請確認包含以下區塊（使用相對路徑可跨 MacBook 通用）：
```corefile
    # 動態時間控管萬用字元 NXDOMAIN 規則（由 quota_enforcer.py 自動產生）
    import active_block.conf

    # 合併靜態黑名單（my_blacklist.txt）與動態時間控管（每 5 秒熱重載）
    hosts active_block.hosts {
        reload 5s
        fallthrough
    }
```

#### 3. 確保瀏覽器不繞過攔截（重要）
1. **macOS 網路 DNS 僅保留 `127.0.0.1`**：請移除 Wi-Fi／Ethernet 網路設定中的第二組 `8.8.8.8`（CoreDNS 內部已轉發 `8.8.8.8` / `8.8.4.4`），否則 macOS 在收到 `NXDOMAIN` 時會自動改問 `8.8.8.8` 導致繞過。
   ```bash
   sudo networksetup -setdnsservers Wi-Fi 127.0.0.1
   sudo dscacheutil -flushcache && sudo killall -HUP mDNSResponder
   ```
2. **關閉 Chrome 安全 DNS（DoH）**：前往 `chrome://settings/security` 關閉「使用安全 DNS」，並完全退出（`Cmd + Q`）重開 Chrome 以釋放既有 QUIC 連線。

---

### 🛠️ 安裝與初始化

#### 1. macOS CoreDNS 簽章修正
```bash
sudo codesign --force --deep --sign - /usr/local/bin/coredns
```

#### 2. Python 環境與資料庫初始化
```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/python init_db.py
```
*註：請於 `dns_monitor.db` 的 `devices` 資料表（或 `config.json`）設定本機裝置名稱與 Telegram `token` / `chat_id`（`quota_enforcer.py` 會透過 `get_device_config()` 自動讀取，不需硬編碼）。*

#### 3. 跨 Mac 一鍵同步（推薦）
若已一併安裝 [about-me](https://github.com/liuchangli0107-dev/about-me)，可直接執行該專案提供的跨機同步腳本，一次完成 `git pull`、資料庫初始化、常用網站預設群組種入、`Corefile` 檢查與 `launchd` 常駐註冊：
```bash
bash ~/about-me/scripts/sync-mac-node.sh --fix-dns
```

---

### ⚙️ 服務管理 (Launchd)

系統採用 macOS `launchd` 確保開機自啟與異常自動重啟：

* **系統級 LaunchDaemons**（`/Library/LaunchDaemons/`）：
  * `com.charlie.coredns.plist`：CoreDNS 解析與封鎖服務（`:53`）
  * `com.charlie.dns-watcher.plist`：`watcher.py` 日誌即時監測
  * `com.charlie.dns-scheduler.plist`：`scheduler.py` 課表與每日自動分析
  * `com.charlie.dns-bot.plist`：`bot_handler.py` Telegram 互動指令與加時按鈕
* **使用者級 LaunchAgent**（`~/Library/LaunchAgents/`，由 `~/about-me/scripts/setup-local-daemons.sh` 自動維護）：
  * `com.charlie.dns-quota-enforcer.plist`：每 60 秒執行一次 `quota_enforcer.py`

---

### ⚡ 常用指令速查

| 功能 | 指令 |
| :--- | :--- |
| **手動重算配額與更新封鎖檔** | `./venv/bin/python -W ignore quota_enforcer.py` |
| **手動分析當日數據** | `./venv/bin/python analyzer.py "YYYY-MM-DD" --type both` |
| **篩選未分類網域** | `./venv/bin/python list_domains.py -d 7` |
| **測試本機 CoreDNS 解析** | `dig @127.0.0.1 google.com +short` |
| **清空所有日誌（免重啟）** | `truncate -s 0 ~/dns-monitor/*.log` |
| **查看 CoreDNS 狀態** | `sudo launchctl list \| grep coredns` |

---

### 🧹 日誌維護

使用 `truncate` 可以在**不停止服務**的情況下將日誌安全歸零：
```bash
truncate -s 0 ~/dns-monitor/*.log
```

---

### ☁️ 雲端與 Web 面板整合

本專案作為各台 Mac 的採集與執行端，與 [liuchangli0107-dev/about-me](https://github.com/liuchangli0107-dev/about-me) 深度整合：

* **雲端同步（遠端檢視）**：`sync_agent.py` 將聚合統計資料以 **RSA-2048** 加密上傳至 Google Cloud Run（`asia-east1`，GCS Fuse 持久化 SQLite），透過 Sanctum 會員登入於 Web 面板檢視各設備狀態、歷史明細與匯出 CSV。
* **本機整合（即時控管）**：在同台 Mac 開啟 `about-me`（`http://127.0.0.1:5173`）時，「DNS 狀態」與「⏱️ 時間控管」頁籤會直接讀取／管理本機 `~/dns-monitor/dns_monitor.db`（SQLite WAL），與每分鐘排程及 Telegram Bot 即時同步。

---

### 📈 功能更新紀錄

* **2026-12-20**：新增 SQLite WAL 域名時間控管引擎（`quota_enforcer.py`）、`quota_settings` / `quota_groups` / `quota_extensions` 資料表、Telegram 互動加時（`bot_handler.py`）、萬用字元 `NXDOMAIN`（`active_block.conf`）＋ IPv4/IPv6（`active_block.hosts`）封鎖，並整合 `about-me` 本機視覺化控管介面。
* **2026-06-07**：新增網域管理稽核工具 `list_domains.py` 與過期報表圖表自動清理。
* **2026-05-01**：報表視覺化與過濾強化、Telegram Bot 分頁搜尋、系統自動更新。
* **2026-04-30**：支援從 Google Drive 同步 `config.json`。
* **2026-04-28**：新增 Webhook 數據攝入接口與課表自動監控功能。

---

**Maintainer**: Charlie Liu  
**Last Updated**: 2026-12-23

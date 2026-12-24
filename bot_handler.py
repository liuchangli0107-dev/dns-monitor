import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import requests
from google import genai

from analyzer import search_domain_stats
from analyzer import send_telegram as send_tg_message
from config import get_bot_config
from init_db import ensure_schema

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)
DB_PATH = os.path.join(BASE_DIR, "dns_monitor.db")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")


def log_print(message, **kwargs):
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    kwargs['flush'] = True
    print(f"[{now}] {message}", **kwargs)


# 執行系統指令並回傳結果 (例如: git version, ls, ps, df)
def run_command(command: str) -> str:
    try:
        # 設定超時防止指令卡死
        result = subprocess.check_output(command, shell=True, stderr=subprocess.STDOUT, timeout=20)
        return result.decode('utf-8')
    except subprocess.CalledProcessError as e:
        return f"指令回傳錯誤代碼: {e.returncode}\n輸出: {e.output.decode('utf-8')}"
    except Exception as e:
        return f"執行異常: {str(e)}"


# 讀取或寫入專案目錄下的特定檔案 (例如: watcher.py, config.json)
def read_local_file(path: str) -> str:
    full_path = os.path.join(BASE_DIR, path)
    try:
        with open(full_path, 'r', encoding='utf-8') as f:
            return f.read()
    except Exception as e:
        return f"讀取失敗: {str(e)}"


# 寫入或修改專案目錄下的特定檔案內容 (例如: watcher.py, config.json)
def write_local_file(path: str, content: str) -> str:
    full_path = os.path.join(BASE_DIR, path)
    try:
        with tempfile.NamedTemporaryFile('w', dir=os.path.dirname(full_path), delete=False, encoding='utf-8') as tf:
            tf.write(content)
            temp_name = tf.name
        os.replace(temp_name, full_path)
        os.chmod(full_path, 0o644)
        return f"✅ 檔案 {path} 已更新成功。"
    except Exception as e:
        return f"寫入失敗: {str(e)}"


def cmd_gemini(token, chat_id, user_states):
    user_states[chat_id] = {"type": "gemini"}
    api_key, model_id = get_model_config()
    model_id = model_id.replace("-", " ").title() if model_id else "Gemini 模型"
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "🚫 取消操作", "callback_data": "cancel"},
            ],
        ]
    }
    guide_msg = (
        f"🤖 *{model_id}*\n\n"
        "現在可以幫您修改程式碼或分析日誌。\n"
        "您可以直接下達自然語言指令，例如：\n"
        "「`列出專案目錄下所有的 Python 檔案`」\n"
        "「`幫我讀取 watcher.log 最後20筆日誌`」\n\n"
        "建議在指令中加入：「`請精簡分析，直接列出重點。`」"
    )
    send_tg_message(token, chat_id, guide_msg, reply_markup)
    return user_states


def cmd_help(token, chat_id, user_states):
    help_msg = (
        "🤖 *DNS 助理*\n"
        "📊 `/report` - 生成報表\n"
        "🔍 `/search` - 搜尋網域\n"
        "⏱️ `/quota` - 時間控管 / 今日放行\n"
        "🤖 `/gemini` - Gemini\n"
        "🚫 `/cancel` - 取消操作"
    )
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "📊 生成報表", "callback_data": "report"},
                {"text": "🔍 搜尋網域", "callback_data": "search"},
            ],
            [
                {"text": "⏱️ 時間控管", "callback_data": "quota"},
                {"text": "🤖 Gemini", "callback_data": "gemini"},
            ],
            [
                {"text": "🚫 取消操作", "callback_data": "cancel"},
            ],
        ]
    }
    send_tg_message(token, chat_id, help_msg, reply_markup)
    return user_states


def apply_quota_action(db_path, action, group_name, mins=0, today_str=None):
    """套用 Telegram 配額操作（extend / allow_today / reset_auto / deny）。"""
    today_str = today_str or datetime.now().strftime("%Y-%m-%d")
    ensure_schema(db_path)

    if action == "extend" and mins > 0:
        conn = sqlite3.connect(db_path, timeout=20)
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO quota_extensions (date_str, group_name, extra_minutes) VALUES (?, ?, ?)",
            (today_str, group_name, mins),
        )
        cur.execute(
            "INSERT INTO quota_pending_actions (action, group_name, minutes, date_str) VALUES (?, ?, ?, ?)",
            ("extend", group_name, mins, today_str),
        )
        conn.commit()
        conn.close()
        return (
            f"✅ *已核准延長*\n\n"
            f"• 服務群組：`{group_name}`\n"
            f"• 延長時間：`+{mins}` 分鐘\n"
            f"• 狀態：已觸發同步，預計數秒內恢復連線。",
            f"已為 {group_name} 增加 {mins} 分鐘",
            True,
        )

    if action == "allow_today":
        conn = sqlite3.connect(db_path, timeout=20)
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE quota_groups
            SET force_mode = 'force_allow',
                force_mode_date = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE group_name = ?
            """,
            (today_str, group_name),
        )
        updated = cur.rowcount
        if updated > 0:
            cur.execute(
                "INSERT INTO quota_pending_actions (action, group_name, minutes, date_str) VALUES (?, ?, ?, ?)",
                ("allow_today", group_name, 0, today_str),
            )
        conn.commit()
        conn.close()
        if updated == 0:
            return (
                f"⚠️ 找不到服務群組 `{group_name}`，未變更任何規則。",
                f"找不到群組 {group_name}",
                False,
            )
        return (
            f"🔓 *已核准今日放行*\n\n"
            f"• 服務群組：`{group_name}`\n"
            f"• 生效日期：`{today_str}`（隔日自動恢復計時）\n"
            f"• 狀態：已觸發同步，預計數秒內恢復連線。",
            f"{group_name} 今日放行已生效",
            True,
        )

    if action == "reset_auto":
        conn = sqlite3.connect(db_path, timeout=20)
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE quota_groups
            SET force_mode = 'auto',
                force_mode_date = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE group_name = ?
            """,
            (group_name,),
        )
        updated = cur.rowcount
        if updated > 0:
            cur.execute(
                "INSERT INTO quota_pending_actions (action, group_name, minutes, date_str) VALUES (?, ?, ?, ?)",
                ("reset_auto", group_name, 0, today_str),
            )
        conn.commit()
        conn.close()
        if updated == 0:
            return (
                f"⚠️ 找不到服務群組 `{group_name}`，未變更任何規則。",
                f"找不到群組 {group_name}",
                False,
            )
        return (
            f"⏱️ *已恢復自動計時*\n\n"
            f"• 服務群組：`{group_name}`\n"
            f"• 狀態：已恢復為自動計時控管並觸發同步。",
            f"{group_name} 已恢復自動計時",
            True,
        )

    return (
        f"🔒 *已維持封鎖*\n\n"
        f"• 服務群組：`{group_name}` 今日額度已結束。",
        "已維持封鎖狀態",
        False,
    )


def trigger_quota_enforcer_async():
    """在背景立即執行 quota_enforcer.py，讓放行／延長數秒內生效。"""
    try:
        subprocess.Popen(
            [sys.executable, os.path.join(BASE_DIR, "quota_enforcer.py")],
            cwd=BASE_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        log_print(f"trigger_quota_enforcer_async ❌ 啟動失敗: {e}")


def cmd_quota(token, chat_id, user_states):
    today_str = datetime.now().strftime("%Y-%m-%d")
    ensure_schema(DB_PATH)
    conn = sqlite3.connect(DB_PATH, timeout=20)
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE quota_groups
        SET force_mode = 'auto',
            force_mode_date = NULL,
            updated_at = CURRENT_TIMESTAMP
        WHERE force_mode = 'force_allow'
          AND (force_mode_date IS NULL OR force_mode_date != ?)
        """,
        (today_str,),
    )
    if cur.rowcount > 0:
        conn.commit()

    cur.execute(
        """
        SELECT group_name, enabled, force_mode, force_mode_date
        FROM quota_groups
        ORDER BY sort_order ASC, id ASC
        """
    )
    rows = cur.fetchall()
    conn.close()

    if not rows:
        send_tg_message(token, chat_id, "⏱️ 目前尚未設定任何時間控管群組。")
        return user_states

    lines = [f"⏱️ *域名時間控管（{today_str}）*\n"]
    buttons = []
    for group_name, enabled, force_mode, force_mode_date in rows:
        if not enabled:
            status_label = "⚪ 已停用"
            lines.append(f"• `{group_name}`：{status_label}")
            continue

        if force_mode == "force_allow" and force_mode_date == today_str:
            status_label = "🔓 今日放行"
            buttons.append([
                {"text": f"⏱️ {group_name} 恢復自動計時", "callback_data": f"reset_auto:{group_name}:0"},
            ])
        elif force_mode == "force_block":
            status_label = "🔒 強制封鎖"
            buttons.append([
                {"text": f"🔓 {group_name} 今日放行", "callback_data": f"allow_today:{group_name}:0"},
            ])
        else:
            status_label = "🟢 自動計時"
            buttons.append([
                {"text": f"🔓 {group_name} 今日放行", "callback_data": f"allow_today:{group_name}:0"},
            ])
        lines.append(f"• `{group_name}`：{status_label}")

    buttons.append([{"text": "🤖 操作說明", "callback_data": "help"}])
    send_tg_message(
        token,
        chat_id,
        "\n".join(lines),
        {"inline_keyboard": buttons},
    )
    return user_states


def cmd_report(token, chat_id, user_states):
    today_str = datetime.now().strftime("%Y-%m-%d")
    hour_str = datetime.now().strftime("%H")
    user_states[chat_id] = {"type": "report"}
    guide_msg = (
        "📅 *報表模式*\n\n"
        "請輸入要查詢的日期或時段：\n"
        f"• `{today_str} {hour_str}` (特定時報表)\n"
        f"• `{today_str}` (當日全天報表)\n\n"
        "💡 *提示*：直接輸入內容即可開始查詢。"
    )
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "🤖 操作說明", "callback_data": "help"},
                {"text": "🚫 取消操作", "callback_data": "cancel"},
            ],
        ]
    }
    send_tg_message(token, chat_id, guide_msg, reply_markup)
    return user_states


def cmd_search(token, chat_id, user_states):
    user_states[chat_id] = {"type": "search"}
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "🤖 操作說明", "callback_data": "help"},
                {"text": "🚫 取消操作", "callback_data": "cancel"},
            ],
        ]
    }
    send_tg_message(
        token, chat_id, "🔍 *搜尋模式*\n請輸入關鍵字 (例如 `google`)：", reply_markup
    )
    return user_states


def cmd_cancel(token, chat_id, user_states):
    user_states[chat_id] = {"type": "cancel"}
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "🤖 操作說明", "callback_data": "help"}
            ],
        ]
    }
    send_tg_message(token, chat_id, "✅ 已取消目前操作。", reply_markup)
    return user_states


def load_system_rules():
    # 使用 pathlib 確保路徑處理正確
    base_path = Path(BASE_DIR)
    host_env_path = base_path / "HOST_ENV.md"
    project_env_path = base_path / "ENV.md"
    rules = []

    # 載入操作規範
    if host_env_path.exists():
        rules.append(f"### 操作規範 (HOST_ENV.md):\n{host_env_path.read_text(encoding='utf-8')}")

    # 載入專案地圖
    if project_env_path.exists():
        rules.append(f"### 專案結構地圖 (ENV.md):\n{project_env_path.read_text(encoding='utf-8')}")

    if not rules:
        return "你是一個專業的系統助理。"

    return "\n\n".join(rules)


def get_model_config():
    try:
        with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
            config = json.load(f)
            api_key = config.get("api_key")
            model_id = config.get("model", "gemini-3.1-flash-lite-preview")
            return api_key, model_id
    except Exception as e:
        log_print(f"get_model_config ❌ 讀取配置失敗: {e}")
        return None, "gemini-3.1-flash-lite-preview"


def handle_command(token, chat_id, text, user_states):
    chat_id = str(chat_id)
    _, authorized_chats = get_bot_config()
    if chat_id not in authorized_chats:
        return user_states

    cmd = text.split("@")[0].lower()
    if cmd in ["/gemini", "gemini"]:
        return cmd_gemini(token, chat_id, user_states)
    if cmd in ["/help", "/start", "hi", "你好"]:
        return cmd_help(token, chat_id, user_states)
    if cmd in ["/cancel", "取消"]:
        return cmd_cancel(token, chat_id, user_states)
    if cmd in ["/report", "報表"]:
        return cmd_report(token, chat_id, user_states)
    if cmd in ["/search", "搜尋"]:
        return cmd_search(token, chat_id, user_states)
    if cmd in ["/quota", "時間控管", "放行"]:
        return cmd_quota(token, chat_id, user_states)

    state = user_states.get(chat_id)
    if state:
        input_text = text.strip()

        # --- Gemini 邏輯區塊 ---
        if state["type"] == "gemini":
            send_tg_message(token, chat_id, "⌛ Gemini 代理人正在執行任務...")

            try:
                # --- 第一階段：初始化 ---
                api_key, model_id = get_model_config()
                if not api_key:
                    send_tg_message(token, chat_id, "❌ API 密鑰未設定。")
                    return user_states

                client = genai.Client(api_key=api_key)
                chat = client.chats.create(
                    model=model_id,
                    config={
                        'tools': [run_command, read_local_file, write_local_file],
                        'system_instruction': f"請嚴格遵守以下操作規範：\n{load_system_rules()}"
                    }
                )

                # --- 第二階段：傳送指令 ---
                start_time = time.time()
                response = chat.send_message(input_text)
                end_time = time.time()
                duration = end_time - start_time

                # 安全解析回覆內容
                texts = [part.text for part in response.candidates[0].content.parts if hasattr(part, 'text') and part.text]
                reply_text = "".join(texts) if texts else "AI 已完成操作，但未提供文字說明。"
                reply_markup = {
                    "inline_keyboard": [
                        [
                            {"text": "🚫 取消操作", "callback_data": "cancel"},
                        ],
                    ]
                }
                send_tg_message(token, chat_id, f"🤖 *{model_id}代理人回報：*\n\n{reply_text}\n\n⏱️ *回應時間: {duration:.2f}秒*", reply_markup)

            except Exception as e:
                # 統一捕捉所有階段的錯誤並回報給 Telegram
                error_detail = f"❌ 執行失敗: {str(e)}"
                user_states[chat_id] = {"type": ""}
                log_print(f"handle_command DEBUG: {error_detail}")  # 終端機也要留紀錄
                send_tg_message(token, chat_id, error_detail)
        # --- Gemini 區塊結束 ---

        elif state["type"] == "report":
            send_tg_message(token, chat_id, f"⌛ 正在生成 `{input_text}` 報表...")
            subprocess.run([sys.executable, "analyzer.py", input_text, "--type", "both"])
            user_states[chat_id] = {"type": ""}

        elif state["type"] == "search":
            result, reply_markup = search_domain_stats(input_text)
            if result:
                send_tg_message(token, chat_id, result, reply_markup)
            else:
                send_tg_message(token, chat_id, f"❌ 找不到 `{input_text}`，請重試或輸入 `/cancel`：")

    return user_states


def handle_callback(token, chat_id, callback_query, user_states):
    data = callback_query["data"]
    callback_id = callback_query["id"]
    chat_id = str(chat_id)
    toast_text = None

    if data == "gemini":
        user_states = cmd_gemini(token, chat_id, user_states)
    if data == "search":
        user_states = cmd_search(token, chat_id, user_states)
    if data.startswith("search_p_"):
        _, _, page_str, keyword = data.split("_", 3)
        page = int(page_str)
        result, reply_markup = search_domain_stats(keyword, page)
        if result:
            url = f"https://api.telegram.org/bot{token}/editMessageText"
            payload = {
                "chat_id": chat_id,
                "message_id": callback_query["message"]["message_id"],
                "text": result,
                "parse_mode": "Markdown",
                "reply_markup": json.dumps(reply_markup)
            }
            requests.post(url, data=payload, timeout=10)
        else:
            # 如果真的沒資料了，彈出一個小通知 (Toast) 提醒即可，不用發新訊息
            requests.post(
                f"https://api.telegram.org/bot{token}/answerCallbackQuery",
                data={"callback_query_id": callback_query["id"], "text": "❌ 沒有更多結果了", "show_alert": False},
                timeout=10
            )

    if data.startswith("report_p_"):
        _, _, page_str, target_date, period = data.split("_", 4)
        period_val = period if period != "none" else None
        # 改為呼叫編輯模式 (is_edit=True, message_id=...)
        subprocess.run([
            sys.executable, "analyzer.py", target_date,
            "--page", page_str,
            "--period", period_val or "",
            "--is_edit", str(callback_query["message"]["message_id"])
        ])
    if data == "help":
        user_states = cmd_help(token, chat_id, user_states)
    if data == "report":
        user_states = cmd_report(token, chat_id, user_states)
    if data == "quota":
        user_states = cmd_quota(token, chat_id, user_states)
    if data == "cancel":
        user_states = cmd_cancel(token, chat_id, user_states)

    # --- 配額延長／今日放行／恢復自動計時／維持封鎖按鈕處理 ---
    if data.startswith(("extend:", "allow_today:", "reset_auto:", "deny:")):
        _, authorized_chats = get_bot_config()
        if chat_id in authorized_chats:
            parts = data.split(":")
            if len(parts) == 3:
                action, group_name, mins_str = parts
                try:
                    mins = int(mins_str)
                except ValueError:
                    mins = 0
                today_str = datetime.now().strftime("%Y-%m-%d")

                reply_text, toast_text, should_sync = apply_quota_action(
                    DB_PATH, action, group_name, mins, today_str
                )
                log_print(f"handle_callback 配額操作 {action} {group_name} ({mins})")
                if should_sync:
                    trigger_quota_enforcer_async()

                # 更新原訊息並移除按鈕，避免重複點擊
                try:
                    requests.post(
                        f"https://api.telegram.org/bot{token}/editMessageText",
                        json={
                            "chat_id": chat_id,
                            "message_id": callback_query["message"]["message_id"],
                            "text": reply_text,
                            "parse_mode": "Markdown",
                        },
                        timeout=10,
                    )
                except Exception as e:
                    log_print(f"handle_callback ❌ 更新配額訊息失敗: {e}")

    # ⚠️ 必須回傳 answer，手機端按鈕才不會一直轉圈圈
    answer_payload = {"callback_query_id": callback_id}
    if toast_text:
        answer_payload["text"] = toast_text
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/answerCallbackQuery",
            data=answer_payload,
            timeout=5,
        )
    except Exception as e:
        log_print(f"handle_callback ❌ 回應按鈕事件失敗: {e}")
        pass
    return user_states


def start_polling():
    token, _ = get_bot_config()
    if not token:
        log_print(f"start_polling 🚨 找不到 Token，程式結束。")
        sys.exit(1)
    log_print(f"start_polling 🤖 Bot 已啟動，工作目錄: {BASE_DIR}")

    last_update_id = 0
    error_count = 0
    user_states = {}

    try:
        resp = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", params={"offset": -1}, timeout=10).json()
        if resp.get("ok") and resp.get("result"):
            last_update_id = resp["result"][0]["update_id"]
        else:
            last_update_id = 0
    except:
        last_update_id = 0

    log_print(f"start_polling 🤖 Bot 已啟動，起始 ID: {last_update_id}")

    while True:
        try:
            url = f"https://api.telegram.org/bot{token}/getUpdates"
            resp_obj = requests.get(
                url, params={"offset": last_update_id + 1, "timeout": 50}, timeout=60
            )
            resp_obj.raise_for_status()  # 💡 增加這一行，若伺服器噴錯 (如 502) 會拋出異常，避免解析 JSON 失敗
            resp = resp_obj.json()
            if resp.get("ok"):
                error_count = 0
                for update in resp.get("result", []):
                    last_update_id = update["update_id"]
                    # 情境 A: 使用者打字 (原本的邏輯)
                    if "message" in update and "text" in update["message"]:
                        chat_id = update["message"]["chat"]["id"]
                        user_states.setdefault(chat_id, {"type": ""})
                        user_states = handle_command(
                            token, chat_id, update["message"]["text"], user_states
                        )
                    # 情境 B: 使用者按按鈕 (新增的邏輯)
                    elif "callback_query" in update:
                        chat_id = update["callback_query"]["message"]["chat"]["id"]
                        user_states.setdefault(chat_id, {"type": ""})
                        user_states = handle_callback(
                            token, chat_id, update["callback_query"], user_states
                        )
            else:
                raise Exception(
                    f"start_polling Telegram API 回傳錯誤: {resp.get('description')}"
                )
        except Exception as e:
            error_count += 1
            # 遞增等待機制，最高 60 秒
            wait_time = min(error_count * 10, 60)
            log_print(f"start_polling 📡 連線異常 ({error_count}/5): {e}")
            if error_count >= 5:
                log_print(f"start_polling 🚨 連線持續失敗，主動結束進程由 Launchd 重啟。")
                sys.exit(1)
            time.sleep(wait_time)


class WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            content_length = int(self.headers["Content-Length"])
            post_data = self.rfile.read(content_length)
            data = json.loads(post_data)
            dev_name = data.get("device", "Unknown")
            domain = data.get("domain")
            if domain:
                conn = sqlite3.connect(DB_PATH, timeout=20)
                cur = conn.cursor()
                cur.execute(
                    "SELECT ip_address FROM devices WHERE device_name = ?", (dev_name,)
                )
                result = cur.fetchone()
                client_ip = result[0] if result else "127.0.0.1"
                cur.execute(
                    "INSERT INTO dns_logs (client_ip, domain, timestamp) VALUES (?, ?, DATETIME('now','localtime'))",
                    (client_ip, domain),
                )
                conn.commit()
                conn.close()
                log_print(f"📡 Webhook 補強成功: {dev_name} ({client_ip}) -> {domain}")
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(b'{"status":"success"}')
        except Exception as e:
            log_print(f"❌ Webhook 處理失敗: {e}")
            self.send_response(500)
            self.end_headers()


def start_webhook_server():
    try:
        server = HTTPServer(("127.0.0.1", 8080), WebhookHandler)
        server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        log_print(f"🌐 Webhook 接收站已啟動 (Port 8080)...")
        server.serve_forever()
    except OSError as e:
        if e.errno == 48:
            log_print("❌ 錯誤：端口 8080 已被佔用，請先執行清理指令。")
        else:
            log_print(f"❌ Webhook Server 啟動失敗: {e}")


if __name__ == "__main__":
    ensure_schema(DB_PATH)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    result = sock.connect_ex(('127.0.0.1', 8080))
    if result == 0:
        log_print("🚨 致命錯誤：端口 8080 已被佔用，請先清理進程。")
        sys.exit(1)
    sock.close()
    t = threading.Thread(target=start_webhook_server, daemon=True)
    t.start()
    start_polling()
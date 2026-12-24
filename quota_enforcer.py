import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
import requests
from config import DB_PATH, get_device_config
from init_db import ensure_schema

# ================= 設定常數 =================
BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "quota_config.json"
STATIC_BLACKLIST_FILE = BASE_DIR / "my_blacklist.txt"
BLOCK_FILE = BASE_DIR / "active_block.hosts"  # 請與 Corefile 中 hosts 指向的路徑一致
BLOCK_CONF_FILE = BASE_DIR / "active_block.conf"  # 供 Corefile `import active_block.conf` 萬用字元 NXDOMAIN 攔截

DEFAULT_GAP_THRESHOLD = 10  # 預設兩次查詢間隔 <= 10 分鐘視為連續使用
MIN_SESSION_MINUTES = 1     # 每次新開啟至少計算 1 分鐘
# ============================================


def load_legacy_quota_config():
    if not CONFIG_FILE.exists():
        return {}
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def seed_quota_groups_if_empty(conn):
    """首次啟動且 quota_groups 為空時，自動從 quota_config.json 匯入初始規則。"""
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM quota_groups")
    if cursor.fetchone()[0] > 0:
        return

    legacy = load_legacy_quota_config()
    for idx, (group_name, cfg) in enumerate(legacy.items()):
        weekday_limit = int(cfg.get("limit", 60))
        weekend_limit = int(cfg.get("weekend_limit", weekday_limit))
        gap_threshold = int(cfg.get("gap_threshold", DEFAULT_GAP_THRESHOLD))
        domains = cfg.get("domains", [])
        cursor.execute(
            """
            INSERT OR IGNORE INTO quota_groups (
                group_name, enabled, weekday_limit, weekend_limit,
                gap_threshold, domains_json, force_mode, sort_order
            ) VALUES (?, 1, ?, ?, ?, ?, 'auto', ?)
            """,
            (
                group_name,
                weekday_limit,
                weekend_limit,
                gap_threshold,
                json.dumps(domains, ensure_ascii=False),
                idx,
            ),
        )
    conn.commit()


def load_quota_settings(conn):
    cursor = conn.cursor()
    cursor.execute("SELECT key, value FROM quota_settings")
    settings = {row[0]: row[1] for row in cursor.fetchall()}
    return {
        "global_enabled": settings.get("global_enabled", "1") == "1",
        "default_gap_threshold": int(settings.get("default_gap_threshold", str(DEFAULT_GAP_THRESHOLD))),
        "telegram_notify_enabled": settings.get("telegram_notify_enabled", "1") == "1",
    }


def reset_expired_force_allow(conn, today_str):
    """「今日放行 (force_allow)」僅限當日有效，跨日後自動恢復為自動計時 (auto)。"""
    cursor = conn.cursor()
    cursor.execute(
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
    if cursor.rowcount > 0:
        conn.commit()
    return cursor.rowcount


def load_quota_groups(conn):
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id, group_name, enabled, weekday_limit, weekend_limit,
               gap_threshold, domains_json, force_mode, force_mode_date, sort_order
        FROM quota_groups
        ORDER BY sort_order ASC, id ASC
        """
    )
    groups = []
    for row in cursor.fetchall():
        try:
            domains = json.loads(row[6] or "[]")
            if not isinstance(domains, list):
                domains = []
        except json.JSONDecodeError:
            domains = []
        groups.append(
            {
                "id": row[0],
                "group_name": row[1],
                "enabled": bool(row[2]),
                "weekday_limit": int(row[3]),
                "weekend_limit": int(row[4]),
                "gap_threshold": int(row[5]),
                "domains": [str(d).strip().lower() for d in domains if str(d).strip()],
                "force_mode": row[7] or "auto",
                "force_mode_date": row[8],
                "sort_order": int(row[9]),
            }
        )
    return groups


def parse_timestamp(ts_str):
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            return datetime.strptime(ts_str, fmt)
        except ValueError:
            continue
    raise ValueError(f"無法解析時間格式: {ts_str}")


def build_sql_condition(patterns):
    """將 ['*.aaa.com', 'bbb.com'] 轉為 SQL 條件"""
    conditions = []
    params = []
    for p in patterns:
        p = p.strip().lower()
        if not p:
            continue
        if p.startswith("*."):
            base = p[2:]
            conditions.append("(LOWER(domain) = ? OR LOWER(domain) LIKE ?)")
            params.extend([base, f"%.{base}"])
        else:
            conditions.append("LOWER(domain) = ?")
            params.append(p)
    return " OR ".join(conditions), params


def get_group_session_minutes(conn, patterns, today_start, gap_threshold=DEFAULT_GAP_THRESHOLD):
    if not patterns:
        return 0.0
    where_sql, params = build_sql_condition(patterns)
    if not where_sql:
        return 0.0

    query = f"""
        SELECT timestamp FROM dns_logs
        WHERE ({where_sql}) AND timestamp >= ?
        ORDER BY timestamp ASC
    """
    params.append(today_start)

    cursor = conn.cursor()
    cursor.execute(query, params)
    rows = cursor.fetchall()
    if not rows:
        return 0.0

    timestamps = [parse_timestamp(row[0]) for row in rows]
    total_minutes = float(MIN_SESSION_MINUTES)

    for i in range(1, len(timestamps)):
        gap_minutes = (timestamps[i] - timestamps[i - 1]).total_seconds() / 60.0
        if gap_minutes <= gap_threshold:
            total_minutes += gap_minutes
        else:
            total_minutes += float(MIN_SESSION_MINUTES)

    return round(total_minutes, 1)


def get_domains_to_block(conn, patterns):
    """撈出歷史紀錄中所有符合條件的實際子網域，供 CoreDNS hosts 檔封鎖"""
    if not patterns:
        return []
    where_sql, params = build_sql_condition(patterns)
    if not where_sql:
        return []

    cursor = conn.cursor()
    cursor.execute(f"SELECT DISTINCT domain FROM dns_logs WHERE {where_sql}", params)
    matched = {row[0].strip().lower().rstrip(".") for row in cursor.fetchall() if row[0]}

    for p in patterns:
        p = p.strip().lower()
        if not p:
            continue
        base = p[2:] if p.startswith("*.") else p
        matched.add(base)
        matched.add(f"www.{base}")

    return sorted(matched)


def get_extra_minutes_today(conn, group_name, today_str):
    cursor = conn.cursor()
    cursor.execute(
        "SELECT COALESCE(SUM(extra_minutes), 0) FROM quota_extensions WHERE date_str = ? AND group_name = ?",
        (today_str, group_name),
    )
    return int(cursor.fetchone()[0])


def resolve_telegram_credentials():
    try:
        cfg = get_device_config()
        token = str(cfg.get("telegram_token") or "").strip()
        chat_id = str(cfg.get("telegram_chat_id") or "").strip()
        if token and chat_id and not token.startswith("YOUR_") and not chat_id.startswith("YOUR_"):
            return token, chat_id
    except Exception as e:
        print(f"讀取 Telegram 設定失敗: {e}")
    return None, None


def send_telegram_alert(conn, group_name, used_mins, current_limit, today_str):
    token, chat_id = resolve_telegram_credentials()
    if not token or not chat_id:
        return

    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM quota_notifications WHERE date_str = ? AND group_name = ? AND notified_limit = ?",
        (today_str, group_name, current_limit),
    )
    if cursor.fetchone():
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    text = (
        f"⏳ *網路使用時間已達上限*\n\n"
        f"• 服務群組：`{group_name}`\n"
        f"• 今日已用：`{used_mins}` 分鐘（上限 `{current_limit}` 分鐘）\n"
        f"• 狀態：已切斷相關子網域連線\n\n"
        f"請選擇要延長的時間："
    )

    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "Markdown",
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": "➕ 10 分鐘", "callback_data": f"extend:{group_name}:10"},
                    {"text": "➕ 30 分鐘", "callback_data": f"extend:{group_name}:30"},
                    {"text": "➕ 60 分鐘", "callback_data": f"extend:{group_name}:60"},
                ],
                [
                    {"text": "🔓 今日放行", "callback_data": f"allow_today:{group_name}:0"},
                    {"text": "🔒 維持封鎖", "callback_data": f"deny:{group_name}:0"},
                ],
            ]
        },
    }

    try:
        resp = requests.post(url, json=payload, timeout=5)
        if resp.status_code == 200:
            cursor.execute(
                "INSERT INTO quota_notifications (date_str, group_name, notified_limit) VALUES (?, ?, ?)",
                (today_str, group_name, current_limit),
            )
            conn.commit()
        else:
            print(f"Telegram API 回傳錯誤: {resp.status_code} {resp.text}")
    except Exception as e:
        print(f"Telegram 發送失敗: {e}")


def load_static_blacklist():
    """讀取 my_blacklist.txt 靜態黑名單，支援純網域或 `0.0.0.0 domain` 格式。"""
    if not STATIC_BLACKLIST_FILE.exists():
        return set()
    domains = set()
    with open(STATIC_BLACKLIST_FILE, "r", encoding="utf-8") as f:
        for line in f:
            trimmed = line.strip()
            if not trimmed or trimmed.startswith("#"):
                continue
            parts = trimmed.split()
            domain = parts[1] if len(parts) >= 2 and parts[0] in ("0.0.0.0", "127.0.0.1", "::") else parts[0]
            domain = domain.strip().lower().rstrip(".")
            if domain:
                domains.add(domain)
    return domains


def write_block_file_atomically(blocked_domains, header_comment):
    merged = set(load_static_blacklist())
    merged.update(d.strip().lower().rstrip(".") for d in blocked_domains if d and d.strip())
    BLOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = BLOCK_FILE.with_suffix(".hosts.tmp")
    with open(tmp_file, "w", encoding="utf-8") as f:
        f.write(f"# {header_comment}\n")
        for d in sorted(merged):
            f.write(f"0.0.0.0 {d}\n")
            f.write(f":: {d}\n")
    os.replace(tmp_file, BLOCK_FILE)


def write_block_conf_atomically(blocked_patterns, header_comment):
    """為被封鎖的萬用字元網域產生 CoreDNS template NXDOMAIN 規則，攔截所有子網域與 A/AAAA/HTTPS 查詢。"""
    zones = set()
    for p in blocked_patterns:
        clean = str(p).strip().lower().rstrip(".")
        if not clean:
            continue
        base = clean[2:] if clean.startswith("*.") else clean
        if base and all(ch.isalnum() or ch in ".-" for ch in base):
            zones.add(base)

    BLOCK_CONF_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = BLOCK_CONF_FILE.with_suffix(".conf.tmp")
    with open(tmp_file, "w", encoding="utf-8") as f:
        f.write(f"# {header_comment}\n")
        for zone in sorted(zones):
            f.write(f"template ANY ANY {zone} {{\n")
            f.write("    rcode NXDOMAIN\n")
            f.write("}\n")
    os.replace(tmp_file, BLOCK_CONF_FILE)


def main():
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    today_start = f"{today_str} 00:00:00"
    is_weekend = now.weekday() >= 5  # 5=週六, 6=週日

    ensure_schema(DB_PATH)
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.execute("PRAGMA busy_timeout = 5000")
    seed_quota_groups_if_empty(conn)
    reset_count = reset_expired_force_allow(conn, today_str)
    if reset_count > 0:
        print(f"[DAILY RESET] 已將 {reset_count} 個跨日「今日放行」群組恢復為自動計時")

    settings = load_quota_settings(conn)
    all_blocked_domains = set()
    all_blocked_patterns = set()

    if not settings["global_enabled"]:
        print(f"[GLOBAL] 全域域名時間控管已暫停 ({now.strftime('%Y-%m-%d %H:%M:%S')})")
        conn.close()
        header = f"Global quota disabled at {now.strftime('%Y-%m-%d %H:%M:%S')}"
        write_block_file_atomically([], header)
        write_block_conf_atomically([], header)
        return

    quota_groups = load_quota_groups(conn)
    for group in quota_groups:
        group_name = group["group_name"]
        patterns = group["domains"]

        if not group["enabled"]:
            print(f"[{group_name}] 已停用（略過控管）")
            continue

        base_limit = group["weekend_limit"] if is_weekend else group["weekday_limit"]
        gap_threshold = group["gap_threshold"] or settings["default_gap_threshold"]
        used = get_group_session_minutes(conn, patterns, today_start, gap_threshold)
        extra = get_extra_minutes_today(conn, group_name, today_str)
        total_limit = max(0, base_limit + extra)
        force_mode = group["force_mode"]
        if force_mode == "force_allow" and group.get("force_mode_date") != today_str:
            force_mode = "auto"

        print(
            f"[{group_name}] 模式:{force_mode} | 已用: {used} / 總上限: {total_limit} 分鐘 "
            f"(基礎 {base_limit} + 延長 {extra})"
        )

        should_block = False
        should_notify = False
        if force_mode == "force_block":
            should_block = True
        elif force_mode == "force_allow":
            should_block = False
        else:
            if used >= total_limit:
                should_block = True
                should_notify = settings["telegram_notify_enabled"]

        if should_block:
            domains_to_block = get_domains_to_block(conn, patterns)
            all_blocked_domains.update(domains_to_block)
            all_blocked_patterns.update(patterns)
            if should_notify:
                send_telegram_alert(conn, group_name, used, total_limit, today_str)

    conn.close()
    header = f"Auto-generated at {now.strftime('%Y-%m-%d %H:%M:%S')}"
    write_block_file_atomically(all_blocked_domains, header)
    write_block_conf_atomically(all_blocked_patterns, header)


if __name__ == "__main__":
    main()

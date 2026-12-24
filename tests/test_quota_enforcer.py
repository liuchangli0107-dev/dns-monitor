import sqlite3
from init_db import ensure_schema
from quota_enforcer import load_quota_groups, reset_expired_force_allow


def test_reset_expired_force_allow_only_clears_previous_days(tmp_path):
    db_path = tmp_path / "test_quota.db"
    ensure_schema(str(db_path))

    conn = sqlite3.connect(str(db_path))
    conn.executemany(
        """
        INSERT INTO quota_groups (
            group_name, enabled, weekday_limit, weekend_limit,
            gap_threshold, domains_json, force_mode, force_mode_date, sort_order
        ) VALUES (?, 1, 30, 60, 10, '["*.example.com"]', ?, ?, ?)
        """,
        [
            ("YesterdayAllow", "force_allow", "2026-12-24", 0),
            ("TodayAllow", "force_allow", "2026-12-25", 1),
            ("NullDateAllow", "force_allow", None, 2),
            ("PermanentBlock", "force_block", None, 3),
        ],
    )
    conn.commit()

    reset_count = reset_expired_force_allow(conn, "2026-12-25")
    assert reset_count == 2

    groups = {g["group_name"]: g for g in load_quota_groups(conn)}
    assert groups["YesterdayAllow"]["force_mode"] == "auto"
    assert groups["YesterdayAllow"]["force_mode_date"] is None
    assert groups["NullDateAllow"]["force_mode"] == "auto"
    assert groups["NullDateAllow"]["force_mode_date"] is None
    assert groups["TodayAllow"]["force_mode"] == "force_allow"
    assert groups["TodayAllow"]["force_mode_date"] == "2026-12-25"
    assert groups["PermanentBlock"]["force_mode"] == "force_block"
    conn.close()


def test_ensure_schema_migrates_legacy_quota_groups_without_force_mode_date(tmp_path):
    db_path = tmp_path / "legacy_quota.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE quota_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_name TEXT UNIQUE NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            weekday_limit INTEGER NOT NULL DEFAULT 60,
            weekend_limit INTEGER NOT NULL DEFAULT 120,
            gap_threshold INTEGER NOT NULL DEFAULT 10,
            domains_json TEXT NOT NULL DEFAULT '[]',
            force_mode TEXT NOT NULL DEFAULT 'auto',
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        INSERT INTO quota_groups (group_name, domains_json, force_mode, updated_at)
        VALUES ('YouTube', '["*.youtube.com"]', 'force_allow', '2026-12-23 05:00:00')
        """
    )
    conn.commit()
    conn.close()

    ensure_schema(str(db_path))

    conn = sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT force_mode, force_mode_date FROM quota_groups WHERE group_name = 'YouTube'"
    ).fetchone()
    assert row == ("force_allow", "2026-12-23")

    reset_expired_force_allow(conn, "2026-12-24")
    row_after = conn.execute(
        "SELECT force_mode, force_mode_date FROM quota_groups WHERE group_name = 'YouTube'"
    ).fetchone()
    assert row_after == ("auto", None)
    conn.close()


def test_bot_apply_quota_action_allow_today_and_reset_auto(tmp_path):
    from bot_handler import apply_quota_action

    db_path = tmp_path / "bot_quota.db"
    ensure_schema(str(db_path))

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        INSERT INTO quota_groups (
            group_name, enabled, weekday_limit, weekend_limit,
            gap_threshold, domains_json, force_mode, force_mode_date, sort_order
        ) VALUES ('YouTube', 1, 30, 60, 10, '["*.youtube.com"]', 'auto', NULL, 0)
        """
    )
    conn.commit()
    conn.close()

    # 1. 點擊「今日放行」
    reply_text, toast, should_sync = apply_quota_action(
        str(db_path), "allow_today", "YouTube", 0, "2026-12-24"
    )
    assert should_sync is True
    assert "今日放行" in reply_text
    assert "YouTube" in toast

    conn = sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT force_mode, force_mode_date FROM quota_groups WHERE group_name = 'YouTube'"
    ).fetchone()
    assert row == ("force_allow", "2026-12-24")

    # 2. 跨日後 enforcer 自動恢復為 auto
    assert reset_expired_force_allow(conn, "2026-12-25") == 1
    row_next_day = conn.execute(
        "SELECT force_mode, force_mode_date FROM quota_groups WHERE group_name = 'YouTube'"
    ).fetchone()
    assert row_next_day == ("auto", None)
    conn.close()

    # 3. 再次設定今日放行後手動恢復自動計時
    apply_quota_action(str(db_path), "allow_today", "YouTube", 0, "2026-12-25")
    reply_reset, _, should_sync_reset = apply_quota_action(
        str(db_path), "reset_auto", "YouTube", 0, "2026-12-25"
    )
    assert should_sync_reset is True
    assert "恢復自動計時" in reply_reset

    conn = sqlite3.connect(str(db_path))
    row_reset = conn.execute(
        "SELECT force_mode, force_mode_date FROM quota_groups WHERE group_name = 'YouTube'"
    ).fetchone()
    assert row_reset == ("auto", None)
    conn.close()


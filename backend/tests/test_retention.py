"""本地运行数据保留策略：预演不删除，apply 才清理。"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta

from app.agent.conversation import SCHEMA as CONVERSATION_SCHEMA
from app.services import retention


def _conversation_db(path):
    with sqlite3.connect(path) as conn:
        conn.executescript(CONVERSATION_SCHEMA)
        conn.execute(
            "INSERT INTO conversation(conversation_id,title,session_id,thread_id,updated_at,created_at) "
            "VALUES('new','新会话','s-new','t-new',?,?)",
            ("2026-12-14T00:00:00", "2026-12-14T00:00:00"),
        )
        conn.execute(
            "INSERT INTO conversation(conversation_id,title,session_id,thread_id,updated_at,created_at) "
            "VALUES('old','旧会话','s-old','t-old',?,?)",
            ("2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "INSERT INTO message(message_id,conversation_id,seq,role,content,created_at) VALUES(?,?,?,?,?,?)",
            [("m-old", "old", 1, "user", "x", "2026-01-01T00:00:00"),
             ("m-new", "new", 1, "user", "x", "2026-12-14T00:00:00")],
        )
        conn.executemany(
            "INSERT INTO artifact(artifact_id,conversation_id,message_id,type,payload_json,created_at) "
            "VALUES(?,?,?,?,?,?)",
            [("a-old", "old", "m-old", "metric", "{}", "2026-01-01T00:00:00"),
             ("a-new", "new", "m-new", "metric", "{}", "2026-12-14T00:00:00")],
        )
        conn.execute(
            "INSERT INTO conversation_state(conversation_id,state_json,updated_at) VALUES('old','{}','2026-01-01T00:00:00')"
        )
        conn.execute(
            "INSERT INTO conversation_event(conversation_id,message_id,seq,event_name,payload_json,created_at) "
            "VALUES('old','m-old',1,'step','{}','2026-01-01T00:00:00')"
        )


def _checkpoint_db(path):
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE checkpoints (thread_id TEXT, checkpoint_id TEXT)")
        conn.execute("CREATE TABLE writes (thread_id TEXT, checkpoint_id TEXT)")
        conn.executemany("INSERT INTO checkpoints VALUES(?,?)", [("t-old", "c1"), ("t-new", "c2")])
        conn.executemany("INSERT INTO writes VALUES(?,?)", [("t-old", "c1"), ("t-new", "c2")])


def _report_db(path):
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE report_doc (report_id TEXT, created_at TEXT)"
        )
        conn.execute(
            "CREATE TABLE report_export (export_id TEXT, report_id TEXT, file_path TEXT)"
        )
        conn.executemany(
            "INSERT INTO report_doc VALUES(?,?)",
            [("old", "2026-01-01T00:00:00"), ("new", "2026-12-14T00:00:00")],
        )


def test_retention_dry_run_and_apply(tmp_path):
    session_db = tmp_path / "sessions.sqlite"
    with sqlite3.connect(session_db) as conn:
        conn.execute("CREATE TABLE auth_session (expires_at TEXT)")
        conn.executemany("INSERT INTO auth_session VALUES(?)", [("2026-01-01T00:00:00",), ("2099-01-01T00:00:00",)])
    conversation_db = tmp_path / "conversations.sqlite"
    _conversation_db(conversation_db)
    checkpoint_db = tmp_path / "checkpoints.sqlite"
    _checkpoint_db(checkpoint_db)
    report_db = tmp_path / "reports.db"
    _report_db(report_db)
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    export_file = export_dir / "old-export.md"
    export_file.write_text("# old", encoding="utf-8")
    with sqlite3.connect(report_db) as conn:
        conn.execute("INSERT INTO report_export VALUES('e-old','old',?)", (str(export_file),))
    upload_root = tmp_path / "contracts"
    rejected = upload_root / "rejected" / "aa"
    rejected.mkdir(parents=True)
    rejected_file = rejected / "old.bin"
    rejected_file.write_text("x", encoding="utf-8")
    old_time = (datetime.now() - timedelta(days=400)).timestamp()
    os.utime(rejected_file, (old_time, old_time))

    cutoff = datetime(2026, 10, 1)
    # 预演：只统计，不删除
    assert retention.purge_expired_sessions(db_path=session_db, now=datetime(2026, 12, 1)) == 1
    assert retention.purge_old_conversations(
        db_path=conversation_db, checkpoint_db=checkpoint_db, cutoff=cutoff
    ) == 1
    assert retention.purge_old_reports(db_path=report_db, cutoff=cutoff) == 1
    assert export_file.exists()
    with sqlite3.connect(conversation_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM conversation").fetchone()[0] == 2

    # apply：按线程/报告清理关联数据
    assert retention.purge_old_conversations(
        db_path=conversation_db, checkpoint_db=checkpoint_db, cutoff=cutoff, apply=True
    ) == 1
    with sqlite3.connect(conversation_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM conversation").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM message").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == 1
    with sqlite3.connect(checkpoint_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0] == 1
    assert retention.purge_old_reports(db_path=report_db, cutoff=cutoff, apply=True) == 1
    assert not export_file.exists()
    assert retention.purge_rejected_uploads(upload_root=upload_root,
                                             cutoff=datetime.now() - timedelta(days=30), apply=True) == 1
    assert not rejected_file.exists()

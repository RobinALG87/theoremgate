"""Regression tests for the independent review of ``c05aae6``.

Covers backup target safety, audit-chain verification, legacy upgrade baseline,
atomic revocation, rotation revocation, and fail-closed CLI database handling.
Every test here failed on ``c05aae6`` before the corresponding fix.
"""

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from unittest import mock

import pytest
from test_service import SHA

from theoremgate.cli import main as cli_main
from theoremgate.config import bootstrap, revoke_identity, rotate_identity
from theoremgate.store import Store


def _three_events(store: Store) -> dict:
    task = store.create_task("alpha", "Audit", "demo", SHA, "alice")
    claimed = store.claim_task("alpha", task["id"], "alice", task["version"])
    store.submit_task(
        "alpha",
        task["id"],
        "alice",
        claimed["version"],
        claimed["lease_token"],
        "b" * 40,
        "done",
    )
    return task


def _boot(tmp_path: Path) -> tuple[dict, Path]:
    state = tmp_path / "state"
    boot = bootstrap(state, teams=["alpha"])
    return boot, state / "theoremgate.db"


# --- H1: backup must never target the live database or its sidecar files -------------


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_backup_refuses_live_database_and_sidecar_targets(tmp_path, suffix):
    store = Store(tmp_path / "theoremgate.db")
    _three_events(store)
    target = Path(str(store.path) + suffix)
    inode_before = os.stat(store.path).st_ino
    with pytest.raises(ValueError, match="live database"):
        store.backup(target)
    assert os.stat(store.path).st_ino == inode_before
    assert store.verify_audit_chain()["ok"] is True


def test_backup_refuses_alias_of_live_database(tmp_path):
    store = Store(tmp_path / "theoremgate.db")
    _three_events(store)
    alias = tmp_path / "sub" / ".." / "theoremgate.db"
    (tmp_path / "sub").mkdir()
    with pytest.raises(ValueError, match="live database"):
        store.backup(alias)


def test_backup_to_separate_file_still_works(tmp_path):
    store = Store(tmp_path / "theoremgate.db")
    _three_events(store)
    result = store.backup(tmp_path / "backups" / "copy.db")
    assert result["integrity"] == "ok"
    copy = sqlite3.connect(tmp_path / "backups" / "copy.db")
    try:
        assert copy.execute("SELECT count(*) FROM events").fetchone()[0] == 3
    finally:
        copy.close()


# --- H4 / L6: audit-verify must not create or bless a missing or foreign database ------


def test_audit_verify_does_not_create_missing_database(tmp_path, capsys):
    boot, db = _boot(tmp_path)
    assert not db.exists()
    rc = cli_main(["--config", boot["config"], "audit-verify"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["ok"] is False
    assert out["error"] == "database_missing"
    assert not db.exists()


def test_audit_verify_rejects_database_without_schema(tmp_path, capsys):
    boot, db = _boot(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE unrelated(x)")
    conn.commit()
    conn.close()
    rc = cli_main(["--config", boot["config"], "audit-verify"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out == {"ok": False, "events_checked": 0, "error": "schema_missing"}
    tables = {
        r[0]
        for r in sqlite3.connect(db).execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert tables == {"unrelated"}


def test_audit_verify_reports_non_sqlite_file_as_structured_failure(tmp_path, capsys):
    boot, db = _boot(tmp_path)
    db.write_bytes(b"this is not a sqlite database at all" * 100)
    rc = cli_main(["--config", boot["config"], "audit-verify"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["ok"] is False
    assert out["error"] == "database_unreadable"


# --- H5: truncation and orphaned chain rows must fail verification --------------------


def test_audit_verify_detects_tail_deleted_from_events_only(tmp_path):
    store = Store(tmp_path / "theoremgate.db")
    _three_events(store)
    with sqlite3.connect(store.path) as conn:
        conn.execute("DELETE FROM events WHERE seq=3")
    report = store.verify_audit_chain()
    assert report["ok"] is False
    assert report["error"] in {"orphan_chain_entry", "truncated_history"}


def test_audit_verify_detects_tail_deleted_from_both_tables(tmp_path):
    store = Store(tmp_path / "theoremgate.db")
    _three_events(store)
    with sqlite3.connect(store.path) as conn:
        conn.execute("DELETE FROM events WHERE seq=3")
        conn.execute("DELETE FROM event_chain WHERE seq=3")
    report = store.verify_audit_chain()
    assert report["ok"] is False
    assert report["error"] == "truncated_history"


def test_audit_verify_detects_task_body_tampering(tmp_path):
    store = Store(tmp_path / "theoremgate.db")
    task = _three_events(store)
    with sqlite3.connect(store.path) as conn:
        body = json.loads(
            conn.execute("SELECT body FROM tasks WHERE id=?", (task["id"],)).fetchone()[0]
        )
        body["summary"] = "forged summary"
        conn.execute("UPDATE tasks SET body=? WHERE id=?", (json.dumps(body), task["id"]))
    report = store.verify_audit_chain()
    assert report["ok"] is False
    assert report["error"] == "task_body_mismatch"


# --- L1: integer clocks must not produce false hash mismatches ------------------------


def test_audit_chain_with_integer_clock_verifies(tmp_path):
    store = Store(tmp_path / "theoremgate.db", clock=lambda: 10)
    _three_events(store)
    report = store.verify_audit_chain()
    assert report["ok"] is True, report
    assert report["events_checked"] == 3


# --- M1: databases created before the audit chain get an explicit legacy baseline -----


def test_pre_chain_database_gets_explicit_legacy_baseline(tmp_path):
    path = tmp_path / "theoremgate.db"
    store = Store(path)
    _three_events(store)
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE event_chain")  # schema of 5576ff9 and earlier
        conn.execute("DROP TABLE IF EXISTS audit_baseline")
    upgraded = Store(path)
    report = upgraded.verify_audit_chain()
    assert report["ok"] is True, report
    assert report["legacy_unchained_events"] == 3
    assert report["baseline_seq"] == 4
    upgraded.create_task("alpha", "After upgrade", "demo", SHA, "alice")
    report = upgraded.verify_audit_chain()
    assert report["ok"] is True, report
    assert report["events_checked"] == 1
    assert report["legacy_unchained_events"] == 3


def test_partially_chained_database_from_c05aae6_upgrade_verifies_with_baseline(tmp_path):
    path = tmp_path / "theoremgate.db"
    store = Store(path)
    _three_events(store)
    # Reproduce the c05aae6 upgrade shape: legacy rows unchained, newer rows chained
    # from the zero hash, and no baseline table.
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE IF EXISTS audit_baseline")
        conn.execute("DELETE FROM event_chain")
    legacy = Store(path)
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM audit_baseline")
    legacy.create_task("alpha", "Chained after upgrade", "demo", SHA, "alice")
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE audit_baseline")
    report = Store(path).verify_audit_chain()
    assert report["ok"] is True, report
    assert report["legacy_unchained_events"] == 3
    assert report["events_checked"] == 1


def test_unchained_event_after_baseline_is_still_rejected(tmp_path):
    store = Store(tmp_path / "theoremgate.db")
    _three_events(store)
    with sqlite3.connect(store.path) as conn:
        conn.execute("DELETE FROM event_chain WHERE seq=2")
    report = store.verify_audit_chain()
    assert report["ok"] is False
    assert report["first_bad_seq"] == 2


# --- H2: multi-token revocation is one transaction ------------------------------------


def _actor_hashes(config: Path, actor: str) -> list[str]:
    data = json.loads(config.read_text(encoding="utf-8"))
    return [r["token_sha256"] for r in data["tokens"] if r["actor"] == actor]


def test_multi_token_revocation_is_all_or_nothing(tmp_path):
    boot, db = _boot(tmp_path)
    config = Path(boot["config"])
    Store(db)  # the running service has created the database
    rotate_identity(config, "alpha-developer-1", tmp_path / "new.token", keep_previous=True)
    hashes = _actor_hashes(config, "alpha-developer-1")
    assert len(hashes) == 2
    before = config.read_bytes()

    real_execute_count = {"n": 0}
    real_connect = sqlite3.connect

    class FlakyConnection:
        def __init__(self, conn):
            object.__setattr__(self, "_conn", conn)

        def __setattr__(self, name, value):
            setattr(self._conn, name, value)

        def execute(self, sql, *args):
            if sql.lstrip().upper().startswith("INSERT INTO REVOKED_TOKENS"):
                real_execute_count["n"] += 1
                if real_execute_count["n"] == 2:
                    raise sqlite3.OperationalError("injected failure on second hash")
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    with mock.patch(
        "theoremgate.store.sqlite3.connect",
        side_effect=lambda *a, **k: FlakyConnection(real_connect(*a, **k)),
    ):
        with pytest.raises(sqlite3.OperationalError):
            revoke_identity(config, actor="alpha-developer-1")

    store = Store(db)
    assert [store.is_token_revoked(h) for h in hashes] == [False, False]
    assert config.read_bytes() == before
    result = revoke_identity(config, actor="alpha-developer-1")
    assert result["revoked_count"] == 2
    assert [store.is_token_revoked(h) for h in hashes] == [True, True]


def test_revoke_identity_refuses_missing_database(tmp_path, monkeypatch):
    boot, _ = _boot(tmp_path)
    monkeypatch.setenv("THEOREMGATE_DB_PATH", str(tmp_path / "elsewhere" / "wrong.db"))
    config = Path(boot["config"])
    before = config.read_bytes()
    with pytest.raises(ValueError, match="database"):
        revoke_identity(config, actor="alpha-developer-1")
    assert config.read_bytes() == before
    assert not (tmp_path / "elsewhere" / "wrong.db").exists()


# --- O-L1: rotation without --keep-previous revokes the replaced token ----------------


def test_rotation_without_keep_previous_revokes_old_token_immediately(tmp_path):
    boot, db = _boot(tmp_path)
    config = Path(boot["config"])
    Store(db)  # the running service has created the database
    old = _actor_hashes(config, "alpha-developer-1")
    result = rotate_identity(config, "alpha-developer-1", tmp_path / "new.token")
    # The new token is loaded on restart; the replaced one must die immediately.
    assert result["restart_required"] is True
    assert result["revoked_previous_token_sha256"] == old
    store = Store(db)
    assert all(store.is_token_revoked(h) for h in old)
    new_token = (tmp_path / "new.token").read_text(encoding="utf-8").strip()
    assert not store.is_token_revoked(hashlib.sha256(new_token.encode()).hexdigest())


# --- M5 (config part): symlinked configuration files are refused before resolving -----


def test_revoke_and_rotate_refuse_symlinked_config(tmp_path):
    boot, _ = _boot(tmp_path)
    real = Path(boot["config"])
    link = tmp_path / "link-config.json"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlink creation not permitted on this host")
    before = real.read_bytes()
    with pytest.raises(ValueError, match="symlink"):
        revoke_identity(link, actor="alpha-developer-1")
    with pytest.raises(ValueError, match="symlink"):
        rotate_identity(link, "alpha-developer-1", tmp_path / "t.token")
    assert real.read_bytes() == before


# --- M5 (client part): the repository root itself may not be a symlink ----------------


def test_write_client_refuses_symlinked_repository_root(tmp_path):
    from theoremgate.clients import ClientConflict, write_client

    real = tmp_path / "real-repo"
    real.mkdir()
    link = tmp_path / "linked-repo"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation not permitted on this host")
    with pytest.raises(ClientConflict):
        write_client("vscode", link, "https://theoremgate.example.invalid", "alpha")
    assert not (real / ".vscode").exists()

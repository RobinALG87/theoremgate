"""Immutable SQLite context receipts, always read on one Store connection."""

import json
import uuid


class TheoremGateStore:
    def __init__(self, store):
        self.store = store
        with store._connection() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS theoremgate_contexts (id TEXT PRIMARY KEY, team TEXT NOT NULL, "
                "task_id TEXT NOT NULL, body TEXT NOT NULL, created_at REAL NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS theoremgate_context_task ON theoremgate_contexts(team,task_id,created_at)"
            )

    def save(self, conn, team, task_id, body, receipt_id=None):
        receipt = {"id": receipt_id or "context-" + uuid.uuid4().hex, **body}
        conn.execute(
            "INSERT INTO theoremgate_contexts(id,team,task_id,body,created_at) VALUES(?,?,?,?,?)",
            (receipt["id"], team, task_id, json.dumps(receipt), receipt["created_at"]),
        )
        return receipt

    def history(self, conn, team, task_id):
        return {
            "items": [
                {
                    k: value
                    for k, value in json.loads(row["body"]).items()
                    if k in {"id", "digest", "created_at", "task_version"}
                }
                for row in conn.execute(
                    "SELECT body FROM theoremgate_contexts WHERE team=? AND task_id=? ORDER BY created_at DESC",
                    (team, task_id),
                )
            ]
        }

    def get(self, conn, team, task_id, context_id):
        row = conn.execute(
            "SELECT body FROM theoremgate_contexts WHERE id=? AND team=? AND task_id=?",
            (context_id, team, task_id),
        ).fetchone()
        return json.loads(row["body"]) if row else None

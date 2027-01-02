"""Research progress belongs to one guarded submission, never to a client retry.

Only an acknowledged stop between batches or report parts is transferable.
A running worker (including a lost one) never grants permission to replay calls.
"""

from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from deeptutor.services.path_service import get_path_service
from deeptutor.services.session.protocol import ResearchAttempt, ResearchOutlineRejected


class ResearchPaused(Exception):
    """The worker has drained all outstanding requests and saved their results."""


@contextmanager
def _ledger():
    # Account-local, outside both the workspace and the portable archive.
    path = get_path_service().get_runtime_state_dir() / "research-receipts.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, owner TEXT NOT NULL)")
        yield db


def receiver_code() -> str:
    with _ledger() as db:
        code = uuid.uuid4().hex[:16]
        db.execute("INSERT OR IGNORE INTO receipts VALUES ('device',?)", (code,))
        code = db.execute("SELECT owner FROM receipts WHERE id='device'").fetchone()[0]
        return code + hashlib.sha256(code.encode()).hexdigest()[:4]


def _claim(checkpoint_id: str, workspace_id: str) -> bool:
    # A second import of the same ZIP has a different workspace. In case of
    # local transaction rollback, the first workspace can still retry.
    with _ledger() as db:
        db.execute("INSERT OR IGNORE INTO receipts VALUES (?,?)", (checkpoint_id, workspace_id))
        return (
            db.execute("SELECT owner FROM receipts WHERE id=?", (checkpoint_id,)).fetchone()[0]
            == workspace_id
        )


def encode(data: dict) -> tuple[str, str]:
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return payload, hashlib.sha256(payload.encode()).hexdigest()


def decode(payload: str, digest: str) -> dict:
    if hashlib.sha256(payload.encode()).hexdigest() != digest:
        raise ValueError("Research checkpoint checksum mismatch.")
    data = json.loads(payload)
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("Unsupported research checkpoint.")
    return data


def details(conn: sqlite3.Connection, turn_id: str | None) -> dict:
    row = conn.execute(
        "SELECT state, id FROM research_checkpoints WHERE turn_id=?", (turn_id,)
    ).fetchone()
    if not row:
        return {}
    return {
        "research_checkpoint": row["id"] if row["state"] in ("paused", "received") else "blocked"
    }


def admit(
    conn: sqlite3.Connection, latest: sqlite3.Row | None, attempt: ResearchAttempt, new_turn: str
) -> None:
    """Transfer ownership inside the same transaction that binds the new turn."""
    old = latest["turn_id"] if latest else None
    row = conn.execute("SELECT * FROM research_checkpoints WHERE turn_id=?", (old,)).fetchone()
    if not row and not attempt.resume_id:
        return
    if row and row["state"] in ("paused", "received") and attempt.resume_id == row["id"] and latest:
        decode(row["payload"], row["digest"])
        if row["state"] == "paused" or (
            row["recipient"] == receiver_code() and _claim(row["id"], latest["workspace_id"])
        ):
            conn.execute(
                """UPDATE research_checkpoints SET id=?,turn_id=?,state='admitted',recipient=''
                            WHERE id=?""",
                (uuid.uuid4().hex, new_turn, row["id"]),
            )
            return
    raise ResearchOutlineRejected(
        "Research cannot be resumed from this copy. Check the latest handoff.",
        reason="research_outline_unconfirmed",
        submission_id=attempt.restart_of,
        turn_id=old or "",
    )


class ResearchCheckpoint:
    def __init__(self, connect, turn_id: str, data: dict):
        self.connect = connect
        self.turn_id = turn_id
        self.data = data

    @classmethod
    def open(cls, connect, turn_id: str, topic: str):
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """UPDATE research_checkpoints SET state='running'
                   WHERE turn_id=? AND state='admitted' RETURNING payload,digest""",
                (turn_id,),
            ).fetchone()
            if row:
                return cls(connect, turn_id, decode(*row))
            if db.execute(
                "SELECT 1 FROM research_checkpoints WHERE turn_id=?", (turn_id,)
            ).fetchone():
                raise RuntimeError("This research turn was already opened.")
            data: dict[str, Any] = {"version": 1, "topic": topic}
            inserted = db.execute(
                """INSERT INTO research_checkpoints(id,session_id,turn_id,state,payload,digest)
                SELECT ?,session_id,turn_id,'running',?,? FROM turn_submissions
                WHERE turn_id=? AND outline_generation IS NOT NULL""",
                (uuid.uuid4().hex, *encode(data), turn_id),
            )
            if inserted.rowcount != 1:
                raise RuntimeError("Missing guarded research submission.")
            return cls(connect, turn_id, data)

    def _advance(self) -> bool:
        with self.connect() as db:
            # Commit the data and acknowledge a pending pause atomically. If the
            # pause arrives later, this step is already admitted and will drain.
            row = db.execute(
                """UPDATE research_checkpoints SET payload=?,digest=?,
                        state=CASE WHEN state='pausing' THEN 'paused' ELSE 'running' END
                        WHERE turn_id=? AND state IN ('running','pausing')
                        AND EXISTS(SELECT 1 FROM turns WHERE id=? AND status='running')
                        RETURNING state""",
                (*encode(self.data), self.turn_id, self.turn_id),
            ).fetchone()
            if not row:
                raise RuntimeError("Research worker no longer owns this turn.")
            return row[0] == "paused"

    async def advance(self) -> None:
        if await asyncio.to_thread(self._advance):
            raise ResearchPaused

    def complete(self) -> None:
        with self.connect() as db:
            db.execute(
                "DELETE FROM research_checkpoints WHERE turn_id=? AND state IN ('running','pausing')",
                (self.turn_id,),
            )


def inventory(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_checkpoints'"
        ).fetchone():
            return []
        rows = db.execute("""SELECT c.id, c.state,c.recipient, json_extract(payload,'$.topic') topic,
                        json_array_length(payload,'$.parts') parts, (SELECT count(*) FROM json_each(c.payload,'$.knowledge')) completed,
                        t.status FROM research_checkpoints c JOIN turns t ON c.turn_id=t.id""")
        return [
            dict(row)
            for row in rows
            if row["state"] in ("paused", "received", "sent")
            or (row["state"] in ("running", "pausing") and row["status"] == "running")
        ]


def request_pause(path: Path, checkpoint_id: str) -> dict:
    with closing(sqlite3.connect(path)) as db, db:
        changed = db.execute(
            """UPDATE research_checkpoints SET state='pausing' WHERE id=? AND state IN ('running','pausing')
                          AND turn_id IN (SELECT id FROM turns WHERE status='running')""",
            (checkpoint_id,),
        )
        if not changed.rowcount:
            raise ValueError("This research is no longer running.")
    return {"state": "pausing"}

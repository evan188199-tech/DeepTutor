"""Explicit single-recipient handoff. Ordinary backups carry no execution rights."""

from __future__ import annotations

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3

from deeptutor.services.path_service import get_path_service
from deeptutor.services.session import research_checkpoints as checkpoints
from deeptutor.services.workspace.context import workspace_context
from deeptutor.services.workspace.models import WorkspaceError


def pause(workspace_id: str, checkpoint_id: str) -> dict:
    with workspace_context(workspace_id):
        path = get_path_service().get_chat_history_db()
        if not any(row["id"] == checkpoint_id for row in checkpoints.inventory(path)):
            raise WorkspaceError("Research not found.")
        return checkpoints.request_pause(path, checkpoint_id)


def prepare_snapshot(db: sqlite3.Connection, checkpoint_id: str, recipient: str) -> None:
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_checkpoints'"
    ).fetchone()
    if not exists and not checkpoint_id:
        return
    if checkpoint_id:
        if (
            not exists
            or len(recipient) != 20
            or hashlib.sha256(recipient[:16].encode()).hexdigest()[:4] != recipient[16:]
            or recipient == checkpoints.receiver_code()
        ):
            raise WorkspaceError("Enter the receiving device's code.")
        ready = db.execute(
            """UPDATE research_checkpoints SET state='received',recipient=?
                    WHERE id=? AND (state='paused' OR (state='sent' AND recipient=?))
                    AND turn_id IN (SELECT id FROM turns WHERE status='completed')
                    RETURNING payload,digest""",
            (recipient, checkpoint_id, recipient),
        )
        saved = ready.fetchone()
        if saved is None:
            raise WorkspaceError(
                "Only a paused research task in the selected conversations can be handed off."
            )
        _verified_progress(*saved)
    db.execute(
        "UPDATE research_checkpoints SET state='copy', recipient='' WHERE id!=?", (checkpoint_id,)
    )


def freeze_source(path: Path, checkpoint_id: str, recipient: str) -> None:
    # Called under exclusive data activity after ZIP creation, before publication.
    # A failed download can be repeated for the same receiver.
    with closing(sqlite3.connect(path)) as db, db:
        frozen = db.execute(
            """UPDATE research_checkpoints SET state='sent',recipient=?
                    WHERE id=? AND (state='paused' OR (state='sent' AND recipient=?))""",
            (recipient, checkpoint_id, recipient),
        )
        if frozen.rowcount != 1:
            raise WorkspaceError("The research task changed during export.")


def restore_checkpoints(db: sqlite3.Connection, rebind) -> None:
    """Verify the original evidence before rebasing its local citations."""
    for (
        checkpoint_id,
        state,
        recipient,
        payload,
        digest,
        valid,
    ) in db.execute("""SELECT c.id,c.state,c.recipient,c.payload,c.digest,
            EXISTS(SELECT 1 FROM turn_submissions s JOIN turns t ON s.turn_id=t.id WHERE
                s.turn_id=c.turn_id AND s.session_id=c.session_id AND s.outline_generation IS NOT NULL
                AND t.status='completed' AND t.capability='deep_research')
            FROM main.research_checkpoints c"""):
        if state == "copy":
            continue
        if state != "received" or not valid or recipient != checkpoints.receiver_code():
            raise WorkspaceError("Research handoff does not match this device or conversation.")
        data = _verified_progress(payload, digest)
        db.execute(
            "UPDATE research_checkpoints SET payload=?,digest=? WHERE id=?",
            (*checkpoints.encode(rebind(data)), checkpoint_id),
        )


def _verified_progress(payload: str, digest: str) -> dict:
    try:
        data = checkpoints.decode(payload, digest)
        _validate_progress(data)
        return data
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise WorkspaceError("The research checkpoint is incomplete or damaged.") from exc


def _validate_progress(data: dict) -> None:
    # Reject inconsistent positions instead of inferring which billable steps to repeat.
    blocks = data["blocks"]
    done = {b["block_id"] for b in blocks if b["status"] in ("completed", "failed")}
    ids = {b["block_id"] for b in blocks}
    report = data.get("report")
    parts = data.get("parts", [])
    if (
        not blocks
        or len(ids) != len(blocks)
        or not data["topic"]
        or done != set(data["knowledge"])
        or any(b["block_id"] not in done and b["status"] != "pending" for b in blocks)
        or not isinstance(data["citations"]["citations"], dict)
        or not isinstance(parts, list)
        or not all(isinstance(text, str) for text in parts)
        or (report is not None and (not data["research_done"] or not report["sections"]))
        or len(parts) > (len(report["sections"]) + 2 if report else 0)
    ):
        raise ValueError("Inconsistent research progress.")

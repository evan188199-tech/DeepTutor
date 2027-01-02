"""Restore saved learning data without installing code, workers or leases from a ZIP."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from deeptutor.services.file_io import atomic_write_json
from deeptutor.services.workspace.migration_bundle import BundleError

MASTERY_DB = "learning/mastery/mastery.sqlite3"
BOARD_FILE = "task_board/board.json"


def restore_notebooks(folder: Path, workspace: Path, rebind: Callable) -> int:
    from deeptutor.services.notebook.service import Notebook

    index = folder / "notebooks_index.json"
    expected = set()
    if index.exists():
        expected = {row["id"] for row in json.loads(index.read_bytes())["notebooks"]}
    restored = set()
    for path in folder.glob("*.json"):
        if path == index:
            continue
        data = rebind(json.loads(path.read_bytes()))
        book = Notebook.model_validate(data)
        if book.id != path.stem or not book.id:
            raise BundleError("A notebook ID does not match its file.")
        restored.add(book.id)
        atomic_write_json(workspace / "notebook" / path.name, data)
    if expected - restored:
        raise BundleError("The ZIP is missing a notebook.")
    # The manager rebuilds its derived index from these validated notebooks.
    return len(restored)


def restore_board(
    source: Path, workspace: Path, workspace_id: str, sessions: set[str], rebind: Callable
) -> int:
    from deeptutor.services.task_board import CreateCard, TaskBoard

    if not source.exists():
        return 0
    board = TaskBoard.model_validate(rebind(json.loads(source.read_bytes())))
    ids = {}
    for card in board.cards:
        if not card.id or card.id in ids:
            raise BundleError("Invalid task card ID.")
        CreateCard(title=card.title, note=card.note, due_date=card.due_date)
        # IDs are account-wide. Even repeated imports get disjoint cards.
        ids[card.id] = uuid5(NAMESPACE_URL, f"{workspace_id}:{card.id}").hex
        card.id = ids[card.id]
        card.workspace_id = workspace_id
    linked = set()
    for link in board.session_links:
        if (
            link.session_id not in sessions
            or link.session_id in linked
            or len(set(link.task_ids)) != len(link.task_ids)
            or not set(link.task_ids) <= ids.keys()
        ):
            raise BundleError("A task card link is missing or invalid.")
        linked.add(link.session_id)
        link.workspace_id = workspace_id
        link.task_ids = [ids[task] for task in link.task_ids]
    if board.cards:
        atomic_write_json(
            workspace / "task-board" / "portable.json",
            board.model_dump(mode="json", include={"cards", "session_links"}),
        )
    return len(board.cards)

"""Copy saved learning progress from an inspected, read-only workspace snapshot."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from deeptutor.services.workspace.migration_bundle import BundleError

# Use the destination schema and only these data tables. Schema migrations, leases,
# indexes and triggers belong to the application on the receiving machine.
_TABLES = (
    "mastery_paths",
    "mastery_detached_sessions",
    "mastery_path_sessions",
    "mastery_interactions",
    "mastery_events",
    "mastery_learning_evidence",
    "mastery_topic_meta",
    "mastery_topic_folders",
    "mastery_topic_memberships",
    "mastery_topic_sources",
    "reading_progress",
    "reading_activities",
    "mastery_review_strategies",
)


def restore_mastery(source: sqlite3.Connection, workspace: Path, rebind: Callable) -> int:
    from deeptutor.learning.models import LearningProgress
    from deeptutor.learning.storage import LearningStore

    tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "mastery_paths" not in tables:
        raise BundleError("Missing Mastery Path data.")
    database = LearningStore(workspace / "learning" / "mastery").db_path
    with closing(sqlite3.connect(database)) as target, target:
        target.execute("PRAGMA foreign_keys=ON")
        target.execute("BEGIN")
        target.execute("PRAGMA defer_foreign_keys=ON")
        for table in _TABLES:
            if table not in tables:
                continue
            existing = {row[1] for row in source.execute(f'PRAGMA table_info("{table}")')}
            columns = [
                row[1]
                for row in target.execute(f'PRAGMA table_info("{table}")')
                if row[1] in existing
            ]
            if not columns:
                raise BundleError("Unexpected Mastery Path schema.")
            names = ",".join(f'"{name}"' for name in columns)
            params = ",".join("?" for _ in columns)
            select = f'SELECT {names} FROM "{table}"'  # nosec B608 - application tables and columns
            insert = f'INSERT INTO "{table}" ({names}) VALUES ({params})'  # nosec B608 - bound values
            for row in source.execute(select):
                values = dict(zip(columns, row, strict=True))
                for key in columns:
                    if key.endswith("_json") and values[key]:
                        values[key] = json.dumps(
                            rebind(json.loads(values[key])), ensure_ascii=False
                        )
                if table == "mastery_paths":
                    state = LearningProgress.model_validate_json(values["state_json"])
                    if state.book_id != values["path_id"]:
                        raise BundleError("The learning path does not match its saved progress.")
                if table == "mastery_topic_sources" and values.get("kind") == "knowledge_base":
                    values["external_id"] = rebind({"kb_name": values["external_id"]})["kb_name"]
                target.execute(insert, tuple(values.values()))
        return target.execute("SELECT COUNT(*) FROM mastery_paths").fetchone()[0]

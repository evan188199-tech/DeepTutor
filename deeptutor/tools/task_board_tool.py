"""Chat tool for the task board of the workspace the conversation runs in."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from deeptutor.core.tool_protocol import BaseTool, ToolDefinition, ToolParameter, ToolResult
from deeptutor.services.task_board import (
    CreateCard,
    TaskCard,
    TaskStatus,
    UpdateCard,
    get_task_board_store,
    workspace_board,
)
from deeptutor.services.workspace.activity import workspace_writer
from deeptutor.services.workspace.context import current_workspace_id
from deeptutor.services.workspace.models import WorkspaceError

MAX_TASKS = 50


class _TaskItem(BaseModel):
    """One row of ``tasks``. The workspace is never the model's to choose."""

    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(default=None, description="update: the card id.")
    title: str | None = Field(default=None, description="create: required. At most 160 characters.")
    note: str | None = Field(default=None, description="Details, e.g. planned minutes.")
    due_date: str | None = Field(
        default=None, description='Local day, YYYY-MM-DD. On update, "" clears it.'
    )
    status: TaskStatus | None = Field(
        default=None, description="update only; a new task always starts as todo."
    )
    archived: bool | None = Field(default=None, description="update only.")

    def to_create(self) -> CreateCard:
        if self.id or self.archived or self.status not in (None, "todo"):
            raise ValueError("A new task takes only title, note and due_date; it starts as todo.")
        return CreateCard(
            title=self.title or "", note=self.note or "", due_date=self.due_date or None
        )

    def to_update(self) -> tuple[str, UpdateCard]:
        if not self.id:
            raise ValueError("Every update needs the id of an existing task.")
        # Some endpoints send null for each field the model left out, so null
        # means "unchanged" here and only an empty due_date clears the date.
        changes: dict[str, Any] = self.model_dump(exclude={"id"}, exclude_none=True)
        if not changes:
            raise ValueError(f"Nothing to change on task {self.id}.")
        if changes.get("due_date") == "":
            changes["due_date"] = None
        return self.id, UpdateCard.model_validate(changes)


def _row(card: TaskCard) -> dict[str, Any]:
    return card.model_dump(
        include={"id", "title", "note", "status", "due_date", "archived"}, exclude_none=True
    )


def _result(payload: dict[str, Any]) -> ToolResult:
    return ToolResult(content=json.dumps(payload, ensure_ascii=False))


class TaskBoardTool(BaseTool):
    """List, create and update the cards the learner sees on the Task Board."""

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="task_board",
            description=(
                "Read and write the learner's Task Board (任务看板) in the current workspace. "
                "When they ask to put a plan or to-dos on the board, create one card per task "
                "here; a note or the learning journal is not a substitute. New cards start as "
                "todo and appear on the board immediately. Write only what the learner asked "
                "for. Update cards by id, from the task context or action=list, rather than "
                "creating them again. Time slots go on the calendar, not here. Card status is "
                "not Mastery Path progress, which only a Study or Review session of that path "
                "can change."
            ),
            parameters=[
                ToolParameter(
                    name="action",
                    type="string",
                    description="What to do.",
                    enum=["list", "create", "update"],
                ),
                ToolParameter(
                    name="tasks",
                    type="array",
                    description="create / update: every card to write, saved all together.",
                    required=False,
                    items=_TaskItem.model_json_schema(),
                    max_items=MAX_TASKS,
                ),
                ToolParameter(
                    name="include_archived",
                    type="boolean",
                    description="list: also return archived cards.",
                    required=False,
                ),
            ],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        action = str(kwargs.get("action") or "").strip().lower()
        try:
            if action == "list":
                return await asyncio.to_thread(self._list, bool(kwargs.get("include_archived")))
            if action not in {"create", "update"}:
                raise ValueError("action must be list, create or update.")
            tasks = kwargs.get("tasks")
            if not isinstance(tasks, list) or not 1 <= len(tasks) <= MAX_TASKS:
                raise ValueError(f"{action} needs tasks: a list of 1 to {MAX_TASKS} items.")
            items = [_TaskItem.model_validate(task) for task in tasks]
            return await self._write(action, items)
        except KeyError as exc:
            reason = f"no task {exc.args[0]!r} on this workspace's board; use action=list for ids."
        except ValidationError as exc:
            reason = "; ".join(
                f"{'.'.join(map(str, error['loc'])) or 'task'}: {error['msg']}"
                for error in exc.errors(include_url=False)
            )
        except (ValueError, WorkspaceError, OSError, sqlite3.Error) as exc:
            reason = str(exc)
        return ToolResult(content=f"Task Board unchanged: {reason}", success=False)

    @staticmethod
    def _list(include_archived: bool) -> ToolResult:
        board = workspace_board(
            get_task_board_store(migrate_legacy=False).read(), current_workspace_id()
        )
        return _result(
            {"tasks": [_row(c) for c in board.cards if include_archived or not c.archived]}
        )

    @staticmethod
    @workspace_writer
    async def _write(action: str, items: list[_TaskItem]) -> ToolResult:
        store = get_task_board_store(migrate_legacy=False)
        workspace_id = current_workspace_id()
        if action == "update":
            changes = [item.to_update() for item in items]
            updated = await asyncio.to_thread(store.update_many, changes, workspace_id)
            return _result({"updated": [_row(card) for card in updated]})
        cards = [item.to_create() for item in items]
        created, existing = await asyncio.to_thread(store.create_many, cards, workspace_id)
        payload: dict[str, Any] = {"created": [_row(card) for card in created]}
        if existing:
            payload["already_on_board"] = [_row(card) for card in existing]
        return _result(payload)


__all__ = ["TaskBoardTool"]

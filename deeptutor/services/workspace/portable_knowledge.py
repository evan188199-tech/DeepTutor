"""Portable knowledge sources. Never activate an archive's indexes or connectors."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import quote, unquote

from deeptutor.services.file_io import atomic_write_json
from deeptutor.services.workspace.knowledge import qualified_kb_id
from deeptutor.services.workspace.migration_bundle import BundleError

_KEYS = {"knowledge_bases", "knowledgeBases", "kb_name", "kbName", "kb_names", "kbNames"}
_KB_URL = re.compile(
    r"""(?<![\w:/])/api/knowledge-bases/([^/?#\s"'<>\)\]\\]+)(?:/files/([^?#\s"'<>\)\]\\]+))?"""
)
_CATALOG = "kb_config.json"


def source_member(relative: str) -> bool:
    """Admit only original material, never an executable database or an old path mapping."""
    parts = relative.split("/")
    return relative == _CATALOG or (len(parts) >= 3 and parts[1] == "raw")


def _portable_entry(name: str, entry: dict) -> dict:
    allowed = {
        key: value
        for key, value in entry.items()
        if key in {"description", "created_at", "updated_at"} and isinstance(value, str)
    }
    provider = entry.get("rag_provider")
    if provider in ("llamaindex", "lightrag", "raganything"):
        allowed["rag_provider"] = provider
    return {**allowed, "name": name, "needs_reindex": True, "status": "needs_reindex"}


def catalog(root: Path) -> dict:
    """Read names as data only. All paths used for copying come from verified members."""
    path = root / _CATALOG
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        entries = value.get("knowledge_bases", {}) if isinstance(value, dict) else None
        if not isinstance(entries, dict):
            raise ValueError
        for name, entry in entries.items():
            if (
                not isinstance(entry, dict)
                or not name.strip()
                or name in {".", ".."}
                or any(ch in name for ch in "/\\:\0")
            ):
                raise ValueError
        return {name: _portable_entry(name, entry) for name, entry in entries.items()}
    except (ValueError, OSError) as exc:
        raise BundleError("The knowledge base catalog cannot be read.") from exc


def write_catalog(root: Path, entries: dict) -> None:
    atomic_write_json(root / _CATALOG, {"knowledge_bases": entries})


def references(value: object) -> Iterator[tuple[str, str]]:
    """The same reference rules drive dependency selection and preview validation."""
    if isinstance(value, dict):
        for key in _KEYS.intersection(value):
            refs = value[key]
            if refs:
                for ref in refs if isinstance(refs, list) else [refs]:
                    yield (ref if isinstance(ref, str) else "", "")
        if any(value.get(key) == "knowledge_base" for key in ("kind", "type")):
            ref = (
                value.get("kb_name")
                or value.get("kbName")
                or value.get("source_id")
                or value.get("ref_id")
                or value.get("id")
            )
            yield (ref if isinstance(ref, str) else "", "")
        for child in value.values():
            yield from references(child)
    elif isinstance(value, list):
        for item in value:
            yield from references(item)
    elif isinstance(value, str):
        for match in _KB_URL.finditer(value):
            yield unquote(match[1]), unquote(match[2] or "")


def chat_references(conn: sqlite3.Connection) -> set[str]:
    """Look at the actual exported conversations, including older citations."""
    result: set[str] = set()
    for query in (
        "SELECT preferences_json FROM sessions",
        "SELECT content,metadata_json,attachments_json,events_json FROM messages",
        "SELECT content,metadata_json FROM turn_events",
    ):
        for row in conn.execute(query):
            for value in row:
                if not isinstance(value, str) or not value:
                    continue
                if value.lstrip().startswith(("{", "[")):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        pass  # Plain chat text may start with a bracket.
                result.update(ref for ref, _ in references(value))
    return result


@dataclass
class KnowledgeSources:
    """Bind qualified IDs only to the original owning scope, never by suffix alone."""

    aliases: dict[str, str]
    documents: set[tuple[str, str]]

    @classmethod
    def inspect(cls, root: Path, plan: dict) -> KnowledgeSources:
        entries = catalog(root)
        documents: set[tuple[str, str]] = set()
        for path in root.glob("*/raw/**/*"):
            if not path.is_file():
                continue
            relative = path.relative_to(root)
            if len(relative.parts) >= 3 and relative.parts[1] == "raw":
                documents.add((relative.parts[0], "/".join(relative.parts[2:])))
        names = {name for name, _ in documents}
        if names - entries.keys():
            raise BundleError("Knowledge base sources are missing their catalog entries.")
        owner = plan.get("source_workspace_id", "")
        if not isinstance(owner, str):
            raise BundleError("Invalid source workspace identity.")
        prefix = plan.get("owned_kb_prefix", "")
        if prefix not in ("", "admin:kb:", "user:kb:"):
            raise BundleError("Invalid knowledge catalog ownership.")
        aliases: dict[str, str] = {}
        for name in names:
            aliases[name] = name
            aliases[qualified_kb_id(name, owner)] = name
            if prefix:
                aliases[prefix + name] = name
        return cls(aliases, documents)

    def missing(self, value: object) -> bool:
        for ref, document in references(value):
            name = self.aliases.get(ref)
            if not name or (document and (name, document) not in self.documents):
                return True
        return False

    def rebind(self, value: str, workspace_id: str, *, reference: bool = False) -> str:
        if reference and value in self.aliases:
            return qualified_kb_id(self.aliases[value], workspace_id)

        def replace(match: re.Match) -> str:
            name = self.aliases.get(unquote(match[1]))
            if not name:
                return match[0]
            target = quote(qualified_kb_id(name, workspace_id), safe="")
            return "/api/knowledge-bases/" + target + ("/files/" + match[2] if match[2] else "")

        return _KB_URL.sub(replace, value)

    def rebind_fields(self, value, workspace_id: str, *, reference: bool = False):
        if isinstance(value, str):
            return self.rebind(value, workspace_id, reference=reference)
        if isinstance(value, list):
            return [self.rebind_fields(x, workspace_id, reference=reference) for x in value]
        if isinstance(value, dict):
            is_kb = any(value.get(k) == "knowledge_base" for k in ("kind", "type"))
            return {
                k: self.rebind_fields(
                    v,
                    workspace_id,
                    reference=k in _KEYS or (is_kb and k in {"id", "source_id", "ref_id"}),
                )
                for k, v in value.items()
            }
        return value

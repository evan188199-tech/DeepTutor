"""Import of data-migration export ZIPs into a new workspace of another account."""

from __future__ import annotations

import asyncio
from collections import namedtuple
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import stat
import struct
import tempfile
import zipfile

from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from deeptutor.__version__ import __version__
from deeptutor.api.routers import attachments, sessions, workspace
from deeptutor.api.routers.auth import _install_request_workspace
from deeptutor.multi_user.models import CurrentUser, UserScope
from deeptutor.multi_user.paths import get_account_path_service, user_context
from deeptutor.services.path_service import get_path_service
from deeptutor.services.session import get_sqlite_session_store
from deeptutor.services.session.sqlite_store import SCHEMA_VERSION
from deeptutor.services.storage.attachment_store import get_attachment_store
from deeptutor.services.workspace import (
    ContentWorkspaceService,
    WorkspaceError,
    data_import,
    get_content_workspace_service,
    migration_bundle,
)
from deeptutor.services.workspace.activity import WorkspaceActivityMiddleware
from deeptutor.services.workspace.context import workspace_context
from deeptutor.services.workspace.data_import import import_bundle, preview_import
from deeptutor.services.workspace.data_migration import (
    assert_no_pending_recovery,
    export_data,
    export_path,
    operations,
    recover_operation,
)
from deeptutor.services.workspace.public import public_data_operation


def _user(tmp_path: Path, name: str) -> CurrentUser:
    return CurrentUser(name, name, "admin", UserScope("admin", name, tmp_path / name))


@pytest.fixture
def source(tmp_path, monkeypatch):
    """Export a workspace of account A once; return its ZIP bytes and identities."""
    monkeypatch.delenv("DEEPTUTOR_WORKSPACE_ROOT", raising=False)
    with user_context(_user(tmp_path, "alice")):
        get_account_path_service().ensure_all_directories()
        service = ContentWorkspaceService()
        workspace_id = service.create_workspace("Physics")["workspace_id"]
        with workspace_context(workspace_id):
            info = asyncio.run(_seed(service, workspace_id))
        operation = export_data(workspace_id, ["chat"])
        info["zip"] = export_path(operation["id"]).read_bytes()
        info["workspace_id"] = workspace_id
    return info


async def _seed(service: ContentWorkspaceService, workspace_id: str) -> dict:
    store = get_sqlite_session_store()
    session = await store.create_session("Kinematics")
    sid = session["id"]
    url = await get_attachment_store().put(
        session_id=sid, attachment_id="att1", filename="notes v1.txt", data=b"hello notes"
    )
    runtime = service.create_runtime_context(
        capability="chat", session_id=sid, turn_id="turn1", workspace_id=workspace_id
    )
    (Path(runtime.output_dir) / "plot.txt").write_text("plot", encoding="utf-8")
    item = service.publish(
        service.binding_by_id(workspace_id), [{"path": f"{runtime.logical_output_dir}/plot.txt"}]
    )[0]
    question = await store.add_message(
        sid, "user", "Explain", attachments=[{"type": "file", "url": url, "filename": "x"}]
    )
    first = await store.add_message(sid, "assistant", f"See {item.url}", parent_message_id=question)
    second = await store.add_message(sid, "assistant", "Alternative", parent_message_id=question)
    return {
        "session_id": sid,
        "attachment_url": url,
        "item_id": item.workspace_item_id,
        "messages": [question, first, second],
    }


@pytest.fixture
def importer(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPTUTOR_WORKSPACE_ROOT", raising=False)
    with user_context(_user(tmp_path, "bob")):
        get_account_path_service().ensure_all_directories()
        yield ContentWorkspaceService()


@pytest.fixture
def client(importer):
    async def select(request: Request):
        _install_request_workspace(request)

    app = FastAPI(dependencies=[Depends(select)])
    app.add_middleware(WorkspaceActivityMiddleware)
    app.include_router(sessions.router, prefix="/api/sessions")
    app.include_router(attachments.router, prefix="/files/attachments")
    app.include_router(workspace.settings_router, prefix="/api/settings/workspace")
    with TestClient(app) as test_client:
        yield test_client


def _entries(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


def _pack(entries: dict[str, bytes], extra: list[zipfile.ZipInfo] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
        for info in extra or []:
            archive.writestr(info, b"target")
    return buffer.getvalue()


def _rebuild(data: bytes, *, manifest=None, rehash: bool = True, **changes) -> bytes:
    """Apply entry changes, then optionally refresh their manifest checksums."""
    entries = _entries(data)
    entries.update(changes.get("put", {}))
    for name in changes.get("drop", ()):
        entries.pop(name)
    document = json.loads(entries["manifest.json"])
    if manifest is not None:
        manifest(document)
    if rehash:
        for name in changes.get("put", {}):
            store, _, relative = name.partition("/")
            if relative in document["sha256"].get(store, {}):
                document["sha256"][store][relative] = hashlib.sha256(entries[name]).hexdigest()
    entries["manifest.json"] = json.dumps(document).encode()
    return _pack(entries)


def _as_v1(data: bytes) -> bytes:
    def convert(document):
        for key in ("app_version", "session_backend", "created_at", "stores"):
            del document[key]
        document["version"] = 1

    return _rebuild(data, manifest=convert)


def _with_database(data: bytes, statements: str) -> bytes:
    """Edit the archived chat database and refresh its checksum."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "chat.db"
        path.write_bytes(_entries(data)["sessions/chat_history.db"])
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript(statements)
        content = path.read_bytes()
    return _rebuild(data, put={"sessions/chat_history.db": content})


def _codes(report: dict) -> set[str]:
    return {blocker["code"] for blocker in report["blockers"]}


def _upload(client: TestClient, data: bytes):
    return client.post(
        "/api/settings/workspace/data/import/preview",
        files={"file": ("export.zip", data, "application/zip")},
    )


def test_export_writes_manifest_v2_covering_every_file(source):
    entries = _entries(source["zip"])
    manifest = json.loads(entries["manifest.json"])
    assert manifest["version"] == 2
    assert manifest["app_version"] == __version__
    assert manifest["session_backend"] == "sqlite"
    assert manifest["stores"]["sessions"] == {"schema_version": SCHEMA_VERSION}
    assert set(manifest["stores"]) >= {"attachments", "outputs", "presentations", "chat"}
    listed = {
        f"{store}/{relative}": digest
        for store, files in manifest["sha256"].items()
        for relative, digest in files.items()
    }
    assert set(listed) == set(entries) - {"manifest.json"}
    for name, digest in listed.items():
        assert hashlib.sha256(entries[name]).hexdigest() == digest
    assert entries["sessions/chat_history.db"].startswith(b"SQLite format 3\x00")


@pytest.mark.parametrize("version", [1, 2])
def test_second_account_imports_into_new_workspace(source, importer, client, version):
    data = source["zip"] if version == 2 else _as_v1(source["zip"])
    existing = importer.create_workspace("Physics")
    response = _upload(client, data)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["blockers"] == []
    assert preview["manifest_version"] == version
    assert preview["conversation_count"] == 1
    assert preview["attachment_count"] == 1
    assert preview["app_version"] == (__version__ if version == 2 else None)

    confirm = {"preview_id": preview["preview_id"], "workspace_name": "Physics"}
    result = client.post("/api/settings/workspace/data/import", json=confirm)
    assert result.status_code == 200, result.text
    imported = result.json()
    assert client.post("/api/settings/workspace/data/import", json=confirm).json() == imported

    new_id = imported["workspace_id"]
    assert new_id not in {existing["workspace_id"], source["workspace_id"]}
    rows = {row["workspace_id"]: row for row in importer.list_workspaces()}
    assert rows[existing["workspace_id"]]["path"] != rows[new_id]["path"]
    assert rows[new_id]["display_name"] == "Physics"

    headers = {"X-DeepTutor-Workspace": new_id}
    session = client.get(f"/api/sessions/{source['session_id']}", headers=headers)
    assert session.status_code == 200, session.text
    messages = session.json()["messages"]
    assert [message["id"] for message in messages][:1] == source["messages"][:1]
    question, first, second = source["messages"]
    parents = {message["id"]: message.get("parent_message_id") for message in messages}
    assert parents.get(first, question) == question
    with workspace_context(new_id):
        with closing(sqlite3.connect(get_path_service().get_chat_history_db())) as conn:
            rows_db = conn.execute(
                "SELECT id, parent_message_id, content FROM messages ORDER BY id"
            ).fetchall()
            preferences = json.loads(
                conn.execute("SELECT preferences_json FROM sessions").fetchone()[0]
            )
        blob, item = importer.resolve_published_item(new_id, source["item_id"])
        assert blob.read_text(encoding="utf-8") == "plot"
        assert item.data_workspace_id == new_id
    assert [row[:2] for row in rows_db] == [(question, None), (first, question), (second, question)]
    assert f"/files/workspace-items/{new_id}/{source['item_id']}" in rows_db[1][2]
    assert source["workspace_id"] not in rows_db[1][2]
    assert preferences["workspace_id"] == new_id

    attachment = messages[0]["attachments"][0]["url"]
    assert f"dt_workspace={new_id}" in attachment
    download = client.get(attachment, headers=headers)
    assert download.status_code == 200
    assert download.content == b"hello notes"


def test_other_account_cannot_use_preview_and_expired_previews_are_removed(
    source, importer, tmp_path
):
    preview = preview_import(io.BytesIO(source["zip"]))
    with user_context(_user(tmp_path, "carol")):
        get_account_path_service().ensure_all_directories()
        with pytest.raises(WorkspaceError, match="not found"):
            import_bundle(preview["preview_id"], "Stolen")
    root = data_import._imports_root() / preview["preview_id"]
    record = json.loads((root / "preview.json").read_text(encoding="utf-8"))
    record["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    (root / "preview.json").write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(WorkspaceError, match="expired"):
        import_bundle(preview["preview_id"], "Late")
    assert not root.exists()
    assert len(importer.list_workspaces()) == 2  # only the built-in workspaces


def _raw(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo("placeholder")
    info.filename = name  # ZipInfo would turn a Windows separator into "/"
    return info


def _symlink(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    return info


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda data: data[: len(data) // 2], "not a readable ZIP"),
        (lambda data: _pack({**_entries(data), "../evil.txt": b"x"}), "unsafe path"),
        (lambda data: _pack({**_entries(data), "/etc/evil": b"x"}), "absolute path"),
        (lambda data: _pack({**_entries(data), "C:/evil": b"x"}), "absolute path"),
        (
            lambda data: _pack(_entries(data), [_raw("outputs\\..\\..\\evil")]),
            # Windows readers already turn the separator into "/".
            "separator|unsafe path",
        ),
        (lambda data: _pack({**_entries(data), "outputs/CON.txt": b"x"}), "not portable"),
        (lambda data: _pack(_entries(data), [_symlink("outputs/link")]), "symbolic link"),
        (
            lambda data: _pack({**_entries(data), "outputs/A.txt": b"1", "outputs/a.txt": b"2"}),
            "colliding",
        ),
        (
            lambda data: _rebuild(data, drop=["sessions/chat_history.db"]),
            "missing a file listed",
        ),
        (
            lambda data: _rebuild(
                data, rehash=False, put={"attachments/" + _attachment(data): b"tampered"}
            ),
            "does not match its checksum",
        ),
    ],
)
def test_unsafe_or_damaged_zip_is_rejected_without_leftovers(source, importer, mutate, message):
    with pytest.raises(WorkspaceError, match=message):
        preview_import(io.BytesIO(mutate(source["zip"])))
    assert list(data_import._imports_root().iterdir()) == []
    assert len(importer.list_workspaces()) == 2


def _attachment(data: bytes) -> str:
    name = next(name for name in _entries(data) if name.startswith("attachments/"))
    return name.split("/", 1)[1]


@pytest.mark.parametrize(
    ("limit", "value", "message"),
    [("MAX_ENTRIES", 3, "entries"), ("MAX_UNCOMPRESSED_BYTES", 1000, "4 GiB")],
)
def test_entry_and_size_caps(source, importer, monkeypatch, limit, value, message):
    monkeypatch.setattr(migration_bundle, limit, value)
    with pytest.raises(WorkspaceError, match=message):
        preview_import(io.BytesIO(source["zip"]))


def test_upload_and_disk_space_limits(source, importer, client, monkeypatch):
    monkeypatch.setattr(data_import, "MAX_UPLOAD_BYTES", 100)
    with pytest.raises(WorkspaceError, match="larger than 1 GiB"):
        preview_import(io.BytesIO(source["zip"]))
    monkeypatch.undo()
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(migration_bundle.shutil, "disk_usage", lambda _path: usage(1, 1, 0))
    # The upload spool is checked before the body is read...
    response = _upload(client, source["zip"])
    assert response.status_code == 507
    assert "disk space" in response.json()["detail"]
    # ...and the extraction target before anything is extracted.
    with pytest.raises(WorkspaceError, match="disk space"):
        preview_import(io.BytesIO(source["zip"]))
    assert not any(get_account_path_service().get_runtime_state_dir().glob("data-imports/*"))


def test_unlisted_files_are_ignored(source, importer):
    data = _pack({**_entries(source["zip"]), "outputs/extra.txt": b"unlisted", "notes.txt": b"x"})
    preview = preview_import(io.BytesIO(data))
    assert preview["blockers"] == []
    result = import_bundle(preview["preview_id"], "Imported")
    root = Path(
        next(
            row["path"]
            for row in importer.list_workspaces()
            if row["workspace_id"] == result["workspace_id"]
        )
    )
    assert not (root / "outputs" / "extra.txt").exists()
    assert not (root / "notes.txt").exists()


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda data: _rebuild(data, manifest=lambda m: m.update(app_version="99.0")), "newer_app"),
        (
            lambda data: _rebuild(
                data, manifest=lambda m: m["stores"].update(sessions={"schema_version": 99})
            ),
            "newer_schema",
        ),
        (lambda data: _with_database(data, "PRAGMA user_version = 99;"), "newer_schema"),
        (
            lambda data: _pack({**_entries(data), "pocketbase.json": b"{}"}),
            "pocketbase_bundle",
        ),
        (
            lambda data: _rebuild(data, manifest=lambda m: m.update(session_backend="pocketbase")),
            "pocketbase_bundle",
        ),
    ],
)
def test_incompatible_bundles_are_blocked(source, importer, change, code):
    preview = preview_import(io.BytesIO(change(source["zip"])))
    assert code in _codes(preview)
    with pytest.raises(WorkspaceError, match="cannot be imported"):
        import_bundle(preview["preview_id"], "Blocked")
    assert len(importer.list_workspaces()) == 2


def test_pocketbase_destination_is_not_supported(source, importer, monkeypatch):
    preview = preview_import(io.BytesIO(source["zip"]))
    monkeypatch.setattr(data_import, "_backend", lambda: "pocketbase")
    with pytest.raises(WorkspaceError, match="PocketBase"):
        import_bundle(preview["preview_id"], "Remote")
    assert "pocketbase_destination" in _codes(preview_import(io.BytesIO(source["zip"])))
    assert len(importer.list_workspaces()) == 2


@pytest.mark.parametrize(
    ("statements", "code"),
    [
        (
            """UPDATE sessions SET preferences_json = '{"knowledge_bases": ["physics"]}';""",
            "knowledge_base",
        ),
        (
            """UPDATE sessions SET preferences_json =
                '{"workspace_dependencies": {"kb_name": "physics"}}';""",
            "knowledge_base",
        ),
        (
            """UPDATE messages SET metadata_json =
                '{"sources": [{"type": "rag", "kb_name": "physics"}]}' WHERE role = 'assistant';""",
            "knowledge_base",
        ),
        (
            """INSERT INTO sessions (id, title, created_at, updated_at, preferences_json)
                VALUES ('rag', 'Cited', 0, 0, '{"knowledge_bases": ["physics"]}');
               UPDATE sessions SET preferences_json = '{"history_references": ["rag"]}'
                WHERE id != 'rag';""",
            "knowledge_base",
        ),
        (
            """INSERT INTO turns (id, session_id, status, created_at, updated_at)
                SELECT 'live', id, 'running', 0, 0 FROM sessions;""",
            "active_turn",
        ),
    ],
)
def test_unsupported_conversations_block_the_whole_import(source, importer, statements, code):
    preview = preview_import(io.BytesIO(_with_database(source["zip"], statements)))
    blocker = next(row for row in preview["blockers"] if row["code"] == code)
    assert "Kinematics" in blocker["conversations"]
    with pytest.raises(WorkspaceError, match="cannot be imported"):
        import_bundle(preview["preview_id"], "Blocked")


def test_missing_attachment_blocks_import(source, importer):
    def drop(document):
        document["sha256"]["attachments"] = {}

    name = "attachments/" + _attachment(source["zip"])
    data = _rebuild(source["zip"], manifest=drop, drop=[name])
    preview = preview_import(io.BytesIO(data))
    assert _codes(preview) == {"missing_attachment"}
    assert preview["blockers"][0]["conversations"] == ["Kinematics"]


def test_guardian_managed_learner_cannot_import(source, client, monkeypatch):
    monkeypatch.setattr(workspace, "current_learning_policy", lambda: {"allowed": []})
    assert _upload(client, source["zip"]).status_code == 403
    response = client.post(
        "/api/settings/workspace/data/import",
        json={"preview_id": "0" * 32, "workspace_name": "Mine"},
    )
    assert response.status_code == 403


@pytest.mark.parametrize("crash_after", ["build", "register"])
def test_interrupted_import_recovers_only_the_new_workspace(
    source, importer, monkeypatch, crash_after
):
    keep = importer.create_workspace("Keep")
    keep_marker = Path(keep["path"]) / "outputs" / "keep.txt"
    keep_marker.write_text("keep", encoding="utf-8")
    with workspace_context(""):
        default_db = get_account_path_service().get_chat_history_db()
        asyncio.run(get_sqlite_session_store().create_session("Default chat"))
    before = default_db.read_bytes()
    preview = preview_import(io.BytesIO(source["zip"]))

    if crash_after == "build":
        original = data_import._build

        def crash(*args):
            original(*args)
            raise KeyboardInterrupt("simulated process termination")

        monkeypatch.setattr(data_import, "_build", crash)
    else:
        original = ContentWorkspaceService.register_imported_workspace

        def crash(self, *args):
            original(self, *args)
            raise KeyboardInterrupt("simulated process termination")

        monkeypatch.setattr(ContentWorkspaceService, "register_imported_workspace", crash)
    with pytest.raises(KeyboardInterrupt):
        import_bundle(preview["preview_id"], "Partial")
    monkeypatch.undo()

    pending = next(row for row in operations() if row.get("kind") == "import")
    assert pending["status"] == "preparing"
    with pytest.raises(WorkspaceError, match="needs recovery"):
        assert_no_pending_recovery()
    plan = pending["plan"]
    assert Path(plan["stage"]).exists() or Path(plan["root"]).exists()

    assert recover_operation(pending["id"])["status"] == "recovered"
    assert not Path(plan["stage"]).exists()
    assert not Path(plan["root"]).exists()
    assert {row["workspace_id"] for row in get_content_workspace_service().list_workspaces()} == {
        row["workspace_id"] for row in importer.list_workspaces()
    }
    assert plan["workspace_id"] not in {row["workspace_id"] for row in importer.list_workspaces()}
    assert keep_marker.read_text(encoding="utf-8") == "keep"
    assert default_db.read_bytes() == before
    assert_no_pending_recovery(reject_unreadable=True)
    # The preview stays usable after recovery.
    assert import_bundle(preview["preview_id"], "Retry")["conversation_count"] == 1


def test_import_history_hides_server_folders_from_non_admins(source, importer, tmp_path):
    preview = preview_import(io.BytesIO(source["zip"]))
    import_bundle(preview["preview_id"], "Imported")
    plan = next(row for row in operations() if row.get("kind") == "import")["plan"]
    member = CurrentUser("bob", "bob", "user", UserScope("user", "bob", tmp_path / "bob"))
    with user_context(member):
        public = public_data_operation({"operations": [{"kind": "import", "plan": plan}]})
    assert public["operations"][0]["plan"] == {
        key: value for key, value in plan.items() if key not in {"root", "stage"}
    }


def test_failed_import_cleans_up_by_itself(source, importer, monkeypatch):
    preview = preview_import(io.BytesIO(source["zip"]))

    def fail(*_args):
        raise WorkspaceError("disk vanished")

    monkeypatch.setattr(ContentWorkspaceService, "register_imported_workspace", fail)
    with pytest.raises(WorkspaceError, match="disk vanished"):
        import_bundle(preview["preview_id"], "Broken")
    row = next(row for row in operations() if row.get("kind") == "import")
    assert row["status"] == "failed"
    assert not Path(row["plan"]["root"]).exists()
    assert_no_pending_recovery(reject_unreadable=True)


def _database(data: bytes) -> bytes:
    return _entries(data)["sessions/chat_history.db"]


def _with_method(data: bytes, name: str, method: int) -> bytes:
    """Set the central-directory compression method of one entry."""
    encoded = name.encode()
    position = data.find(b"PK\x01\x02")
    while data[position + 46 : position + 46 + len(encoded)] != encoded:
        position = data.find(b"PK\x01\x02", position + 4)
    return data[: position + 10] + struct.pack("<H", method) + data[position + 12 :]


def _bad_page_size(data: bytes) -> bytes:
    database = bytearray(_database(data))
    database[16:18] = struct.pack(">H", 1000)  # not a power of two
    return _rebuild(data, put={"sessions/chat_history.db": bytes(database)})


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda data: _rebuild(data, put={"sessions/chat_history.db": b"plain text" * 512}),
            "database in the ZIP is damaged",
        ),
        (_bad_page_size, "database in the ZIP is damaged"),
        (
            lambda data: _with_method(
                _pack({**_entries(data), "outputs/deflate64.bin": b"x"}),
                "outputs/deflate64.bin",
                9,  # Deflate64, which zipfile cannot read
            ),
            "unsupported compression method",
        ),
        (
            lambda data: _with_database(
                data,
                """CREATE TABLE copy AS SELECT * FROM sessions;
                   DROP TABLE sessions;
                   CREATE TABLE sessions AS SELECT * FROM copy UNION ALL SELECT * FROM copy;
                   DROP TABLE copy;""",
            ),
            "inconsistent",
        ),
    ],
)
def test_malformed_content_is_a_clean_preview_error(source, importer, client, mutate, message):
    response = _upload(client, mutate(source["zip"]))
    assert response.status_code == 409, response.text
    assert message in response.json()["detail"]
    assert list(data_import._imports_root().iterdir()) == []
    assert len(importer.list_workspaces()) == 2


def _zip64_end(entries: int) -> bytes:
    record = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, entries, entries, 0, 0)
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, 0, 1)
    end = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
    return record + locator + end


def _undercount(data: bytes) -> bytes:
    end = data.rfind(b"PK\x05\x06")
    return data[: end + 8] + struct.pack("<2H", 1, 1) + data[end + 12 :]


@pytest.mark.parametrize(
    ("archive", "limit"),
    [
        (lambda data: _zip64_end(200_000), None),
        # A directory holding more records than its end record admits.
        (_undercount, 3),
    ],
)
def test_entry_cap_holds_before_the_directory_is_parsed(
    source, importer, monkeypatch, archive, limit
):
    data = archive(source["zip"])
    if limit:
        monkeypatch.setattr(migration_bundle, "MAX_ENTRIES", limit)

    def unexpected(*_args, **_kwargs):
        raise AssertionError("the archive was parsed")

    monkeypatch.setattr(data_import.zipfile, "ZipFile", unexpected)
    with pytest.raises(WorkspaceError, match="entries"):
        preview_import(io.BytesIO(data))
    assert list(data_import._imports_root().iterdir()) == []


def test_a_new_preview_replaces_unconfirmed_ones(source, importer):
    done = preview_import(io.BytesIO(source["zip"]))
    import_bundle(done["preview_id"], "Done")
    first = preview_import(io.BytesIO(source["zip"]))
    second = preview_import(io.BytesIO(source["zip"]))
    kept = {path.name for path in data_import._imports_root().iterdir()}
    # The confirmed preview keeps its small result so a repeated confirm still answers.
    assert kept == {done["preview_id"], second["preview_id"]}
    with pytest.raises(WorkspaceError, match="not found"):
        import_bundle(first["preview_id"], "Old")
    assert import_bundle(done["preview_id"], "Done")["workspace_name"] == "Done"


def test_startup_sweep_removes_expired_previews(source, importer):
    expired = preview_import(io.BytesIO(source["zip"]))
    root = data_import._imports_root() / expired["preview_id"]
    record = json.loads((root / "preview.json").read_text(encoding="utf-8"))
    record["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    (root / "preview.json").write_text(json.dumps(record), encoding="utf-8")
    data_import.sweep_expired_previews()
    assert not root.exists()


def test_confirm_after_a_crash_before_the_preview_was_updated(source, importer):
    preview = preview_import(io.BytesIO(source["zip"]))
    result = import_bundle(preview["preview_id"], "Once")
    path = data_import._imports_root() / preview["preview_id"] / "preview.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    del record["result"]  # the process died after completing the journal
    path.write_text(json.dumps(record), encoding="utf-8")
    assert import_bundle(preview["preview_id"], "Once") == result
    assert len(importer.list_workspaces()) == 3


def test_counts_cover_only_imported_conversations(source, importer):
    data = _with_database(
        source["zip"],
        """INSERT INTO messages (session_id, role, content, created_at)
            VALUES ('gone', 'user', 'orphan', 0);""",
    )
    preview = preview_import(io.BytesIO(data))
    assert preview["blockers"] == []
    assert preview["message_count"] == len(source["messages"])


def test_import_keeps_only_categories_linked_to_imported_sessions(source, importer):
    data = _with_database(
        source["zip"],
        """
        INSERT INTO notebook_entries
            (id, session_id, origin_ref, question_id, question, created_at, updated_at)
        VALUES (1, (SELECT id FROM sessions), 'kept', 'q1', 'Kept?', 0, 0),
               (2, NULL, 'detached', 'q2', 'Detached?', 0, 0);
        INSERT INTO notebook_categories (id, name, created_at)
        VALUES (1, 'Shared', 0), (2, 'Detached only', 0);
        INSERT INTO notebook_entry_categories (entry_id, category_id)
        VALUES (1, 1), (2, 1), (2, 2);
        """,
    )
    preview = preview_import(io.BytesIO(data))
    result = import_bundle(preview["preview_id"], "Imported")
    with workspace_context(result["workspace_id"]):
        with closing(sqlite3.connect(get_path_service().get_chat_history_db())) as conn:
            assert conn.execute("SELECT id FROM notebook_entries").fetchall() == [(1,)]
            assert conn.execute("SELECT name FROM notebook_categories").fetchall() == [("Shared",)]
            links = conn.execute("SELECT entry_id, category_id FROM notebook_entry_categories")
            assert links.fetchall() == [(1, 1)]


def test_each_newer_store_is_reported_by_name(source, importer):
    def newer(document):
        for store in ("sessions", "chat"):
            document["stores"][store] = {"schema_version": 99}

    preview = preview_import(io.BytesIO(_rebuild(source["zip"], manifest=newer)))
    stores = [row["store"] for row in preview["blockers"] if row["code"] == "newer_schema"]
    assert sorted(stores) == ["chat", "sessions"]


def _seed_portable_kb(name, payload):
    paths = get_path_service()
    root = paths.get_knowledge_bases_root()
    folder = root / name / "raw"
    folder.mkdir(parents=True)
    (folder / "field notes.txt").write_bytes(payload)
    (root / name / "rag_storage").mkdir()
    (root / name / "rag_storage" / "index.bin").write_bytes(b"old index")
    (root / "kb_config.json").write_text(
        json.dumps(
            {
                "knowledge_bases": {
                    name: {
                        "name": name,
                        "description": "Study",
                        "status": "ready",
                        "linked_folders": [{"path": "/old/home"}],
                        "api_key": "not-portable",
                    }
                }
            }
        ),
        encoding="utf-8",
    )


def test_import_reopens_own_knowledge_offline_without_reusing_same_name(
    tmp_path, source, importer, client
):
    from urllib.parse import quote

    from deeptutor.api.routers import knowledge
    from deeptutor.services.workspace.knowledge import qualified_kb_id

    name = "Thermal 中文"
    old = source["workspace_id"]
    ref = qualified_kb_id(name, old)
    with user_context(_user(tmp_path, "alice")):
        with workspace_context(old):
            _seed_portable_kb(name, b"alice-original")
            with closing(sqlite3.connect(get_path_service().get_chat_history_db())) as conn, conn:
                conn.execute(
                    "UPDATE sessions SET preferences_json=?",
                    (json.dumps({"knowledge_bases": [ref]}),),
                )
                conn.execute(
                    "UPDATE messages SET content=? WHERE role='user'",
                    (
                        f"/api/knowledge-bases/{quote(ref, safe='')}/files/field%20notes.txt?dt_workspace={old}",
                    ),
                )
        zip_data = export_path(export_data(old, ["chat"])["id"]).read_bytes()
    entries = _entries(zip_data)
    assert b"not-portable" not in entries["knowledge_bases/kb_config.json"]
    assert not any("rag_storage" in p or p.startswith("parse_cache/") for p in entries)
    assert str(tmp_path).encode() not in entries["manifest.json"]
    foreign = qualified_kb_id(name, "ws_" + "1" * 32)
    edited = _with_database(
        zip_data,
        "UPDATE sessions SET preferences_json='"
        + json.dumps({"knowledge_bases": [foreign]})
        + "';",
    )
    assert "knowledge_base" in _codes(preview_import(io.BytesIO(edited)))
    with workspace_context(""):
        _seed_portable_kb(name, b"other-account")
    report = preview_import(io.BytesIO(zip_data))
    assert not report["blockers"], report
    assert report["knowledge_bases"] == [name]
    assert "knowledge_rebuild" in [warning["code"] for warning in report["warnings"]]
    wid = import_bundle(report["preview_id"], "Restored")["workspace_id"]
    new_ref = qualified_kb_id(name, wid)
    with workspace_context(wid):
        paths = get_path_service()
        kb = paths.get_knowledge_bases_root()
        assert (kb / name / "raw" / "field notes.txt").read_bytes() == b"alice-original"
        config = json.loads((kb / "kb_config.json").read_text())["knowledge_bases"][name]
        assert config["needs_reindex"] and "linked_folders" not in config
        with closing(sqlite3.connect(paths.get_chat_history_db())) as conn:
            assert json.loads(conn.execute("SELECT preferences_json FROM sessions").fetchone()[0])[
                "knowledge_bases"
            ] == [new_ref]
            url = conn.execute("SELECT content FROM messages WHERE role='user'").fetchone()[0]
            assert old not in url and quote(new_ref, safe="") in url
    client.app.include_router(knowledge.router, prefix="/api")
    response = client.get(url, headers={"X-DeepTutor-Workspace": wid})
    assert response.status_code == 200, response.text
    assert response.content == b"alice-original"
    with workspace_context(""):
        assert (
            get_path_service().get_knowledge_bases_root() / name / "raw" / "field notes.txt"
        ).read_bytes() == b"other-account"
    missing = _rebuild(
        zip_data,
        manifest=lambda doc: doc["sha256"].update(
            knowledge_bases={"kb_config.json": doc["sha256"]["knowledge_bases"]["kb_config.json"]}
        ),
        drop={"knowledge_bases/" + name + "/raw/field notes.txt"},
    )
    assert "knowledge_base" in _codes(preview_import(io.BytesIO(missing)))


def test_offline_progress_is_scoped_reopenable_and_never_resumes_workers(
    tmp_path, source, importer, client
):
    from deeptutor.learning.models import LearningProgress
    from deeptutor.learning.storage import LearningStore
    from deeptutor.services.notebook.service import NotebookManager
    from deeptutor.services.task_board import (
        CreateCard,
        LinkStatus,
        LinkTasks,
        UpdateCard,
        get_task_board_store,
        workspace_board,
    )

    old, sid = source["workspace_id"], source["session_id"]
    with user_context(_user(tmp_path, "alice")):
        board = get_task_board_store()
        board.create(CreateCard(title="Private to another workspace"), "")
        board.create(CreateCard(title="复习", due_date="2027-02-01"), old, card_id="task")
        board.update("task", UpdateCard(status="doing"), workspace_id=old)
        board.link_tasks(sid, LinkTasks(workspace_id=old, task_ids=["task"]))
        board.link_status(sid, LinkStatus(workspace_id=old, enabled=False))
        with workspace_context(old):
            notebook = NotebookManager().create_notebook("笔记")
            store = LearningStore()
            store.save(
                LearningProgress(book_id="path", name="力学", mastery_levels={"speed": 0.75})
            )
            with closing(sqlite3.connect(store.db_path)) as conn, conn:
                conn.execute("INSERT INTO mastery_path_leases VALUES ('path',?,'turn1',1)", (sid,))
                conn.execute(
                    "CREATE TRIGGER old_trigger AFTER UPDATE ON mastery_paths BEGIN SELECT 1; END"
                )
            db = get_path_service().get_chat_history_db()
            store = get_sqlite_session_store()
            jobs = {
                status: asyncio.run(store.create_session(status))["id"]
                for status in ("queued", "running", "waiting_input")
            }
            with closing(sqlite3.connect(db)) as conn, conn:
                for status, session in jobs.items():
                    conn.execute(
                        "INSERT INTO turns(id,session_id,status,created_at,updated_at,owner_id) VALUES (?,?,?,1,2,'worker')",
                        (status, session, status),
                    )
        selected = ["chat", "notebook", "learning"]
        assert "task_board/board.json" not in _entries(
            export_path(export_data(old, selected)["id"]).read_bytes()
        )
        data = export_path(export_data(old, selected, include_task_board=True)["id"]).read_bytes()
        assert b"Private to another" not in _entries(data)["task_board/board.json"]
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM turns WHERE status='running' AND owner_id='worker'"
            ).fetchone() == (1,)

    get_task_board_store().create(CreateCard(title="Existing"), "", card_id="task")
    with pytest.raises(WorkspaceError, match="learning module"):
        preview_import(io.BytesIO(data))
    response = _upload(client, data)
    assert response.status_code == 200, response.text
    report = response.json()
    assert not report["blockers"], report
    assert (
        report["task_count"],
        report["notebook_count"],
        report["mastery_count"],
        report["interrupted_count"],
    ) == (1, 1, 1, 3)
    assert "interrupted" in [w["code"] for w in report["warnings"]]
    response = client.post(
        "/api/settings/workspace/data/import",
        json={"preview_id": report["preview_id"], "workspace_name": "New"},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result == import_bundle(report["preview_id"], "New")
    assert {item["id"] for item in result["interrupted_sessions"]} == set(jobs.values())
    wid = result["workspace_id"]
    with workspace_context(wid):
        assert NotebookManager().list_notebooks()[0]["id"] == notebook["id"]
        restored = LearningStore()
        assert restored.load("path").mastery_levels == {"speed": 0.75}
        with closing(sqlite3.connect(restored.db_path)) as conn:
            assert not conn.execute("SELECT * FROM mastery_path_leases").fetchall()
            assert not conn.execute(
                "SELECT name FROM sqlite_master WHERE name='old_trigger'"
            ).fetchall()
        with closing(sqlite3.connect(get_path_service().get_chat_history_db())) as conn:
            assert conn.execute(
                "SELECT DISTINCT status,owner_id,failure_code FROM turns"
            ).fetchall() == [("cancelled", "", "migration_interrupted")]
    account = get_task_board_store().read()
    assert workspace_board(account, "").cards[0].title == "Existing"
    local = workspace_board(account, wid)
    assert len(local.cards) == 1
    card = local.cards[0]
    assert (card.title, card.status, card.due_date) == ("复习", "doing", "2027-02-01")
    assert card.id != "task" and local.session_links[0].task_ids == [card.id]
    assert (
        local.session_links[0].session_id == sid and not local.session_links[0].status_link_enabled
    )
    assert get_task_board_store().read() == account
    document = json.loads(_entries(data)["task_board/board.json"])
    document["session_links"][0]["task_ids"] = ["missing"]
    bad = _rebuild(data, put={"task_board/board.json": json.dumps(document).encode()})
    response = _upload(client, bad)
    assert response.status_code == 409 and "task card link" in response.text
    assert get_task_board_store().read() == account


def test_chat_export_finds_historical_citations_without_packing_unrelated_sources(
    tmp_path, source, importer
):
    with user_context(_user(tmp_path, "alice")):
        old = source["workspace_id"]
        with workspace_context(old):
            _seed_portable_kb("Past", b"used")
            paths = get_path_service()
            root = paths.get_knowledge_bases_root()
            other = root / "Other" / "raw"
            other.mkdir(parents=True)
            (other / "other.txt").write_bytes(b"other")
            config = root / "kb_config.json"
            raw = json.loads(config.read_text())
            raw["knowledge_bases"]["Other"] = {}
            config.write_text(json.dumps(raw))
            with closing(sqlite3.connect(paths.get_chat_history_db())) as conn, conn:
                conn.execute(
                    "UPDATE messages SET content='/api/knowledge-bases/Past/files/field%20notes.txt' WHERE role='user'"
                )
        chat = export_path(export_data(old, ["chat"])["id"]).read_bytes()
        complete = export_path(export_data(old, ["knowledge_bases"])["id"]).read_bytes()
    assert not any("Other/" in path for path in _entries(chat))
    assert preview_import(io.BytesIO(chat))["knowledge_bases"] == ["Past"]
    preview = preview_import(io.BytesIO(complete))
    assert preview["knowledge_bases"] == ["Other", "Past"]
    assert not preview["blockers"]
    wid = import_bundle(preview["preview_id"], "Sources")["workspace_id"]
    with workspace_context(wid):
        assert (
            get_path_service().get_knowledge_bases_root() / "Other" / "raw" / "other.txt"
        ).read_bytes() == b"other"


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [False, True])
async def test_transfer_preserves_research_confirmation_and_blocks_unverified_restart(
    tmp_path, source, importer, completed
):
    from deeptutor.services.session.protocol import (
        HIDDEN_SUBMISSION_PREFIX,
        ResearchAttempt,
        ResearchOutlineRejected,
    )

    sid = source["session_id"]
    old = source["workspace_id"]
    digest = f"{HIDDEN_SUBMISSION_PREFIX}digest"
    with user_context(_user(tmp_path, "alice")):
        with workspace_context(old):
            store = get_sqlite_session_store()
            outline = await store.add_message(
                sid,
                "assistant",
                "Outline",
                capability="deep_research",
                events=[
                    {
                        "type": "result",
                        "metadata": {
                            "outline_preview": True,
                            "topic": "Physics",
                            "sub_topics": [{"title": "Motion", "overview": "Speed"}],
                        },
                    }
                ],
            )
            await store.reserve_submission("first", digest, sid)
            turn = await store.begin_turn(
                sid,
                "deep_research",
                submission_id="first",
                research_attempt=ResearchAttempt(outline),
            )
            if completed:
                await store.update_turn_status(turn["id"], "completed")
            await store.retire_submission(sid, "withdrawn")
        data = export_path(export_data(old, ["chat"])["id"]).read_bytes()
    report = preview_import(io.BytesIO(data))
    assert not report["blockers"]
    wid = import_bundle(report["preview_id"], "Research")["workspace_id"]
    with workspace_context(wid):
        store = get_sqlite_session_store()
        assert (await store.submission_status(sid, "withdrawn"))["state"] == "retired"
        attempts = await store.outline_attempts(sid, outline)
        assert len(attempts) == 1 and attempts[0]["submission_id"] == "first"
        assert (
            attempts[0]["turn"]["id"] == turn["id"] and attempts[0]["execution_ended"] is completed
        )
        messages = (await store.get_session_with_messages(sid))["messages"]
        assert next(m for m in messages if m["id"] == outline)["events"][0]["metadata"][
            "outline_preview"
        ]
        await store.reserve_submission("second", digest, sid)
        with pytest.raises(ResearchOutlineRejected):
            await store.begin_turn(
                sid,
                "deep_research",
                submission_id="second",
                research_attempt=ResearchAttempt(outline),
            )
        confirmed = ResearchAttempt(outline, "first")
        if completed:
            restarted = await store.begin_turn(
                sid, "deep_research", submission_id="second", research_attempt=confirmed
            )
            assert restarted["id"] != turn["id"]
        else:
            with pytest.raises(ResearchOutlineRejected, match="may still be running"):
                await store.begin_turn(
                    sid, "deep_research", submission_id="second", research_attempt=confirmed
                )


def test_export_rebinds_only_owned_legacy_catalog_references(tmp_path, source, importer):
    with user_context(_user(tmp_path, "alice")):
        with workspace_context(""):
            _seed_portable_kb("Legacy", b"mine")

            async def create():
                store = get_sqlite_session_store()
                session = await store.create_session("Legacy")
                await store.update_session_preferences(
                    session["id"], {"knowledge_bases": ["admin:kb:Legacy"]}
                )

            asyncio.run(create())
        data = export_path(export_data("", ["chat"])["id"]).read_bytes()
    foreign = _rebuild(data, manifest=lambda doc: doc["plan"].update(owned_kb_prefix="user:kb:"))
    assert "knowledge_base" in _codes(preview_import(io.BytesIO(foreign)))
    report = preview_import(io.BytesIO(data))
    assert not report["blockers"] and report["knowledge_bases"] == ["Legacy"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary", ["block_1", "parallel", "plan", "intro", "section1", "conclusion"]
)
async def test_research_handoff_runs_paid_steps_once(
    tmp_path, source, importer, monkeypatch, boundary
):
    """Two accounts, real ZIP import, guarded turns, provider calls replaced with a ledger."""
    from unittest.mock import AsyncMock

    from deeptutor.agents.research.capability import DeepResearchCapability
    from deeptutor.agents.research.pipeline import (
        ReportOutline,
        ReportSectionPlan,
        ResearchedBlock,
        ResearchPipeline,
    )
    from deeptutor.core.context import UnifiedContext
    from deeptutor.runtime.stream_bus import StreamBus
    from deeptutor.services.session.protocol import (
        HIDDEN_SUBMISSION_PREFIX,
        ResearchAttempt,
        ResearchOutlineRejected,
    )
    from deeptutor.services.workspace.data_migration import discover
    from deeptutor.services.workspace.research_transfer import pause

    sid = source["session_id"]
    wid = source["workspace_id"]
    receiver = discover()["receiver_code"]
    calls = []
    digest = HIDDEN_SUBMISSION_PREFIX + "digest"

    def charge(name):
        assert name not in calls
        calls.append(name)
        if name == boundary or (name == "block_1" and boundary == "parallel"):
            (row,) = discover(wid)["research"]
            assert pause(wid, row["id"])["state"] == "pausing"

    async def block(self, *, block, queue, citations, **kw):
        queue.mark_researching(block.block_id)
        if block.block_id == "block_1":
            queue.add_block("Appended", "New evidence")
            citations.restore_checkpoint(
                {
                    "citations": {"CIT-1-01": {"title": "Test source"}},
                    "counters": {"plan_counter": 0, "block_counters": {"1": 1}},
                }
            )
        charge(block.block_id)
        queue.mark_completed(block.block_id)
        return ResearchedBlock(block, "Evidence " + block.block_id)

    async def plan(self, *, blocks, **kw):
        assert [item.knowledge for item in blocks] == [
            "Evidence block_1",
            "Evidence block_2",
            "Evidence block_3",
        ]
        charge("plan")
        return ReportOutline(
            "Motion",
            tuple(
                ReportSectionPlan(str(i), f"Topic {i}", "intent", (f"block_{i}",)) for i in (1, 2)
            ),
        )

    async def intro(self, **kw):
        charge("intro")
        return "## 1. Introduction\n\nStart."

    async def section(self, *, section_index, citations, topic, **kw):
        assert topic == "Original topic"
        assert citations.get_all_citations()["CIT-1-01"]["title"] == "Test source"
        charge(f"section{section_index}")
        return f"## {section_index + 1}. Section {section_index}\n\nText {section_index}."

    async def conclusion(self, *, section_bodies, **kw):
        assert len(section_bodies) == 2
        charge("conclusion")
        return "## 4. Conclusion\n\nEnd."

    def fake_client(self):
        self.execution_mode = "parallel" if boundary == "parallel" else "series"
        self.max_parallel_topics = 2
        self.queue_max_length = 6
        return None

    for method, fn in {
        "_build_client": fake_client,
        "_research_block": block,
        "_gen_report_outline": plan,
        "_write_intro": intro,
        "_write_section": section,
        "_write_conclusion": conclusion,
        "_prepare_pageindex_tools": AsyncMock(),
        "_prepare_research_providers": AsyncMock(),
    }.items():
        monkeypatch.setattr(ResearchPipeline, method, fn)

    async def run(store, turn, topic):
        context = UnifiedContext(
            session_id=sid,
            user_message=topic,
            config_overrides={
                "mode": "report",
                "depth": "standard",
                "confirmed_outline": [{"title": "A"}, {"title": "B"}],
            },
        )
        context.runtime.turn_id = turn["id"]
        context.runtime.open_research_checkpoint = store.research_checkpoint
        stream = StreamBus()
        await DeepResearchCapability().run(context, stream)
        await store.update_turn_status(turn["id"], "completed")
        await stream.close()
        return [event.metadata async for event in stream.subscribe() if event.type == "result"][-1]

    def transfer(**kw):
        op = export_data(wid, ["chat"], **kw)
        return export_path(op["id"]).read_bytes()

    async def resume(store):
        await store.reserve_submission("second", digest, sid)
        return await store.begin_turn(
            sid,
            "deep_research",
            submission_id="second",
            research_attempt=ResearchAttempt(outline, "first", token),
        )

    with user_context(_user(tmp_path, "alice")):
        with workspace_context(wid):
            store = get_sqlite_session_store()
            outline = await store.add_message(
                sid, "assistant", "Outline", capability="deep_research"
            )
            await store.reserve_submission("first", digest, sid)
            turn = await store.begin_turn(
                sid,
                "deep_research",
                submission_id="first",
                research_attempt=ResearchAttempt(outline),
            )
            result = await run(store, turn, "Original topic")
            assert result["research_paused"]
            if boundary == "parallel":
                assert calls == ["block_1", "block_2"]
            token = (await store.outline_attempts(sid, outline))[0]["research_checkpoint"]
        original = transfer()
        zipped = transfer(checkpoint_id=token, recipient=receiver)
        with workspace_context(wid), pytest.raises(ResearchOutlineRejected):
            await resume(store)
        with pytest.raises(WorkspaceError):
            preview_import(io.BytesIO(zipped))
        assert transfer(checkpoint_id=token, recipient=receiver)

    if boundary == "intro":
        damaged = _with_database(zipped, "UPDATE research_checkpoints SET payload='{}';")
        with pytest.raises(WorkspaceError, match="incomplete or damaged"):
            preview_import(io.BytesIO(damaged))

    def receive(data, title):
        report = preview_import(io.BytesIO(data))
        assert not report["blockers"]
        return import_bundle(report["preview_id"], title)["workspace_id"]

    with workspace_context(receive(original, "Archive")), pytest.raises(ResearchOutlineRejected):
        await resume(get_sqlite_session_store())
    with workspace_context(receive(zipped, "Destination")):
        store = get_sqlite_session_store()
        resumed = await resume(store)
        result = await run(store, resumed, "Changed topic")
        assert result["response"].count("Text 1.") == 1
        assert "End." in result["response"]
        assert not result["metadata"]["partial"]
        assert result["metadata"]["citation_count"] == 1
    with workspace_context(receive(zipped, "Duplicate")), pytest.raises(ResearchOutlineRejected):
        await resume(get_sqlite_session_store())
    assert calls == [
        "block_1",
        "block_2",
        "block_3",
        "plan",
        "intro",
        "section1",
        "section2",
        "conclusion",
    ]

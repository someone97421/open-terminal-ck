import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import Headers

from open_terminal import workspaces
from open_terminal.workspace_context import WorkspaceIdentity, sign_workspace_context, verify_workspace_context
from open_terminal.workspace_snapshot import copy_snapshot, inspect_snapshot


KEY = "test-workspace-key"
CHAT = WorkspaceIdentity("owner", "chat")


def sign(operation, **changes):
    chat_scope = operation == "delete-chat"
    fields = dict(
        user_id="owner", chat_id="chat", owner_id="owner", operation=operation,
        scope_type="chat" if chat_scope else "project", scope_id="chat" if chat_scope else "project",
    )
    fields.update(changes)
    return sign_workspace_context(KEY, **fields)


def identity(operation, **changes):
    return verify_workspace_context(KEY, Headers(sign(operation, **changes)))


def test_signatures_bind_scope_actor_and_snapshot():
    admin = identity("delete-chat", user_id="admin", is_admin=True, snapshot="a" * 64)
    assert admin.workspace_key == CHAT.workspace_key
    assert admin.snapshot == "a" * 64
    assert identity("delete", chat_id="project:project").operation == "delete"
    with pytest.raises(ValueError):
        identity("delete-chat", scope_id="another-chat")
    with pytest.raises(ValueError):
        identity("delete-chat", user_id="another-user")
    for op in ("import-chat", "promote-chat"):
        assert identity(op).chat_id == CHAT.chat_id
        with pytest.raises(ValueError):
            identity(op, user_id="admin", is_admin=True)
        with pytest.raises(ValueError):
            identity(op, snapshot="a" * 64)
    headers = Headers(sign("delete-chat", snapshot="a" * 64)).mutablecopy()
    headers["x-session-id"] = "other-chat"
    with pytest.raises(ValueError):
        verify_workspace_context(KEY, headers)


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(workspaces, "API_KEY", KEY)
    monkeypatch.setattr(workspaces, "WORKSPACE_ROOT", str(tmp_path.resolve()))
    monkeypatch.setattr(workspaces, "WORKSPACE_RUNTIME_PATHS", [])
    monkeypatch.setattr(workspaces.platform, "system", lambda: "Linux")
    monkeypatch.setattr(workspaces.shutil, "which", lambda _: "/usr/bin/bwrap")
    monkeypatch.setattr(workspaces.sys, "executable", "/usr/bin/python3")
    result = workspaces.WorkspaceManager()

    async def snapshot(source, stage=None):
        return copy_snapshot(source, stage / "snapshot") if stage else inspect_snapshot(source)

    monkeypatch.setattr(result, "_snapshot", snapshot)
    return result


def test_routes_match_signed_operation_and_ignore_body(manager, monkeypatch):
    async def app(*args):
        pytest.fail("操作签名不能进入工作区文件 API")

    async def receive():
        pytest.fail("管理操作不接受请求体指定路径或工作区")

    async def request(method, path, headers):
        messages = []

        async def send(message):
            messages.append(message)

        await gateway({"type": "http", "method": method, "path": path, "headers": [
            *Headers(headers).raw, (b"authorization", b"Bearer test-workspace-key"),
        ]}, receive, send)
        return messages[0]["status"], json.loads(messages[1]["body"])

    monkeypatch.setattr(workspaces, "WorkspaceManager", lambda: manager)
    monkeypatch.setattr(workspaces, "matches_api_key", lambda token: token == KEY)
    gateway = workspaces.WorkspaceGateway(app)
    assert asyncio.run(request("DELETE", "/api/workspace", {}))[0] == 401
    assert asyncio.run(request("DELETE", "/api/workspace", sign("import-chat")))[0] == 403
    assert asyncio.run(request("GET", "/files/read", sign("delete-chat")))[0] == 403
    empty = asyncio.run(request("POST", "/api/workspace/import-chat", sign("promote-chat")))
    assert empty == (200, {
        "source": str(manager._workspace_path(CHAT)),
        "destination": str(manager._workspace_path(identity("promote-chat"))),
        "copied": False,
    })
    assert list(manager.root.iterdir()) == []
    assert asyncio.run(request("DELETE", "/api/workspace", sign("delete-chat"))) == (
        200, {"deleted": True, "chat_id": CHAT.chat_id},
    )
    assert not any(path.is_dir() for path in manager.root.iterdir())


@pytest.mark.parametrize("operation", ["import-chat", "promote-chat"])
def test_publish_keeps_source_and_retries_same_snapshot(manager, operation):
    source = Path(manager._workspace(CHAT))
    (source / "nested").mkdir()
    (source / "nested" / "file").write_text("内容", encoding="utf-8")
    (source / "relative").symlink_to("nested/file")
    target = identity(operation)
    project = manager._workspace_path(target)
    if operation == "import-chat":
        collision = project / f"chat-{source.name}"
        collision.mkdir(parents=True)
        (collision / "keep").touch()
    result = asyncio.run(manager.import_chat(target))
    destination = Path(result["destination"])
    assert result["copied"] and result["source"] == str(source)
    if operation == "promote-chat":
        assert destination == project
    else:
        assert destination.parent == project
    assert (destination / "relative").readlink() == Path("nested/file")
    assert (source / "nested" / "file").exists()
    if operation == "import-chat":
        assert destination != collision and (collision / "keep").exists()
    assert asyncio.run(manager.import_chat(target)) == result
    delete = identity("delete-chat", snapshot=result["snapshot"])
    asyncio.run(manager.delete_chat(delete))
    asyncio.run(manager.delete_chat(delete))
    assert not source.exists() and (destination / "relative").exists()
    with pytest.raises(workspaces.WorkspaceDeletedError):
        asyncio.run(manager.get(CHAT))


def test_guarded_delete_and_import_retry_keep_post_copy_writes(manager):
    source = Path(manager._workspace(CHAT))
    file = source / "document"
    file.write_text("before", encoding="utf-8")
    target = identity("promote-chat")
    result = asyncio.run(manager.import_chat(target))
    file.write_text("new!!!", encoding="utf-8")
    with pytest.raises(workspaces.WorkspaceConflictError):
        asyncio.run(manager.delete_chat(identity("delete-chat", snapshot=result["snapshot"])))
    with pytest.raises(workspaces.WorkspaceConflictError):
        asyncio.run(manager.import_chat(target))
    assert file.read_text(encoding="utf-8") == "new!!!"
    assert not manager._deletion_marker(CHAT).exists()


def test_busy_target_does_not_stop_either_worker(manager):
    source = Path(manager._workspace(CHAT))
    target = identity("import-chat")
    first = SimpleNamespace(active=0, draining=False, process=SimpleNamespace(returncode=None), is_idle=AsyncMock(return_value=True), close=AsyncMock())
    second = SimpleNamespace(active=0, draining=False, process=SimpleNamespace(returncode=None), is_idle=AsyncMock(return_value=False), close=AsyncMock())
    manager.workers.update({CHAT.workspace_key: first, target.workspace_key: second})
    with pytest.raises(workspaces.WorkspaceConflictError):
        asyncio.run(manager.import_chat(target))
    first.close.assert_not_called()
    second.close.assert_not_called()
    first.active = 1
    with pytest.raises(workspaces.WorkspaceConflictError):
        asyncio.run(manager.delete_chat(identity("delete-chat", snapshot="a" * 64)))
    assert source.exists() and not manager.maintenance
    asyncio.run(manager.delete_chat(identity("delete-chat")))
    first.close.assert_awaited_once()
    second.close.assert_not_called()
    assert not source.exists() and manager._deletion_marker(CHAT).exists()


def test_escape_and_failed_publication_leave_source_untouched(manager):
    source = Path(manager._workspace(CHAT))
    target = identity("promote-chat")
    (source / "nested").mkdir()
    (source / "nested" / "back").symlink_to("..")
    (source / "escape").symlink_to("nested/back/../private")
    with pytest.raises(ValueError, match="符号链接"):
        asyncio.run(manager.import_chat(target))
    assert (source / "escape").is_symlink()
    assert not manager._workspace_path(target).exists()
    assert not list(source.parent.glob(".chat-import-*"))
    (source / "escape").unlink()
    project = Path(manager._workspace(target))
    with pytest.raises(workspaces.WorkspaceConflictError):
        asyncio.run(manager.import_chat(target))
    assert list(project.iterdir()) == [] and (source / "nested" / "back").is_symlink()

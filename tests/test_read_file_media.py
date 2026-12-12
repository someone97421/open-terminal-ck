import asyncio
import runpy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from starlette.datastructures import Headers
from starlette.requests import Request

from open_terminal import config, env, workspaces
from open_terminal.utils.fs import UserFS
from open_terminal.workspace_context import sign_workspace_context


DEFAULT_BYTES = 12 * 1024 * 1024
VIDEO_BYTES = 20_000_000
AUDIO_BYTES = 8_000_000


@pytest.fixture
def terminal(monkeypatch):
    with monkeypatch.context() as startup:
        startup.setattr(env, "API_KEY", "test-terminal-key")
        from open_terminal import main

    monkeypatch.setattr(main, "BINARY_FILE_MIME_PREFIXES", ["image"])
    return main


def read_media(terminal, tmp_path, kind, size, headers):
    file = tmp_path / ("media.wav" if kind == "audio" else "media.mp4")
    with file.open("wb") as stream:
        stream.write(b"\xff")
        stream.truncate(size)
    fs = UserFS(home=str(tmp_path), workspace_root=str(tmp_path))
    request = Request({"type": "http", "headers": Headers(headers).raw})
    return asyncio.run(terminal.read_file(request, file.name, None, None, None, fs))


@pytest.mark.parametrize(
    ("kind", "size", "configured", "audio", "video", "limit"),
    [
        ("video", VIDEO_BYTES, None, str(AUDIO_BYTES), str(VIDEO_BYTES), VIDEO_BYTES),
        ("audio", AUDIO_BYTES + 1, None, str(AUDIO_BYTES), str(VIDEO_BYTES), AUDIO_BYTES),
        ("video", DEFAULT_BYTES + 1, None, str(VIDEO_BYTES), None, DEFAULT_BYTES),
        ("video", DEFAULT_BYTES + 1, None, None, "0", DEFAULT_BYTES),
        ("video", DEFAULT_BYTES + 1, None, None, "-1", DEFAULT_BYTES),
        ("video", DEFAULT_BYTES + 1, None, None, "20_000_000", DEFAULT_BYTES),
        ("video", VIDEO_BYTES, DEFAULT_BYTES, None, str(VIDEO_BYTES), DEFAULT_BYTES),
        ("video", AUDIO_BYTES + 1, VIDEO_BYTES, None, str(AUDIO_BYTES), AUDIO_BYTES),
        ("video", VIDEO_BYTES, VIDEO_BYTES, None, None, VIDEO_BYTES),
    ],
)
def test_read_media_uses_effective_limit(terminal, monkeypatch, tmp_path, kind, size, configured, audio, video, limit):
    monkeypatch.setattr(terminal, "READ_MEDIA_MAX_BYTES", configured)
    headers = {"X-Model-Media-Capabilities": "audio,video"}
    if audio is not None:
        headers["X-Model-Audio-Max-Bytes"] = audio
    if video is not None:
        headers["X-Model-Video-Max-Bytes"] = video
    response = read_media(terminal, tmp_path, kind, size, headers)
    if size <= limit:
        assert response.media_type.startswith(f"{kind}/")
        assert response.headers["X-File-Size"] == str(size)
        assert response.headers["X-File-Max-Bytes"] == str(limit)
    else:
        assert response["reason"] == "media_too_large"
        assert response["size"] == size and response["max_bytes"] == limit
        assert f"{limit} 字节" in response["hint"]


def test_size_header_cannot_enable_native_media(terminal, tmp_path):
    response = read_media(terminal, tmp_path, "video", 128, {"X-Model-Video-Max-Bytes": str(VIDEO_BYTES)})
    assert response["reason"] == "model_capability_disabled"
    assert response["required_capability"] == "native_video"


@pytest.mark.parametrize(
    ("toml_limit", "env_limit", "expected"),
    [
        (None, None, None),
        (None, "", None),
        (None, "  ", None),
        (VIDEO_BYTES, "  ", VIDEO_BYTES),
        (VIDEO_BYTES, None, VIDEO_BYTES),
        (VIDEO_BYTES, str(DEFAULT_BYTES), DEFAULT_BYTES),
        (None, "1", 1024 * 1024),
    ],
)
def test_worker_inherits_only_explicit_media_cap(monkeypatch, tmp_path, toml_limit, env_limit, expected):
    name = "OPEN_TERMINAL_READ_MEDIA_MAX_BYTES"
    monkeypatch.setattr(config, "_config", {} if toml_limit is None else {"read_media_max_bytes": toml_limit})
    monkeypatch.delenv(name, raising=False)
    if env_limit is not None:
        monkeypatch.setenv(name, env_limit)
    settings = runpy.run_path(env.__file__)
    assert settings["READ_MEDIA_MAX_BYTES"] == expected
    monkeypatch.setattr(env, "READ_MEDIA_MAX_BYTES", settings["READ_MEDIA_MAX_BYTES"])
    manager = SimpleNamespace(runtime_paths=[])
    worker_env = workspaces.WorkspaceManager._environment(manager, str(tmp_path), "test-worker-key")
    assert worker_env.get(name) == (None if expected is None else str(expected))


def test_workspace_gateway_forwards_media_headers_after_authentication(monkeypatch):
    gateway_key, worker_key = "test-gateway-key", "test-worker-key"
    media_headers = {
        "X-Model-Media-Capabilities": "audio,video",
        "X-Model-Audio-Max-Bytes": str(AUDIO_BYTES),
        "X-Model-Video-Max-Bytes": str(VIDEO_BYTES),
    }

    async def worker_request(request):
        assert request.url.path == "/files/read"
        assert all(request.headers[name] == value for name, value in media_headers.items())
        assert request.headers["Authorization"] == f"Bearer {worker_key}"
        assert "X-Workspace-Signature" not in request.headers
        return httpx.Response(200, headers={"X-File-Max-Bytes": str(VIDEO_BYTES)}, stream=httpx.ByteStream(b"media"))

    async def request():
        headers = {
            **sign_workspace_context(gateway_key, "owner", "chat"),
            **media_headers,
            "Authorization": f"Bearer {gateway_key}",
        }
        scope = {
            "type": "http", "method": "GET", "path": "/files/read", "query_string": b"path=media.mp4",
            "headers": Headers(headers).raw,
        }
        received = False
        sent = []

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": b""}
            await asyncio.Event().wait()

        async def send(message):
            sent.append(message)

        async with httpx.AsyncClient(base_url="http://workspace", transport=httpx.MockTransport(worker_request)) as client:
            worker = SimpleNamespace(key=worker_key, client=client)
            manager = SimpleNamespace(get=AsyncMock(return_value=worker), release=Mock())
            monkeypatch.setattr(workspaces, "WorkspaceManager", lambda: manager)
            monkeypatch.setattr(workspaces, "API_KEY", gateway_key)
            monkeypatch.setattr(workspaces, "matches_api_key", lambda token: token == gateway_key)
            await workspaces.WorkspaceGateway(None)(scope, receive, send)
            manager.release.assert_called_once_with(worker)
        assert sent[0]["status"] == 200
        assert Headers(raw=sent[0]["headers"])["X-File-Max-Bytes"] == str(VIDEO_BYTES)
        assert b"".join(message["body"] for message in sent[1:]) == b"media"

    asyncio.run(request())

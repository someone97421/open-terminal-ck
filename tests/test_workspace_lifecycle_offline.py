"""无服务环境：直接加载工作区管理器和原子上传函数，文件操作使用真实临时目录。"""

import ast
import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1] / 'open_terminal'


def load(filename, *names, **env):
    path = ROOT / filename
    nodes = [node for node in ast.parse(path.read_text(encoding='utf-8')).body if getattr(node, 'name', '') in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec'), env)
    return SimpleNamespace(**{name: env[name] for name in names})


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cls = load('workspaces.py', 'WorkspaceManager', asyncio=asyncio, time=time, WORKSPACE_IDLE_TIMEOUT=900).WorkspaceManager
        self.manager = cls.__new__(cls)
        self.manager.lock = asyncio.Lock()
        self.manager.starting, self.manager.deleting, self.manager.maintenance = {}, {}, {}
        self.worker = SimpleNamespace(active=0, draining=False, last_used=time.monotonic() - 901,
                                      is_idle=AsyncMock(return_value=True), close=AsyncMock())
        self.manager.workers = {'key': self.worker}

        self.worker.process = SimpleNamespace(returncode=None)
    async def test_retire_only_confirmed_idle(self):
        async def close():
            self.assertTrue(self.manager.lock.locked())
            self.assertTrue(self.worker.draining)
        self.worker.close.side_effect = close
        self.worker.is_idle.return_value = False
        await self.manager._expire_idle()
        self.worker.is_idle.assert_awaited_once_with(preserve_results=True)
        self.worker.close.assert_not_called()
        self.worker.is_idle.return_value = True
        await self.manager._expire_idle()
        self.assertFalse(self.manager.workers)
        self.worker.close.assert_awaited_once()

    async def test_busy_and_maintenance_excluded(self):
        for group in (self.manager.starting, self.manager.deleting, self.manager.maintenance):
            group['key'] = True
            await self.manager._expire_idle()
            group.clear()
        self.worker.active = 1
        await self.manager._expire_idle()
        self.manager.release(self.worker)
        await self.manager._expire_idle()
        self.worker.is_idle.assert_not_called()

    async def test_fast_request_finishes_during_probe(self):
        async def probe(*, preserve_results):
            self.assertFalse(self.manager.lock.locked())
            self.worker.active += 1
            self.manager.release(self.worker)
            return True
        self.worker.is_idle.side_effect = probe
        await self.manager._expire_idle()
        self.worker.close.assert_not_called()

    async def test_replaced_during_probe(self):
        async def replace(*, preserve_results):
            self.manager.workers['key'] = object()
            return True
        self.worker.is_idle.side_effect = replace
        await self.manager._expire_idle()
        self.worker.close.assert_not_called()
        self.assertIn('key', self.manager.workers)
    async def test_exited_worker_needs_no_probe(self):
        self.worker.process.returncode = 1
        self.worker.last_used = time.monotonic()
        await self.manager._expire_idle()
        self.worker.is_idle.assert_not_called()
        self.assertFalse(self.manager.workers)

    async def test_retirement_completes_before_cancellation(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def close():
            entered.set()
            await release.wait()

        self.worker.close.side_effect = close
        task = asyncio.create_task(self.manager._expire_idle())
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        self.assertTrue(self.manager.lock.locked())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.manager.workers)

    async def test_failed_close_retains_worker(self):
        self.worker.close.side_effect = OSError()
        with self.assertRaises(OSError):
            await self.manager._expire_idle()
        self.assertIs(self.manager.workers['key'], self.worker)
        self.assertFalse(self.worker.draining)

    async def test_lifespan_stops_or_disables_reaper(self):
        for ttl in (0, 900):
            manager = SimpleNamespace(reap_idle=AsyncMock(side_effect=asyncio.Event().wait), close=AsyncMock())
            cls = load('workspaces.py', 'WorkspaceGateway', asyncio=asyncio, WORKSPACE_IDLE_TIMEOUT=ttl,
                       WorkspaceManager=lambda: manager).WorkspaceGateway
            async def app(*args):
                await asyncio.sleep(0)
            await cls(app)({'type': 'lifespan'}, None, None)
            self.assertEqual(manager.reap_idle.await_count, int(bool(ttl)))
            manager.close.assert_awaited_once()


    async def test_capacity_retains_lru_eviction(self):
        self.worker.last_used = time.monotonic()
        async with self.manager.lock:
            self.assertTrue(await self.manager._evict_idle())
        self.worker.close.assert_awaited_once()

    def test_notebook_dependencies_deferred(self):
        tree = ast.parse((ROOT / 'utils/notebooks.py').read_text(encoding='utf-8'))
        imports = [node for node in ast.walk(tree) if (isinstance(node, ast.ImportFrom) and node.module == 'nbclient')
                   or (isinstance(node, ast.Import) and node.names[0].name == 'nbformat')]
        self.assertTrue(imports)
        self.assertFalse(any(node in tree.body for node in imports))


@unittest.skipUnless(hasattr(os, 'O_NOFOLLOW'), '隔离工作区使用 POSIX 文件接口')
class UploadTests(unittest.TestCase):
    def setUp(self):
        self.publish = load('main.py', '_publish_new_upload', '_same_upload', os=os, CHUNK_SIZE=3)._publish_new_upload
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.incoming = self.root / '.incoming'
        self.incoming.write_bytes(b'123456')

    def test_replay_and_normal_upload(self):
        (self.root / 'a.m4a').write_bytes(b'123457')
        for reuse, expected in [(True, 'a (1).m4a'), (True, 'a (1).m4a'), (False, 'a (2).m4a')]:
            self.assertEqual(self.publish(self.incoming, self.root, 'a.m4a', reuse), expected)
        self.assertEqual((self.root / 'a.m4a').read_bytes(), b'123457')

    def test_link_is_not_a_receipt(self):
        (self.root / 'a.m4a').symlink_to(self.incoming)
        self.assertEqual(self.publish(self.incoming, self.root, 'a.m4a', True), 'a (1).m4a')

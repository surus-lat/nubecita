"""Reverse TCP-over-WebSocket tunnel manager for nubecita agents (F2 NAT traversal).

Allows an enrolled agent behind NAT/CGNAT to open a single outbound WebSocket
connection to `/agent/tunnel` (zero open ports on the agent machine). The
control plane binds ephemeral loopback ports on `127.0.0.1` per `(node_id,
remote_port)` and multiplexes SSH/TCP streams over the WebSocket.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
from typing import Any, Optional

log = logging.getLogger("nubecita.tunnel")


class TunnelSession:
    """Multiplexed reverse tunnel session for one authenticated agent node."""

    def __init__(self, node_id: str, ws: Any, loop: asyncio.AbstractEventLoop):
        self.node_id = node_id
        self.ws = ws
        self.loop = loop
        self._closed = False
        self._next_sid = 1
        self._send_lock = asyncio.Lock()
        self._pending_open: dict[int, asyncio.Future] = {}
        self._writers: dict[int, asyncio.StreamWriter] = {}
        self._remote_done: dict[int, asyncio.Event] = {}
        self._forwards: dict[int, tuple[asyncio.AbstractServer, int]] = {}
        self._forward_lock = asyncio.Lock()

    async def _send(self, msg: dict) -> None:
        if self._closed:
            raise ConnectionError("tunnel session closed")
        payload = json.dumps(msg, separators=(",", ":"))
        async with self._send_lock:
            await self.ws.send_text(payload)

    def get_cached_forward(self, remote_port: int) -> Optional[int]:
        entry = self._forwards.get(int(remote_port))
        return entry[1] if entry else None

    async def ensure_forward(self, remote_port: int) -> int:
        remote_port = int(remote_port)
        if not (1 <= remote_port <= 65535):
            raise ValueError(f"invalid remote port: {remote_port}")
        async with self._forward_lock:
            existing = self._forwards.get(remote_port)
            if existing is not None:
                return existing[1]

            async def _on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
                await self._handle_local_tcp(remote_port, reader, writer)

            srv = await asyncio.start_server(_on_client, "127.0.0.1", 0)
            local_port = srv.sockets[0].getsockname()[1]
            self._forwards[remote_port] = (srv, local_port)
            return local_port

    async def _handle_local_tcp(
        self,
        remote_port: int,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        sid = self._next_sid
        self._next_sid += 1
        fut = self.loop.create_future()
        self._pending_open[sid] = fut
        try:
            await self._send({"t": "open", "s": sid, "port": remote_port})
            await asyncio.wait_for(fut, timeout=10.0)
        except Exception as e:
            self._pending_open.pop(sid, None)
            log.debug(f"tunnel open failed node={self.node_id} port={remote_port}: {e}")
            try:
                writer.close()
            except Exception:
                pass
            return

        done_ev = asyncio.Event()
        self._writers[sid] = writer
        self._remote_done[sid] = done_ev
        try:
            while not self._closed:
                chunk = await reader.read(16384)
                if not chunk:
                    await self._send({"t": "eof", "s": sid})
                    break
                b64 = base64.b64encode(chunk).decode("ascii")
                await self._send({"t": "data", "s": sid, "b": b64})
            # Wait for remote half-close / close so server-to-client responses finish draining
            if not self._closed:
                try:
                    await asyncio.wait_for(done_ev.wait(), timeout=30.0)
                except asyncio.TimeoutError:
                    pass
        except Exception:
            pass
        finally:
            self._writers.pop(sid, None)
            self._remote_done.pop(sid, None)
            try:
                if not self._closed:
                    await self._send({"t": "close", "s": sid})
            except Exception:
                pass
            try:
                writer.close()
            except Exception:
                pass

    async def handle_message(self, raw: str) -> None:
        msg = json.loads(raw)
        kind = msg.get("t")
        sid = msg.get("s")

        if kind == "ping":
            await self._send({"t": "pong"})
            return
        if kind == "pong":
            return

        if kind == "ok" and sid is not None:
            fut = self._pending_open.pop(int(sid), None)
            if fut and not fut.done():
                fut.set_result(True)
            return

        if kind == "err" and sid is not None:
            fut = self._pending_open.pop(int(sid), None)
            if fut and not fut.done():
                fut.set_exception(RuntimeError(msg.get("msg", "remote open failed")))
            return

        if kind == "data" and sid is not None:
            w = self._writers.get(int(sid))
            if w is not None:
                data = base64.b64decode(msg.get("b", ""))
                w.write(data)
                await w.drain()
            return

        if kind == "eof" and sid is not None:
            w = self._writers.get(int(sid))
            if w is not None and w.can_write_eof():
                try:
                    w.write_eof()
                except Exception:
                    pass
            ev = self._remote_done.get(int(sid))
            if ev is not None:
                ev.set()
            return

        if kind == "close" and sid is not None:
            w = self._writers.pop(int(sid), None)
            ev = self._remote_done.pop(int(sid), None)
            if ev is not None:
                ev.set()
            if w is not None:
                try:
                    w.close()
                except Exception:
                    pass

    async def serve(self) -> None:
        try:
            while not self._closed:
                raw = await self.ws.receive_text()
                await self.handle_message(raw)
        except Exception:
            pass
        finally:
            await self.close_all()

    async def close_all(self) -> None:
        if self._closed:
            return
        self._closed = True
        for sid, fut in list(self._pending_open.items()):
            if not fut.done():
                fut.set_exception(ConnectionError("tunnel closed"))
        self._pending_open.clear()
        for w in list(self._writers.values()):
            try:
                w.close()
            except Exception:
                pass
        self._writers.clear()
        for ev in list(self._remote_done.values()):
            ev.set()
        self._remote_done.clear()
        for srv, _ in list(self._forwards.values()):
            try:
                srv.close()
            except Exception:
                pass
        self._forwards.clear()


class TunnelManager:
    """Registry of active agent reverse tunnels on the control plane."""

    def __init__(self):
        self._sessions: dict[str, TunnelSession] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread_id: Optional[int] = None

    def register(self, node_id: str, ws: Any) -> TunnelSession:
        loop = asyncio.get_running_loop()
        self._loop = loop
        self._loop_thread_id = threading.get_ident()
        prev = self._sessions.get(node_id)
        if prev is not None:
            loop.create_task(prev.close_all())
        sess = TunnelSession(node_id, ws, loop)
        self._sessions[node_id] = sess
        return sess

    def unregister(self, node_id: str, sess: TunnelSession) -> None:
        if self._sessions.get(node_id) is sess:
            del self._sessions[node_id]

    def has_node(self, node_id: str) -> bool:
        sess = self._sessions.get(node_id)
        return sess is not None and not sess._closed

    def active_nodes(self) -> list[str]:
        return [nid for nid, s in self._sessions.items() if not s._closed]

    async def ensure_forward(self, node_id: str, remote_port: int) -> Optional[int]:
        sess = self._sessions.get(node_id)
        if sess is None or sess._closed:
            return None
        return await sess.ensure_forward(remote_port)

    def ensure_forward_sync(self, node_id: str, remote_port: int) -> Optional[int]:
        sess = self._sessions.get(node_id)
        if sess is None or sess._closed:
            return None
        cached = sess.get_cached_forward(remote_port)
        if cached is not None:
            return cached
        if self._loop is None or self._loop.is_closed():
            return None
        if threading.get_ident() == self._loop_thread_id:
            # Should not block the event loop thread; callers on loop should await ensure_forward()
            return None
        fut = asyncio.run_coroutine_threadsafe(sess.ensure_forward(remote_port), self._loop)
        return fut.result(timeout=5.0)

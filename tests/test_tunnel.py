#!/usr/bin/env python3
"""Tests para el túnel saliente SSH/TCP sobre WebSocket (F2 NAT traversal)."""
import asyncio
import json
import os
import socket
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent"))

import tunnel
import nubecita_agent as na


class _FakeWsBridge:
    """Puente WebSocket en memoria entre TunnelSession (server) y _StdlibWsTunnelClient."""

    def __init__(self):
        self.to_server: asyncio.Queue[str] = asyncio.Queue()
        self.to_client: asyncio.Queue[str] = asyncio.Queue()
        self.closed = False

    async def send_text(self, data: str) -> None:
        await self.to_client.put(data)

    async def receive_text(self) -> str:
        msg = await self.to_server.get()
        if msg is None:
            raise RuntimeError("ws closed")
        return msg

    async def close(self) -> None:
        self.closed = True
        await self.to_client.put("")
        await self.to_server.put(None)  # type: ignore[arg-type]


class TestTunnelManager(unittest.TestCase):
    def test_register_unregister_race_safety(self):
        async def _run():
            mgr = tunnel.TunnelManager()
            ws1, ws2 = _FakeWsBridge(), _FakeWsBridge()
            s1 = mgr.register("agent-1", ws1)
            s2 = mgr.register("agent-1", ws2)
            # s1 unregister must NOT evict s2
            mgr.unregister("agent-1", s1)
            self.assertTrue(mgr.has_node("agent-1"))
            self.assertEqual(mgr.active_nodes(), ["agent-1"])
            # s2 unregister removes it
            mgr.unregister("agent-1", s2)
            self.assertFalse(mgr.has_node("agent-1"))
            await s1.close_all()
            await s2.close_all()

        asyncio.run(_run())

    def test_end_to_end_tcp_echo_over_tunnel(self):
        """Abre un TCP echo server local (simulando sshd de VM), lo tuneliza y verifica ida/vuelta."""
        # 1. Start local TCP echo server on ephemeral port
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(4)
        echo_port = srv_sock.getsockname()[1]
        stop_echo = threading.Event()

        def _echo_loop():
            srv_sock.settimeout(0.2)
            while not stop_echo.is_set():
                try:
                    conn, _ = srv_sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break

                def _handle(c):
                    with c:
                        while True:
                            data = c.recv(4096)
                            if not data:
                                break
                            c.sendall(b"ECHO:" + data)

                threading.Thread(target=_handle, args=(conn,), daemon=True).start()

        threading.Thread(target=_echo_loop, daemon=True).start()

        async def _run():
            mgr = tunnel.TunnelManager()
            bridge = _FakeWsBridge()
            sess = mgr.register("agent-echo", bridge)
            serve_task = asyncio.create_task(sess.serve())

            # Agent-side multiplexer loop connected to bridge queues
            agent_conns: dict[int, socket.socket] = {}
            allowed_ports = {echo_port}

            async def _agent_loop():
                while not bridge.closed:
                    raw = await bridge.to_client.get()
                    if not raw:
                        break
                    msg = json.loads(raw)
                    t = msg.get("t")
                    sid = int(msg.get("s", 0))
                    if t == "open":
                        port = int(msg.get("port", 0))
                        if port not in allowed_ports:
                            await bridge.to_server.put(json.dumps({"t": "err", "s": sid, "msg": "port_forbidden"}))
                            continue
                        s = socket.create_connection(("127.0.0.1", port), timeout=5)
                        agent_conns[sid] = s
                        await bridge.to_server.put(json.dumps({"t": "ok", "s": sid}))

                        def _pump(stream_id, sock_obj, loop):
                            import base64
                            try:
                                while True:
                                    chunk = sock_obj.recv(4096)
                                    if not chunk:
                                        break
                                    asyncio.run_coroutine_threadsafe(
                                        bridge.to_server.put(json.dumps({
                                            "t": "data",
                                            "s": stream_id,
                                            "b": base64.b64encode(chunk).decode("ascii"),
                                        })),
                                        loop,
                                    ).result(timeout=5)
                            finally:
                                asyncio.run_coroutine_threadsafe(
                                    bridge.to_server.put(json.dumps({"t": "eof", "s": stream_id})),
                                    loop,
                                )

                        threading.Thread(
                            target=_pump,
                            args=(sid, s, asyncio.get_running_loop()),
                            daemon=True,
                        ).start()
                    elif t == "data" and sid in agent_conns:
                        import base64
                        agent_conns[sid].sendall(base64.b64decode(msg["b"]))
                    elif t == "eof" and sid in agent_conns:
                        try:
                            agent_conns[sid].shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                    elif t == "close" and sid in agent_conns:
                        try:
                            agent_conns.pop(sid).close()
                        except OSError:
                            pass

            agent_task = asyncio.create_task(_agent_loop())

            local_port = await mgr.ensure_forward("agent-echo", echo_port)
            self.assertIsNotNone(local_port)

            # Connect as SSH client / gateway to 127.0.0.1:local_port
            reader, writer = await asyncio.open_connection("127.0.0.1", local_port)
            writer.write(b"hola-nubecita")
            await writer.drain()
            writer.write_eof()
            resp = await asyncio.wait_for(reader.read(1024), timeout=5)
            self.assertEqual(resp, b"ECHO:hola-nubecita")
            writer.close()

            # Forbidden port is rejected cleanly
            bad_port = await mgr.ensure_forward("agent-echo", echo_port + 1)
            r2, w2 = await asyncio.open_connection("127.0.0.1", bad_port)
            data2 = await asyncio.wait_for(r2.read(1024), timeout=5)
            self.assertEqual(data2, b"")
            w2.close()

            await bridge.close()
            await serve_task
            await agent_task
            for s in agent_conns.values():
                try:
                    s.close()
                except Exception:
                    pass

        try:
            asyncio.run(_run())
        finally:
            stop_echo.set()
            srv_sock.close()

    def test_agent_tunnel_url_conversion(self):
        rt = na.FakeRuntime()
        ag = na.Agent("https://nube.example.edu.ar/", "node-1", "cred-1", rt)
        self.assertEqual(ag._ws_tunnel_url(), "wss://nube.example.edu.ar/agent/tunnel")
        ag2 = na.Agent("http://127.0.0.1:8000", "node-1", "cred-1", rt)
        self.assertEqual(ag2._ws_tunnel_url(), "ws://127.0.0.1:8000/agent/tunnel")


if __name__ == "__main__":
    unittest.main()

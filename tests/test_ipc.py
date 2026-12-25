"""验证 IPC 消息边界、持久客户端和 Linux Unix Socket。"""
import json
import socket
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import test_agent
from gf_agent.api import DeviceAPI
from gf_agent.config import load_startup, read_default
from gf_agent.data_hub import DataHub
from gf_agent.ipc import Connection, IpcServer, MAX_LINE, dispatch
from gf_agent.settings import DEFAULTS, SAFETY_DEFAULTS
from gf_client import GeekForgeClient, GeekForgeError


class IpcTests(unittest.TestCase):
    def setUp(self):
        """创建不连接硬件的 Agent，使用真实 API 查询缓存。"""
        hub = DataHub(load_startup("configs"), DEFAULTS)
        self.api = DeviceAPI(hub, SAFETY_DEFAULTS)

    def test_validation(self):
        """拒绝旧协议、畸形 JSON、重复键、未知字段和非有限数。"""
        template = {"v": 2, "id": 1, "method": "get_config", "params": {}}
        for change, code in (
            ({"v": 1}, "VERSION_MISMATCH"),
            ({"method": "subscribe"}, "UNKNOWN_METHOD"),
            ({"params": {"bad": 2}}, "INVALID_DATA"),
            ({"params": {"fields": ["motor_pulses", "motor_pulses"]}}, "INVALID_DATA"),
            ({"params": {"fields": float("nan")}}, "INVALID_DATA"),
        ):
            reply = dispatch(self.api, None, json.dumps(dict(template, **change)).encode())
            self.assertFalse(reply["ok"])
            self.assertEqual(reply["error"]["code"], code)
        for raw in (b"!", b'{"v":2,"v":2}', b'{"v":2,"params":1e999}'):
            self.assertEqual(dispatch(self.api, None, raw)["error"]["code"], "INVALID_DATA")

    def test_client_over_connected_stream(self):
        """用两端已连接的套接字验证持久连接和同一连接的多次请求。"""
        server_sock, client_sock = socket.socketpair()
        self.addCleanup(server_sock.close)
        self.addCleanup(client_sock.close)
        handler = Thread(target=Connection, args=(server_sock, None, SimpleNamespace(api=self.api)),
                         daemon=True)
        handler.start()
        client = GeekForgeClient()
        client.sock = client_sock
        client.reader = client_sock.makefile("rb")
        with client:
            self.assertEqual(client.get_config("motor_pulses")["data"], {"ram": {"motor_pulses": 11}})
            self.assertFalse(client.get_actual()["valid"])
            self.assertEqual(client.get_status()["state"], "OFFLINE")
            with self.assertRaises(GeekForgeError) as error:
                client.stop()
            self.assertEqual(error.exception.code, "OFFLINE")
            self.assertIn("target", client.get_snapshot())
        handler.join(1)
        self.assertFalse(handler.is_alive())

    def test_offset_client(self):
        """通过真实 IPC 长连接和 Mock UART 验证四个配置接口。"""
        fixture = test_agent.AgentTests()
        fixture.setUp()
        fixture.start()
        self.addCleanup(fixture.quit)
        fixture.wait_for(lambda: fixture.hub.state == "ONLINE")
        server_sock, client_sock = socket.socketpair()
        self.addCleanup(server_sock.close)
        handler = Thread(target=Connection, args=(server_sock, None, SimpleNamespace(api=fixture.api)),
                         daemon=True)
        handler.start()
        client = GeekForgeClient()
        client.sock = client_sock
        client.reader = client_sock.makefile("rb")
        with client:
            client.set_config({"pitch_angle_offset": -2.55})
            config = client.get_config("pitch_angle_offset")
            self.assertEqual(config["data"]["nvs"]["pitch_angle_offset"], -2.6)
            turret = read_default("configs")["turret"]
            turret.update(pitch_max_angle=110, pitch_angle_offset=70)
            client.apply_config(turret=turret)
            self.assertEqual(client.get_snapshot()["config"]["data"]["nvs"]["pitch_angle_offset"], 70)
        handler.join(1)
        self.assertFalse(handler.is_alive())

    def test_line_limit(self):
        """超长行应收到错误，而后服务关闭连接。"""
        a, b = socket.socketpair()
        with a, b:
            b.settimeout(2)
            handler = Thread(target=Connection, args=(a, None, SimpleNamespace(api=self.api)),
                             daemon=True)
            handler.start()
            b.sendall(b" " * (MAX_LINE + 1) + b"\n")
            self.assertEqual(json.loads(b.recv(4096))["error"]["code"], "INVALID_DATA")
            handler.join(1)
            self.assertFalse(handler.is_alive())

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "当前 Python 没有 AF_UNIX")
    def test_unix_socket_two_clients(self):
        """使用真实 Unix Socket、两条长连接及 0660 权限。"""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "gf.sock"
            with IpcServer(path, self.api) as server:
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    self.assertEqual(path.stat().st_mode & 0o777, 0o660)
                    with GeekForgeClient(path) as left, GeekForgeClient(path) as right:
                        self.assertEqual(left.get_status()["version"], "2.0.0")
                        self.assertEqual(right.get_target()["data"]["motor_target_rpm"], [0] * 4)
                        self.assertFalse(left.get_actual()["valid"])
                    with self.assertRaises(OSError):
                        IpcServer(path, self.api)
                finally:
                    server.shutdown()
                    worker.join(1)
            self.assertFalse(path.exists())

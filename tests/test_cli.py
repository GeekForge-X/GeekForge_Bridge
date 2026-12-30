"""验证 gf 命令、配置持久化、静态输出和刷新。"""
import io
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

from gf_agent.config import load_startup, read_default, read_profile
from gf_console.main import HELP, main
from gf_console import display
from rich.console import Console
import test_agent


class LocalClient:
    def __init__(self, api):
        """命令测试使用同一 API 的内存入口。"""
        self.api = api
        self.connected = True

    def is_alive(self):
        """模拟客户端连接存活。"""
        return self.connected

    def connect(self):
        """模拟持久连接。"""
        self.connected = True
        return self

    def close(self):
        """触发 Agent 的真实连接退出处理。"""
        self.connected = False
        self.api.release_owner(self)

    def set_target(self, values, duration_ms=None):
        """在模拟固件上执行，并附当前控制来源。"""
        return self.api.set_target(values, duration_ms, owner=self)

    def __getattr__(self, name):
        """直接访问其它 API，供测试 Console 解析行为。"""
        return getattr(self.api, name)


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        """准备独立磁盘配置和可选模拟串口。"""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name) / "profiles"
        shutil.copytree("configs", self.directory)
        self.fixture = test_agent.AgentTests()
        self.fixture.setUp()
        self.client = LocalClient(self.fixture.api)
        self.started = False
        self.addCleanup(self.stop_fixture)

    def stop_fixture(self):
        """结束测试启动的 UART 生命周期。"""
        if self.started:
            self.fixture.quit()

    def start(self):
        """启动模拟固件直到上线。"""
        self.fixture.start()
        self.started = True
        self.fixture.wait_for(lambda: self.fixture.hub.state == "ONLINE")

    def cli(self, *args):
        """运行 gf 入口并收集 stdout/stderr。"""
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch("gf_console.main.GeekForgeClient",
                                                               return_value=self.client):
            # API 适配器故意不掩盖无效命令，统一成真实客户端的异常格式。
            from gf_agent.uart import AgentError

            try:
                result = main(["--configs", str(self.directory), *args])
            except AgentError as error:
                result = 1
                err.write(error.code)
        return result, out.getvalue(), err.getvalue()

    def test_help_and_deleted_commands(self):
        """全部一级命令都提供 -h，并拒绝旧命令和未注册的总入口。"""
        self.assertEqual(len(HELP), 17)
        self.assertTrue({"wifi", "ap", "startup"} <= HELP.keys())
        self.assertIn("launcher", self.cli()[1])
        for command in HELP:
            for flag in ("help", "-h"):
                code, output, error = self.cli(command, flag)
                self.assertEqual((code, error), (0, ""))
                self.assertIn(command, output)
        for command in ("status", "diagnose", "version", "tui", "turret", "setup"):
            self.assertNotEqual(self.cli(command)[0], 0)

    def test_device_and_config_commands(self):
        """验证设备设置、参数广播、track 映射和组合查询。"""
        self.start()
        self.assertEqual(self.cli("load", "track", "turret")[0], 0)
        self.assertNotEqual(self.cli("motor", "lf", "speed")[0], 0)
        self.assertEqual(self.cli("motor", "lb", "rb", "speed", "15", "-15", "50mS")[0], 0)
        self.assertNotEqual(self.cli("motor", "all", "speed", "15")[0], 0)
        self.assertEqual(self.cli("motor", "kp", "0.005", "ki", "0.003")[0], 0)
        self.assertIn("RPM", self.cli("motor", "all", "speed")[1])
        self.assertEqual(self.cli("servo", "pan", "pitch", "angle", "90", "95")[0], 0)
        self.assertEqual(self.cli("servo", "all", "speed", "15")[0], 0)
        for name in ("led", "ir"):
            self.assertEqual(self.cli(name, "50")[0], 0)
            self.assertNotEqual(self.cli(name, "on")[0], 0)
        self.assertEqual(self.cli("ir-cut", "on")[0], 0)
        self.assertNotEqual(self.cli("laser", "on")[0], 0)
        self.assertEqual(self.cli("laser", "off")[0], 0)
        self.assertEqual(self.cli("launcher", "on", "70ms")[0], 0)
        self.assertEqual(self.cli("battery", "warning", "11.2")[0], 0)
        self.assertIn("11.2", self.cli("battery", "voltage", "warning")[1])
        self.assertNotEqual(self.cli("battery", "warning", "print")[0], 0)
        self.assertNotEqual(self.cli("info", "print", "51Hz")[0], 0)
        self.assertIn("ONLINE", self.cli("info")[1])
        self.assertEqual(self.cli("stop")[0], 0)

    def test_pitch_offset_profile(self):
        """旧方案只在内存补零，调试值显式保存后才覆盖磁盘。"""
        path = self.directory / "turret.ini"
        legacy = path.read_text().replace("angle_offset = 0.0", "")
        path.write_text(legacy)
        self.assertEqual(read_default(self.directory)["turret"]["pitch_angle_offset"], 0)
        self.start()
        for degrees in ("5.0", "-2.5"):
            self.assertEqual(self.cli("servo", "pitch", "offset", degrees)[0], 0)
            self.assertIn("Unsaved", self.cli("config")[1])
            self.assertEqual(path.read_text(), legacy)
            self.assertEqual(self.cli("save", "turret")[0], 0)
            legacy = path.read_text()
            self.assertEqual(read_default(self.directory)["turret"]["pitch_angle_offset"], float(degrees))
            self.assertNotIn("Unsaved", self.cli("config")[1])
        self.assertEqual(self.cli("servo", "pitch", "offset", "0")[0], 0)
        self.assertEqual(self.cli("load", "turret")[0], 0)
        self.assertIn("-2.5", self.cli("servo", "pitch", "offset")[1])

    def test_offset_commands_and_display(self):
        """用 Mock 固件验证组合修改、逻辑目标、单次与非终端循环输出。"""
        self.start()
        for args in ("pan offset 1", "all offset 2", "pan pitch min 70 offset 1",
                     "pitch offset print", "pitch offset nan", "pitch offset 66", "pitch offset -76"):
            self.assertNotEqual(self.cli("servo", *args.split())[0], 0)
        self.assertEqual(self.cli("servo", "pitch", "min", "70", "max", "110", "offset", "5")[0], 0)
        self.assertIn("+5.0", self.cli("servo", "pitch", "start", "min", "max", "speed", "offset")[1])
        self.assertEqual(self.cli("servo", "pitch", "angle", "91")[0], 0)
        self.fixture.wait_for(lambda: self.fixture.ports[0].outputs["pitch_target_angle"] == 91)
        self.fixture.wait_for(lambda: self.client.get_actual()["data"]["pitch_actual_angle"] == 91)
        for args in ("servo pitch angle", "servo all angle print 20Hz", "info", "info print"):
            with patch("gf_console.display.time.sleep", side_effect=KeyboardInterrupt):
                output = self.cli(*args.split())[1]
            for cell in ("91.0", "+5.0", "96.0", "映射输出"):
                self.assertIn(cell, output)
        for invalid in ("valid", "stale", "config", "missing"):
            snapshot = self.client.get_snapshot()
            if invalid == "config":
                snapshot["config"]["valid"] = False
            elif invalid == "missing":
                del snapshot["config"]["data"]["nvs"]["pitch_angle_offset"]
            else:
                snapshot["actual"][invalid] = invalid == "stale"
            with patch.object(self.client, "get_snapshot", return_value=snapshot):
                output = self.cli("servo", "pitch", "angle")[1]
            self.assertIn("未知", output)
            self.assertNotIn("96.0", output)

    def test_save_new_default_and_reload(self):
        """记录配置和默认选择，并拒绝覆盖、穿越及失效保存。"""
        self.assertEqual(self.cli("config", "track")[0], 0)
        self.assertNotEqual(self.cli("save")[0], 0)
        self.assertNotEqual(self.cli("load", "../wheel")[0], 0)
        self.assertNotEqual(self.cli("load", "wheel", "track")[0], 0)
        self.start()
        self.assertEqual(self.cli("config", "current")[0], 0)
        self.assertIn("Saved", self.cli("config")[1])
        wheel_original = (self.directory / "wheel.ini").read_bytes()
        self.assertEqual(self.cli("load", "track")[0], 0)
        self.assertEqual(self.cli("motor", "kp", "0.005")[0], 0)
        self.assertIn("Unsaved", self.cli("config")[1])
        self.assertEqual(self.cli("save", "chassis", "new", "track_test")[0], 0)
        self.assertNotEqual(self.cli("save", "chassis", "new", "track_test")[0], 0)
        self.assertEqual(read_default(self.directory)["chassis"]["name"], "wheel")
        self.assertEqual(self.cli("save", "default")[0], 0)
        restored = load_startup(self.directory)
        self.assertEqual(restored["host"]["chassis_name"], "track_test")
        self.assertAlmostEqual(restored["ram"]["motor_pid"][0], 0.005, places=7)
        self.assertAlmostEqual(restored["ram"]["motor_gear_ratio"], 21.3, places=5)
        self.assertEqual(self.cli("load", "default")[0], 0)
        self.assertEqual(self.cli("save")[0], 0)
        self.assertEqual((self.directory / "wheel.ini").read_bytes(), wheel_original)
        self.assertEqual(read_profile(self.directory, "track")[1]["motor_pulses"], 11)

    def test_static_and_live_rendering(self):
        """TTY 只更新表格区域；非 TTY 的采样输出不含 ANSI。"""
        for terminal in (True, False):
            out = io.StringIO()
            console = Console(file=out, force_terminal=terminal, width=80)
            with patch("gf_console.display.time.sleep", side_effect=[None, KeyboardInterrupt]):
                with self.assertRaises(KeyboardInterrupt):
                    display.show(console, lambda: display.rows("报告", {"RPM": 12}), 20)
            output = out.getvalue()
            self.assertIn("RPM", output)
            self.assertNotIn("\x1b[?1049h", output)
            if not terminal:
                self.assertNotIn("\x1b", output)

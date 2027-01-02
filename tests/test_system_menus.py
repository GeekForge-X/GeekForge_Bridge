"""隔离系统命令，验证三个菜单、WiFi 配置筛选和热点管理。"""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch

from gf_console import ap, main, startup, system_menu as ui, wifi


class MenuTests(unittest.TestCase):
    """从实际 gf 入口验证参数、返回和错误处理。"""

    def test_no_agent_and_retry(self):
        """Mock 状态查询失败后仍能输入并返回，不连接设备。"""
        for module in (wifi, ap, startup):
            name = module.__name__.split(".")[-1]
            output = io.StringIO()
            with (
                redirect_stdout(output), patch.object(main, "GeekForgeClient") as client,
                patch.object(main, "load_settings") as settings,
                patch.object(module, "show_status", side_effect=OSError("不可用")),
                patch("builtins.input", side_effect=["", "abc", "9" * 5000, "0"]),
            ):
                self.assertEqual(main.main([name]), 0)
                client.assert_not_called()
                settings.assert_not_called()
            self.assertIn("不可用", output.getvalue())
            self.assertIn("编号无效", output.getvalue())
            for option in module.OPTIONS:
                self.assertIn(option, output.getvalue())

    def test_cancel_and_refresh(self):
        """扫描子菜单返回、取消断开和刷新都回到 WiFi 菜单。"""
        with (
            redirect_stdout(io.StringIO()), patch.object(wifi, "show_status") as status,
            patch.object(wifi, "access_points", return_value=[POINT]),
            patch.object(wifi, "last_scan_ms", side_effect=[10, 20]),
            patch.object(ui, "service_info", return_value={"ActiveState": "inactive"}),
            patch.object(ui, "command") as command,
            patch("builtins.input", side_effect=["1", "0", "3", "0", "7", "0"]),
        ):
            wifi.run()
            self.assertEqual(status.call_count, 4)
            command.assert_called_once_with("nmcli", "-g", "GENERAL.DBUS-PATH", "device", "show", "wlan0")

    def test_command_errors(self):
        """Mock 子进程异常和失败输出均不泄露密码。"""
        with patch("subprocess.run") as execute:
            execute.return_value = subprocess.CompletedProcess([], 4, "", "敏感密码")
            with self.assertRaises(OSError) as failure:
                ui.command("nmcli", stdin="敏感密码")
            self.assertNotIn("敏感密码", str(failure.exception))
            execute.side_effect = subprocess.TimeoutExpired("nmcli", 30)
            with self.assertRaisesRegex(OSError, "超时"):
                ui.command("nmcli")
            execute.side_effect = FileNotFoundError
            with self.assertRaisesRegex(OSError, "找不到"):
                ui.command("iw")


# ==================== 无线网络 ====================

SSID = r"中文 网络:lab\A $;#"
BSSID = "AA:BB:CC:DD:EE:FF"
POINT = wifi.AccessPoint(SSID, BSSID, "5G", "36", "82", True, "WPA2", 5180)


class WifiTests(unittest.TestCase):
    """使用 Mock nmcli 输出验证两类标识、转义和接口限制。"""

    def test_scan(self):
        """扫描等待使用 yes，缓存读取使用 no，保留不同频段的同名网络。"""
        rows = (
            r"*:中文 网络\:lab\\A $;#:AA\:BB\:CC\:DD\:EE\:FF:5180 MHz:36:82:WPA2" "\n"
            r":中文 网络\:lab\\A $;#:11\:22\:33\:44\:55\:66:2437 MHz:6:65:" "\n"
            r"::11\:22\:33\:44\:55\:67:2437 MHz:6:30:WPA2"
        )
        with patch.object(ui, "command", return_value=rows) as command:
            points = wifi.access_points("yes")
            self.assertEqual(points[0], POINT)
            self.assertEqual(len(points), 2)
            self.assertEqual(points[1].band, "2.4G")
            self.assertFalse(points[1].connected)
            self.assertEqual(command.call_args.args[-4:], ("ifname", "wlan0", "--rescan", "yes"))
            wifi.access_points("no")
            self.assertEqual(command.call_args.args[-1], "no")

    def test_saved_profiles(self):
        """排除有线、其他设备和 AP，不能用配置名称冒充 SSID。"""
        rows = (
            "1:802-3-ethernet:有线:eth0:yes\n2:802-11-wireless:热点::no\n"
            "3:802-11-wireless:家庭配置:wlan0:yes\n4:wifi:其他:ap0:no\n5:wifi:其他::no"
        )
        settings = (
            "connection.interface-name:wlan0\n802-11-wireless.mode:infrastructure\n"
            r"802-11-wireless.ssid:中文 网络\:lab\\A $;#" "\n802-11-wireless.bssid:"
        )
        with patch.object(ui, "command", side_effect=[
            rows, settings.replace("infrastructure", "ap"), settings, settings.replace("wlan0", "ap0"),
        ]):
            self.assertEqual(wifi.profiles(), [wifi.WifiProfile("3", "家庭配置", SSID, "yes", "")])

    def test_reuse_uuid(self):
        """复用已保存的 UUID，指定本次接入点而不修改绑定。"""
        saved = wifi.WifiProfile("uuid1", "配置名", SSID, "no", "")
        with (
            patch.object(ui, "service_info", return_value={"ActiveState": "inactive"}),
            patch.object(wifi, "profiles", return_value=[saved]), patch.object(ui, "command") as command,
            patch.object(ui, "confirm", return_value=True), patch.object(ui, "read_password") as password,
            redirect_stdout(io.StringIO()),
        ):
            wifi.connect(SSID, point=POINT)
            password.assert_not_called()
            self.assertEqual(command.call_args_list[0].args[3:], (
                "connection", "up", "uuid", "uuid1", "ifname", "wlan0", "ap", BSSID,
            ))

    def test_hidden_password_pipe(self):
        """中文、引号和空格原样传递，密码不进入参数、输出或 shell。"""
        secret = " abc'中文\"$!\\ # "
        output = io.StringIO()
        with (
            patch.object(ui, "service_info", return_value={"ActiveState": "inactive"}),
            patch.object(wifi, "profiles", return_value=[]), patch.object(ui, "confirm", return_value=True),
            patch("getpass.getpass", return_value=secret), patch("subprocess.run") as execute,
            patch.object(os, "geteuid", return_value=1000, create=True), redirect_stdout(output),
        ):
            execute.return_value = subprocess.CompletedProcess([], 0, "192.168.1.2/24\n", "")
            wifi.connect(SSID)
            invocation = execute.call_args_list[0]
            self.assertEqual(invocation.args[0][-5:], [SSID, "ifname", "wlan0", "hidden", "yes"])
            self.assertNotIn(secret, str(invocation.args))
            self.assertEqual(invocation.kwargs["input"], secret + "\n")
            self.assertFalse(invocation.kwargs.get("shell", False))
            self.assertNotIn(secret, output.getvalue())
            self.assertIn("192.168.1.2", output.getvalue())

    def test_failures(self):
        """扫描为空、扫描失败或密码错误时给出可操作提示。"""
        with patch.object(ui, "command") as command, redirect_stdout(io.StringIO()):
            command.side_effect = ["/device", "x 10", "", "x 20"]
            with self.assertRaisesRegex(ValueError, "未发现"):
                wifi.scan()
            command.side_effect = ["/device", "x 10", "", "x 10", "", "x 10"]
            with self.assertRaisesRegex(ValueError, "未更新"):
                wifi.scan()
            self.assertTrue(command.call_args_list[-2].kwargs["admin"])
            command.side_effect = OSError("失败")
            with self.assertRaisesRegex(ValueError, "扫描失败"):
                wifi.scan()
        with (
            patch.object(ui, "service_info", return_value={"ActiveState": "inactive"}),
            patch.object(ui, "confirm", return_value=True), redirect_stdout(io.StringIO()),
            patch.object(os, "geteuid", return_value=0, create=True),
            patch("subprocess.run", return_value=subprocess.CompletedProcess([], 4, "", "Authentication failed")),
        ):
            with self.assertRaisesRegex(ValueError, "密码"):
                wifi.connect(SSID, wifi.WifiProfile("1", "配置", SSID, "no", ""))

    def test_delete_auto_and_disconnect(self):
        """删除和自启动使用 UUID，断开仅作用于 wlan0。"""
        profile = wifi.WifiProfile("123", "家", SSID, "no", "")
        with (
            patch.object(wifi, "profiles", return_value=[profile]), redirect_stdout(io.StringIO()),
            patch("builtins.input", side_effect=["1", "1", "1", "1", "1", "1"]),
            patch.object(ui, "command") as command,
        ):
            for number in (5, 6, 3):
                wifi.handle(number, None)
            self.assertEqual(command.call_args_list, [
                call("nmcli", "connection", "delete", "uuid", "123", admin=True),
                call("nmcli", "connection", "modify", "uuid", "123", "connection.autoconnect", "yes", admin=True),
                call("nmcli", "device", "disconnect", "wlan0", admin=True),
            ])


# ==================== 热点配置 ====================


class ApTests(unittest.TestCase):
    """在临时目录中验证热点写入和运行状态。"""

    @unittest.skipUnless(hasattr(os, "chown"), "需要 POSIX 文件权限")
    def test_backup_permissions_and_password(self):
        """备份与原文件逐字节相同，除目标键外保留原始内容。"""
        initial = b"# channel=1\r\nssid=GF#42\r\nhw_mode=g\r\nchannel=6\r\nchannel=6\r\nwpa_passphrase=old12345\r\n"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "hostapd.conf"
            config.write_bytes(initial)
            config.chmod(0o640)
            original_mode = config.stat().st_mode
            with patch.object(ap, "CONFIG", config):
                ap.config_operation("a")
                self.assertEqual(config.with_suffix(".conf.bak").read_bytes(), initial)
                self.assertEqual(config.stat().st_mode, original_mode)
                updated = initial.replace(b"hw_mode=g", b"hw_mode=a")
                updated = updated.replace(b"channel=6\r\nchannel=6", b"channel=36")
                self.assertEqual(config.read_bytes(), updated)
                password = "中文#=$ 123"
                ap.save_config(ap.password_settings(password))
                self.assertEqual(config.read_bytes(), updated.replace(b"old12345", password.encode()))
                self.assertNotIn("wpa_passphrase", ap.public_config())
                ap.config_operation("g")
                self.assertEqual(ap.public_config()["channel"], "6")
        for password in ("short", "a" * 64, "中" * 22, "secret123\nchannel=1"):
            with self.assertRaises(ValueError):
                ap.password_settings(password)

    def test_actual_band(self):
        """Mock 并发场景中运行信道来自驱动，不能回退到配置值。"""
        actual = "Interface ap0\n\tssid GF\n\tchannel 6 (2437 MHz), width: 20 MHz"
        output = io.StringIO()
        with (
            redirect_stdout(output), patch.object(ap, "public_config", return_value={"hw_mode": "a", "channel": "36"}),
            patch.object(ui, "service_info", return_value={"ActiveState": "active", "UnitFileState": "disabled"}),
            patch.object(ui, "command", side_effect=[actual, f"Station {BSSID} (on ap0)"]),
        ):
            ap.show_status()
        for expected in ("配置 5G · 信道 36", "实际 2.4G · 信道 6", "wlan0", "已连接设备 1", "已关闭"):
            self.assertIn(expected, output.getvalue())
        self.assertEqual(ap.radio_info(""), ("", "未知", "未知"))

    def test_restart_only_when_confirmed_and_active(self):
        """关闭时只保存，运行中需再次同意，启用不触发启动。"""
        with (
            patch.object(ui, "privileged_module"), patch.object(ui, "control_service") as control,
            patch.object(ui, "service_info") as info, redirect_stdout(io.StringIO()),
            patch.object(ui, "confirm", side_effect=[True, True, False, True, True]),
        ):
            info.return_value = {"ActiveState": "inactive"}
            ap.change_settings(4)
            info.return_value = {"ActiveState": "active"}
            ap.change_settings(5)
            control.assert_not_called()
            ap.change_settings(4)
            ap.handle(7, None)
            self.assertEqual(control.call_args_list, [call("restart", ap.UNIT), call("enable", ap.UNIT)])

"""用 Mock 命令和单调时钟验证 gf wifi 连接顺序，不访问真实设备。"""
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
import io
import os
import subprocess
import unittest
from unittest.mock import patch

from gf_console import system_menu as ui, wifi, wifi_csa

# ==================== Mock 接入点及无线设备 ====================

TARGET = wifi.AccessPoint("同名", "02:11:22:33:44:55", "5G", "149", "70", False, "WPA2", 5745)
PROFILE = wifi.WifiProfile("uuid1", "配置", TARGET.ssid, "yes", "")
CLIENT = "Station 02:aa:bb:cc:dd:ee (on ap0)"
SECRET = "不应显示的测试口令"


class WifiCsaTests(unittest.TestCase):
    """仅响应预期的查询、运行时切换和单次激活，拒绝其他命令。"""

    def setUp(self):
        """默认从 36 切到 149，模拟成功完成事件后的两端状态。"""
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(patch.object(os, "geteuid", return_value=0, create=True))
        stack.enter_context(patch("subprocess.run", side_effect=self.execute))
        stack.enter_context(patch.object(wifi, "profiles", return_value=[]))
        self.password = stack.enter_context(patch.object(ui, "read_password", return_value=SECRET))
        self.confirm = stack.enter_context(patch.object(ui, "confirm", return_value=True))
        self.service = "active"
        self.source = (36, 5180)
        self.target = TARGET
        self.link = "Not connected."
        self.restriction = ""
        self.reply = "OK"
        self.switched = False
        self.driver_ready = True
        self.control_ready = True
        self.after = CLIENT
        self.failure = None
        self.calls = []
        self.activations = []

    def execute(self, argv, **options):
        """模拟命令边界，同时检查无持久绑定、无配置写入和服务重启。"""
        args = tuple(argv)
        self.calls.append(args)
        self.assertNotIn(SECRET, str(args))
        self.assertGreater(options["timeout"], 0)
        channel, frequency = self.source
        if args[0] == "systemctl" and args[2] == "show" and args[-1] == "geekforge-ap.service":
            output = "ActiveState=" + self.service
        elif args == ("iw", "dev", "ap0", "info"):
            if self.switched and self.driver_ready:
                channel, frequency = self.target.channel, self.target.frequency_mhz
            output = f"type AP\nwiphy 2\nchannel {channel} ({frequency} MHz), width: 20 MHz"
        elif args == ("iw", "dev", "wlan0", "link"):
            output = self.link
        elif args == ("iw", "phy", "phy2", "info"):
            output = f"* {self.target.frequency_mhz} MHz [{self.target.channel}] (20.0 dBm){self.restriction}"
        elif args == ("iw", "dev", "ap0", "station", "dump"):
            output = CLIENT
            if self.switched:
                output = self.after
        elif args == (*wifi_csa.HOSTAPD, "status"):
            if self.failure == "socket":
                return subprocess.CompletedProcess(argv, 1, "", "wpa_ctrl_open: No such file")
            if self.failure == "missing":
                raise FileNotFoundError
            if self.switched and self.control_ready:
                frequency = self.target.frequency_mhz
            output = f"state=ENABLED\nfreq={frequency}"
        elif args == (*wifi_csa.HOSTAPD, "chan_switch", "10", str(self.target.frequency_mhz)):
            if self.failure == "command":
                return subprocess.CompletedProcess(argv, 1, "", "failed")
            output = self.reply
            self.switched = output == "OK"
        elif args[:3] == ("nmcli", "--wait", "45"):
            self.activations.append(args[3:])
            if self.failure == "auth":
                self.assertEqual(options["input"], SECRET + "\n")
                return subprocess.CompletedProcess(argv, 4, "", "Authentication failed " + SECRET)
            output = ""
        elif args == ("nmcli", "-g", "IP4.ADDRESS", "device", "show", "wlan0"):
            output = "192.0.2.1/24"
        else:
            self.fail(f"意外命令：{args}")
        return subprocess.CompletedProcess(argv, 0, output, "")

    # ==================== 激活入口与频率判定 ====================

    def connect(self):
        """使用已选择的扫描项连接。"""
        wifi.connect(self.target.ssid, point=self.target)

    def test_inactive_and_same_channel(self):
        """热点未运行或同信道时无需控制接口和二次确认。"""
        self.service = "inactive"
        self.connect()
        self.assertFalse(any(args[0] == "iw" for args in self.calls))
        self.service = "active"
        self.source = (149, 5745)
        self.connect()
        self.assertEqual(self.confirm.call_count, 2)
        self.assertEqual(len(self.activations), 2)
        self.assertFalse(any(args[0] == "hostapd_cli" for args in self.calls))

    def test_cancel_password_before_csa(self):
        """输入密码时取消，连只读检查也不应执行。"""
        self.password.side_effect = ui.ReturnToMenu
        with self.assertRaises(ui.ReturnToMenu):
            self.connect()
        self.assertFalse(self.calls)

    def test_delayed_driver_update(self):
        """第一次轮询仍是旧频率，确认等待期间未发起连接。"""
        self.driver_ready = False

        def update_frequency(seconds):
            """模拟一次短暂等待后驱动报告目标信道。"""
            self.assertLessEqual(seconds, 0.1)
            self.assertTrue(self.switched)
            self.assertFalse(self.activations)
            self.driver_ready = True

        with patch.object(wifi_csa.time, "sleep", side_effect=update_frequency) as wait:
            self.connect()
        wait.assert_called_once()
        self.assertEqual(len(self.activations), 1)

    def test_supported_pairs(self):
        """遍历六组双向主频率，确认成功后才通过位置参数选择 BSSID。"""
        frequencies = {1: 2412, 2: 2417, 6: 2437, 11: 2462, 36: 5180, 44: 5220, 149: 5745, 157: 5785}
        for first, second in ((1, 6), (2, 6), (6, 11), (36, 44), (36, 149), (149, 157)):
            for start, end in ((first, second), (second, first)):
                self.source = start, frequencies[start]
                self.target = replace(TARGET, channel=str(end), frequency_mhz=frequencies[end])
                self.switched = False
                self.connect()
                self.assertEqual(self.calls[-4], (
                    "hostapd_cli", "-p", "/run/hostapd", "-i", "ap0", "status",
                ))
                self.assertEqual(self.activations[-1], (
                    "--ask", "device", "wifi", "connect", TARGET.bssid, "ifname", "wlan0",
                ))
        self.assertEqual(self.confirm.call_count, 12)

    def test_saved_and_manual(self):
        """已绑定的同名配置只选匹配项，手动输入遇到多个候选则保留原流程。"""
        other = replace(TARGET, bssid="02:11:22:33:44:66", channel="36", frequency_mhz=5180)
        with patch.object(wifi, "access_points", return_value=[other, TARGET]) as cache:
            wifi.connect(TARGET.ssid, replace(PROFILE, bssid=TARGET.bssid))
            cache.assert_called_once_with("no")
            self.assertTrue(self.switched)
            self.assertEqual(self.activations[0], (
                "connection", "up", "uuid", "uuid1", "ifname", "wlan0", "ap", TARGET.bssid,
            ))
            self.password.assert_not_called()
            self.switched = False
            wifi.connect(TARGET.ssid)
            self.assertFalse(self.switched)
            self.assertEqual(self.activations[-1][-5:], (TARGET.ssid, "ifname", "wlan0", "hidden", "yes"))

    def test_hidden_cancel(self):
        """缓存缺失的隐藏网络在用户取消后不激活。"""
        self.confirm.side_effect = [True, False]
        with patch.object(wifi, "access_points", return_value=[]), self.assertRaises(ui.ReturnToMenu):
            wifi.connect("隐藏")
        self.assertFalse(self.activations)

    def test_cross_band(self):
        """跨频段只允许确认后普通连接。"""
        self.source = 6, 2437
        self.confirm.side_effect = [True, False, True, True]
        with self.assertRaises(ui.ReturnToMenu):
            self.connect()
        self.assertFalse(self.activations)
        self.assertIn("2.4GHz", self.confirm.call_args.args[0])
        self.assertIn("5GHz", self.confirm.call_args.args[0])
        self.connect()
        self.assertFalse(self.switched)
        self.assertEqual(len(self.activations), 1)

    # ==================== 安全降级及失败提示 ====================

    def test_restricted_and_busy(self):
        """监管限制、未验证组合或现有 STA 均禁止 CSA。"""
        for self.restriction in (" (disabled)", " (no IR)", " (radar detection)", " (DFS)"):
            self.connect()
        self.restriction = ""
        self.source = (44, 5220)
        self.connect()
        self.source = (36, 5180)
        self.link = "Connected to other network"
        self.connect()
        self.assertEqual(self.confirm.call_count, 12)
        self.assertFalse(self.switched)

    def test_control_failures(self):
        """旧系统缺少套接字或命令、退出失败、返回 FAIL 时都需要再次确认。"""
        for self.failure in ("socket", "missing", "command", None):
            self.reply = "FAIL"
            self.connect()
        self.assertEqual(self.confirm.call_count, 8)
        self.assertEqual(len(self.activations), 4)

    def test_timeout(self):
        """只返回 OK 或 hostapd 未跟随时，使用 Mock 时钟验证有限等待及取消。"""
        for self.driver_ready, self.control_ready in ((False, True), (True, False)):
            self.switched = False
            self.confirm.side_effect = [True, False]
            with (
                patch.object(wifi_csa.time, "monotonic", side_effect=(tick / 10 for tick in range(40))),
                patch.object(wifi_csa.time, "sleep"), self.assertRaises(ui.ReturnToMenu),
            ):
                self.connect()
            self.assertIn("超时", self.confirm.call_args.args[0])
            self.assertFalse(self.activations)

    def test_client_loss(self):
        """原客户端消失时不能直接继续连接。"""
        self.after = ""
        self.confirm.side_effect = [True, False]
        with self.assertRaises(ui.ReturnToMenu):
            self.connect()
        self.assertFalse(self.activations)

    def test_activation_failed_after_switch(self):
        """CSA 成功不代表认证成功，错误和终端都不能出现密码。"""
        self.failure = "auth"
        with self.assertRaisesRegex(ValueError, "认证失败") as error:
            self.connect()
        self.assertTrue(self.switched)
        self.assertNotIn(SECRET, str(error.exception))
        self.assertNotIn(SECRET, self.output.getvalue())

    def test_error_messages(self):
        """退出码 4 不能推断权限或密码错误。"""
        cases = (
            (4, "", "激活失败"), (3, "", "超时"), (8, "", "NetworkManager"),
            (4, "DHCP failed", "获取 IP"), (10, "", "不可用"), (1, "not authorized", "授权"),
        )
        for code, detail, expected in cases:
            message = ui.wifi_failure(code, detail + SECRET, True)
            self.assertIn(expected, message)
            self.assertNotIn(SECRET, message)

    def test_scan_permission_denied(self):
        """扫描权限不足时不将原始错误传到终端。"""
        failure = subprocess.CompletedProcess([], 1, "", "Not authorized " + SECRET)
        with patch("subprocess.run", return_value=failure), self.assertRaisesRegex(OSError, "授权") as error:
            wifi.access_points("yes")
        self.assertNotIn(SECRET, str(error.exception))

    # ==================== 客户端保护与扫描界面 ====================

    def test_empty_hotspot(self):
        """无人时跨频和同频均不触发额外操作。"""
        with patch.object(wifi_csa, "clients", return_value=set()):
            self.connect()
            self.source = 6, 2437
            self.connect()
        self.assertEqual(self.confirm.call_count, 2)
        self.assertEqual(len(self.activations), 2)
        self.assertFalse(self.switched)

    def test_unknown_clients_and_reverse_band(self):
        """人数未知时三个入口均要求确认，取消不执行网络写操作。"""
        self.target = replace(TARGET, frequency_mhz=2437, channel="6", band="2.4G")
        other = replace(TARGET, bssid="02:11:22:33:44:66")
        bound = replace(PROFILE, bssid=TARGET.bssid)
        with (
            patch.object(wifi_csa, "clients", side_effect=OSError),
            patch.object(wifi, "access_points", return_value=[self.target, other]) as cache,
        ):
            for profile, point in ((None, self.target), (bound, None), (None, None)):
                self.confirm.side_effect = [True, False]
                with self.assertRaises(ui.ReturnToMenu):
                    wifi.connect(TARGET.ssid, profile, point)
                prompt = self.confirm.call_args.args[0]
                if profile or point:
                    self.assertIn("目标网络频段：2.4GHz", prompt)
                    self.assertTrue(self.confirm.call_args.kwargs["default_cancel"])
                else:
                    self.assertIn("无法确定目标", prompt)
            self.assertEqual(cache.call_count, 2)
            for invocation in cache.call_args_list:
                self.assertEqual(invocation.args, ("no",))
        self.assertFalse(self.switched)
        self.assertFalse(self.activations)

    def test_scan_display(self):
        """Mock 窄屏扫描与查询失败，热点只显示驱动报告值。"""
        with (
            patch.object(ui, "command", side_effect=["/device", "ssid 测试热点\nchannel 6 (2437 MHz)"]),
            patch.object(ui, "service_info", return_value={"ActiveState": "active"}),
            patch.object(wifi, "access_points", return_value=[TARGET]),
            patch.object(wifi, "last_scan_ms", side_effect=[1, 2]),
            patch.object(ui, "select_number", return_value=0),
            patch.object(ui, "console", ui.Console(width=36)),
        ):
            self.assertEqual(wifi.scan(), TARGET)
        for expected in ("测试热点", "2.4G", "10.1.1.1", "5 GHz", "149", "70%", "同名"):
            self.assertIn(expected, self.output.getvalue())
        with patch.object(ui, "command", side_effect=OSError):
            wifi.show_hotspot()
        self.assertIn("未知", self.output.getvalue())


class ConfirmationTests(unittest.TestCase):
    """验证跨频提醒真实输入处理。"""

    def test_default_cancel(self):
        """只有明确输入同意才继续。"""
        with redirect_stdout(io.StringIO()), patch("builtins.input", side_effect=["", "n", "Y", "1"]):
            for expected in (False, False, True, True):
                self.assertEqual(ui.confirm("跨频", default_cancel=True), expected)

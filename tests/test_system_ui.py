"""隔离系统调用，验证三个系统菜单的终端布局、翻页和结果提示。"""
import io
import os
import re
import unittest
from unittest.mock import patch

from rich.cells import cell_len
from rich.console import Console

from gf_console import ap, startup, system_menu as ui, wifi

# ==================== Mock 终端与状态 ====================

WIDTHS = (24, 36, 40, 60, 80, 120)
SSID = "[red]测试网络[/red]"
SERVICE = startup.StartupItem("web", "/home/测试 [app]/start.sh", "simple")
ACTIVE = {"ActiveState": "active", "UnitFileState": "enabled"}


class SystemMenuRenderingTests(unittest.TestCase):
    """用内存终端检查真实绘制函数，不操作主机网络或 systemd。"""

    def terminal(self, width, tty=False):
        """每次设置独立宽度，模拟交互终端或普通重定向。"""
        output = io.StringIO()
        terminal = Console(
            file=output, width=width, force_terminal=tty, legacy_windows=False,
            highlight=False, markup=False,
        )
        console_patch = patch.object(ui, "console", terminal)
        console_patch.start()
        self.addCleanup(console_patch.stop)
        return output

    def assert_width(self, output, width):
        """按终端字符列而非 Python 字符数校验折行。"""
        self.assertNotIn("\x1b", output)
        for line in output.splitlines():
            self.assertLessEqual(cell_len(line), width, line)

    # ==================== 宽度和菜单编号 ====================

    def test_menu_widths(self):
        """三组菜单必须完整、编号唯一，在临界宽度按列排列。"""
        for width in (*WIDTHS, 32, 59):
            for module in (startup, wifi, ap):
                with self.subTest(width=width, module=module.__name__):
                    output = self.terminal(width)
                    with patch.object(module, "show_status"), patch("builtins.input", return_value="0"):
                        module.run()
                    page = output.getvalue()
                    self.assert_width(page, width)
                    for number, label in enumerate(("退出", *module.OPTIONS)):
                        self.assertEqual(page.count(f"[{number}] {label}"), 1)
                    columns = 1
                    if width >= 60:
                        columns = 3
                    elif width >= 32:
                        columns = 2
                    first = next(line for line in page.splitlines() if "[1]" in line)
                    self.assertEqual(len(re.findall(r"\[\d\]", first)), columns)

    def test_status_widths(self):
        """长名称、符号、日志路径和一次性状态在不同窗口均可读。"""
        for width in WIDTHS:
            output = self.terminal(width)
            startup.service_table([
                ("web", "运行中", "已开启"), ("init", "执行成功", "已关闭"),
                ("worker_" * 6, "失败后重试中", "已开启"), ("stop", "已停止", "已关闭"),
                ("broken", "执行失败", "已关闭"),
            ])
            startup.describe(SERVICE)
            with patch.object(ui, "service_info", return_value={"ActiveState": "inactive"}), \
                    patch.object(ap, "public_config", return_value={"ssid": SSID}):
                ap.show_status()
            with patch.object(ui, "command", side_effect=["30 (disconnected)", ""]):
                wifi.show_status()
            page = output.getvalue()
            self.assert_width(page, width)
            compact = "".join(page.split())
            for label in ("已注册5", "运行中1", "已停止1", "执行成功", "失败后重试中",
                          "执行失败", "已断开", "未运行", SSID, "/home/测试[app]/start.sh"):
                self.assertIn(label, compact)
            self.assertNotIn("[1]", page)

    def test_scan_and_connected_status(self):
        """重复 SSID 保留编号、频段、信号与当前连接标记。"""
        points = [
            wifi.AccessPoint(SSID, "AA", "5G", "36", "71", True, "WPA2"),
            wifi.AccessPoint(SSID, "BB", "2.4G", "6", "29", False, "WPA2"),
        ]
        for width in WIDTHS:
            output = self.terminal(width)
            with (
                patch.object(ui, "service_info", return_value=ACTIVE),
                patch.object(ui, "command", side_effect=[
                    "100 (connected)", "192.168.31.45/24", "/device",
                    "ssid GeekForge\nchannel 6 (2437 MHz)",
                ]),
                patch.object(wifi, "access_points", return_value=points),
                patch.object(wifi, "last_scan_ms", side_effect=[10, 11]),
                patch("builtins.input", return_value="2"),
            ):
                wifi.show_status()
                self.assertEqual(wifi.scan(), points[1])
            page = output.getvalue()
            self.assert_width(page, width)
            compact = "".join(page.split())
            self.assertEqual(compact.count(SSID), 3)
            for label in ("GeekForge", "10.1.1.1", "跨频段", "2.4GHz", "5GHz", "36", "信道"):
                self.assertIn(label, compact)
            for label in ("已连接", "192.168.31.45", "[1]", "[2]", "当前", "71%", "29%"):
                self.assertIn(label, compact)

    # ==================== 操作与返回 ====================

    @patch.dict(os.environ, TERM="xterm-256color")
    def test_refresh_results(self):
        """每次新页面只清屏一次，失败和成功结果均保留至下次输入。"""
        output = self.terminal(40, tty=True)
        with (
            patch.object(ui, "interactive", return_value=True),
            patch.object(ap, "show_status") as status,
            patch.object(ui, "control_service", side_effect=[OSError("[bad] 权限不足"), None]),
            patch("builtins.input", side_effect=["1", "1", "0"]),
        ):
            ap.run()
        pages = output.getvalue().split("\x1b[2J")
        self.assertEqual(status.call_count, 3)
        self.assertEqual(len(pages), 4)
        self.assertIn("[bad] 权限不足", pages[2])
        self.assertNotIn("权限不足", pages[3])
        self.assertIn("启动热点成功", pages[3])
        self.assertLess(pages[3].index("启动热点成功"), pages[3].index("选择操作"))

    def test_details_and_logs_wait(self):
        """用户选择启动项后才显示编号，日志与详情主动返回。"""
        for choice in ("8", "9"):
            output = self.terminal(36)
            with (
                patch.object(startup, "show_status", return_value=[SERVICE]),
                patch.object(startup, "verified_info", return_value=ACTIVE),
                patch.object(ui, "command", return_value="日志 [red]保留[/red]"),
                patch("builtins.input", side_effect=[choice, "1", "0", "0"]) as inputs,
            ):
                startup.run()
            self.assertEqual(inputs.call_count, 4)
            page = output.getvalue()
            self.assertIn("[1] web", page)
            self.assertIn("回车或 0 返回", page)
            if choice == "8":
                self.assertIn("日志 [red]保留[/red]", page)
            else:
                self.assertIn("[app]", page)

    def test_empty_and_password_cancel(self):
        """空列表给出提示，取消密码输入不执行任何配置写入。"""
        output = self.terminal(36)
        with patch.object(startup, "UNIT_DIR") as root, patch("builtins.input", side_effect=["2", "0"]):
            root.glob.return_value = []
            startup.run()
        self.assertIn("已注册 0", output.getvalue())
        self.assertIn("没有可选", output.getvalue())
        with (
            patch.object(ap, "show_status"), patch.object(ui, "privileged_module") as write,
            patch("builtins.input", side_effect=["6", "0", "6", "1", "0"]),
            patch("getpass.getpass", return_value="0") as hidden,
        ):
            ap.run()
            hidden.assert_called_once()
            write.assert_not_called()

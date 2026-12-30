"""在临时目录和 Mock systemd 中验证启动项的生命周期及隔离。"""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch

from gf_console import startup, system_menu as ui


@unittest.skipUnless(os.name == "posix", "需要 Linux 文件系统及账户接口")
class StartupTests(unittest.TestCase):
    """不修改宿主系统的服务和账户。"""

    def setUp(self):
        """准备含空格、中文、引号和特殊字符的脚本及临时单元目录。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.script = self.root / '目录 %n $HOME # "引号" \\路径' / 'run $USER %i;%.sh'
        self.script.parent.mkdir()
        self.script.write_text("echo OK\n")
        self.item = startup.StartupItem("demo-1_A", str(self.script), "simple")
        self.path = self.root / self.item.unit
        directory = patch.object(startup, "UNIT_DIR", self.root)
        directory.start()
        self.addCleanup(directory.stop)
        self.loaded = {
            "Id": self.item.unit, "FragmentPath": str(self.path), "DropInPaths": "",
            "NeedDaemonReload": "no", "LoadState": "loaded", "ActiveState": "inactive",
            "UnitFileState": "disabled",
        }
        self.missing = {"LoadState": "not-found", "ActiveState": "inactive"}

    def test_unit_and_round_trip(self):
        """验证实际生成内容可逆，运行账户和两种模式不可混淆。"""
        content = self.item.render()
        self.assertIn("User=geekforge\n", content)
        self.assertIn("WorkingDirectory=" + str(self.script.parent).replace("%", "%%"), content)
        self.assertIn(r'\"引号\" \\路径/run $$USER %%i;%%.sh"', content)
        self.assertIn("Restart=on-failure\nRestartSec=3", content)
        self.path.write_text(content)
        self.assertEqual(startup.read_item(self.path), self.item)
        once = startup.StartupItem(self.item.name, self.item.script, "oneshot")
        self.assertNotIn("Restart", once.render())
        self.assertIn("RemainAfterExit=yes", once.render())
        self.assertIn("执行成功", startup.status_text(once, {"SubState": "exited", "Result": "success"}))
        self.assertIn("失败", startup.status_text(once, {"ActiveState": "failed"}))
        self.assertIn("已停止", startup.status_text(once, self.loaded))

    @unittest.skipUnless(shutil.which("systemd-analyze"), "需要 systemd-analyze")
    def test_systemd_verify(self):
        """离线语法检查，不向运行中的管理器加载测试单元。"""
        for mode in startup.MODES:
            item = startup.StartupItem(self.item.name, self.item.script, mode)
            self.path.write_text(item.render())
            result = subprocess.run(
                ["systemd-analyze", "verify", str(self.path)], capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(item.unit, result.stderr)

    def test_invalid_inputs(self):
        """拒绝路径穿越、配置注入、缺失脚本和非常规文件。"""
        for name in ("", ".", "../demo", "abc.service", "a;b", "a\nUser=root", "b" * 250, "中文"):
            with self.assertRaises(ValueError):
                startup.unit_name(name)
        for script in ("path", "//home/demo", "/tmp/../run.sh", "/a\nUser=root", "/tmp/\0run"):
            with self.assertRaises(ValueError):
                startup.StartupItem("demo", script, "simple").render()
        with patch("pwd.getpwnam") as account:
            account.return_value.pw_uid = 1000
            for path in (self.root, self.root / "missing.sh"):
                with self.assertRaises(ValueError):
                    startup.check_script(str(path))
            account.return_value.pw_uid = 0
            with self.assertRaisesRegex(ValueError, "root"):
                startup.check_script(self.item.script)
            account.return_value.pw_uid = 1000
            with patch.object(os, "geteuid", return_value=1000), patch.object(os, "access", return_value=False):
                with self.assertRaisesRegex(ValueError, "读取"):
                    startup.check_script(self.item.script)

    def test_add_choices(self):
        """先确认摘要再创建，开机自启动和立即执行分别选择。"""
        for enable, start, action in (("1", "2", 3), ("2", "1", 5), ("2", "2", None)):
            with (
                patch("builtins.input", side_effect=["demo", self.item.script, "2", enable, start, "1"]),
                patch.object(startup, "ensure_available"), patch.object(startup, "check_script"),
                patch.object(ui, "privileged_module") as write, patch.object(startup, "manage") as manage,
                redirect_stdout(io.StringIO()),
            ):
                startup.add_item()
                write.assert_called_once_with("gf_console.startup", "create", "demo", "oneshot", self.item.script)
                if action:
                    self.assertEqual(manage.call_args.args[1], action)
                else:
                    manage.assert_not_called()

    def test_first_registration(self):
        """模拟板端无匹配时过滤查询退出 1，添加预检和创建都应使用完整列表。"""
        list_command = ["systemctl", "list-unit-files", "--no-legend", "--no-pager"]

        def list_units(argv, **kwargs):
            """只在完整列表中返回名称相似的其他服务。"""
            if argv == list_command:
                return subprocess.CompletedProcess(argv, 0, f"{self.item.unit}.backup disabled\n")
            self.assertEqual(argv, [*list_command, self.item.unit])
            return subprocess.CompletedProcess(argv, 1, "")

        with (
            patch.object(ui, "service_info", side_effect=[self.missing, self.missing, self.loaded]),
            patch.object(ui, "control_service") as control,
            patch("subprocess.run", side_effect=list_units) as query,
        ):
            startup.ensure_available(self.item.unit)
            startup.create_unit(self.item)
            self.assertEqual(query.call_count, 2)
            control.assert_called_once_with("daemon-reload")
            self.assertEqual(startup.read_item(self.path), self.item)

    def test_unit_list_collision_and_error(self):
        """其他目录同名服务和完整列表查询失败都必须阻止创建。"""
        with (
            patch.object(ui, "service_info", return_value=self.missing),
            patch("subprocess.run") as query, patch.object(ui, "control_service") as control,
        ):
            query.return_value = subprocess.CompletedProcess([], 0, f"  {self.item.unit}  disabled\n")
            with self.assertRaisesRegex(ValueError, "同名服务"):
                startup.create_unit(self.item)
            query.return_value = subprocess.CompletedProcess([], 1, "")
            with self.assertRaisesRegex(OSError, "systemctl 失败"):
                startup.create_unit(self.item)
            control.assert_not_called()
            self.assertFalse(self.path.exists())

    def test_creation_and_collision(self):
        """只发布新文件，已有条目、别名、其他目录的同名服务均受保护。"""
        with (
            patch.object(ui, "command", return_value=""), patch.object(ui, "service_info") as info,
            patch.object(ui, "control_service") as control,
        ):
            info.side_effect = [self.missing, self.loaded, self.missing]
            startup.create_unit(self.item)
            control.assert_called_once_with("daemon-reload")
            self.assertEqual(startup.read_item(self.path), self.item)
            with self.assertRaises(ValueError):
                startup.create_unit(self.item)
            self.path.unlink()
            info.side_effect = None
            info.return_value = self.loaded
            with self.assertRaises(ValueError):
                startup.create_unit(self.item)
            self.path.symlink_to(self.script)
            info.return_value = self.missing
            with self.assertRaises(ValueError):
                startup.create_unit(self.item)
            self.assertEqual(self.script.read_text(), "echo OK\n")

    def test_isolation(self):
        """同前缀服务、篡改单元、覆盖文件和加载路径不一致时不能管理。"""
        with (
            patch.object(ui, "service_info") as info, patch.object(ui, "control_service") as control,
            redirect_stdout(io.StringIO()),
        ):
            info.return_value = self.loaded
            for content in ("[Service]\nUser=root", self.item.render() + "Alias=someone.service\n"):
                self.path.write_text(content)
                self.assertEqual(startup.show_status(), [])
                with self.assertRaises(ValueError):
                    startup.delete_unit(self.item)
            self.path.write_text(self.item.render())
            for change in ({"FragmentPath": "/other"}, {"DropInPaths": "override.conf"},
                           {"Id": "other.service"}, {"NeedDaemonReload": "yes"}):
                info.return_value = {**self.loaded, **change}
                with self.assertRaises(ValueError):
                    startup.manage(self.item, 6)
            control.assert_not_called()

    def test_rollback_on_reload_failure(self):
        """重载失败时撤销新建的单元，保留脚本，并再次重载。"""
        with (
            patch.object(ui, "service_info", return_value=self.missing),
            patch.object(ui, "command", return_value=""),
            patch.object(ui, "control_service", side_effect=[OSError("重载失败"), None]) as control,
        ):
            with self.assertRaisesRegex(OSError, "重载失败"):
                startup.create_unit(self.item)
            self.assertEqual(control.call_args_list, [call("daemon-reload"), call("daemon-reload")])
            self.assertFalse(self.path.exists())
            self.assertTrue(self.script.is_file())

    def test_moved_script(self):
        """移动脚本后仍可查看详情，不允许启动失效路径。"""
        self.path.write_text(self.item.render())
        self.script.rename(self.root / "moved.sh")
        output = io.StringIO()
        with (
            patch.object(ui, "service_info", return_value=self.loaded), redirect_stdout(output),
            patch.object(ui, "control_service") as control, patch("pwd.getpwnam") as account,
        ):
            account.return_value.pw_uid = 1000
            startup.manage(self.item, 9)
            self.assertIn("已移动", output.getvalue())
            with self.assertRaisesRegex(ValueError, "已移动"):
                startup.manage(self.item, 5)
            control.assert_not_called()

    def test_delete_and_logs(self):
        """未确认时保留服务，确认后仅停止禁用并删除服务，原始脚本仍在。"""
        self.path.write_text(self.item.render())
        with (
            patch.object(ui, "service_info", return_value=self.loaded), redirect_stdout(io.StringIO()),
            patch.object(ui, "control_service") as control, patch.object(ui, "command") as command,
            patch.object(ui, "confirm", return_value=False), patch.object(ui, "privileged_module") as write,
        ):
            startup.manage(self.item, 2)
            write.assert_not_called()
            startup.manage(self.item, 8)
            command.assert_called_once_with(
                "journalctl", "-u", self.item.unit, "-n", "30", "--no-pager", admin=True,
            )
            startup.delete_unit(self.item)
            self.assertFalse(self.path.exists())
            self.assertTrue(self.script.is_file())
            self.assertEqual(control.call_args_list, [
                call("stop", self.item.unit), call("disable", self.item.unit), call("daemon-reload"),
            ])

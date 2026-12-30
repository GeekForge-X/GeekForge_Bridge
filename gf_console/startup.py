"""将用户 Shell 脚本注册为固定普通账户的 systemd 服务。"""
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import sys
import tempfile

from . import system_menu as ui

# ==================== 服务定义 ====================

UNIT_DIR = Path("/etc/systemd/system")
PREFIX = "gf-startup-"
MARKER = "# Managed by gf startup"
RUN_USER = "geekforge"
MODES = {"simple": "常驻运行", "oneshot": "开机执行一次"}
OPTIONS = (
    "添加启动项", "删除启动项", "开启开机自启动", "关闭开机自启动",
    "立即启动", "停止运行", "重启服务", "查看运行日志", "查看启动项详情",
)


def unit_name(name):
    """只允许安全的单段名称，完整文件名不得超过 systemd 的 255 字节限制。"""
    unit = f"{PREFIX}{name}.service"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or len(unit) > 255:
        raise ValueError("名称仅限英文字母、数字、_ 和 -，且不能过长。")
    return unit


def validate_path(script):
    """禁止相对路径、父目录跳转及能在单元文件中产生换行的字符。"""
    path = PurePosixPath(script)
    if path.anchor != "/" or ".." in path.parts or not script.isprintable() or str(path) != script:
        raise ValueError("请输入规范的脚本绝对路径，不得包含 .. 或控制字符。")


def check_script(script):
    """检查实际运行账户及脚本访问权限，不要求脚本本身具有执行位。"""
    validate_path(script)
    import pwd

    try:
        uid = pwd.getpwnam(RUN_USER).pw_uid
    except KeyError:
        raise ValueError(f"找不到运行账户 {RUN_USER}。") from None
    if uid == 0:
        raise ValueError("禁止使用 root 运行启动脚本。")
    if not Path(script).is_file():
        raise ValueError("脚本不存在、已移动或不是普通文件。")
    if uid == os.geteuid():
        if not os.access(script, os.R_OK):
            raise ValueError(f"{RUN_USER} 无法读取脚本。")
    else:
        try:
            ui.command("sudo", "-u", RUN_USER, "--", "test", "-r", script)
        except OSError:
            raise ValueError(f"请检查 sudo 权限和 {RUN_USER} 对脚本的读取权限。") from None


@dataclass(frozen=True)
class StartupItem:
    """从服务文件还原的启动项，不另外维护注册数据库。"""

    name: str
    script: str
    mode: str

    @property
    def unit(self):
        """统一生成并校验服务文件名。"""
        return unit_name(self.name)

    @property
    def directory(self):
        """保留用户原始路径，工作目录取脚本父目录。"""
        return str(PurePosixPath(self.script).parent)

    def render(self):
        """WorkingDirectory 是路径，ExecStart 则按 systemd 参数规则单独转义。"""
        unit_name(self.name)
        validate_path(self.script)
        if self.mode not in MODES:
            raise ValueError("无效运行模式。")
        directory = self.directory.replace("%", "%%")
        if directory.endswith(("\\", " ")):
            directory += "/."
        argument = self.script.replace("\\", "\\\\").replace('"', '\\"')
        argument = argument.replace("%", "%%").replace("$", "$$")
        lines = [
            MARKER, "[Unit]", f"Description=GeekForge Startup - {self.name}",
            "After=network.target", "", "[Service]", f"Type={self.mode}",
            f"User={RUN_USER}", "NoNewPrivileges=yes",
            f"WorkingDirectory={directory}", f'ExecStart=/bin/bash "{argument}"',
        ]
        if self.mode == "simple":
            lines.extend(["Restart=on-failure", "RestartSec=3"])
        else:
            # 成功后保留 active/exited，区别于从未执行和执行失败。
            lines.append("RemainAfterExit=yes")
        lines.extend(["", "[Install]", "WantedBy=multi-user.target", ""])
        return "\n".join(lines)


# ==================== 归属校验与注册 ====================


def read_item(path):
    """只认本工具的完整模板，拒绝链接、额外指令及手动替换的服务。"""
    if path.is_symlink() or not path.is_file():
        raise ValueError("启动项文件无效。")
    content = path.read_bytes().decode()
    name = path.stem.removeprefix(PREFIX)
    mode = re.search(r"^Type=(simple|oneshot)$", content, re.M)
    argument = re.search(r'^ExecStart=/bin/bash "(.*)"$', content, re.M)
    if not mode or not argument or not content.startswith(MARKER + "\n"):
        raise ValueError("不是 gf startup 创建的服务。")
    script = re.sub(r'\\(["\\])', r"\1", argument[1]).replace("%%", "%").replace("$$", "$")
    item = StartupItem(name, script, mode[1])
    if path != UNIT_DIR / item.unit or item.render() != content:
        raise ValueError("服务文件与注册模板不符。")
    return item


def verified_info(item):
    """拒绝别名、覆盖指令和 systemd 仍在使用的旧版本。"""
    path = UNIT_DIR / item.unit
    info = ui.service_info(item.unit)
    if (
        read_item(path) != item or info.get("Id") != item.unit
        or info.get("FragmentPath") != str(path) or info.get("DropInPaths")
        or info.get("LoadState") != "loaded" or info.get("NeedDaemonReload") != "no"
    ):
        raise ValueError("服务来源或加载状态异常，已拒绝操作。")
    return info


def ensure_available(unit):
    """同时检查磁盘和管理器，避免覆盖其他搜索目录中的同名服务。"""
    info = ui.service_info(unit)
    if (
        os.path.lexists(UNIT_DIR / unit) or info.get("LoadState") != "not-found"
        or info.get("DropInPaths") or info.get("ActiveState") != "inactive"
        or ui.command("systemctl", "list-unit-files", "--no-legend", "--no-pager", unit)
    ):
        raise ValueError("同名服务或覆盖配置已存在，不能注册。")


def create_unit(item):
    """在系统目录中以硬链接独占发布完整文件，并立即重载。"""
    contents = item.render()
    ensure_available(item.unit)
    path = UNIT_DIR / item.unit
    with tempfile.NamedTemporaryFile(dir=UNIT_DIR) as temporary:
        temporary.write(contents.encode())
        temporary.flush()
        os.chmod(temporary.name, 0o644)
        os.link(temporary.name, path)
    try:
        ui.control_service("daemon-reload")
        verified_info(item)
    except (OSError, ValueError):
        if read_item(path) == item:
            path.unlink()
            ui.control_service("daemon-reload")
        raise


def delete_unit(item):
    """只移除核实过的服务文件，不访问或删除脚本及工程目录。"""
    verified_info(item)
    ui.control_service("stop", item.unit)
    ui.control_service("disable", item.unit)
    verified_info(item)
    (UNIT_DIR / item.unit).unlink()
    ui.control_service("daemon-reload")


def file_operation(action, name, mode, script):
    """短时提权入口，不接受自定义单元内容、目标目录或执行账户。"""
    item = StartupItem(name, script, mode)
    if action == "create":
        check_script(script)
        create_unit(item)
    elif action == "delete":
        delete_unit(item)
    else:
        raise ValueError("未知启动项操作。")


# ==================== 状态与交互 ====================


def status_text(item, info):
    """一次性任务成功后显示已执行，失败不当作正常停止。"""
    running, boot = ui.service_state(info)
    if item.mode == "oneshot" and info.get("SubState") == "exited":
        if info.get("Result") == "success":
            running = "执行成功"
        else:
            running = "执行失败"
    if info.get("SubState") == "auto-restart":
        running = "失败后重试中"
    return f"{running} · 自启动 {boot}"


def show_status():
    """从固定目录列出已注册项，编号与本轮选择使用同一份列表。"""
    items = []
    for path in sorted(UNIT_DIR.glob(f"{PREFIX}*.service")):
        try:
            items.append(read_item(path))
        except (ValueError, OSError):
            continue
    print(f"已注册 {len(items)} 项")
    for number, item in enumerate(items, 1):
        try:
            state = status_text(item, verified_info(item))
        except (OSError, ValueError) as error:
            state = str(error)
        print(f"启动项 {number} · {item.name}")
        print("  ", state)
    return items


def describe(item):
    """展示注册摘要和详情共用的固定配置。"""
    print("名称", item.name)
    print("脚本", item.script)
    print("工作目录", item.directory)
    print("运行用户", RUN_USER)
    print("运行模式", MODES[item.mode])


def add_item():
    """逐步确认运行方式和两个独立选项，注册成功后再按需执行。"""
    name = input("启动项名称（0 返回）：")
    if name == "0":
        return
    ensure_available(unit_name(name))
    script = input("Shell 脚本绝对路径（0 返回）：")
    if script == "0":
        return
    check_script(script)
    print("[1] 常驻运行，主进程须前台运行")
    print("[2] 开机执行一次")
    mode = list(MODES)[ui.select_number("运行模式，0 返回", 2)]
    item = StartupItem(name, script, mode)
    enable = ui.select_number("开机自启动 1 是，2 否，0 返回", 2) == 0
    start = ui.select_number("立即执行 1 是，2 否，0 返回", 2) == 0
    describe(item)
    answers = {True: "是", False: "否"}
    print(f"开机自启动 {answers[enable]} · 立即执行 {answers[start]}")
    if not ui.confirm("确认注册以上启动项？"):
        return
    ui.privileged_module(__name__, "create", name, mode, script)
    print("已注册", item.unit)
    if enable:
        manage(item, 3)
    if start:
        manage(item, 5)


def manage(item, number):
    """每次操作前重新核对归属，脚本丢失不妨碍查看日志和删除。"""
    info = verified_info(item)
    if number == 2:
        if ui.confirm(f"停止、禁用并删除 {item.name}？\n将保留原始脚本。"):
            ui.privileged_module(__name__, "delete", item.name, item.mode, item.script)
            print("已删除启动项。")
    elif number == 8:
        print(ui.command("journalctl", "-u", item.unit, "-n", "30", "--no-pager", admin=True))
    elif number == 9:
        describe(item)
        print(status_text(item, info))
        if not Path(item.script).is_file():
            print("脚本不存在、已移动或不可访问。")
    else:
        action = {3: "enable", 4: "disable", 5: "start", 6: "stop", 7: "restart"}[number]
        if number in (3, 5, 7):
            check_script(item.script)
        if number == 5 and info.get("ActiveState") == "active":
            print("服务已启动，如需重新执行请选 7。")
            return
        try:
            ui.control_service(action, item.unit)
        except OSError as error:
            raise ValueError(f"{error}\n请选 8 查看运行日志。") from None
        print(status_text(item, verified_info(item)))


def handle(number, items):
    """使用当前菜单的启动项列表选择目标，不接受任意服务名。"""
    if number == 1:
        add_item()
    elif items:
        item = items[ui.select_number("选择启动项，0 返回", len(items))]
        manage(item, number)
    else:
        print("没有可选的启动项。")


def run():
    """进入启动项管理菜单。"""
    ui.menu("开机启动管理", OPTIONS, show_status, handle)


if __name__ == "__main__":
    try:
        file_operation(*sys.argv[1:])
    except (OSError, ValueError, TypeError):
        sys.exit("启动项文件操作失败。")

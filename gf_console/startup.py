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
    "添加启动项", "删除启动项", "开启自启", "关闭自启",
    "立即启动", "停止运行", "重启服务", "查看日志", "查看详情",
)
GROUPS = (("启动项管理", (1, 2, 3, 4)), ("运行控制", (5, 6, 7)), ("查看信息", (8, 9, 0)))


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
    ):
        raise ValueError("同名服务或覆盖配置已存在，不能注册。")

    # 部分 systemd 版本按名称查询无匹配时退出码为 1。完整查询成功后再精确比较首列。
    unit_files = ui.command("systemctl", "list-unit-files", "--no-legend", "--no-pager")
    for line in unit_files.splitlines():
        columns = line.split(maxsplit=1)
        if columns and columns[0] == unit:
            raise ValueError("同名服务已存在，不能注册。")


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
    rows = []
    for item in items:
        try:
            status = status_text(item, verified_info(item))
            running, _, boot = status.partition(" · 自启动 ")
            rows.append((item.name, running, boot))
        except (OSError, ValueError) as error:
            rows.append((item.name, "异常", "未知"))
            ui.console.print(ui.Text(f"! {item.name} · {error}", ui.BAD))
    service_table(rows)
    return items


def service_table(rows):
    """主列表不带编号，执行成功、重试和失败不计入已停止。"""
    active = sum(status == "运行中" for _, status, _ in rows)
    stopped = sum(status == "已停止" for _, status, _ in rows)
    stopped_color = ui.MUTED
    if stopped:
        stopped_color = ui.WARN
    gap = "    "
    if ui.console.width < ui.WIDE:
        gap = "  "
    ui.console.print(ui.Text.assemble(
        (f"已注册 {len(rows)}", ui.MUTED), (f"{gap}运行中 {active}", ui.GOOD),
        (f"{gap}已停止 {stopped}", stopped_color),
    ))
    if not rows:
        return
    if ui.console.width < ui.COMPACT:
        for name, running, boot in rows:
            ui.console.print(ui.Text(name, "bold " + ui.MAIN))
            ui.console.print(ui.Text.assemble(ui.state(running), "  ", ui.state(boot)))
        return
    if ui.console.width >= ui.WIDE:
        ui.console.print()
        table = ui.grid(None, None, None)
        headers = ("服务名称", "运行状态", "开机自启动")
    else:
        status_width = 10
        if any("重试" in status for _, status, _ in rows):
            status_width = 14
        table = ui.grid(None, status_width, 8)
        headers = ("服务名称", "运行状态", "开机自启")
    table.add_row(*(ui.Text(label, ui.MUTED) for label in headers))
    for name, running, boot in rows:
        table.add_row(ui.Text(name, "bold " + ui.MAIN), ui.state(running), ui.state(boot))
    ui.console.print(table)


def describe(item):
    """详情和确认页保留完整路径与运行配置。"""
    ui.facts(
        ("启动项名称", item.name), ("运行模式", MODES[item.mode]),
        ("脚本路径", item.script), ("工作目录", item.directory), ("运行用户", RUN_USER),
    )


def add_item():
    """逐步确认运行方式和两个独立选项，注册成功后再按需执行。"""
    ui.header("添加启动项")
    name = ui.ask("1/5 启动项名称（0 返回）")
    if name == "0":
        return
    ensure_available(unit_name(name))
    script = ui.ask("2/5 脚本绝对路径（0 返回）")
    if script == "0":
        return
    check_script(script)
    ui.console.print(ui.Text("[1] 常驻运行，主进程须前台运行\n[2] 开机执行一次", ui.MUTED))
    mode = list(MODES)[ui.select_number("3/5 运行模式，0 返回", 2)]
    item = StartupItem(name, script, mode)
    enable = ui.select_number("4/5 开机自启 1 是，2 否，0 返回", 2) == 0
    start = ui.select_number("5/5 立即执行 1 是，2 否，0 返回", 2) == 0
    ui.header("确认启动项")
    describe(item)
    answers = {True: "是", False: "否"}
    ui.facts(("开机自启动", answers[enable]), ("立即执行", answers[start]))
    ui.rule()
    if not ui.confirm("确认注册以上启动项？"):
        return
    ui.privileged_module(__name__, "create", name, mode, script)
    ui.result(f"{name} 已注册")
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
            ui.result(f"{item.name} 已删除")
    elif number == 8:
        logs = ui.command("journalctl", "-u", item.unit, "-n", "30", "--no-pager", admin=True)
        ui.console.print(ui.Text(str(logs) or "暂无日志", ui.MAIN))
    elif number == 9:
        describe(item)
        running, _, boot = status_text(item, info).partition(" · 自启动 ")
        ui.facts(("运行状态", ui.state(running)), ("开机自启动", ui.state(boot)))
        if not Path(item.script).is_file():
            ui.console.print(ui.Text("! 脚本不存在、已移动或不可访问。", ui.BAD))
    else:
        action = {3: "enable", 4: "disable", 5: "start", 6: "stop", 7: "restart"}[number]
        if number in (3, 5, 7):
            check_script(item.script)
        if number == 5 and info.get("ActiveState") == "active":
            ui.result("服务已启动，如需重新执行请选 7。", ui.WARN)
            return
        try:
            ui.control_service(action, item.unit)
        except OSError as error:
            raise ValueError(f"{error}\n请选 8 查看运行日志。") from None
        status = status_text(item, verified_info(item))
        if number in (3, 4):
            ui.result(f"{item.name} · {OPTIONS[number - 1]}成功")
        elif "失败" in status:
            ui.result(f"{item.name} · {status}", ui.BAD)
        elif number in (5, 7) and status.startswith(("运行中", "执行成功")):
            action_name = {5: "启动", 7: "重启"}[number]
            ui.result(f"{item.name} · {action_name}成功")
        else:
            ui.result(f"{item.name} · {status}")


def handle(number, items):
    """使用当前菜单的启动项列表选择目标，不接受任意服务名。"""
    if number == 1:
        add_item()
    elif items:
        title = OPTIONS[number - 1]
        ui.header(title)
        for index, entry in enumerate(items, 1):
            ui.console.print(ui.Text.assemble((f"[{index}] ", ui.BRAND), entry.name))
        ui.rule()
        item = items[ui.select_number("选择启动项，0 返回", len(items))]
        if number in (8, 9):
            ui.header(f"{title} · {item.name}")
        manage(item, number)
        if number in (8, 9):
            ui.back()
    else:
        ui.result("没有可选的启动项。", ui.WARN)


def run():
    """进入启动项管理菜单。"""
    ui.menu("开机启动管理", OPTIONS, GROUPS, show_status, handle)


if __name__ == "__main__":
    try:
        file_operation(*sys.argv[1:])
    except (OSError, ValueError, TypeError):
        sys.exit("启动项文件操作失败。")

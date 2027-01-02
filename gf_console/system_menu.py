"""系统管理菜单共用的数字输入、命令执行和 systemd 状态读取。"""
import getpass
import os
import subprocess
import sys
import warnings
from itertools import zip_longest

from rich.console import Console
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

# ==================== 终端样式与布局 ====================

BRAND, GOOD, WARN, BAD = "#62d6ec", "#69e5ae", "#ffca78", "#ff8888"
MAIN, MUTED, LINE = "#edf3fc", "#9cacc2", "#40516a"
# 支持 COLORFGBG 的浅色终端使用高对比度前景，其余终端沿用默认背景。
if os.getenv("COLORFGBG", "").split(";")[-1] in ("7", "15"):
    BRAND, GOOD, WARN, BAD = "#006b83", "#006442", "#905000", "#af2424"
    MAIN, MUTED, LINE = "default", "#48596d", "#788698"

WIDE = 60
COMPACT = 32
# 让 Rich 自行识别输出重定向，管道输入时也禁用终端控制序列。
terminal_mode = None
if sys.stdin is None or not sys.stdin.isatty():
    terminal_mode = False
console = Console(highlight=False, markup=False, emoji=False, force_terminal=terminal_mode)
# 一次操作可能产生多个结果，例如注册成功但立即启动失败。
_messages = None


def interactive():
    """仅真实交互终端允许清屏，重定向不影响已有文本。"""
    return console.is_terminal and not console.is_dumb_terminal and sys.stdin.isatty()


def rule():
    """按当前窗口宽度绘制分隔线。"""
    console.print(Rule(style=LINE))


def header(title):
    """进入页面时只清除可见区域，不进入备用屏幕。"""
    if interactive():
        console.clear()
    console.print(Text.assemble(("GeekForge", "bold " + BRAND), (" / ", MUTED), (title, "bold " + MAIN)))
    rule()


def grid(*widths):
    """指定固定列宽，其余列平分剩余字符，内容按中文显示宽度折行。"""
    table = Table.grid(expand=True, padding=(0, 1))
    for width in widths:
        if width:
            table.add_column(width=width, overflow="fold")
        else:
            table.add_column(ratio=1, overflow="fold")
    return table


def facts(*pairs):
    """宽屏左右配对，窄屏每行一个字段，路径等长值完整折行。"""
    columns = 1
    if console.width >= WIDE:
        columns = 2
    cells = []
    for label, content in pairs:
        if isinstance(content, str):
            content = Text(content, MAIN)
        cell = Text.assemble((label + " ", MUTED), content)
        if cell.cell_len * 2 + 1 > console.width:
            columns = 1
        cells.append(cell)
    table = grid(*([None] * columns))
    for start in range(0, len(cells), columns):
        table.add_row(*cells[start:start + columns])
    console.print(table)


def state(label):
    """颜色和文字同时表达状态，自启动标记与运行标记分开。"""
    if label in ("运行中", "已连接"):
        return Text("● " + label, GOOD)
    if label in ("已停止", "已断开"):
        return Text("○ " + label, WARN)
    if label in ("已开启", "执行成功"):
        return Text(label, GOOD)
    if "失败" in label or "异常" in label:
        return Text("! " + label, BAD)
    if label in ("已关闭", "未知", "--"):
        return Text(label, MUTED)
    return Text(label, WARN)


def actions(options, groups):
    """桌面按业务分组，手机按原编号从左到右排列。"""
    rule()
    labels = ("退出", *options)
    if console.width >= WIDE:
        table = grid(None, None, None)
        table.add_row(*(Text(title, "bold " + MUTED) for title, numbers in groups))
        rows = zip_longest(*(numbers for title, numbers in groups))
    else:
        columns = 1
        if console.width >= COMPACT:
            columns = 2
        table = grid(*([None] * columns))
        order = [*range(1, len(labels)), 0]
        rows = [order[i:i + columns] for i in range(0, len(order), columns)]
    for row in rows:
        cells = []
        for number in row:
            if number is None:
                cells.append("")
            else:
                cells.append(Text.assemble((f"[{number}] ", "bold " + BRAND), (labels[number], MAIN)))
        table.add_row(*cells)
    console.print(table)
    rule()


def result(message, color=GOOD):
    """将本次操作的结果保留到主菜单底部，避免清屏丢失。"""
    prefix = "✓ "
    if color != GOOD:
        prefix = "! "
    line = Text(prefix + message, color)
    if _messages is None:
        console.print(line)
    else:
        _messages.append(line)


# ==================== 交互输入 ====================


class ReturnToMenu(Exception):
    """取消当前操作并返回主菜单。"""


def ask(label):
    """使用普通行输入，保留路径、SSID 中的前后空格。"""
    console.print(Text("› " + label + "：", "bold " + BRAND), end="")
    answer = input()
    if not interactive():
        console.print()
    return answer


def back():
    """详情与日志保留到用户主动返回。"""
    rule()
    while ask("回车或 0 返回").strip() not in ("", "0"):
        console.print(Text("请输入 0 或直接回车。", BAD))


def choose(prompt, count):
    """限定数字范围，0 由调用方决定返回或退出。"""
    while True:
        number = ask(prompt).strip()
        if number.isascii() and number.isdecimal() and len(number) <= len(str(count)):
            if int(number) <= count:
                return int(number)
        console.print(Text(f"! 编号无效，请输入 0 到 {count}。", BAD))


def select_number(prompt, count):
    """将子菜单中的有效编号转换为从零开始的索引。"""
    number = choose(prompt, count)
    if not number:
        raise ReturnToMenu
    return number - 1


def confirm(prompt, *, default_cancel=False):
    """明确同意后才继续可能中断连接或覆盖配置的操作。"""
    console.print(Text(prompt, WARN))
    if default_cancel:
        return ask("[y/N]").strip().lower() in ("y", "yes", "1")
    return choose("1 确认，0 返回", 1) == 1


def read_password(prompt):
    """终端无法关闭回显时拒绝降级为明文输入。"""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            console.print(Text("› " + prompt, "bold " + BRAND), end="")
            password = getpass.getpass("")
        except getpass.GetPassWarning:
            raise ValueError("无法隐藏密码，请使用交互终端。") from None
    if password == "0":
        raise ReturnToMenu
    if any(character in password for character in "\r\n\0"):
        raise ValueError("密码含非法字符。")
    return password


def menu(title, options, groups, show_status, handle):
    """一次输入驱动一次重绘，状态、结果与下次输入始终在同一页。"""
    global _messages
    _messages = []
    try:
        while True:
            header(title)
            try:
                entries = show_status()
            except (OSError, ValueError) as error:
                console.print(Text(f"! 状态读取失败：{error}", BAD))
                entries = None
            actions(options, groups)
            for message in _messages:
                console.print(message)
            _messages.clear()
            number = choose(f"选择操作 [0-{len(options)}]", len(options))
            if number == 0:
                return
            try:
                handle(number, entries)
            except ReturnToMenu:
                continue
            except (OSError, ValueError) as error:
                result(f"操作失败：{error}", BAD)
    except EOFError:
        return
    finally:
        _messages = None


# ==================== 系统命令 ====================


def wifi_failure(code, stderr, activating):
    """只用 nmcli 错误特征选择固定提示，不回显可能含凭据的原始输出。"""
    message = stderr.lower()
    if code == 8 or "networkmanager is not running" in message:
        return "NetworkManager 未运行，请检查服务状态。"
    if code == 3 or "timed out" in message:
        return "网络操作超时，请刷新确认实际状态。"
    denied = ("not authorized", "permission denied", "not permitted", "not allowed to execute")
    if any(hint in message for hint in denied):
        return "网络操作未获授权，请检查权限。"
    if not activating:
        return f"无法获取无线扫描结果（nmcli {code}）。"
    if "secrets were required" in message or "no secrets" in message:
        return "缺少可用的认证信息，请检查密码或已保存配置。"
    if "authentication failed" in message or "wrong password" in message:
        return "WiFi 认证失败，请检查密码。"
    if "ip configuration could not be reserved" in message or "dhcp failed" in message:
        return "获取 IP 地址失败，请检查 DHCP 或网络配置。"
    unavailable = ("could not be found", "no suitable device", "no network with ssid")
    if code == 10 or any(hint in message for hint in unavailable):
        return "目标网络、配置或无线设备不可用，请重新扫描。"
    return f"网络激活失败（nmcli {code}），请检查信号和已保存配置。"


def command(*args, admin=False, stdin=None, timeout=30):
    """仅按参数数组执行。密码从标准输入传递，不显示命令行或原始错误。"""
    argv = list(args)
    if admin and os.geteuid() != 0:
        argv = ["sudo", "--", *argv]
    try:
        result = subprocess.run(
            argv, input=stdin, capture_output=True, timeout=timeout,
            encoding="utf-8", errors="replace", env={**os.environ, "LC_ALL": "C.UTF-8"},
        )
    except subprocess.TimeoutExpired:
        raise OSError(f"{args[0]} 超时，请刷新确认实际状态。") from None
    except FileNotFoundError:
        raise OSError(f"找不到命令 {argv[0]}，请检查系统安装。") from None
    if result.returncode:
        if args[:2] == ("nmcli", "--wait"):
            raise OSError(wifi_failure(result.returncode, result.stderr, activating=True))
        if args[0] == "nmcli" and ("--rescan" in args or "GENERAL.DBUS-PATH" in args):
            raise OSError(wifi_failure(result.returncode, result.stderr, activating=False))
        if args[0] == "nmcli" and result.returncode == 3:
            raise OSError("网络操作超时，请检查信号和密码。")
        raise OSError(f"{args[0]} 失败（{result.returncode}），请检查权限及服务状态。")
    return result.stdout.rstrip("\n")


def privileged_module(module, *args, stdin=None):
    """用已安装环境执行固定文件操作，隔离当前目录和用户 Python 环境。"""
    try:
        return command(sys.executable, "-I", "-m", module, *args, admin=True, stdin=stdin, timeout=180)
    except OSError as error:
        raise OSError(f"系统文件操作失败，请检查授权、安装及文件状态。\n{error}") from None


def service_info(unit):
    """一次查询运行、启用及服务来源信息，不读取可能含密钥的环境变量。"""
    fields = (
        "Id,FragmentPath,DropInPaths,NeedDaemonReload,LoadState,"
        "ActiveState,SubState,UnitFileState,Result"
    )
    output = command("systemctl", "--no-pager", "show", "-p", fields, unit)
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def service_state(info):
    """运行和自启动互相独立，未知状态保留系统原文。"""
    if info.get("LoadState") == "not-found":
        return "未安装", "未知"
    active = info.get("ActiveState", "未知")
    enabled = info.get("UnitFileState", "未知")
    states = {
        "active": "运行中", "inactive": "已停止", "failed": "执行失败",
        "activating": "启动中", "deactivating": "停止中",
    }
    boot = {"enabled": "已开启", "disabled": "已关闭", "enabled-runtime": "仅本次"}
    return states.get(active, active), boot.get(enabled, enabled)


def control_service(action, *units):
    """只在明确选择管理操作后提权，等待 systemd 完成任务。"""
    command("systemctl", "--no-pager", action, *units, admin=True, timeout=120)


def frequency_band(frequency_mhz):
    """根据实际 MHz 读数判断频段，不使用配置值推断。"""
    if 2400 <= frequency_mhz < 2500:
        return "2.4G"
    if 4900 <= frequency_mhz < 5925:
        return "5G"
    return "未知"

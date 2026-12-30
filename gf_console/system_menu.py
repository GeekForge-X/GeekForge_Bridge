"""系统管理菜单共用的数字输入、命令执行和 systemd 状态读取。"""
import getpass
import os
import subprocess
import sys
import warnings

# ==================== 交互输入 ====================


class ReturnToMenu(Exception):
    """取消当前操作并返回主菜单。"""


def choose(prompt, count):
    """限定数字范围，0 由调用方决定返回或退出。"""
    while True:
        number = input(f"{prompt} [0～{count}]：").strip()
        if number.isascii() and number.isdecimal() and len(number) <= len(str(count)):
            if int(number) <= count:
                return int(number)
        print("编号无效，请重新选择。")


def select_number(prompt, count):
    """将子菜单中的有效编号转换为从零开始的索引。"""
    number = choose(prompt, count)
    if not number:
        raise ReturnToMenu
    return number - 1


def confirm(prompt):
    """明确同意后才继续可能中断连接或覆盖配置的操作。"""
    print(prompt)
    return choose("1 确认，0 返回", 1) == 1


def read_password(prompt):
    """终端无法关闭回显时拒绝降级为明文输入。"""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            password = getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise ValueError("无法隐藏密码，请使用交互终端。") from None
    if password == "0":
        raise ReturnToMenu
    if any(character in password for character in "\r\n\0"):
        raise ValueError("密码含非法字符。")
    return password


def menu(title, options, show_status, handle):
    """每轮重读状态，保留查询失败后的重试和退出入口。"""
    while True:
        print(f"\n=== {title} ===")
        try:
            try:
                entries = show_status()
            except (OSError, ValueError) as error:
                print(f"状态读取失败：{error}")
                entries = None
            for number, label in enumerate(options, 1):
                print(f"[{number}] {label}")
            print("[0] 退出")
            number = choose("请选择", len(options))
            if number == 0:
                return
            handle(number, entries)
        except ReturnToMenu:
            continue
        except EOFError:
            return
        except (OSError, ValueError) as error:
            print(f"操作失败：{error}")


# ==================== 系统命令 ====================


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

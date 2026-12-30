"""复用 geekforge-ap 服务管理 ap0，仅编辑频段、信道和口令。"""
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

from . import system_menu as ui

# ==================== 热点配置 ====================

CONFIG = Path("/etc/geekforge-ap/hostapd.conf")
UNIT = "geekforge-ap.service"
INTERFACE = "ap0"
ADDRESS = "10.1.1.1"
BANDS = {"g": "2.4G", "a": "5G"}
CHANNELS = {"g": "6", "a": "36"}
WARNING = "手机、SSH 或网页终端可能断开。"
OPTIONS = (
    "启动热点", "关闭热点", "重启热点", "切换 2.4GHz", "切换 5GHz",
    "修改密码", "开启自启", "关闭自启", "设备列表",
)
GROUPS = (("热点控制", (1, 2, 3)), ("热点配置", (4, 5, 6)), ("自启与设备", (7, 8, 9, 0)))


def public_config():
    """仅读取显示所需字段，口令不返回菜单。"""
    settings = {}
    for line in CONFIG.read_bytes().decode(errors="replace").split("\n"):
        key, separator, content = line.partition("=")
        if separator and key.strip() in ("ssid", "hw_mode", "channel"):
            if key.strip() == "ssid":
                settings["ssid"] = content.rstrip("\r")
            else:
                settings[key.strip()] = content.partition("#")[0].strip()
    return settings


def password_settings(password):
    """hostapd 的 WPA 口令为 8～63 字节，拒绝控制字符及多行配置。"""
    if not 8 <= len(password.encode()) <= 63 or not password.isprintable():
        raise ValueError("请输入 8～63 字节的可打印密码。")
    return {"wpa_passphrase": password}


def update_config(original, changes):
    """按完整键替换并去除目标键重复项，其他内容和原换行保持不变。"""
    remaining = dict(changes)
    lines = []
    for line in original.splitlines(keepends=True):
        key, separator, content = line.partition("=")
        key = key.strip()
        if not separator or key not in changes:
            lines.append(line)
        elif key in remaining:
            ending = content[len(content.rstrip("\r\n")):]
            # 口令中的 # 是密码本身，只有频段、信道可按行尾注释保留。
            if key in ("hw_mode", "channel") and "#" in content:
                ending = re.search(r"[ \t]*#.*", content)[0].rstrip("\r") + ending
            lines.append(f"{key}={remaining.pop(key)}{ending}")
    if remaining and lines and not lines[-1].endswith("\n"):
        lines.append("\n")
    for key, content in remaining.items():
        lines.append(f"{key}={content}\n")
    return "".join(lines)


def save_config(changes):
    """先写同目录备份，再原子替换配置，保留原属主、组和权限。"""
    if CONFIG.is_symlink() or not CONFIG.is_file():
        raise ValueError("热点配置路径无效。")
    metadata = CONFIG.stat()
    original = CONFIG.read_bytes()
    updated = update_config(original.decode(errors="surrogateescape"), changes)
    for destination, contents in (
        (CONFIG.with_suffix(".conf.bak"), original),
        (CONFIG, updated.encode(errors="surrogateescape")),
    ):
        with tempfile.NamedTemporaryFile(dir=CONFIG.parent, delete=False) as temporary:
            path = Path(temporary.name)
            try:
                temporary.write(contents)
                temporary.flush()
                os.fsync(temporary.fileno())
                os.chown(path, metadata.st_uid, metadata.st_gid)
                shutil.copystat(CONFIG, path)
                os.replace(path, destination)
            finally:
                path.unlink(missing_ok=True)


def config_operation(action):
    """短时提权入口，固定文件与允许修改的键，口令只从管道读取。"""
    if action == "read":
        print(json.dumps(public_config()))
    elif action in CHANNELS:
        save_config({"hw_mode": action, "channel": CHANNELS[action]})
    elif action == "password":
        save_config(password_settings(sys.stdin.read()))
    else:
        raise ValueError("未知配置操作。")


# ==================== 运行状态 ====================


def radio_info(output):
    """从 iw 的主信道行提取频率，忽略中心频率。"""
    channel = re.search(r"^\s*channel (\d+) \((\d+) MHz\)", output, re.M)
    ssid = re.search(r"^\s*ssid (.+)$", output, re.M)
    name = ""
    if ssid:
        name = ssid[1]
    if not channel:
        return name, "未知", "未知"
    return name, ui.frequency_band(int(channel[2])), channel[1]


def stations():
    """仅列出驱动报告的已关联设备，不把未过期的 DHCP 租约当作在线设备。"""
    try:
        output = ui.command("iw", "dev", INTERFACE, "station", "dump")
    except OSError:
        output = ui.command("iw", "dev", INTERFACE, "station", "dump", admin=True)
    return re.findall(r"^Station ([\da-fA-F:]{17})\b", output, re.M)


def show_status():
    """分别显示服务、配置和实际无线状态，查询失败不推测运行参数。"""
    info = ui.service_info(UNIT)
    running, boot = ui.service_state(info)
    settings = {}
    try:
        try:
            settings = public_config()
        except PermissionError:
            settings = json.loads(ui.privileged_module(__name__, "read"))
    except (OSError, ValueError) as error:
        ui.console.print(ui.Text(f"! 配置读取失败：{error}", ui.BAD))
    name, band, channel = "", "--", "--"
    count = "0"
    if info.get("ActiveState") == "active":
        try:
            name, band, channel = radio_info(ui.command("iw", "dev", INTERFACE, "info"))
        except OSError as error:
            band, channel = "未知", "未知"
            ui.console.print(ui.Text(f"! {error}", ui.BAD))
        try:
            count = str(len(stations()))
        except OSError:
            count = "未知"
    configured_band = BANDS.get(settings.get("hw_mode"), "未知")
    configured_channel = settings.get("channel", "未知")
    actual = "未运行"
    if channel != "--":
        actual = f"{band} · 信道 {channel}"
    ui.facts(
        ("热点状态", ui.state(running)), ("开机自启", ui.state(boot)),
        ("热点名称", name or settings.get("ssid", "未知")), ("固定 IP", ADDRESS),
        ("配置", f"{configured_band} · 信道 {configured_channel}"), ("实际", actual),
        ("已连接设备", f"{count} 台"),
    )
    if channel not in ("--", "未知") and (configured_band, configured_channel) != (band, channel):
        ui.console.print(ui.Text("! AP 可能跟随 STA (wlan0) 信道。", ui.WARN))


# ==================== 菜单操作 ====================


def change_settings(number):
    """只保存所选配置，运行中且用户同意才重启。"""
    password = None
    if number == 6:
        if not ui.confirm(f"修改热点密码？{WARNING}\n将备份并覆盖配置，替换上次备份。"):
            return
        password = ui.read_password("新热点密码（0 返回）：")
        password_settings(password)
        action = "password"
    else:
        action = {4: "g", 5: "a"}[number]
        ui.facts(("频段", BANDS[action]), ("信道", CHANNELS[action]))
        ui.console.print(ui.Text("实际信道可能跟随 wlan0。", ui.WARN))
        if not ui.confirm("备份并覆盖配置？将替换上次备份。"):
            return
    ui.privileged_module(__name__, action, stdin=password)
    ui.result(f"{OPTIONS[number - 1]} · 已保存，备份为 hostapd.conf.bak")
    if ui.service_info(UNIT).get("ActiveState") == "active":
        if ui.confirm(f"配置已保存。立即重启热点生效？{WARNING}"):
            ui.control_service("restart", UNIT)
            ui.result("热点已重启")
            return
    ui.result("下次启动热点时生效。", ui.WARN)


def handle(number, _entries):
    """启停与开机设置独立，不直接控制 DHCP。"""
    if number in (2, 3, 4, 5, 6, 9):
        ui.header(OPTIONS[number - 1])
    if number in (4, 5, 6):
        change_settings(number)
    elif number == 9:
        devices = stations()
        ui.console.print(ui.Text(f"已连接设备 {len(devices)} 台", ui.MUTED))
        for device in devices:
            ui.console.print(ui.Text(device, ui.MAIN))
        ui.back()
    else:
        action = {1: "start", 2: "stop", 3: "restart", 7: "enable", 8: "disable"}[number]
        if number in (2, 3) and not ui.confirm(f"{OPTIONS[number - 1]}？{WARNING}"):
            return
        ui.control_service(action, UNIT)
        if number in (7, 8):
            ui.result(f"热点已{OPTIONS[number - 1]}")
        else:
            ui.result(f"{OPTIONS[number - 1]}成功")


def run():
    """进入热点管理菜单。"""
    ui.menu("AP 热点管理", OPTIONS, GROUPS, show_status, handle)


if __name__ == "__main__":
    try:
        config_operation(sys.argv[1])
    except (OSError, ValueError, IndexError):
        sys.exit("热点配置操作失败。")

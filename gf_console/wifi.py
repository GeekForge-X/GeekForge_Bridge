"""通过 NetworkManager 管理 wlan0 的无线连接，不切换无线总开关。"""
from dataclasses import dataclass

from . import ap, system_menu as ui, wifi_csa

# ==================== 接口与数据类型 ====================

INTERFACE = "wlan0"
OPTIONS = (
    "扫描并连接", "手动连接", "断开连接", "已保存网络", "删除网络", "自动连接", "刷新状态",
)
GROUPS = (("网络连接", (1, 2, 3)), ("保存的网络", (4, 5, 6)), ("其他操作", (7, 0)))
SCAN_TABLE_WIDTH = 44  # 小于此列数时将 SSID 单独放一行。
SWITCH_WARNING = "切换网络可能中断当前 SSH 或网页终端。"


@dataclass(frozen=True)
class AccessPoint:
    """单个无线接入点的扫描结果，允许相同 SSID 存在多个信道。"""

    ssid: str
    bssid: str
    band: str
    channel: str
    signal: str
    connected: bool
    security: str
    frequency_mhz: int = 0


@dataclass(frozen=True)
class WifiProfile:
    """可供 wlan0 使用的已保存客户端配置。"""

    uuid: str
    name: str
    ssid: str
    autoconnect: str
    bssid: str


# ==================== 状态和扫描 ====================


def fields(line):
    """解析 nmcli 简洁输出，冒号和反斜杠都可能是字段内容。"""
    columns = [""]
    escaped = False
    for character in line:
        if escaped:
            columns[-1] += character
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == ":":
            columns.append("")
        else:
            columns[-1] += character
    return columns


def query(columns, *args, admin=False):
    """固定输出语言和转义规则，按行解析表格。"""
    output = ui.command("nmcli", "-t", "-e", "yes", "-f", columns, *args, admin=admin)
    return [fields(line) for line in output.split("\n") if line]


def access_points(rescan, admin=False):
    """yes 要求 nmcli 主动扫描并等待更新，状态刷新只读取缓存。"""
    rows = query(
        "IN-USE,SSID,BSSID,FREQ,CHAN,SIGNAL,SECURITY",
        "device", "wifi", "list", "ifname", INTERFACE, "--rescan", rescan, admin=admin,
    )
    points = []
    for marker, ssid, bssid, frequency, channel, signal, security in rows:
        if not ssid.isprintable() or (not ssid and marker != "*"):
            continue
        frequency_mhz = 0
        number = frequency.partition(" ")[0]
        if number.isdecimal():
            frequency_mhz = int(number)
        band = ui.frequency_band(frequency_mhz)
        points.append(AccessPoint(
            ssid, bssid, band, channel, signal, marker == "*", security, frequency_mhz,
        ))
    return points


def network_address():
    """读取接口 IPv4，未分配时不显示上次连接的地址。"""
    address = ui.command("nmcli", "-g", "IP4.ADDRESS", "device", "show", INTERFACE)
    return address.partition("/")[0] or "未分配"


def show_status():
    """连接状态来自设备，实际频段和信号来自使用中的接入点。"""
    state = ui.command("nmcli", "-g", "GENERAL.STATE", "device", "show", INTERFACE)
    code = state.partition(" ")[0]
    states = {
        "10": "未托管", "20": "不可用", "30": "已断开", "60": "等待密码",
        "100": "已连接", "110": "正在断开", "120": "连接失败",
    }
    connection = ui.state(states.get(code, "正在连接"))
    current = None
    if code == "100":
        current = next((point for point in access_points("no") if point.connected), None)
    name, radio, signal = "--", "--", "--"
    if current:
        name = current.ssid
        radio = f"{current.band} · 信道 {current.channel}"
        signal = signal_text(current.signal, bar=True)
    ui.facts(
        ("连接状态", connection), ("无线接口", INTERFACE),
        ("WiFi 名称", name), ("IPv4", network_address()),
        ("频段", radio), ("信号", signal),
    )


def signal_text(signal, bar=False):
    """百分比保留原值，字符条每格约 10%，颜色仅辅助比较。"""
    if not signal.isdecimal():
        return ui.Text("--", ui.MUTED)
    percent = int(signal)
    color = ui.BAD
    if percent >= 70:
        color = ui.GOOD
    elif percent >= 40:
        color = ui.WARN
    meter = ""
    if bar:
        filled = min(10, (percent + 5) // 10)
        meter = "█" * filled + "░" * (10 - filled) + " "
    return ui.Text(f"{meter}{signal}%", color)


def last_scan_ms(device_path):
    """读取 NetworkManager 完成扫描的时间戳，防止超时后拿到旧缓存。"""
    timestamp = ui.command(
        "busctl", "--no-pager", "get-property", "org.freedesktop.NetworkManager",
        device_path, "org.freedesktop.NetworkManager.Device.Wireless", "LastScan",
    )
    return int(timestamp.removeprefix("x "))


def show_hotspot():
    """扫描页只读驱动快照，不将默认配置当作当前工作信道。"""
    try:
        state = ui.service_info(ap.UNIT).get("ActiveState")
        if state in ("inactive", "failed"):
            return
        if state != "active":
            raise ValueError("热点状态未知")
        output = ui.command("iw", "dev", ap.INTERFACE, "info", timeout=3)
        name, band, channel = ap.radio_info(output)
    except (OSError, ValueError):
        name, band, channel = "未知", "未知", "未知"
    ui.facts(("热点", name or "未知"), ("热点 IP", ap.ADDRESS), ("实际频段", band), ("信道", channel))
    if band != "未知":
        ui.console.print(ui.Text(
            f"优先连接同频段（{band}Hz）WiFi，跨频段可能暂时中断热点连接。", ui.WARN,
        ))
    ui.rule()


def scan():
    """列出本轮扫描的可选网络，不因扫描停止热点。"""
    ui.console.print(ui.Text("正在扫描，请稍候…", ui.MUTED))
    try:
        device_path = ui.command("nmcli", "-g", "GENERAL.DBUS-PATH", "device", "show", INTERFACE)
        previous = last_scan_ms(device_path)
        points = access_points("yes")
        if last_scan_ms(device_path) <= previous:
            # SSH 会话可能没有主动扫描权限，仅在没有更新时提权重试一次。
            ui.console.print(ui.Text("扫描结果尚未刷新，将提权重试一次。", ui.WARN))
            points = access_points("yes", admin=True)
            if last_scan_ms(device_path) <= previous:
                raise ValueError("扫描结果未更新，请稍后重试。")
    except (OSError, ValueError) as error:
        raise ValueError(f"扫描失败：{error}") from None
    if not points:
        raise ValueError("未发现可用网络，可重试或手动输入名称。")
    show_hotspot()
    narrow = ui.console.width < SCAN_TABLE_WIDTH
    if narrow:
        table = ui.grid(None)
    else:
        table = ui.grid(max(4, len(str(len(points))) + 2), None, 7, 4, 4)
        table.add_row(*(ui.Text(label, ui.MUTED) for label in ("编号", "WiFi 名称", "频段", "信道", "信号")))
    for number, point in enumerate(points, 1):
        name = ui.Text(point.ssid, ui.MAIN)
        if point.connected:
            name = ui.Text("● " + point.ssid + " (当前)", ui.GOOD)
        index = ui.Text(f"[{number}]", ui.BRAND)
        strength = signal_text(point.signal)
        band = point.band.replace("G", " GHz")
        channel = point.channel or "未知"
        if narrow:
            table.add_row(ui.Text.assemble(index, f" {band} 信道 {channel} ", strength))
            table.add_row(name)
        else:
            table.add_row(index, name, band, channel, strength)
    ui.console.print(table)
    ui.rule()
    return points[ui.select_number("选择 WiFi，0 返回", len(points))]


# ==================== 已保存连接 ====================


def profiles():
    """先筛选 WiFi，再排除 AP、其他接口及正在其他设备上使用的配置。"""
    saved = []
    for uuid, kind, name, device, automatic in query(
        "UUID,TYPE,NAME,DEVICE,AUTOCONNECT", "connection", "show"
    ):
        if kind not in ("802-11-wireless", "wifi") or device not in ("", "--", INTERFACE):
            continue
        settings = dict(query(
            "connection.interface-name,802-11-wireless.mode,802-11-wireless.ssid,802-11-wireless.bssid",
            "connection", "show", "uuid", uuid,
        ))
        if settings.get("connection.interface-name", "") not in ("", "--", INTERFACE):
            continue
        if settings.get("802-11-wireless.mode", "") not in ("", "--", "infrastructure"):
            continue
        ssid = settings.get("802-11-wireless.ssid", "")
        if not ssid or not ssid.isprintable() or not name.isprintable():
            continue
        bssid = settings.get("802-11-wireless.bssid", "")
        saved.append(WifiProfile(uuid, name, ssid, automatic, bssid))
    return saved


def select_profile(saved):
    """同名网络按配置名称及 UUID 区分。"""
    if not saved:
        raise ValueError("没有已保存的 wlan0 WiFi。")
    for number, profile in enumerate(saved, 1):
        automatic = {"yes": "开", "no": "关"}.get(profile.autoconnect, profile.autoconnect)
        ui.console.print(ui.Text.assemble(
            (f"[{number}] ", ui.BRAND), profile.ssid, (f" · 自动连接 {automatic}", ui.MUTED),
        ))
        ui.console.print(ui.Text(f"    配置 {profile.name} ({profile.uuid[:8]})", ui.MUTED))
    ui.rule()
    return saved[ui.select_number("选择配置，0 返回", len(saved))]


# ==================== 连接前信道处理 ====================


def cached_point(ssid, profile):
    """手动或已保存入口只读缓存，匹配已有绑定，不替用户猜测同名接入点。"""
    matches = []
    for point in access_points("no"):
        if point.ssid != ssid:
            continue
        if profile and profile.bssid not in ("", "--"):
            if profile.bssid.lower() != point.bssid.lower():
                continue
        matches.append(point)
    if len(matches) == 1:
        return matches[0]
    return None


def prepare_connection(ssid, profile, point):
    """返回本次激活应使用的接入点；风险降级时保留用户原先的选择。"""
    try:
        state = ui.service_info(ap.UNIT).get("ActiveState")
        if state in ("inactive", "failed"):
            return point
        if state != "active":
            raise ValueError("无法确认热点运行状态。")
        # 只有明确无人关联时才跳过热点保护，查询失败仍走原有安全检查。
        try:
            if not wifi_csa.clients(3):
                return point
        except (OSError, ValueError):
            pass
        target = point or cached_point(ssid, profile)
        warning = wifi_csa.synchronize(target, INTERFACE)
        if not warning:
            return target
        if not ui.confirm(f"{warning}\n是否继续连接？", default_cancel=True):
            raise ui.ReturnToMenu
        return target
    except (OSError, ValueError) as error:
        warning = f"{error}\n当前无法平滑切换热点信道，继续连接可能导致手机暂时断开。"
    if not ui.confirm(f"{warning}\n是否继续连接？"):
        raise ui.ReturnToMenu
    return point


def connect(ssid, profile=None, point=None):
    """优先按 UUID 激活；首次连接通过管道回答 nmcli 的密码询问。"""
    if profile is None:
        matches = [
            saved for saved in profiles() if saved.ssid == ssid
            and (not point or saved.bssid in ("", "--") or saved.bssid.lower() == point.bssid.lower())
        ]
        if len(matches) == 1:
            profile = matches[0]
        elif matches:
            profile = select_profile(matches)
    ui.header("连接 WiFi")
    if not ui.confirm(f"连接 {ssid}？\n{SWITCH_WARNING}"):
        return
    password_input = None
    if not profile:
        password = ""
        if not point or point.security not in ("", "--"):
            password = ui.read_password("WiFi 密码（开放网络留空，0 返回）：")
        password_input = password + "\n"
    point = prepare_connection(ssid, profile, point)
    if profile:
        args = ["connection", "up", "uuid", profile.uuid, "ifname", INTERFACE]
        if point:
            args.extend(["ap", point.bssid])
    else:
        if point:
            args = ["--ask", "device", "wifi", "connect", point.bssid, "ifname", INTERFACE]
        else:
            args = ["--ask", "device", "wifi", "connect", ssid, "ifname", INTERFACE, "hidden", "yes"]
    ui.console.print(ui.Text("正在连接 WiFi…", ui.MUTED))
    try:
        ui.command("nmcli", "--wait", "45", *args, admin=True, stdin=password_input, timeout=60)
    except OSError as error:
        raise ValueError(f"连接失败：{error}") from None
    ui.result(f"WiFi 连接成功 · IPv4 {network_address()}")


# ==================== 菜单操作 ====================


def handle(number, _entries):
    """断开仅作用于 wlan0，删除和自动连接仅按筛选后的 UUID 操作。"""
    if number != 7:
        ui.header(OPTIONS[number - 1])
    if number == 1:
        point = scan()
        connect(point.ssid, point=point)
    elif number == 2:
        ssid = ui.ask("WiFi 名称（0 返回）")
        if ssid == "0":
            return
        if not 1 <= len(ssid.encode()) <= 32 or not ssid.isprintable():
            raise ValueError("SSID 需为 1～32 字节的可打印字符。")
        connect(ssid)
    elif number == 3:
        if ui.confirm("断开 wlan0 将中断使用该网络的 SSH 或网页终端。"):
            ui.command("nmcli", "device", "disconnect", INTERFACE, admin=True)
            ui.result("已断开 wlan0")
    elif number in (4, 5, 6):
        profile = select_profile(profiles())
        if number == 4:
            connect(profile.ssid, profile)
        elif number == 5:
            if ui.confirm(f"删除配置 {profile.name}？\n密码将清除，当前连接可能中断。"):
                ui.command("nmcli", "connection", "delete", "uuid", profile.uuid, admin=True)
                ui.result(f"已删除配置 {profile.name}")
        else:
            automatic = ("yes", "no")[ui.select_number("自动连接 1 开启，2 关闭，0 返回", 2)]
            if ui.confirm(f"保存 {profile.name} 的自动连接设置？"):
                ui.command(
                    "nmcli", "connection", "modify", "uuid", profile.uuid,
                    "connection.autoconnect", automatic, admin=True,
                )
                ui.result(f"{profile.name} 已更新自动连接设置")


def run():
    """进入 WiFi 管理菜单。"""
    ui.menu("WiFi 管理", OPTIONS, GROUPS, show_status, handle)

"""仅在 gf wifi 主动连接前同步运行中的热点信道，不写入系统配置。"""
import re
import time

from . import ap, system_menu as ui

# ==================== 已实测的同频段组合 ====================

# 按主频率 MHz 配对，避免不同频段的同号信道混淆。每对均验证过双向切换。
SUPPORTED_PAIRS = {
    (2412, 2437), (2417, 2437), (2437, 2462),
    (5180, 5220), (5180, 5745), (5745, 5785),
}
HOSTAPD = ("hostapd_cli", "-p", "/run/hostapd", "-i", ap.INTERFACE)
SWITCH_TIMEOUT = 3.0
POLL_INTERVAL = 0.1


def radio(timeout=3):
    """读取 ap0 主频率和所属物理设备，不使用中心频率或配置文件。"""
    output = ui.command("iw", "dev", ap.INTERFACE, "info", timeout=timeout)
    channel = re.search(r"^\s*channel (\d+) \((\d+) MHz\)", output, re.M)
    phy = re.search(r"^\s*wiphy (\d+)$", output, re.M)
    if not channel or not re.search(r"^\s*type AP$", output, re.M):
        raise ValueError("无法确认热点实际信道。")
    device = ""
    if phy:
        device = "phy" + phy[1]
    return int(channel[2]), channel[1], device


def allowed(phy, point):
    """仅接受当前无线设备明确列出的普通信道，拒绝 disabled、no IR、雷达等标记。"""
    if not phy or not point.channel.isdecimal():
        return False
    capabilities = ui.command("iw", "phy", phy, "info", timeout=3)
    pattern = rf"^\s*\* {point.frequency_mhz} MHz \[{point.channel}\] \([\d.]+ dBm\)\s*$"
    return re.search(pattern, capabilities, re.M) is not None


def hostapd_ready(frequency_mhz, timeout):
    """通过正式控制接口确认 hostapd 已启用且与驱动主频率一致。"""
    output = ui.command(*HOSTAPD, "status", admin=True, timeout=timeout)
    lines = output.splitlines()
    return "state=ENABLED" in lines and f"freq={frequency_mhz}" in lines


def clients(timeout):
    """获取当前关联地址快照，用于发现切换期间丢失的客户端。"""
    output = ui.command("iw", "dev", ap.INTERFACE, "station", "dump", admin=True, timeout=timeout)
    addresses = set(re.findall(r"^Station ([\da-fA-F:]{17})\b", output, re.M))
    if output.strip() and not addresses:
        raise ValueError("无法确认热点客户端。")
    return addresses


# ==================== 运行时切换 ====================


def switch(channel, point):
    """发起一次 CSA，在同一个时间预算内核对驱动、hostapd 和原客户端。"""
    previous = clients(3)
    ui.console.print(ui.Text(f"正在同步热点信道（{channel} → {point.channel}）…", ui.MUTED))
    deadline = time.monotonic() + SWITCH_TIMEOUT

    def remaining():
        """每次查询仅使用剩余时间，避免单次命令阻塞整个轮询。"""
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise ValueError("热点切换确认超时。")
        return seconds

    reply = ui.command(
        *HOSTAPD, "chan_switch", "10", str(point.frequency_mhz), admin=True, timeout=remaining(),
    )
    if reply.strip() != "OK":
        raise ValueError("热点未接受切换请求。")
    while True:
        actual, _, _ = radio(remaining())
        if actual == point.frequency_mhz and hostapd_ready(actual, remaining()):
            if previous and not previous.issubset(clients(remaining())):
                raise ValueError("部分设备已离开热点。")
            return
        time.sleep(min(POLL_INTERVAL, remaining()))


def synchronize(point, interface):
    """只在可确定目标且 STA 未关联时尝试 CSA，返回需用户确认的风险说明。"""
    if not point or not point.frequency_mhz:
        raise ValueError("无法确定目标接入点及频率。")
    if not re.fullmatch(r"(?:[\da-fA-F]{2}:){5}[\da-fA-F]{2}", point.bssid):
        raise ValueError("无法确定目标 BSSID。")
    current, channel, phy = radio()
    if current == point.frequency_mhz:
        return ""
    source_band = ui.frequency_band(current)
    target_band = ui.frequency_band(point.frequency_mhz)
    if "未知" in (source_band, target_band):
        raise ValueError("无法确定无线频段。")
    if source_band != target_band:
        return (
            "跨频段连接提醒\n"
            f"当前热点频段：{source_band}Hz\n目标网络频段：{target_band}Hz\n"
            "热点可能跟随目标 WiFi 切换频段。手机或电脑可能暂时断开，网页终端和 SSH 也可能中断。\n"
            f"断开后请重新连接 GeekForge 热点，再次访问 {ap.ADDRESS}。"
        )
    if tuple(sorted((current, point.frequency_mhz))) not in SUPPORTED_PAIRS:
        raise ValueError("该信道组合尚未验证。")
    if ui.command("iw", "dev", interface, "link", timeout=3).strip() != "Not connected.":
        raise ValueError("当前 STA 已关联或状态不明。")
    if not allowed(phy, point):
        raise ValueError("无法确认目标信道允许热点发射。")
    if not hostapd_ready(current, 10):
        raise ValueError("热点控制接口不可用或状态不一致。")
    switch(channel, point)
    return ""

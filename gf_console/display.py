"""Rich 静态表格与非全屏实时显示。"""
import time

from rich.console import Console
from rich.live import Live
from rich.table import Table
from rich.text import Text

from gf_agent.config import MOTOR_IDS

LABELS = {
    "laser_enable": "激光", "launcher_enable": "水枪", "led_brightness": "LED (%)",
    "ir_brightness": "IR (%)", "ircut_state": "IR-CUT 电平",
    "battery_voltage": "电压 (V)", "battery_warning_voltage": "预警 (V)",
}

# ============================================================
# 1. 通用显示
# ============================================================
def fmt(value):
    """格式化空值、布尔和线路浮点数，保留用户可读精度。"""
    if value is None:
        return "未知"
    if type(value) is bool:
        if value:
            return "ON"
        return "OFF"
    if type(value) is float:
        return f"{value:.7g}"
    if isinstance(value, list):
        return " ".join(fmt(item) for item in value)
    if isinstance(value, dict):
        return " · ".join(f"{key}={fmt(item)}" for key, item in value.items())
    return str(value)


def table(title, columns, rows, caption=None):
    """生成紧凑 Rich 表格，字段按纯文本输出。"""
    view = Table(title=Text(title, style="cyan"), caption=caption, expand=False)
    for label in columns:
        view.add_column(label, overflow="fold")
    for row in rows:
        view.add_row(*(Text(fmt(value)) for value in row))
    return view


def rows(title, data):
    """把一组键值（支持分组）显示成表格。"""
    result = []
    for key, value in data.items():
        if isinstance(value, dict):
            for subkey, item in value.items():
                result.append((f"{key}.{subkey}", servo_setting_text(subkey, item)))
        else:
            result.append((key, servo_setting_text(key, value)))
    return table(title, ("字段", "值"), result)


def result(console, reply):
    """输出处理结果和接受值。没有固件确认时显示本地受理。"""
    status = {
        "accepted": "本地已受理，等待报告",
        "confirmed": "固件已接收目标",
        "applied": "运行配置已应用",
        "safe_values_sent": "安全值已发送，普通输出已获固件确认",
    }.get(reply.get("status"), "已完成")
    details = reply.get("accepted", reply.get("data", {}))
    if "result_name" in reply:
        details = dict(details, result_name=reply["result_name"])
    if reply.get("responses"):
        details = dict(details, **{group + "_result": data["result_name"]
                                  for group, data in reply["responses"].items()})
    if details:
        console.print(rows(status, details))
    else:
        console.print(status, style="green")


def show(console, fetch, hz=None):
    """静态输出或按 Hz 刷新。非 TTY 输出带时间的纯文本快照。"""
    if hz is None:
        console.print(fetch())
        return
    interval = 1 / hz
    next_refresh = time.monotonic()
    if console.is_terminal:
        with Live(console=console, screen=False, auto_refresh=False, transient=False) as live:
            while True:
                live.update(fetch(), refresh=True)
                next_refresh = max(next_refresh + interval, time.monotonic())
                time.sleep(next_refresh - time.monotonic())
    else:
        while True:
            console.print(time.strftime("%Y-%m-%d %H:%M:%S"))
            console.print(fetch())
            next_refresh = max(next_refresh + interval, time.monotonic())
            time.sleep(next_refresh - time.monotonic())


def state_caption(snapshot, hz=None):
    """显示真实连接状态、上报频率及过期反馈的年龄。"""
    status = snapshot["status"]
    labels = {"ONLINE": "green", "OFFLINE": "red", "SYNCING": "yellow"}
    state = status["state"]
    caption = Text(state, style=labels.get(state, "white"))
    caption.append(f" · REPORT {status['report_hz']}Hz")
    if hz is not None:
        caption.append(f" · 刷新请求 {hz}Hz")
        caption.append(" · Ctrl+C 退出")
    if snapshot["actual"]["stale"]:
        caption.append(f" · 反馈过期 {snapshot['actual']['age_ms']}ms", style="yellow")
    elif not snapshot["actual"]["valid"]:
        caption.append(" · 反馈未知", style="yellow")
    return caption

# ============================================================
# 2. 设备与整机快照
# ============================================================
def motor_rows(snapshot, names):
    """显示指定电机的接口、期望、固件目标与实测 RPM。"""
    target = snapshot["target"]["data"]["motor_target_rpm"]
    actual = snapshot["actual"]["data"]
    values = []
    for name in names:
        slot = MOTOR_IDS[name]
        slave = actual["motor_target_rpm"]
        measured = actual["motor_actual_rpm"]
        if slave is not None:
            slave = slave[slot]
        if measured is not None:
            measured = measured[slot]
        values.append((name, slot, target[slot], slave, measured))
    return values


def angle_text(angle, signed=False):
    """角度保留一位小数，安装偏移显式标注正负号。"""
    if angle is None:
        return "未知"
    if signed:
        return f"{angle:+.1f}"
    return f"{angle:.1f}"


def servo_setting_text(field, setting):
    """统一磁盘、运行配置和命令回显中的舵机角度格式。"""
    if field == "pitch_angle_offset":
        return angle_text(setting, signed=True)
    if field.startswith(("pitch_", "pan_")) and field.endswith("_angle"):
        return angle_text(setting)
    return setting


def servo_table(snapshot, names, caption=None):
    """单次和循环显示复用缓存快照，仅对有效反馈计算映射值。"""
    target = snapshot["target"]["data"]
    feedback = snapshot["actual"]
    actual = feedback["data"]
    config = snapshot["config"]
    offset = None
    if config["valid"]:
        offset = config["data"]["nvs"].get("pitch_angle_offset")
    rows = []
    for axis in names:
        current = actual[axis + "_actual_angle"]
        offset_text = "-"
        mapped = None
        if axis == "pitch":
            offset_text = angle_text(offset, signed=True)
        if feedback["valid"] and not feedback["stale"] and current is not None:
            if axis == "pan":
                mapped = current
            elif offset is not None:
                mapped = current + offset
        rows.append((axis, angle_text(target[axis + "_target_angle"]),
                     angle_text(actual[axis + "_target_angle"]), angle_text(current),
                     offset_text, angle_text(mapped)))
    note = Text("映射输出为计算值，非轴角实测值，可能与限速中的 PWM 输出不同。")
    if caption is not None:
        note.append("\n").append(caption)
    columns = ("设备", "Host目标", "固件目标", "逻辑角", "偏移", "映射输出")
    return table("舵机角度 (°)", columns, rows, note)


def info(snapshot, disk, hz):
    """显示整机运行摘要和设备快照。disk 可在刷新前读取一次。"""
    from rich.console import Group

    status = snapshot["status"]
    config = snapshot["config"]["data"]
    target = snapshot["target"]["data"]
    actual = snapshot["actual"]["data"]
    diagnostics = {key: status[key] for key in ("version", "port", "baudrate", "boot_id", "reason")}
    if status["event"] is None:
        diagnostics["事件"] = "未知 / 未收到事件"
    elif "normal" in status["event"]:
        diagnostics["事件"] = "收到恢复正常事件"
    else:
        event = {}
        if "motor_stall" in status["event"]:
            mask = status["event"]["motor_stall"]
            event["堵转接口"] = [slot for slot in range(4) if mask & (1 << slot)]
        if "low_voltage" in status["event"]:
            event["低压 (V)"] = status["event"]["low_voltage"]
        diagnostics["事件"] = event
    diagnostics["计数"] = status["counts"]
    diagnostics["配置同步"] = "未同步"
    if snapshot["config"]["valid"]:
        diagnostics["配置同步"] = "已同步"
    diagnostics.update(disk)
    motors = motor_rows(snapshot, config["host"]["motor_names"])
    outputs = [(LABELS[key], target[key], actual[key]) for key in LABELS if key in target]
    outputs.append(("电池电压 (V)", None, actual["battery_voltage"]))
    outputs.append(("电池预警 (V)", None, config["nvs"]["battery_warning_voltage"]))
    return Group(
        table("GeekForge 信息", ("字段", "值"),
              [(key, fmt(value)) for key, value in diagnostics.items()],
              state_caption(snapshot, hz)),
        table("电机", ("名称", "ID", "Host 目标 RPM", "固件目标 RPM", "实际 RPM"), motors),
        servo_table(snapshot, ("pan", "pitch")),
        table("外设", ("设备", "Host 目标", "软件输出 / 配置"), outputs),
    )

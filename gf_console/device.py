"""普通外设和电池命令。"""
import time

from . import display, syntax

OUTPUTS = {"led": "led_brightness", "ir": "ir_brightness", "ir-cut": "ircut_state",
           "laser": "laser_enable", "launcher": "launcher_enable"}


def run(gf, console, command, args):
    """读写普通外设。水枪开启时保持控制来源直到计时结束。"""
    args, hz, duration = syntax.options(args)
    key = OUTPUTS[command]
    if args:
        if len(args) != 1 or hz is not None:
            raise ValueError("只接受一个设置值，不能和 print 混用")
        if command in ("led", "ir"):
            value = syntax.number(args[0], integer=True)
            if not 0 <= value <= 100:
                raise ValueError("亮度必须为 0～100")
        else:
            if args[0] not in ("on", "off"):
                raise ValueError("只接受 on 或 off")
            value = args[0] == "on"
        display.result(console, gf.set_target({key: value}, duration))
        if command == "launcher" and value and duration is not None:
            time.sleep(duration / 1000)
        return
    if duration is not None:
        raise ValueError("查询不接受定时")

    def render():
        """显示期望状态和软件输出。"""
        snapshot = gf.get_snapshot()
        target = snapshot["target"]["data"][key]
        actual = snapshot["actual"]["data"][key]
        return display.table(display.LABELS[key], ("Host 目标", "软件输出"), [(target, actual)],
                             display.state_caption(snapshot, hz))

    display.show(console, render, hz)


def battery(gf, console, args):
    """查询电压和预警阈值，或写入下位机 NVS。"""
    args, hz, duration = syntax.options(args)
    if duration is not None:
        raise ValueError("电池不支持定时")
    if len(args) == 2 and args[0] == "warning" and args[1] not in ("voltage", "warning"):
        if hz is not None:
            raise ValueError("设置预警不能使用 print")
        value = syntax.number(args[1])
        display.result(console, gf.set_config({"battery_warning_voltage": value}))
        return
    if not args:
        args = ["voltage", "warning"]
    if (len(set(args)) != len(args) or not set(args) <= {"voltage", "warning"}
            or (hz is not None and "voltage" not in args)):
        raise ValueError("可读 voltage / warning，实时刷新需要 voltage")

    def render():
        """返回当前电压和选中的阈值。"""
        snapshot = gf.get_snapshot()
        data = {"voltage": snapshot["actual"]["data"]["battery_voltage"],
                "warning": snapshot["config"]["data"]["nvs"]["battery_warning_voltage"]}
        return display.table("电池", ("参数", "值 (V)"), [(key, data[key]) for key in args],
                             display.state_caption(snapshot, hz))

    display.show(console, render, hz)

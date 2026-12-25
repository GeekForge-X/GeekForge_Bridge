"""电机多选、定时控制与共用参数。"""
import time

from . import display, syntax

FIELDS = {
    "ratio": "motor_gear_ratio", "pulses": "motor_pulses", "max": "motor_max_rpm",
    "kp": "motor_kp", "ki": "motor_ki", "kd": "motor_kd",
}
UNITS = {"ratio": "减速比", "pulses": "脉冲/电机轴圈", "max": "RPM",
         "kp": "PID P", "ki": "PID I", "kd": "PID D"}


def run(gf, console, args):
    """执行 motor 配置查询、修改，或按当前底盘选电机。"""
    args, hz, duration = syntax.options(args)
    if not args:
        raise ValueError("请指定速度或公共参数")
    if args[0] in FIELDS:
        if hz is not None or duration is not None:
            raise ValueError("公共配置不支持 print 或定时")
        names, values = syntax.parameters(args, FIELDS, ("pulses", "max"))
        if values:
            reply = gf.set_config({FIELDS[name]: value for name, value in values.items()})
            display.result(console, reply)
            return
        snapshot = gf.get_snapshot()
        config = snapshot["config"]["data"]
        pid = config["ram"]["motor_pid"]
        lookup = dict(config["ram"], motor_max_rpm=config["host"]["motor_max_rpm"],
                      motor_kp=pid[0], motor_ki=pid[1], motor_kd=pid[2])
        console.print(display.table("电机配置", ("参数", "值", "单位"),
                                    [(name, lookup[FIELDS[name]], UNITS[name]) for name in names],
                                    display.state_caption(snapshot)))
        return

    snapshot = gf.get_snapshot()
    available = snapshot["config"]["data"]["host"]["motor_names"]
    names, tail = syntax.devices(args, available, {"speed"})
    if not tail:
        raise ValueError("电机选择后需要 speed")
    if len(tail) > 1:
        if hz is not None:
            raise ValueError("设置不能使用 print")
        values = syntax.assigned(names, tail[1:], integer=True)
        reply = gf.set_target({"motor_target_rpm": values}, duration)
        display.result(console, reply)
        if any(values.values()) and duration is not None:
            # 保持当前控制连接；定时由 Agent 执行。
            time.sleep(duration / 1000)
        return
    if duration is not None:
        raise ValueError("读取速度不能使用定时")

    def render():
        """实时查询时按新底盘过滤已禁用的接口。"""
        current = gf.get_snapshot()
        active = current["config"]["data"]["host"]["motor_names"]
        selected = [name for name in names if name in active]
        if args[0] == "all":
            selected = active
        return display.table("电机速度", ("名称", "ID", "Host 目标 RPM",
                                         "固件目标 RPM", "实际 RPM"),
                             display.motor_rows(current, selected),
                             display.state_caption(current, hz))

    display.show(console, render, hz)

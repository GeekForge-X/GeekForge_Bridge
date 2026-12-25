"""水平和俯仰舵机查询、设置及多项配置。"""
from . import display, syntax

AXES = ("pan", "pitch")
FIELDS = {"start": "start_angle", "min": "min_angle", "max": "max_angle", "speed": "speed",
          "offset": "angle_offset"}


def run(gf, console, args):
    """执行舵机角度命令，或在同一个请求里修改关联配置。"""
    args, hz, duration = syntax.options(args)
    if duration is not None:
        raise ValueError("舵机不支持定时")
    names, tail = syntax.devices(args, AXES, {"angle", *FIELDS})
    if not tail:
        raise ValueError("缺少舵机参数")
    if tail[0] == "angle":
        if len(tail) > 1:
            if hz is not None:
                raise ValueError("设置角度不能使用 print")
            values = syntax.assigned(names, tail[1:])
            reply = gf.set_target({axis + "_target_angle": angle for axis, angle in values.items()})
            display.result(console, reply)
            return

        def render():
            """从缓存显示两路角度。"""
            snapshot = gf.get_snapshot()
            return display.servo_table(snapshot, names, display.state_caption(snapshot, hz))

        display.show(console, render, hz)
        return

    if hz is not None:
        raise ValueError("舵机配置不支持 print")
    fields, values = syntax.parameters(tail, FIELDS)
    if "offset" in fields and "pan" in names:
        raise ValueError("offset 仅支持 pitch，不能包含 pan")
    if values:
        data = {}
        for axis in names:
            for field, value in values.items():
                data[axis + "_" + FIELDS[field]] = value
        display.result(console, gf.set_config(data))
        return
    snapshot = gf.get_snapshot()
    config = snapshot["config"]["data"]["nvs"]
    rows = []
    for axis in names:
        for field in fields:
            unit = "°"
            if field == "speed":
                unit = "°/s"
            setting = config.get(axis + "_" + FIELDS[field])
            if field == "offset" and not snapshot["config"]["valid"]:
                setting = None
            rows.append((axis, field, display.angle_text(setting, field == "offset"), unit))
    console.print(display.table("舵机配置", ("设备", "参数", "值", "单位"), rows,
                                display.state_caption(snapshot)))

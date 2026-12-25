"""命令共用的设备选择、数值与单位解析。"""
import math
import re


def number(text, integer=False):
    """解析有限数值。integer 要求十进制有符号整数。"""
    if integer:
        if not re.fullmatch(r"[+-]?[0-9]+", text):
            raise ValueError(f"需要整数：{text}")
        return int(text)
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text):
        raise ValueError(f"数值无效：{text}")
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("数值必须有限")
    return value


def options(args):
    """拆出末尾 print [Hz] 或正整数 ms；返回参数、频率和时长。"""
    hz = None
    duration = None
    if "print" in args:
        index = args.index("print")
        tail = args[index + 1:]
        hz = 10
        if tail:
            if len(tail) != 1 or not re.fullmatch(r"[0-9]+hz", tail[0], re.I):
                raise ValueError("使用 print [20Hz]")
            hz = int(tail[0][:-2])
        if not 1 <= hz <= 50:
            raise ValueError("刷新频率必须为 1～50Hz")
        args = args[:index]
    if args and args[-1].lower().endswith("ms"):
        if hz is not None or not re.fullmatch(r"[0-9]+ms", args[-1], re.I):
            raise ValueError("持续时间必须为正整数 ms，不能与 print 一起用")
        duration = int(args[-1][:-2])
        if not 1 <= duration <= 2_147_483_647:
            raise ValueError("持续时间超出范围")
        args = args[:-1]
    return args, hz, duration


def devices(args, available, fields):
    """读取设备前缀并展开 all，返回设备及后续参数。"""
    index = 0
    while index < len(args) and args[index] not in fields:
        index += 1
    names = args[:index]
    if names == ["all"]:
        names = list(available)
    if not names or len(set(names)) != len(names) or not set(names) <= set(available):
        raise ValueError("设备选择无效，可用名称为 " + " ".join(available) + " all")
    return names, args[index:]


def assigned(names, raw, integer=False):
    """单值广播，多值按名称顺序对应。"""
    if len(raw) == 1:
        raw = raw * len(names)
    if len(raw) != len(names):
        raise ValueError("设备和值的数量不匹配")
    return {name: number(value, integer) for name, value in zip(names, raw)}


def parameters(args, fields, integers=()):
    """读取参数列表，或解析逐对的参数、数值。"""
    if not args:
        raise ValueError("缺少参数")
    if all(arg in fields for arg in args):
        if len(set(args)) != len(args):
            raise ValueError("参数重复")
        return args, {}
    if len(args) % 2:
        raise ValueError("参数和值必须成对")
    values = {}
    for key, raw in zip(args[::2], args[1::2]):
        if key not in fields or key in values:
            raise ValueError(f"参数无效或重复：{key}")
        values[key] = number(raw, key in integers)
    return list(values), values

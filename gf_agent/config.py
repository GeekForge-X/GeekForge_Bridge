"""共用 INI 格式、方案校验与连接同步。"""
import configparser
import re
import stat
from pathlib import Path

from . import protocol as p

# ============================================================
# 1. 方案与运行值校验
# ============================================================
MOTOR_IDS = {"lf": 0, "lb": 1, "rf": 2, "rb": 3}  # 接口与四槽数组一一对应。
MOTOR_LAYOUTS = {4: list(MOTOR_IDS), 2: ["lb", "rb"]}
RESERVED = {"default", "current", "help", "new", "chassis"}
CHASSIS_KEYS = {"name", "motor_names", "motor_count", "motor_max_rpm", *p.RAM}
TURRET_KEYS = {"name", *p.TURRET}


def check_name(name):
    """检查方案名称，允许基础炮塔名 turret。"""
    if (type(name) is not str or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name)
            or name.lower() in RESERVED or (name.lower() == "turret" and name != "turret")):
        raise ValueError("方案名称非法")
    return name


def check_max_rpm(value):
    """Host 转速限制必须为正整数 RPM，且能装入 int16。"""
    if type(value) is not int or not 1 <= value <= 32767:
        raise ValueError("最大 RPM 必须为 1～32767")


def check_turret(values):
    """同时校验两路舵机的关联限位，角度单位为度。"""
    for axis in ("pan", "pitch"):
        lo = values[axis + "_min_angle"]
        hi = values[axis + "_max_angle"]
        start = values[axis + "_start_angle"]
        if not lo <= start <= hi:
            raise ValueError(f"{axis} 需要最小角度 ≤ 初始角度 ≤ 最大角度")

    # 校验偏移可用范围，实际输出补偿由固件执行。
    offset = values["pitch_angle_offset"]
    if offset < -values["pitch_min_angle"] or values["pitch_max_angle"] + offset > 180:
        raise ValueError("俯仰偏移后的角度须在 0～180° 内")


def normalize_profile(kind, values):
    """严格检查一个完整方案，返回线路精度下的副本。"""
    if type(values) is not dict:
        raise ValueError("需要完整方案")
    if kind == "chassis" and values.keys() == CHASSIS_KEYS:
        name = check_name(values["name"])
        if name == "turret":
            raise ValueError("turret 保留给炮塔")
        count = values["motor_count"]
        if type(count) is not int or MOTOR_LAYOUTS.get(count) != values["motor_names"]:
            raise ValueError("电机数量或接口映射错误")
        check_max_rpm(values["motor_max_rpm"])
        normalized = p.normalize({key: values[key] for key in p.RAM})
        return dict(normalized, name=name, motor_count=count,
                    motor_names=MOTOR_LAYOUTS[count].copy(), motor_max_rpm=values["motor_max_rpm"])
    if kind == "turret" and values.keys() == TURRET_KEYS:
        normalized = p.normalize({key: values[key] for key in p.TURRET})
        check_turret(values)
        check_turret(normalized)
        return dict(normalized, name=check_name(values["name"]))
    raise ValueError("方案类型或字段不匹配")


def merge_profiles(config, chassis=None, turret=None):
    """把已校验方案并入候选配置，保留独立的电池预警值。"""
    if chassis is not None:
        config["host"].update(chassis_name=chassis["name"], motor_names=chassis["motor_names"],
                              motor_count=chassis["motor_count"], motor_max_rpm=chassis["motor_max_rpm"])
        config["ram"].update({key: chassis[key] for key in p.RAM})
    if turret is not None:
        config["host"]["turret_name"] = turret["name"]
        config["nvs"].update({key: turret[key] for key in p.TURRET})
    if config["host"]["chassis_name"] == config["host"]["turret_name"]:
        raise ValueError("底盘与炮塔名称不能相同")
    return config


def profiles_from(config):
    """从运行配置拆出底盘和炮塔方案，供保存或比较。"""
    host = config["host"]
    chassis = dict(config["ram"], name=host["chassis_name"], motor_max_rpm=host["motor_max_rpm"],
                   motor_names=host["motor_names"], motor_count=host["motor_count"])
    turret = {key: config["nvs"][key] for key in p.TURRET}
    turret["name"] = host["turret_name"]
    return {"chassis": chassis, "turret": turret}

# ============================================================
# 2. 读取方案文件
# ============================================================
def read_ini(path):
    """读取普通 INI 文件，拒绝符号链接、默认继承和重复字段。"""
    path = Path(path)
    if path.parent.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"不是普通配置文件：{path}")
    parser = configparser.ConfigParser(interpolation=None)
    with path.open(encoding="utf-8") as stream:
        parser.read_file(stream)
    if parser.defaults():
        raise ValueError(f"不能使用 DEFAULT 段：{path}")
    return parser


def read_profile(directory, name):
    """按名称读取 INI，返回 (种类, 已校验方案)。"""
    parser = read_ini(Path(directory) / (check_name(name) + ".ini"))
    kind = parser["profile"]["type"]
    layout = {"profile": {"type"}}
    if kind == "chassis":
        layout.update(chassis={"motor_count", "motors"},
                      motor={"gear_ratio", "pulses", "max_rpm"}, pid={"kp", "ki", "kd"})
    elif kind == "turret":
        fields = {"start_angle", "min_angle", "max_angle", "speed"}
        layout.update(pan=fields, pitch=fields | {"angle_offset"})
        # 旧版方案仅在内存补默认值，不回写文件。
        parser["pitch"].setdefault("angle_offset", "0.0")
    if parser.sections() and set(parser.sections()) != layout.keys():
        raise ValueError("配置段不完整或含未知段")
    for section, keys in layout.items():
        if parser[section].keys() != keys:
            raise ValueError(f"{section} 字段不完整或含未知字段")
    values = {"name": name}
    if kind == "chassis":
        values.update(motor_count=parser.getint("chassis", "motor_count"),
                      motor_names=parser["chassis"]["motors"].split(),
                      motor_max_rpm=parser.getint("motor", "max_rpm"),
                      motor_pulses=parser.getint("motor", "pulses"),
                      motor_gear_ratio=parser.getfloat("motor", "gear_ratio"),
                      motor_pid=[parser.getfloat("pid", key) for key in ("kp", "ki", "kd")])
    elif kind == "turret":
        for axis in ("pan", "pitch"):
            for field in layout[axis]:
                values[axis + "_" + field] = parser.getfloat(axis, field)
    return kind, normalize_profile(kind, values)


def read_default(directory):
    """读取默认选择并检查两个文件的类型和参数。"""
    parser = read_ini(Path(directory) / "default.ini")
    if parser.sections() != ["default"] or parser["default"].keys() != {"chassis", "turret"}:
        raise ValueError("default.ini 格式错误")
    profiles = {}
    for kind in ("chassis", "turret"):
        actual_kind, profile = read_profile(directory, parser["default"][kind])
        if actual_kind != kind:
            raise ValueError(f"默认 {kind} 类型不符")
        profiles[kind] = profile
    return profiles


def load_startup(directory):
    """构造启动配置。电池预警要等固件返回才有值。"""
    return merge_profiles(dict(host={}, ram={}, nvs={"battery_warning_voltage": None}),
                          **read_default(directory))

# ============================================================
# 3. 初始化同步
# ============================================================
def synchronize(link):
    """按固件顺序完成 NVS、RAM、首帧和 ACK 握手。"""
    config = link.hub.config_copy()
    reply = link.request(p.CMD_NVS_DATA_GET, expect=p.NVS, full_query=True)
    with link.condition:
        link.require_live()
        link.expected_boot = reply["boot_id"]
        with link.hub.target_lock:
            link.hub.boot_id = link.expected_boot
    check_turret(reply)
    changes = {}
    for key in p.TURRET:
        if config["nvs"][key] != reply[key]:
            changes[key] = config["nvs"][key]
    if changes:
        link.request(p.CMD_NVS_DATA_SET, changes)
    config["nvs"]["battery_warning_voltage"] = reply["battery_warning_voltage"]
    link.request(p.CMD_RAM_DATA_SET_RESP, config["ram"])
    link.finish_handshake(config)

"""新版 UART 帧和 TLV。物理单位只在这里转换。"""
import math
import struct
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

# ============================================================
# 1. 基础帧格式
# ============================================================
SOF = b"\xaa\x55"
HEADER = struct.Struct("<HBH")  # SEQ、CMD、Payload 长度，不含帧头。
MAX_PAYLOAD = 512               # Payload 上限，B。
FRAME_OVERHEAD = 9              # 帧头、字段及 CRC 开销，B。
REPORT_SIZE = 61                # 固定 REPORT Payload，B。
PARTIAL_TIMEOUT = 0.050         # 半包无新字节允许等待的秒数。

# ============================================================
# 2. CMD
# ============================================================
CMD_RAM_DATA_SET = 0x01       # 上→下，高频目标，不回复。
CMD_RAM_DATA_SET_RESP = 0x02  # 上→下，RAM 设置，同 SEQ 回复。
CMD_RAM_DATA_REPORT = 0x03    # 下→上，实时快照，同 SEQ 空回复。
CMD_NVS_DATA_SET = 0x04       # 上→下，保存 NVS，同 SEQ 回复。
CMD_NVS_DATA_GET = 0x05       # 上→下，查 NVS，同 SEQ 回复。空查询重握手。
CMD_RESPONSE = 0x06           # 双向，结果或空 ACK，不回复。
CMD_EVENT = 0x07              # 下→上，事件快照，不回复。

# ============================================================
# 3. TAG
# ============================================================
# 编号对应（字段名、小端格式）。格式大小就是 VALUE 字节数。
TAG_PITCH_ANGLE_OFFSET = 0x36  # 俯仰安装偏移，int16，0.1°。
TAGS = {
    # System
    0x01: ("boot_id", "I"),                  # Actual，uint32 启动标识。
    # 电机
    0x10: ("motor_gear_ratio", "f"),          # RAM，float32 减速比，>0。
    0x11: ("motor_pulses", "H"),              # RAM，uint16 原始脉冲/电机轴圈，>0。
    0x12: ("motor_pid", "3f"),                # RAM，3×float32，KP/KI/KD，>=0。
    0x13: ("motor_target_rpm", "4h"),         # Target/上报目标，4×int16 RPM。
    0x14: ("motor_actual_rpm", "4h"),         # Actual，4×int16 RPM。
    # 水平舵机
    0x20: ("pan_target_angle", "H"),         # Target/上报目标，uint16，0.1°。
    0x21: ("pan_actual_angle", "H"),         # Actual 软件角度，uint16，0.1°。
    0x22: ("pan_start_angle", "H"),          # NVS 初始角度，uint16，0.1°。
    0x23: ("pan_min_angle", "H"),            # NVS 最小角度，uint16，0.1°。
    0x24: ("pan_max_angle", "H"),            # NVS 最大角度，uint16，0.1°。
    0x25: ("pan_speed", "H"),                # NVS 速度，uint16，0.1°/s，>0。
    # 俯仰舵机
    0x30: ("pitch_target_angle", "H"),       # Target/上报目标，uint16，0.1°。
    0x31: ("pitch_actual_angle", "H"),       # Actual 软件角度，uint16，0.1°。
    0x32: ("pitch_start_angle", "H"),        # NVS 初始角度，uint16，0.1°。
    0x33: ("pitch_min_angle", "H"),          # NVS 最小角度，uint16，0.1°。
    0x34: ("pitch_max_angle", "H"),          # NVS 最大角度，uint16，0.1°。
    0x35: ("pitch_speed", "H"),              # NVS 速度，uint16，0.1°/s，>0。
    TAG_PITCH_ANGLE_OFFSET: ("pitch_angle_offset", "h"),
    # 普通外设，Target/Actual 共用
    0x40: ("laser_enable", "B"),             # bool，0 关、1 开。
    0x41: ("launcher_enable", "B"),          # bool，0 关、1 开。
    0x42: ("led_brightness", "B"),           # uint8，0～100%。
    0x43: ("ir_brightness", "B"),            # uint8，0～100%。
    0x44: ("ircut_state", "B"),              # bool，0 低、1 高。
    # 电池
    0x50: ("battery_voltage", "H"),          # Actual，uint16 mV。
    0x51: ("battery_warning_voltage", "H"),  # NVS，uint16 mV，>0。
    # Response
    0x60: ("result_code", "B"),              # uint8 请求结果。
    # Event
    0x70: ("normal", ""),                    # 0 B，全部恢复。
    0x71: ("motor_stall", "B"),               # uint8，四路堵转位。
    0x72: ("low_voltage", "H"),               # uint16 mV，低压读数。
}
FIELDS = {}
for tag, (name, fmt) in TAGS.items():
    FIELDS[name] = (tag, struct.Struct("<" + fmt))

RAM = ("motor_gear_ratio", "motor_pulses", "motor_pid")
TURRET = ("pan_start_angle", "pan_min_angle", "pan_max_angle", "pan_speed",
          "pitch_start_angle", "pitch_min_angle", "pitch_max_angle", "pitch_speed",
          "pitch_angle_offset")
NVS = (*TURRET, "battery_warning_voltage")
OUTPUTS = ("laser_enable", "launcher_enable", "led_brightness", "ir_brightness", "ircut_state")
REPORT = ("boot_id", "motor_target_rpm", "motor_actual_rpm", "pan_target_angle",
          "pan_actual_angle", "pitch_target_angle", "pitch_actual_angle", *OUTPUTS, "battery_voltage")
BOOL_FIELDS = ("laser_enable", "launcher_enable", "ircut_state")

# ============================================================
# 4. 结果码
# ============================================================
RESULTS = {0: "SUCCESS", 1: "FAILED", 2: "INVALID_DATA", 3: "SAVE_FAILED"}

# ============================================================
# 5. 帧结构
# ============================================================
@dataclass(frozen=True)
class Frame:
    seq: int       # 主动序号或应答复制的序号。
    command: int   # CMD 编号。
    payload: bytes # 已通过帧校验的 TLV 字节。

# ============================================================
# 6. 帧编解码
# ============================================================
def crc16(data):
    """计算 CRC-16/MODBUS，返回 uint16。"""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            low_bit = crc & 1
            crc >>= 1
            if low_bit:
                crc ^= 0xA001
    return crc


def encode_frame(command, payload=b"", seq=0):
    """编码整帧。SEQ 为 uint16，Payload 上限为 512 B。"""
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("Payload 超长")
    body = HEADER.pack(seq, command, len(payload)) + payload
    return SOF + body + struct.pack("<H", crc16(body))


class Decoder:
    def __init__(self):
        """准备有界半包缓冲及诊断计数。"""
        self.buffer = bytearray()
        self.last_byte = None
        self.crc_errors = 0
        self.length_errors = 0
        self.partial_timeouts = 0
        self.resync = False

    def feed(self, data, now=None):
        """接收任意分块，返回完整且 CRC 正确的帧。now 为单调秒。"""
        if now is None:
            now = time.monotonic()
        frames = []
        if self.buffer and now - self.last_byte >= PARTIAL_TIMEOUT:
            self.partial_timeouts += 1
            self._parse(frames, discard_partial=True)
        if data:
            self.last_byte = now
            self.buffer.extend(data)
            self._parse(frames)
        return frames

    def _parse(self, frames, discard_partial=False):
        """正常半包先保留。坏帧后继续越过嵌套假帧头找完整帧。"""
        offset = 0
        partial = None
        end = len(self.buffer)
        while offset < end:
            start = self.buffer.find(SOF, offset)
            if start < 0:
                if not discard_partial and self.buffer[-1] == SOF[0] and partial is None:
                    partial = end - 1
                break
            offset = start + 1
            if end - start >= 7:
                seq, command, size = HEADER.unpack_from(self.buffer, start + 2)
                if size > MAX_PAYLOAD:
                    self.length_errors += 1
                    self.resync = True
                    continue
                limit = start + FRAME_OVERHEAD + size
                if limit <= end:
                    received, = struct.unpack_from("<H", self.buffer, limit - 2)
                    if crc16(self.buffer[start + 2:limit - 2]) != received:
                        self.crc_errors += 1
                        self.resync = True
                        continue
                    frames.append(Frame(seq, command, bytes(self.buffer[start + 7:limit - 2])))
                    partial = None
                    self.resync = False
                    offset = limit
                    continue
            if not discard_partial:
                if partial is None:
                    partial = start
                if not self.resync:
                    break
        if partial is None:
            self.buffer.clear()
        else:
            del self.buffer[:partial]

# ============================================================
# 7. TLV 与用户单位
# ============================================================
def _scaled(value, scale, maximum, minimum=0):
    """按十进制四舍五入，先检查原始范围，再得到线路整数。"""
    if type(value) not in (int, float) or not minimum / scale <= value <= maximum / scale:
        raise ValueError("数值超出范围")
    number = Decimal(str(value)) * scale
    return int(number.to_integral_value(rounding=ROUND_HALF_UP))


def _check_wire(name, values):
    """检查线路值域，拒绝误报、非有限配置和非法布尔值。"""
    value = values[0]
    if name in BOOL_FIELDS and value not in (0, 1):
        raise ValueError("非法开关值")
    if name.endswith("_brightness") and value > 100:
        raise ValueError("亮度超出范围")
    if name.endswith("_angle") and value > 1800:
        raise ValueError("角度超出范围")
    if name in ("motor_gear_ratio", "motor_pulses", "pan_speed", "pitch_speed",
                "battery_warning_voltage") and not value > 0:
        raise ValueError(f"{name} 必须大于零")
    if name in ("motor_gear_ratio", "motor_pid"):
        for gain in values:
            if not math.isfinite(gain) or gain < 0:
                raise ValueError("减速比或 PID 无效")
    if name == "motor_stall" and not 1 <= value <= 15:
        raise ValueError("堵转位无效")
    if name == "result_code" and value not in RESULTS:
        raise ValueError("未知结果码")


def encode_values(values):
    """以用户单位编码字段字典，非法类型或范围抛出 ValueError。"""
    payload = bytearray()
    for name, value in values.items():
        try:
            tag, fmt = FIELDS[name]
            if name in ("motor_pid", "motor_target_rpm", "motor_actual_rpm"):
                count = 4
                kinds = (int,)
                if name == "motor_pid":
                    count = 3
                    kinds = (int, float)
                if not isinstance(value, (list, tuple)) or len(value) != count:
                    raise ValueError("数组长度错误")
                for item in value:
                    if type(item) not in kinds:
                        raise ValueError("数组元素类型错误")
                args = value
            elif name in BOOL_FIELDS:
                if type(value) is not bool:
                    raise ValueError("需要布尔值")
                args = (int(value),)
            elif name.endswith("_angle"):
                args = (_scaled(value, 10, 1800),)
            elif name == "pitch_angle_offset":
                args = (_scaled(value, 10, 32767, -32768),)
            elif name.endswith("_speed"):
                args = (_scaled(value, 10, 65535),)
            elif name in ("battery_voltage", "battery_warning_voltage", "low_voltage"):
                args = (_scaled(value, 1000, 65535),)
            elif name == "normal" and value is None:
                args = ()
            elif name == "motor_gear_ratio" and type(value) in (int, float):
                args = (value,)
            elif type(value) is int:
                args = (value,)
            else:
                raise ValueError("字段类型错误")
            raw = fmt.pack(*args)
            if args:
                _check_wire(name, args)
                _check_wire(name, fmt.unpack(raw))
            payload.extend((tag, len(raw)))
            payload.extend(raw)
        except (KeyError, OverflowError, struct.error, ValueError) as error:
            raise ValueError(f"{name} 无效：{error}") from error
    return bytes(payload)


def decode_values(payload):
    """完整校验 TLV 并返回用户单位值；拒绝重复、截断和未知 TAG。"""
    offset = 0
    values = {}
    while offset < len(payload):
        if offset + 2 > len(payload):
            raise ValueError("TLV 头不完整")
        tag, size = payload[offset:offset + 2]
        offset += 2
        if tag not in TAGS:
            raise ValueError("未知 TAG")
        name, _ = TAGS[tag]
        _, fmt = FIELDS[name]
        if name in values or size != fmt.size or offset + size > len(payload):
            raise ValueError("TLV 重复或长度错误")
        raw = fmt.unpack_from(payload, offset)
        offset += size
        if not raw:
            values[name] = None
            continue
        _check_wire(name, raw)
        value = raw[0]
        if len(raw) > 1:
            value = list(raw)
        elif name in BOOL_FIELDS:
            value = bool(value)
        elif name == "pitch_angle_offset" or name.endswith(("_angle", "_speed")):
            value /= 10
        elif name in ("battery_voltage", "battery_warning_voltage", "low_voltage"):
            value /= 1000
        values[name] = value
    return values


def normalize(values):
    """返回线路精度下的独立副本，供校验、比较和显示。"""
    return decode_values(encode_values(values))


def format_float32(value):
    """返回能还原相同 float32 线路值的最短十进制表示。"""
    raw = struct.pack("<f", value)
    for digits in range(1, 10):
        text = format(value, f".{digits}g")
        if struct.pack("<f", float(text)) == raw:
            return text
    return format(value, ".9g")

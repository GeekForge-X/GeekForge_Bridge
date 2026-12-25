"""三张共享表和只读快照，表内一律用用户单位。"""
from copy import deepcopy
from threading import Lock
import time

from .protocol import REPORT

# ============================================================
# 1. Target 和 Actual
# ============================================================
SAFE_TARGET = {
    "motor_target_rpm": [0, 0, 0, 0],  # 四槽期望 RPM。
    "pan_target_angle": None,          # 水平目标，°。等首份反馈。
    "pitch_target_angle": None,        # 俯仰目标，°。等首份反馈。
    "laser_enable": False,             # 激光开关。
    "launcher_enable": False,          # 水枪开关。
    "led_brightness": 0,               # LED 百分比。
    "ir_brightness": 0,                # IR 百分比。
    "ircut_state": True,               # IR-CUT 默认及恢复为高电平（正常模式）。
}
# Actual 用协议的固定报告字段。目标字段在这里代表固件的有效目标。
ACTUAL_FIELDS = {
    **SAFE_TARGET,
    "boot_id": None,             # uint32 启动标识，0 也有效。
    "motor_actual_rpm": None,    # 接口 0～3 的实际 RPM。
    "pan_actual_angle": None,    # 水平软件输出，°。
    "pitch_actual_angle": None,  # 俯仰软件输出，°。
    "battery_voltage": None,     # 采样电压，V。
}

# ============================================================
# 2. Config 字段分组
# ============================================================
HOST_FIELDS = (
    "chassis_name", "turret_name",   # 当前方案名称。
    "motor_names", "motor_count",   # 有效接口及数量。
    "motor_max_rpm",                # Host 转速上限，RPM。
)
# ram 保存减速比、原始脉冲/圈和 PID。
# nvs 保存舵机角度 (°)、速度 (°/s) 和电池阈值 (V)。

# ============================================================
# 3. 表锁、诊断和快照
# ============================================================
class DataHub:
    def __init__(self, config, settings, clock=time.monotonic):
        """发布启动期望值。三锁顺序为 Target → Actual → Config。"""
        self.target_lock = Lock()
        self.actual_lock = Lock()
        self.config_lock = Lock()
        self.target = deepcopy(SAFE_TARGET)
        self.actual = dict.fromkeys(ACTUAL_FIELDS)
        self.config = deepcopy(config)
        self.deadlines = {}  # 输出或电机槽 → 单调秒截止时间。
        self.owners = {}      # 电机槽或水枪 → 当前 IPC 连接。
        self.actual_valid = False
        self.config_valid = False
        self.last_report = None
        self.report_hz = 0.0
        self.state = "OFFLINE"
        self.reason = "等待串口"
        self.event = None
        self.boot_id = None
        self.counts = dict(reports=0, acks=0, crc_errors=0, length_errors=0,
                           partial_timeouts=0, parse_errors=0, response_timeouts=0,
                           unmatched_responses=0, events=0, reconnects=0, reboots=0)
        self.port = settings["port"]
        self.baudrate = settings["baudrate"]
        self.clock = clock

    def clear_target(self):
        """清掉期望、所有定时和来源。调用方持有 Target 锁。"""
        self.target = deepcopy(SAFE_TARGET)
        self.deadlines.clear()
        self.owners.clear()

    def publish_report(self, values):
        """整帧更新反馈及测得的上报频率。"""
        if values.keys() != set(REPORT):
            raise ValueError("REPORT 字段不完整")
        now = self.clock()
        with self.actual_lock:
            if self.actual_valid and now > self.last_report:
                sample_hz = 1 / (now - self.last_report)
                if self.report_hz == 0:
                    self.report_hz = sample_hz
                else:
                    self.report_hz = self.report_hz * 0.9 + sample_hz * 0.1
            self.actual = deepcopy(values)
            self.last_report = now
            self.actual_valid = True
            self.counts["reports"] += 1

    def config_copy(self):
        """返回配置独立副本，可能尚未同步。"""
        with self.config_lock:
            return deepcopy(self.config)

    def snapshot(self):
        """一次复制三张表和状态。锁内只操作内存。"""
        with self.target_lock, self.actual_lock, self.config_lock:
            age_ms = None
            if self.last_report is not None:
                age_ms = round((self.clock() - self.last_report) * 1000)
            status = dict(state=self.state, reason=self.reason, boot_id=self.boot_id,
                          port=self.port, baudrate=self.baudrate, event=deepcopy(self.event),
                          report_hz=round(self.report_hz, 1), counts=self.counts.copy(),
                          config_synced=self.config_valid, report_age_ms=age_ms)
            return dict(
                target={"data": deepcopy(self.target)},
                actual=dict(data=deepcopy(self.actual), valid=self.actual_valid,
                            stale=age_ms is not None and not self.actual_valid, age_ms=age_ms),
                config=dict(data=deepcopy(self.config), valid=self.config_valid),
                status=status,
            )

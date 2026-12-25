"""串口参数、连接资源和一个在途确认请求。"""
from dataclasses import dataclass, field
from threading import Condition, Thread

from . import protocol as p
from .uart_rx import receive
from .uart_tx import SAFETY_TIMEOUT, transmit

READ_WAIT = 0.010       # 秒。等一个字节，再取走已到达的数据。
WRITE_WAIT = 0.030      # 秒。整帧交给驱动的上限。
REPORT_TIMEOUT = 0.500  # 秒。首帧与连续上报超时。
REQUEST_TIMEOUT = 1.0   # 秒。普通确认超时。
NVS_TIMEOUT = 2.5       # 秒。给 Flash 写入留出时间。
RECONNECT_WAIT = 1.0    # 秒。重试间隔。


class AgentError(Exception):
    def __init__(self, code, message, **details):
        """保存 IPC 错误码、说明和已经确认的结果。"""
        super().__init__(message)
        self.code = code
        self.details = details


@dataclass
class Request:
    command: int           # 要发送的 CMD。
    payload: bytes         # 已编码的 TLV，或空查询。
    expect: set            # 成功时要求的返回字段。
    deadline: float        # 等待确认的截止时间，单调秒。
    values: dict = field(default_factory=dict)  # SET 应回显的规范值。
    control: bool = False  # stop 可以取消的普通控制。
    safety: bool = False   # 确认安全值失败时必须断链。
    seq: int | None = None # TX 发送时分配序号。
    result: dict | None = None
    error: AgentError | None = None


def open_serial(settings):
    """打开唯一生产串口，使用固件的 8N1 和无流控设置。"""
    import serial

    port = serial.Serial(port=settings["port"], baudrate=settings["baudrate"],
                         timeout=READ_WAIT, write_timeout=WRITE_WAIT,
                         bytesize=8, parity="N", stopbits=1, xonxoff=False,
                         rtscts=False, dsrdtr=False, exclusive=True)
    try:
        port.reset_input_buffer()
    except OSError:
        port.close()
        raise
    return port


class Uart:
    def __init__(self, hub, serial, seq=0):
        """为一次串口连接建立 RX/TX 共用资源。"""
        self.hub = hub
        self.serial = serial
        self.clock = hub.clock
        # 这把锁仲裁发送和撤销。先取它，再取表锁；写串口前释放表锁。
        self.condition = Condition()
        self.next_seq = seq
        self.alive = True
        self.expected_boot = None
        self.report_start = None  # RAM 初始化确认后的首帧等待起点。
        self.report_ack = None    # 最新 REPORT 的 ACK 槽。
        self.ack_sent = False
        self.request_slot = None
        self.safety_values = {}
        self.safety_deadline = None
        self.motor_dirty = False
        self.motor_changed = [None] * 4  # 各槽首次发送时刻。False 表示待发送。
        self.control_epoch = 0           # stop 或安全取消使旧控制结果失效。
        self.rx = Thread(target=receive, args=(self,), name="uart-rx")
        self.tx = Thread(target=transmit, args=(self,), name="uart-tx")

    def start(self):
        """标记同步中并开启两个串口线程。"""
        with self.hub.target_lock:
            self.hub.state = "SYNCING"
            self.hub.reason = "同步配置"
        self.rx.start()
        self.tx.start()

    def require_live(self):
        """确认当前串口尚可用。调用方持有发送仲裁锁。"""
        if not self.alive:
            raise AgentError("OFFLINE", self.hub.reason)

    def fail(self, reason):
        """停止写入和 ACK，作废控制、同步标记及在途确认。"""
        with self.condition:
            if not self.alive:
                return
            self.alive = False
            self.report_ack = None
            self.safety_values.clear()
            self.motor_dirty = False
            if self.request_slot:
                self.request_slot.error = AgentError("OFFLINE", reason)
                self.request_slot = None
            with self.hub.target_lock, self.hub.actual_lock, self.hub.config_lock:
                self.hub.clear_target()
                self.hub.event = None
                self.hub.actual_valid = False
                self.hub.config_valid = False
                self.hub.report_hz = 0
                self.hub.state = "OFFLINE"
                self.hub.reason = reason
            self.condition.notify_all()

    def close(self):
        """结束收发，等线程退出后释放串口。"""
        self.fail("串口已关闭")
        self.tx.join()
        self.rx.join()
        self.serial.close()

    def sequence(self):
        """分配主动序号。调用方持有仲裁锁。"""
        seq = self.next_seq
        self.next_seq = (seq + 1) & 0xFFFF
        return seq

    def request(self, command, values=None, expect=(), *, control=False, full_query=False,
                safety_timeout=False):
        """发一次确认请求，返回规范化字典，失败抛 AgentError。"""
        if values is None:
            values = {}
        if command == p.CMD_NVS_DATA_GET:
            payload = bytearray()
            if not full_query:
                if not expect or not set(expect) <= set(p.NVS):
                    raise ValueError("需要指定在线查询的 NVS 字段")
                for name in expect:
                    payload.extend((p.FIELDS[name][0], 0))
            elif set(expect) != set(p.NVS):
                raise ValueError("握手需要全部 NVS 字段")
            expected = {*expect, "boot_id"}
        else:
            payload = p.encode_values(values)
            expected = set(values)
        timeout = REQUEST_TIMEOUT
        if command == p.CMD_NVS_DATA_SET:
            timeout = NVS_TIMEOUT
        if safety_timeout:
            timeout = SAFETY_TIMEOUT

        with self.condition:
            self.require_live()
            if self.request_slot or self.safety_values:
                raise AgentError("BUSY", "另一个串口请求正在处理")
            job = Request(command, bytes(payload), expected, self.clock() + timeout,
                          values, control)
            self.request_slot = job
            self.condition.notify_all()
            while job.result is None and job.error is None:
                remaining = job.deadline - self.clock()
                if remaining <= 0:
                    # 等待者也守住时限，避免 TX 异常退出后一直占用事务。
                    with self.hub.target_lock:
                        self.hub.counts["response_timeouts"] += 1
                    self.request_slot = None
                    self.condition.notify_all()
                    raise AgentError("TIMEOUT", "串口确认超时，固件执行结果未知")
                self.condition.wait(timeout=remaining)
            if job.error:
                raise job.error
            return job.result

    def finish_handshake(self, config):
        """等首帧 ACK 写入后，用软件输出初始化目标，再放行控制。"""
        with self.condition:
            deadline = self.clock() + REPORT_TIMEOUT
            while self.alive and not self.ack_sent:
                remaining = deadline - self.clock()
                if remaining <= 0:
                    self.fail("首帧 REPORT 或 ACK 超时")
                    break
                self.condition.wait(timeout=remaining)
            self.require_live()
            with self.hub.target_lock, self.hub.actual_lock, self.hub.config_lock:
                self.hub.target["pan_target_angle"] = self.hub.actual["pan_actual_angle"]
                self.hub.target["pitch_target_angle"] = self.hub.actual["pitch_actual_angle"]
                self.hub.config = config
                self.hub.config_valid = True
                self.hub.state = "ONLINE"
                self.hub.reason = ""
            self.condition.notify_all()

"""模拟固件运行真实 Agent RX/TX、API 和重连。"""
import time
import unittest
from queue import Empty, Queue
from threading import Event, Lock, Thread

from gf_agent import control, protocol as p
from gf_agent.api import DeviceAPI
from gf_agent.config import load_startup, read_profile
from gf_agent.data_hub import DataHub, SAFE_TARGET
from gf_agent.main import run_uart
from gf_agent.settings import DEFAULTS, SAFETY_DEFAULTS
from gf_agent.uart import AgentError, Uart


class SimSerial:
    def __init__(self, boot=0, report=True):
        """模拟 20 ms 报告、同序号 ACK、握手和设值确认。"""
        self.boot = boot
        self.allow_reports = report
        self.bytes = Queue()
        self.lock = Lock()
        self.decoder = p.Decoder()
        self.requests = []
        self.acks = []
        self.seq = 500
        self.latest = None
        self.reporting = False
        self.closed = Event()
        self.nvs = load_startup("configs")["nvs"]
        self.nvs["battery_warning_voltage"] = 10.5
        self.nvs["pan_speed"] = 30
        self.response_error = {}
        self.ignore = set()
        self.wrong_seq = False
        self.hold_control = False
        self.reject_ram = False
        self.delayed = None
        self.rpm_block = False
        self.outputs = dict(SAFE_TARGET, motor_target_rpm=[0] * 4,
                            pan_target_angle=90, pitch_target_angle=90)
        self.worker = Thread(target=self.report_loop, daemon=True)
        self.worker.start()

    @property
    def in_waiting(self):
        """模拟可立刻读到的驱动字节数。"""
        return self.bytes.qsize()

    def read(self, count):
        """等待一个字节，随后读可用的数据。"""
        result = bytearray()
        for index in range(count):
            try:
                result.append(self.bytes.get(timeout=0.010))
            except Empty:
                break
        return bytes(result)

    def push(self, command, values, seq):
        """把模拟下位机的一帧放入 RX 缓冲。"""
        for byte in p.encode_frame(command, p.encode_values(values), seq):
            self.bytes.put(byte)

    def write(self, data):
        """按命令位模拟固件响应，记录写入捕获结果。"""
        with self.lock:
            for frame in self.decoder.feed(data):
                self.requests.append(frame)
                cmd = frame.command
                if cmd == p.CMD_RESPONSE:
                    if frame.seq == self.latest and not frame.payload:
                        self.acks.append(frame.seq)
                    continue
                if cmd in self.ignore:
                    continue
                code = self.response_error.get(cmd, 0)
                if self.reject_ram and cmd == p.CMD_RAM_DATA_SET_RESP:
                    if p.decode_values(frame.payload).keys() == set(p.RAM):
                        code = 2
                values = {}
                if not code and cmd == p.CMD_NVS_DATA_GET:
                    if not frame.payload:
                        self.reporting = False
                        self.outputs.update(SAFE_TARGET, motor_target_rpm=[0] * 4,
                                            pan_target_angle=90, pitch_target_angle=90)
                        values.update(self.nvs)
                    else:
                        for tag in frame.payload[::2]:
                            key = p.TAGS[tag][0]
                            values[key] = self.nvs[key]
                    values["boot_id"] = self.boot
                elif not code:
                    values = p.decode_values(frame.payload)
                    if cmd == p.CMD_NVS_DATA_SET:
                        self.nvs.update(values)
                    else:
                        for key in self.outputs.keys() & values.keys():
                            self.outputs[key] = values[key]
                        if self.rpm_block:
                            self.outputs["motor_target_rpm"] = [0] * 4
                        if values.keys() == set(p.RAM):
                            self.reporting = True
                if cmd != p.CMD_RAM_DATA_SET:
                    values["result_code"] = code
                    seq = frame.seq
                    if self.wrong_seq:
                        seq = (seq + 1) & 65535
                    if self.hold_control and values.get("led_brightness") == 42:
                        self.delayed = (values, seq)
                    else:
                        self.push(p.CMD_RESPONSE, values, seq)
        return len(data)

    def report_loop(self):
        """每个周期取最新状态，生成固定格式报告。"""
        while not self.closed.wait(0.020):
            with self.lock:
                if self.reporting and self.allow_reports:
                    report = dict(self.outputs, boot_id=self.boot, battery_voltage=12.34,
                                  motor_actual_rpm=self.outputs["motor_target_rpm"],
                                  pan_actual_angle=self.outputs["pan_target_angle"],
                                  pitch_actual_angle=self.outputs["pitch_target_angle"])
                    self.seq += 1
                    self.latest = self.seq & 65535
                    self.push(p.CMD_RAM_DATA_REPORT, report, self.latest)

    def close(self):
        """让模拟串口停止上报。"""
        self.closed.set()
        self.worker.join(timeout=0.1)


class Owner:
    def __init__(self):
        """建立一个可撤销的测试来源。"""
        self.connected = True

    def is_alive(self):
        """返回测试设置的来源状态。"""
        return self.connected


class AgentTests(unittest.TestCase):
    def setUp(self):
        """创建真实 Agent 对象和两次连接的替身串口。"""
        self.ports = []
        self.settings = DEFAULTS.copy()
        self.hub = DataHub(load_startup("configs"), self.settings)
        self.api = DeviceAPI(self.hub, dict(SAFETY_DEFAULTS, motor_max_duration_ms=500,
                                           launcher_max_duration_ms=500))
        self.shutdown = Event()

    def start(self, report=True):
        """启动真实生命周期线程，模拟第一条 UART 连接。"""
        def open_port(settings):
            """每次重连生成新的替身 UART，保留 NVS 值。"""
            number = len(self.ports)
            port = SimSerial(number, report=report or number > 0)
            if self.ports:
                port.nvs = self.ports[-1].nvs.copy()
            self.ports.append(port)
            return port

        self.worker = Thread(target=run_uart, args=(self.api, self.settings, self.shutdown, open_port))
        self.worker.start()
        self.addCleanup(self.quit)

    def quit(self):
        """结束 Agent 并等它释放模拟串口。"""
        self.shutdown.set()
        self.worker.join(5)
        self.assertFalse(self.worker.is_alive())

    def wait_for(self, predicate, timeout=3):
        """等到后台出现预期状态，避免固定长延迟。"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(.005)
        self.fail("后台状态未在限定时间内到达")

    def test_deadlines_with_simulated_clock(self):
        """不用睡眠推进单调时间，检查每个槽独立替换和到期。"""
        now = [10.0]

        def clock():
            """返回当前模拟单调秒数。"""
            return now[0]

        hub = DataHub(load_startup("configs"), DEFAULTS, clock)
        hub.state = "ONLINE"
        link = Uart(hub, None)
        owner = Owner()
        safety = self.api.safety
        control.set_target(link, {"motor_target_rpm": {"lb": -10}}, 100, owner, safety)
        now[0] = 10.01
        control.set_target(link, {"motor_target_rpm": {"rb": 20}}, 500, owner, safety)
        now[0] = 10.08
        control.set_target(link, {"motor_target_rpm": {"lb": -15}}, 150, owner, safety)
        now[0] = 10.11
        with link.condition:
            control.expire(link, now[0])
        self.assertEqual(hub.target["motor_target_rpm"], [0, -15, 0, 20])
        now[0] = 10.24
        with link.condition:
            control.expire(link, now[0])
        self.assertEqual(hub.target["motor_target_rpm"], [0, 0, 0, 20])

    def test_handshake_targeted_query_and_wrap(self):
        """确认协议顺序、炮塔差异、首帧 ACK 和在线指定查询。"""
        self.start()
        self.wait_for(lambda: self.hub.state == "ONLINE")
        self.assertEqual(self.api.get_status()["boot_id"], 0)
        port = self.ports[0]
        commands = [frame.command for frame in port.requests]
        self.assertEqual(commands[:4], [5, 4, 2, 6])
        self.assertEqual(p.decode_values(port.requests[1].payload), {"pan_speed": 33.3})
        self.assertEqual(p.decode_values(port.requests[2].payload).keys(), set(p.RAM))
        self.assertEqual(port.requests[3].payload, b"")
        self.assertIn(port.requests[3].seq, port.acks)
        link = self.api.link
        with link.condition:
            link.next_seq = 65535
        for _ in range(2):
            reply = link.request(5, expect=["battery_warning_voltage"])
            self.assertEqual(reply["battery_warning_voltage"], 10.5)
        query = [frame for frame in port.requests if frame.command == 5][-2:]
        self.assertEqual([(frame.seq, frame.payload) for frame in query],
                         [(65535, b"\x51\0"), (0, b"\x51\0")])

        self.assertEqual(link.request(5, expect=["pitch_angle_offset"])["pitch_angle_offset"], 0)
        self.assertEqual([frame for frame in port.requests if frame.command == 5][-1].payload,
                         bytes.fromhex("3600"))

    def test_first_report_timeout_reconnect(self):
        """首帧缺失时保持控制禁用，随后重连。"""
        self.start(report=False)
        self.wait_for(lambda: self.hub.state == "SYNCING")
        with self.assertRaises(AgentError):
            self.api.set_target({"led_brightness": 50})
        self.wait_for(lambda: self.hub.state == "ONLINE")
        self.assertEqual(self.hub.boot_id, 1)

    def test_ircut_default_and_restore(self):
        """验证首次反馈未知、限时低电平和各条停止路径恢复高电平。"""
        self.assertIs(self.api.get_target()["data"]["ircut_state"], True)
        self.assertIsNone(self.api.get_actual()["data"]["ircut_state"])
        self.start()
        self.wait_for(lambda: self.hub.state == "ONLINE")
        port = self.ports[0]
        self.api.set_target({"ircut_state": False}, 200)
        self.wait_for(lambda: self.api.get_actual()["data"]["ircut_state"] is False)
        self.wait_for(lambda: port.outputs["ircut_state"] is True)
        self.wait_for(lambda: self.api.link.request_slot is None and not self.api.link.safety_values)
        self.assertIs(self.api.get_target()["data"]["ircut_state"], True)

        self.api.set_target({"ircut_state": False})
        self.assertIs(port.outputs["ircut_state"], False)
        self.api.stop()
        self.assertIs(self.api.get_target()["data"]["ircut_state"], True)
        self.assertIs(port.outputs["ircut_state"], True)

        self.api.set_target({"ircut_state": False})
        port.boot = 99
        self.wait_for(lambda: self.hub.state == "OFFLINE")
        self.assertIs(self.api.get_target()["data"]["ircut_state"], True)
        self.wait_for(lambda: self.hub.state == "ONLINE")
        self.assertIs(self.api.get_target()["data"]["ircut_state"], True)
        self.api.set_target({"ircut_state": False})
        self.quit()
        self.assertIs(self.ports[1].outputs["ircut_state"], True)

    def test_control_expiry_owner_event_and_reboot(self):
        """检查替换、定时、堵转、来源断开、BOOT_ID 和禁止旧动作恢复。"""
        self.start()
        self.wait_for(lambda: self.hub.state == "ONLINE")
        port = self.ports[0]
        owner = Owner()
        with self.assertRaises(ValueError):
            self.api.set_target({"motor_target_rpm": {"lb": -20}}, owner=owner)
        self.api.set_target({"motor_target_rpm": {"lb": -20, "rb": 40}}, 400, owner=owner)
        self.wait_for(lambda: port.outputs["motor_target_rpm"] == [0, -20, 0, 40])
        self.api.set_target({"motor_target_rpm": {"lb": 25}}, 50, owner=owner)
        self.wait_for(lambda: port.outputs["motor_target_rpm"] == [0, 0, 0, 40])
        port.push(7, {"motor_stall": 8}, 60)
        self.wait_for(lambda: port.outputs["motor_target_rpm"] == [0] * 4)
        self.api.set_target({"launcher_enable": True}, 500, owner=owner)
        owner.connected = False
        self.wait_for(lambda: not port.outputs["launcher_enable"])
        self.api.set_target({"led_brightness": 60}, 50)
        self.wait_for(lambda: port.outputs["led_brightness"] == 0)
        self.wait_for(lambda: self.api.link.request_slot is None and not self.api.link.safety_values)
        self.api.set_target({"ir_brightness": 5})
        port.boot = 99
        self.wait_for(lambda: self.hub.state == "OFFLINE")
        self.assertFalse(self.api.get_actual()["valid"])
        self.wait_for(lambda: self.hub.state == "ONLINE")
        self.assertEqual(self.ports[1].outputs["ir_brightness"], 0)

    def test_pitch_offset_reconnect(self):
        """Mock 下位机丢失偏移后，重连只重写已确认的运行差异。"""
        self.start()
        self.wait_for(lambda: self.hub.state == "ONLINE")
        port = self.ports[0]
        self.api.set_config({"pitch_angle_offset": -2.5})
        port.nvs["pitch_angle_offset"] = 0
        port.boot = 99
        self.wait_for(lambda: len(self.ports) == 2 and self.hub.state == "ONLINE")
        self.assertEqual(p.decode_values(self.ports[1].requests[1].payload),
                         {"pitch_angle_offset": -2.5})
        self.assertEqual(self.ports[1].nvs["pitch_angle_offset"], -2.5)

    def test_config_failure_and_track(self):
        """NVS 保存失败保留旧确认值，track 禁止 LF 和 RF。"""
        self.start()
        self.wait_for(lambda: self.hub.state == "ONLINE")
        port = self.ports[0]
        port.response_error[4] = 3
        with self.assertRaises(AgentError) as failed:
            self.api.set_config({"pan_speed": 32})
        self.assertEqual(failed.exception.code, "SAVE_FAILED")
        self.assertEqual(self.api.get_config()["data"]["nvs"]["pan_speed"], 33.3)
        port.response_error.clear()
        _, track = read_profile("configs", "track")
        self.api.apply_config(chassis=track)
        self.assertAlmostEqual(self.api.get_config()["data"]["ram"]["motor_gear_ratio"], 21.3, places=5)
        with self.assertRaises(ValueError):
            self.api.set_target({"motor_target_rpm": [1, 0, 0, 0]}, 100, owner=Owner())
        with self.assertRaises(AgentError):
            self.api.set_target({"laser_enable": True})

    def test_stop_preempts_old_request(self):
        """停止期间收到旧控制确认，也不会恢复原目标。"""
        self.start()
        self.wait_for(lambda: self.hub.state == "ONLINE")
        port = self.ports[0]
        port.hold_control = True
        caught = []

        def call_target():
            """让控制请求保持在途。"""
            try:
                self.api.set_target({"led_brightness": 42})
            except AgentError as error:
                caught.append(error.code)

        def call_stop():
            """等待真正收到安全值确认。"""
            caught.append(self.api.stop()["status"])

        setter = Thread(target=call_target)
        stopper = Thread(target=call_stop)
        setter.start()
        self.wait_for(lambda: port.delayed is not None)
        stopper.start()
        self.wait_for(lambda: self.api.link.control_epoch > 0)
        response, seq = port.delayed
        port.push(p.CMD_RESPONSE, response, seq)
        setter.join(1)
        stopper.join(1)
        self.assertCountEqual(caught, ["CANCELLED", "safe_values_sent"])
        self.assertEqual(port.outputs["led_brightness"], 0)
        self.assertEqual(self.api.get_target()["data"]["led_brightness"], 0)

    def test_config_partial_keeps_confirmed_nvs(self):
        """NVS 成功、RAM 失败时明确报告部分成功，并重同步。"""
        self.start()
        self.wait_for(lambda: self.hub.state == "ONLINE")
        self.ports[0].reject_ram = True
        with self.assertRaises(AgentError) as failed:
            self.api.set_config({"pan_speed": 32, "motor_pulses": 12})
        self.assertEqual(failed.exception.code, "PARTIAL")
        self.assertEqual(failed.exception.details["confirmed"], {"nvs": {"pan_speed": 32.0}})
        self.assertFalse(self.api.get_config()["valid"])
        self.wait_for(lambda: self.hub.state == "ONLINE")
        data = self.api.get_config()["data"]
        self.assertEqual((data["ram"]["motor_pulses"], data["nvs"]["pan_speed"]), (11, 32.0))

    def test_ack_while_request_waits_and_wrong_response(self):
        """错序响应不能完成请求，等待期间报告 ACK 继续送出。"""
        self.start()
        self.wait_for(lambda: self.hub.state == "ONLINE")
        port = self.ports[0]
        port.wrong_seq = True
        start = len(port.acks)
        with self.assertRaises(AgentError) as failed:
            self.api.set_config({"battery_warning_voltage": 11})
        self.assertEqual(failed.exception.code, "TIMEOUT")
        self.assertGreater(len(port.acks) - start, 15)
        self.assertFalse(self.api.get_config()["valid"])

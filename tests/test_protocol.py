"""新版线路规则、配置模板和 Data Hub 单元测试。"""
import re
import struct
import unittest
from pathlib import Path

from gf_agent import protocol as p
from gf_agent.config import load_startup, read_profile
from gf_agent.data_hub import DataHub, SAFE_TARGET
from gf_agent.settings import DEFAULTS


class ProtocolTests(unittest.TestCase):
    def test_firmware_numbers_and_crc(self):
        """核对固件源码中的编号、CRC 向量和小端帧。"""
        header = Path("docs/reference/communication/protocol.h").read_text(encoding="utf-8")
        tags = re.findall(r"TAG_[A-Z_]+\s*=\s*0x([0-9A-F]{2})", header)
        cmds = re.findall(r"(CMD_[A-Z_]+)\s*=\s*0x([0-9A-F]{2})", header)
        # 旧参考头文件缺少 0x36，单独按新协议核对，保留其余编号的严格比较。
        reference_tags = {int(tag, 16) for tag in tags}
        self.assertEqual(p.TAG_PITCH_ANGLE_OFFSET, 0x36)
        self.assertEqual(reference_tags | {0x36}, p.TAGS.keys())
        self.assertEqual(len(p.TAGS), 30)
        self.assertEqual(sum(0x10 <= tag <= 0x5F for tag in p.TAGS), 25)
        self.assertEqual((len(p.TURRET), len(p.NVS)), (9, 10))
        self.assertEqual(len(cmds), 7)
        for name, number in cmds:
            self.assertEqual(getattr(p, name), int(number, 16))
        self.assertEqual(p.crc16(b"123456789"), 0x4B37)
        payload = p.encode_values({"motor_target_rpm": [-1, 0, 1, -32768]})
        self.assertEqual(payload.hex(), "1308ffff000001000080")
        frame = p.encode_frame(p.CMD_RAM_DATA_SET, payload, 0x1234)
        self.assertEqual(frame[:7].hex(), "aa553412010a00")

    def test_fragment_resync_and_sticky_frames(self):
        """逐字节组帧，跳过坏长度、坏 CRC 和卡住的半包。"""
        frame = p.encode_frame(p.CMD_RESPONSE, seq=9)
        decoder = p.Decoder()
        for byte in frame[:-1]:
            self.assertEqual(decoder.feed(bytes([byte]), 0), [])
        self.assertEqual(decoder.feed(frame[-1:] + frame, 0), [p.Frame(9, 6, b"")] * 2)
        bad_crc = frame[:-1] + bytes([frame[-1] ^ 1])
        bad_len = p.SOF + p.HEADER.pack(0, 6, 513)
        self.assertEqual(decoder.feed(bad_crc + bad_len + frame, 0), [p.Frame(9, 6, b"")])
        partial = p.SOF + p.HEADER.pack(0, 6, 512)
        self.assertEqual(decoder.feed(partial + frame, 0), [])
        self.assertEqual(decoder.feed(b"", 0.1), [p.Frame(9, 6, b"")])
        self.assertEqual((decoder.crc_errors, decoder.length_errors, decoder.partial_timeouts),
                         (1, 1, 1))

    def test_tlv_validation(self):
        """非法 TLV、bool、角度、数值和浮点不会进入业务。"""
        for raw in ("400102", "420165", "22020907", "420132420100", "1004", "ff00"):
            with self.assertRaises(ValueError):
                p.decode_values(bytes.fromhex(raw))
        for n in (float("nan"), float("inf"), 1e99, 0):
            with self.assertRaises(ValueError):
                p.encode_values({"motor_gear_ratio": n})
        self.assertEqual(p.normalize({"pan_target_angle": 90.05})["pan_target_angle"], 90.1)
        encoded = p.encode_values({"motor_pid": [0.004, 0.0032, 0]})
        self.assertEqual(encoded[2:], struct.pack("<3f", 0.004, 0.0032, 0))
        self.assertTrue(p.normalize({"laser_enable": True})["laser_enable"])

    def test_pitch_offset_wire(self):
        """核对有符号小端向量、输入边界及完整 NVS 响应长度。"""
        for degrees, raw in [(0, "0000"), (0.1, "0100"), (-0.1, "ffff"), (5, "3200"), (-5, "ceff")]:
            fields = {"pitch_angle_offset": degrees}
            payload = bytes.fromhex("3602" + raw)
            self.assertEqual(p.encode_values(fields), payload)
            self.assertEqual(p.decode_values(payload), fields)
        for invalid in (True, None, "1", float("inf"), float("nan"), -3276.9, 3276.8):
            with self.assertRaises(ValueError):
                p.encode_values({"pitch_angle_offset": invalid})
        nvs = load_startup("configs")["nvs"]
        nvs.update(battery_warning_voltage=10.5, pitch_angle_offset=-2.5)
        reply = dict(nvs, result_code=0, boot_id=1)
        payload = p.encode_values(reply)
        self.assertEqual(len(payload), 49)
        self.assertEqual(len(p.encode_frame(p.CMD_RESPONSE, payload, 1)), 58)
        self.assertEqual(p.decode_values(payload), reply)

    def test_report_size(self):
        """固定报告恰好包含 13 项，整帧 70 B。"""
        values = dict(SAFE_TARGET, boot_id=0, pan_target_angle=90, pitch_target_angle=90,
                      motor_actual_rpm=[0, -1, 0, 0], pan_actual_angle=90,
                      pitch_actual_angle=90, battery_voltage=12.345)
        payload = p.encode_values(values)
        self.assertEqual(len(payload), 61)
        self.assertEqual(len(p.encode_frame(p.CMD_RAM_DATA_REPORT, payload, 0x1234)), 70)
        self.assertEqual(p.decode_values(payload).keys(), set(p.REPORT))

    def test_configuration_and_snapshot(self):
        """确认模板参数和快照复制，未建立连接时不能冒充有效值。"""
        config = load_startup("configs")
        self.assertEqual(config["host"]["motor_names"], ["lf", "lb", "rf", "rb"])
        self.assertEqual(config["host"]["motor_max_rpm"], 625)
        self.assertAlmostEqual(config["ram"]["motor_gear_ratio"], 9.6, places=5)
        _, track = read_profile("configs", "track")
        self.assertEqual(track["motor_names"], ["lb", "rb"])
        self.assertEqual(track["motor_pulses"], 11)
        self.assertEqual(track["motor_max_rpm"], 282)
        self.assertAlmostEqual(track["motor_gear_ratio"], 21.3, places=5)
        hub = DataHub(config, DEFAULTS)
        snap = hub.snapshot()
        snap["target"]["data"]["motor_target_rpm"][0] = 100
        self.assertEqual(hub.snapshot()["target"]["data"]["motor_target_rpm"], [0] * 4)
        self.assertFalse(snap["config"]["valid"])
        self.assertIsNone(snap["actual"]["data"]["boot_id"])

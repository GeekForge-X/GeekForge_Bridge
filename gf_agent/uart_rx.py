"""接收完整帧，发布反馈及事件，把 ACK 交给 TX。"""
from . import protocol as p

RX_CHUNK = 1024  # 每次从驱动取出的上限，B。
MOTOR_GRACE = 0.080  # 秒。新目标首次发送后留出报告传播时间。

# ============================================================
# 1. REPORT 和 EVENT
# ============================================================
def accept_report(link, frame):
    """整帧合法并属于当前启动时才更新 Actual 和 ACK 槽。"""
    if len(frame.payload) != p.REPORT_SIZE:
        raise ValueError("REPORT 长度错误")
    values = p.decode_values(frame.payload)
    if values.keys() != set(p.REPORT):
        raise ValueError("REPORT 字段错误")
    # NVS GET 尚未返回时，可能还收到旧连接留下的 REPORT。
    if link.expected_boot is None:
        return
    hub = link.hub
    if link.expected_boot != values["boot_id"]:
        with hub.target_lock:
            hub.counts["reboots"] += 1
        link.fail("下位机 BOOT_ID 已变化")
        return
    if link.report_start is None:
        return
    hub.publish_report(values)
    link.report_ack = frame.seq
    now = link.clock()
    with hub.target_lock:
        for slot, rpm in enumerate(hub.target["motor_target_rpm"]):
            changed = link.motor_changed[slot]
            if rpm and changed is not False and changed is not None:
                if now - changed >= MOTOR_GRACE and values["motor_target_rpm"][slot] != rpm:
                    # 固件拒绝或保护清零时，主动撤销，不能继续续期。
                    hub.target["motor_target_rpm"][slot] = 0
                    hub.deadlines.pop(slot, None)
                    hub.owners.pop(slot, None)
                    link.motor_dirty = True


def accept_event(link, frame):
    """替换已知事件集合，同时撤销受堵转保护的旧电机输出。"""
    values = p.decode_values(frame.payload)
    if not values or not values.keys() <= {"normal", "motor_stall", "low_voltage"}:
        raise ValueError("EVENT 字段错误")
    if "normal" in values and len(values) != 1:
        raise ValueError("NORMAL 不能和异常同帧")
    if link.expected_boot is None:
        return
    hub = link.hub
    with hub.target_lock:
        hub.event = values
        hub.counts["events"] += 1
        stall = values.get("motor_stall", 0)
        for slot in range(4):
            if stall & (1 << slot):
                hub.target["motor_target_rpm"][slot] = 0
                hub.deadlines.pop(slot, None)
                hub.owners.pop(slot, None)
                # 明确发回零值，解除固件堵转保护的旧目标锁定。
                link.motor_dirty = True

# ============================================================
# 2. 普通请求确认
# ============================================================
def accept_response(link, frame):
    """匹配在途 SEQ，校验 RESULT、字段以及 SET 回显值。"""
    from .uart import AgentError

    job = link.request_slot
    hub = link.hub
    if job is None or job.seq != frame.seq or link.clock() >= job.deadline:
        with hub.target_lock:
            hub.counts["unmatched_responses"] += 1
        return
    values = p.decode_values(frame.payload)
    if "result_code" not in values:
        raise ValueError("响应缺少 RESULT")
    result = values.pop("result_code")
    if result == 0:
        if values.keys() != job.expect:
            raise ValueError("成功响应字段不匹配")
        if job.values and p.encode_values(values) != p.encode_values(
                {key: job.values[key] for key in values}):
            raise ValueError("SET 回显与请求不匹配")
        if "boot_id" in values and link.expected_boot is not None:
            if link.expected_boot != values["boot_id"]:
                with hub.target_lock:
                    hub.counts["reboots"] += 1
                link.fail("NVS 查询发现下位机重启")
                return
        # 在 RX 中记录 RAM 初始化成功，支持同一 read 里的首个 REPORT。
        if hub.state == "SYNCING" and job.values.keys() == set(p.RAM):
            link.report_start = link.clock()
        job.result = dict(values, result_code=0, result_name=p.RESULTS[0])
    else:
        if values:
            raise ValueError("失败响应含多余字段")
        job.error = AgentError(p.RESULTS[result], "固件拒绝请求",
                               result_code=result, result_name=p.RESULTS[result])
    link.request_slot = None
    if job.safety and job.error:
        link.fail("固件未确认安全值，等待固件超时保护")

# ============================================================
# 3. 接收循环
# ============================================================
def receive(link):
    """有限等待串口字节，不在这里写串口或等待 IPC。"""
    decoder = p.Decoder()
    try:
        while link.alive:
            data = link.serial.read(1)
            if data and link.serial.in_waiting:
                data += link.serial.read(min(link.serial.in_waiting, RX_CHUNK - 1))
            frames = decoder.feed(data, link.clock())
            with link.condition:
                if not link.alive:
                    return
                hub = link.hub
                with hub.target_lock:
                    hub.counts["crc_errors"] += decoder.crc_errors
                    hub.counts["length_errors"] += decoder.length_errors
                    hub.counts["partial_timeouts"] += decoder.partial_timeouts
                decoder.crc_errors = 0
                decoder.length_errors = 0
                decoder.partial_timeouts = 0
                for frame in frames:
                    if not link.alive:
                        return
                    try:
                        if frame.command == p.CMD_RAM_DATA_REPORT:
                            accept_report(link, frame)
                        elif frame.command == p.CMD_RESPONSE:
                            accept_response(link, frame)
                        elif frame.command == p.CMD_EVENT:
                            accept_event(link, frame)
                        else:
                            raise ValueError("下位机 CMD 方向错误")
                    except ValueError:
                        with hub.target_lock:
                            hub.counts["parse_errors"] += 1
                if frames:
                    link.condition.notify_all()
    except OSError as error:
        link.fail(f"串口读失败：{error}")

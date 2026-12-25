"""唯一 UART 写入口，优先处理 ACK 和安全值。"""
from . import protocol as p

MOTOR_REFRESH = 0.050  # 秒。早于固件的 200 ms 目标失效时间。
SAFETY_TIMEOUT = 0.100 # 秒。安全值确认不及时则停 ACK，交由固件保护。
TX_IDLE_WAIT = 0.010   # 秒。检查到期和来源断开。


def transmit(link):
    """按 ACK、停止、普通请求、运动刷新顺序送帧。"""
    from .control import expire
    from .uart import AgentError, REPORT_TIMEOUT, Request

    next_motor = 0
    hub = link.hub
    try:
        while link.alive:
            with link.condition:
                if not link.alive:
                    return
                now = link.clock()
                last_report = link.report_start
                if hub.actual_valid:
                    last_report = hub.last_report
                if last_report is not None and now - last_report >= REPORT_TIMEOUT:
                    link.fail("有效 REPORT 超时")
                    continue

                job = link.request_slot
                if job and now >= job.deadline:
                    with hub.target_lock:
                        hub.counts["response_timeouts"] += 1
                    job.error = AgentError("TIMEOUT", "串口确认超时，固件执行结果未知")
                    link.request_slot = None
                    link.condition.notify_all()
                    if job.safety:
                        link.fail("安全值确认超时，等待固件保护")
                        continue

                expire(link, now)
                if link.safety_values and now >= link.safety_deadline:
                    link.fail("安全值无法及时发送，等待固件保护")
                    continue
                if link.report_ack is not None:
                    frame = p.encode_frame(p.CMD_RESPONSE, seq=link.report_ack)
                    write_frame(link, frame)
                    link.report_ack = None
                    link.ack_sent = True
                    with hub.target_lock:
                        hub.counts["acks"] += 1
                    link.condition.notify_all()
                    continue

                with hub.target_lock:
                    rpm = hub.target["motor_target_rpm"].copy()
                    online = hub.state == "ONLINE"
                if online and link.motor_dirty:
                    send_motor(link, rpm, now)
                    next_motor = now + MOTOR_REFRESH
                    continue

                job = link.request_slot
                if job is None and link.safety_values:
                    values = link.safety_values
                    job = Request(p.CMD_RAM_DATA_SET_RESP, p.encode_values(values),
                                  set(values), link.safety_deadline, values, safety=True)
                    link.request_slot = job
                    link.safety_values = {}
                if job and job.seq is None:
                    job.seq = link.sequence()
                    write_frame(link, p.encode_frame(job.command, job.payload, job.seq))
                    continue
                if online and any(rpm) and now >= next_motor:
                    send_motor(link, rpm, now)
                    next_motor = now + MOTOR_REFRESH
                    continue

                # 有定时时尽量在真实截止点唤醒，不积攒过期控制。
                wait = TX_IDLE_WAIT
                with hub.target_lock:
                    if hub.deadlines:
                        wait = min(wait, max(0, min(hub.deadlines.values()) - now))
                link.condition.wait(timeout=wait)
    except (OSError, ValueError) as error:
        link.fail(f"串口发送失败：{error}")


def send_motor(link, rpm, now):
    """发送最新四槽 RPM。首次发出的目标开始计算传播宽限。"""
    values = p.encode_values({"motor_target_rpm": rpm})
    write_frame(link, p.encode_frame(p.CMD_RAM_DATA_SET, values, link.sequence()))
    for slot in range(4):
        if link.motor_changed[slot] is False:
            link.motor_changed[slot] = now
    link.motor_dirty = False
    link.condition.notify_all()


def write_frame(link, frame):
    """仅 TX 调用。短写即断链，不在共享表锁内写入。"""
    if link.serial.write(frame) != len(frame):
        raise OSError("串口短写")

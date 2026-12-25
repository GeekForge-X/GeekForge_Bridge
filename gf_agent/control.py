"""校验控制值、维护每路定时和来源、执行软件停止。"""
from . import protocol as p
from .config import MOTOR_IDS
from .data_hub import SAFE_TARGET
from .uart import AgentError
from .uart_tx import SAFETY_TIMEOUT

MAX_DURATION_MS = 2_147_483_647  # IPC 正整数的表示上限，不是硬件持续时间。
STOP_WAIT = 0.5                 # 秒。等待安全值和配置切换前的静止反馈。

# ============================================================
# 1. 撤销和定时
# ============================================================
def queue_safety(link, values):
    """合并待发安全值，保留最早截止时间。持有仲裁锁。"""
    if not values:
        return
    if not link.safety_values:
        link.safety_deadline = link.clock() + SAFETY_TIMEOUT
    link.safety_values.update(values)
    link.condition.notify_all()


def expire(link, now, closed_owner=None):
    """撤销到期或来源断开的输出。now 为单调秒，持有仲裁锁。"""
    hub = link.hub
    with hub.target_lock:
        if hub.state != "ONLINE":
            return
        deadlines = hub.deadlines.copy()
        owners = hub.owners.copy()
    expired = {key for key, deadline in deadlines.items() if now >= deadline}
    for key, owner in owners.items():
        if owner is closed_owner or not owner.is_alive():
            expired.add(key)
    if not expired:
        return

    safe = {}
    job = link.request_slot
    # 若未发出的组合帧含过期项，整帧撤销，避免发出旧值。
    if job and job.control and expired.intersection(job.values):
        job.error = AgentError("CANCELLED", "输出已到期或控制连接已断开")
        if job.seq is None:
            expired.update(job.values)
            link.request_slot = None
    with hub.target_lock, hub.actual_lock:
        for key in expired:
            hub.deadlines.pop(key, None)
            hub.owners.pop(key, None)
            if type(key) is int:
                hub.target["motor_target_rpm"][key] = 0
                link.motor_changed[key] = None
                link.motor_dirty = True
            elif key in p.OUTPUTS:
                safe[key] = SAFE_TARGET[key]
                hub.target[key] = safe[key]
            else:
                angle = hub.actual[key.replace("_target_", "_actual_")]
                hub.target[key] = angle
                if angle is not None:
                    safe[key] = angle
    queue_safety(link, safe)
    link.condition.notify_all()


def stop(link, stationary=False):
    """撤销全部动作。stationary 要求再等到报告显示电机和舵机静止。"""
    hub = link.hub
    with link.condition:
        link.control_epoch += 1
        link.require_live()
        if hub.state != "ONLINE":
            with hub.target_lock:
                hub.clear_target()
            raise AgentError("NOT_SYNCED", "本地目标已撤销，远端停止未确认")
        job = link.request_slot
        if job and job.control:
            job.error = AgentError("CANCELLED", "控制已被 stop 撤销")
            if job.seq is None:
                link.request_slot = None

        values = {key: SAFE_TARGET[key] for key in p.OUTPUTS}
        with hub.target_lock, hub.actual_lock, hub.config_lock:
            hub.clear_target()
            if hub.actual_valid:
                for axis in ("pan", "pitch"):
                    angle = hub.actual[axis + "_actual_angle"]
                    hub.target[axis + "_target_angle"] = angle
                    # 若下位机软件输出尚在新限位外，无法合法发保持角。
                    nvs = hub.config["nvs"]
                    if nvs[axis + "_min_angle"] <= angle <= nvs[axis + "_max_angle"]:
                        values[axis + "_target_angle"] = angle
                    # 固件通信保护可在任意当前输出角度保持。
            hold_failed = hub.actual_valid and (
                "pan_target_angle" not in values or "pitch_target_angle" not in values)
        if hold_failed:
            link.fail("舵机无法确认保持，等待固件超时保护")
            raise AgentError("OFFLINE", hub.reason)
        link.motor_changed = [None] * 4
        link.motor_dirty = True
        queue_safety(link, values)
        deadline = link.clock() + STOP_WAIT
        while link.alive and (link.motor_dirty or link.safety_values
                              or (link.request_slot and link.request_slot.safety)):
            remaining = deadline - link.clock()
            if remaining <= 0:
                link.fail("软件停止确认超时")
                break
            link.condition.wait(remaining)
        link.require_live()
        if stationary:
            with hub.actual_lock:
                after = hub.last_report
            while link.alive:
                with hub.actual_lock:
                    values = hub.actual
                    if (hub.last_report > after and not any(values["motor_target_rpm"])
                            and not any(values["motor_actual_rpm"])
                            and values["pan_target_angle"] == values["pan_actual_angle"]
                            and values["pitch_target_angle"] == values["pitch_actual_angle"]):
                        break
                remaining = deadline - link.clock()
                if remaining <= 0:
                    raise AgentError("TIMEOUT", "报告未确认电机和舵机静止")
                link.condition.wait(remaining)
            link.require_live()
        return dict(status="safe_values_sent", result_code=0, result_name=p.RESULTS[0])

# ============================================================
# 2. 控制校验与提交
# ============================================================
def check_duration(duration_ms, maximum, device):
    """危险输出需要正整数毫秒及管理员确认的硬件上限。"""
    if duration_ms is None:
        raise ValueError(f"{device} 需要持续时间")
    if maximum is None:
        raise AgentError("SAFETY_LOCKED", f"{device} 持续时间上限未确认")
    if duration_ms > maximum:
        raise ValueError(f"{device} 持续时间超过 {maximum} ms")


def set_target(link, values, duration_ms, owner, safety):
    """先校验整个批次，再提交确认式目标和指定电机槽。"""
    if type(values) is not dict or not values or not values.keys() <= SAFE_TARGET.keys():
        raise ValueError("目标字段无效")
    if duration_ms is not None:
        if type(duration_ms) is not int or not 1 <= duration_ms <= MAX_DURATION_MS:
            raise ValueError("时间必须为合法的正整数毫秒")
        if {"pan_target_angle", "pitch_target_angle"}.intersection(values):
            raise ValueError("舵机目标不接受时间")
    hub = link.hub
    with link.condition:
        link.require_live()
        if hub.state != "ONLINE":
            raise AgentError("NOT_SYNCED", "配置还未同步")
        if link.safety_values or (link.request_slot and link.request_slot.safety):
            raise AgentError("BUSY", "正在确认安全值")
        config = hub.config_copy()
        host = config["host"]
        motors = {}
        if "motor_target_rpm" in values:
            requested = values["motor_target_rpm"]
            names = host["motor_names"]
            if isinstance(requested, (list, tuple)):
                p.normalize({"motor_target_rpm": requested})
                for name, slot in MOTOR_IDS.items():
                    if name in names:
                        motors[slot] = requested[slot]
                    elif requested[slot] != 0:
                        raise ValueError("禁用电机槽只能为 0 RPM")
            elif type(requested) is dict and requested and requested.keys() <= set(names):
                for name, rpm in requested.items():
                    motors[MOTOR_IDS[name]] = rpm
            else:
                raise ValueError("请选择当前底盘的有效电机")

        ordinary = {key: value for key, value in values.items() if key != "motor_target_rpm"}
        accepted = p.normalize(ordinary)
        nvs = config["nvs"]
        for axis in ("pan", "pitch"):
            key = axis + "_target_angle"
            if key in ordinary and not nvs[axis + "_min_angle"] <= ordinary[key] <= nvs[axis + "_max_angle"]:
                raise ValueError(f"{axis} 目标超出当前限位")
        if accepted.get("launcher_enable"):
            check_duration(duration_ms, safety["launcher_max_duration_ms"], "水枪")
        if accepted.get("laser_enable") and not safety["laser_allowed"]:
            raise AgentError("SAFETY_LOCKED", "红外激光安全条件未确认")
        if (accepted.get("launcher_enable") or any(motors.values())) and (
                owner is None or not owner.is_alive()):
            raise AgentError("CANCELLED", "需要有效的控制连接")
        with hub.target_lock:
            stall = (hub.event or {}).get("motor_stall", 0)
        for slot, rpm in motors.items():
            if type(rpm) is not int or abs(rpm) > host["motor_max_rpm"]:
                raise ValueError("电机 RPM 必须为有效范围内的整数")
            if rpm:
                check_duration(duration_ms, safety["motor_max_duration_ms"], "电机")
                if stall & (1 << slot):
                    raise AgentError("SAFETY_LOCKED", "电机堵转，先确认故障已恢复")

        epoch = link.control_epoch
        deadline = None
        if duration_ms is not None:
            deadline = link.clock() + duration_ms / 1000
        if link.request_slot:
            raise AgentError("BUSY", "另一个串口请求正在确认")
        result = {"status": "accepted"}
        if ordinary:
            # 提交时就开始计时，慢确认不能延长实际输出时间。
            with hub.target_lock:
                hub.target.update(accepted)
                for key, value in accepted.items():
                    hub.deadlines.pop(key, None)
                    hub.owners.pop(key, None)
                    # IR-CUT 低电平也可限时，到期恢复默认高电平。
                    if deadline is not None and (value or key == "ircut_state"):
                        hub.deadlines[key] = deadline
                    if value and key == "launcher_enable":
                        hub.owners[key] = owner
            try:
                safety_off = accepted == {"launcher_enable": False}
                reply = link.request(p.CMD_RAM_DATA_SET_RESP, accepted, control=True,
                                     safety_timeout=safety_off)
            except AgentError as error:
                if error.code != "CANCELLED":
                    link.fail("目标确认失败，已撤销本地动作")
                raise
            result.update(status="confirmed", result_code=reply["result_code"],
                          result_name=reply["result_name"])
        if epoch != link.control_epoch:
            raise AgentError("CANCELLED", "旧目标已被 stop 撤销")
        link.require_live()
        if motors:
            # 等确认期间来源可能已断开或定时已到，不能启动剩余电机。
            if any(motors.values()) and (not owner.is_alive() or link.clock() >= deadline):
                raise AgentError("CANCELLED", "电机控制已失效", accepted=accepted)
            with hub.target_lock:
                stall = (hub.event or {}).get("motor_stall", 0)
                for slot, rpm in motors.items():
                    if rpm and stall & (1 << slot):
                        raise AgentError("CANCELLED", "电机堵转，未提交新目标", accepted=accepted)
                for slot, rpm in motors.items():
                    hub.target["motor_target_rpm"][slot] = rpm
                    hub.deadlines.pop(slot, None)
                    hub.owners.pop(slot, None)
                    link.motor_changed[slot] = None
                    if rpm:
                        hub.owners[slot] = owner
                        hub.deadlines[slot] = deadline
                        link.motor_changed[slot] = False
                accepted["motor_target_rpm"] = hub.target["motor_target_rpm"].copy()
            link.motor_dirty = True
            link.condition.notify_all()
            result["status"] = "accepted"
        result["accepted"] = accepted
        return result

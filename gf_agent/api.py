"""九个公共 API，串行执行校验、控制和配置事务。"""
from threading import Lock

from . import __version__, protocol as p
from . import control
from .config import check_max_rpm, check_turret, merge_profiles, normalize_profile
from .uart import AgentError

# ============================================================
# 1. 独立快照与字段选择
# ============================================================
def select_fields(table, fields):
    """筛选单字段或字段列表，同时保留表有效性元数据。"""
    if fields is None:
        return table
    if isinstance(fields, str):
        fields = [fields]
    if type(fields) is not list or any(type(field) is not str for field in fields):
        raise ValueError("fields 需要字段名或字段名列表")
    if len(set(fields)) != len(fields):
        raise ValueError("fields 有重复字段")
    data = table["data"]
    selected = {}
    for field in fields:
        if field in data:
            selected[field] = data[field]
            continue
        for group in ("host", "ram", "nvs"):
            if group in data and field in data[group]:
                selected.setdefault(group, {})[field] = data[group][field]
                break
        else:
            raise ValueError(f"未知字段 {field}")
    return dict(table, data=selected)


class DeviceAPI:
    def __init__(self, hub, safety):
        """持有 Data Hub 和当前连接，配置和目标修改各次串行。"""
        self.hub = hub
        self.safety = safety
        self.link = None
        self.mutation = Lock()

    def get_target(self, fields=None):
        """返回期望目标字典，可选字段。离线也能读。"""
        return select_fields(self.hub.snapshot()["target"], fields)

    def get_actual(self, fields=None):
        """返回固件反馈和有效性，离线时反馈可能过期。"""
        return select_fields(self.hub.snapshot()["actual"], fields)

    def get_config(self, fields=None):
        """返回 host/ram/nvs 配置和同步状态，允许离线读取。"""
        return select_fields(self.hub.snapshot()["config"], fields)

    def get_status(self):
        """返回连接状态、上报频率、事件和诊断计数。"""
        return dict(self.hub.snapshot()["status"], version=__version__)

    def get_snapshot(self):
        """一次读取三张表及诊断状态。"""
        snapshot = self.hub.snapshot()
        snapshot["status"]["version"] = __version__
        return snapshot

    # ========================================================
    # 2. 控制和配置事务
    # ========================================================
    def online_link(self):
        """获取当前在线连接，随后还需在仲裁锁内检查有效性。"""
        link = self.link
        if link is None or not link.alive:
            raise AgentError("OFFLINE", "UART 离线，远端状态未确认")
        if self.hub.state != "ONLINE":
            raise AgentError("NOT_SYNCED", "UART 正在同步")
        return link

    def set_target(self, values, duration_ms=None, *, owner=None):
        """更新部分目标，时间用 ms。非零运动/水枪需要持续连接。"""
        link = self.online_link()
        if not self.mutation.acquire(blocking=False):
            raise AgentError("BUSY", "另一个修改正在处理")
        try:
            return control.set_target(link, values, duration_ms, owner, self.safety)
        finally:
            self.mutation.release()

    def stop(self):
        """撤销当前动作和定时，立即尝试下发安全状态。"""
        return control.stop(self.online_link())

    def set_config(self, values):
        """部分修改运行配置，在线确认后发布，角度、电压为用户单位。"""
        if type(values) is not dict or not values:
            raise ValueError("配置修改不能为空")
        keys = {*p.RAM, *p.NVS, "motor_max_rpm", "motor_kp", "motor_ki", "motor_kd"}
        if not values.keys() <= keys:
            raise ValueError("存在不可写配置字段")
        link = self.online_link()
        if not self.mutation.acquire(blocking=False):
            raise AgentError("BUSY", "另一个修改正在处理")
        try:
            candidate = self.hub.config_copy()
            values = values.copy()
            pid_parts = ("motor_kp", "motor_ki", "motor_kd")
            if values.keys() & set(pid_parts):
                if "motor_pid" in values:
                    raise ValueError("PID 数组不能和单项同时设置")
                pid = candidate["ram"]["motor_pid"]
                for index, key in enumerate(pid_parts):
                    if key in values:
                        pid[index] = values.pop(key)
                values["motor_pid"] = pid
            if "motor_max_rpm" in values:
                maximum = values.pop("motor_max_rpm")
                check_max_rpm(maximum)
                candidate["host"]["motor_max_rpm"] = maximum
            for key, value in p.normalize(values).items():
                if key in p.RAM:
                    candidate["ram"][key] = value
                else:
                    candidate["nvs"][key] = value
            raw_nvs = {key: values[key] for key in values if key in p.TURRET}
            check_turret(dict(candidate["nvs"], **raw_nvs))
            check_turret(candidate["nvs"])
            return self.commit_config(link, candidate)
        finally:
            self.mutation.release()

    def apply_config(self, chassis=None, turret=None):
        """应用完整方案。仅名称改变时直接更新一致的运行元数据。"""
        if chassis is None and turret is None:
            raise ValueError("需要底盘或炮塔方案")
        link = self.online_link()
        rename_only = False
        profiles = {"chassis": chassis, "turret": turret}
        for kind, profile in profiles.items():
            if profile is None:
                continue
            if type(profile) is dict and "rename_only" in profile:
                profile = profile.copy()
                if profile.pop("rename_only") is not True:
                    raise ValueError("rename_only 需要为 true")
                rename_only = True
            profiles[kind] = normalize_profile(kind, profile)
        if not self.mutation.acquire(blocking=False):
            raise AgentError("BUSY", "另一个修改正在处理")
        try:
            candidate = merge_profiles(self.hub.config_copy(), **profiles)
            return self.commit_config(link, candidate, apply=True, rename_only=rename_only)
        finally:
            self.mutation.release()

    def commit_config(self, link, candidate, apply=False, rename_only=False):
        """逐组确认，保留部分成功值。调用方串行持有修改锁。"""
        old = self.hub.config_copy()
        nvs = {}
        for key, value in candidate["nvs"].items():
            if value != old["nvs"][key]:
                nvs[key] = value
        ram = candidate["ram"] != old["ram"]
        host = dict(candidate["host"], chassis_name=old["host"]["chassis_name"],
                    turret_name=old["host"]["turret_name"])
        changed = ram or host != old["host"] or bool(nvs)
        if rename_only and changed:
            raise AgentError("BUSY", "运行配置已变化，不能只改名称")
        needs_stop = (apply or ram or host != old["host"] or bool(nvs.keys() & set(p.TURRET)))
        if rename_only:
            needs_stop = False
        confirmed = {}
        replies = {}
        with link.condition:
            link.require_live()
            if needs_stop:
                control.stop(link, stationary=True)
                with self.hub.actual_lock:
                    feedback = self.hub.actual.copy()
                for axis in ("pan", "pitch"):
                    angle = feedback[axis + "_actual_angle"]
                    if not (candidate["nvs"][axis + "_min_angle"] <= angle
                            <= candidate["nvs"][axis + "_max_angle"]):
                        raise ValueError(f"{axis} 当前输出超出新限位")
            try:
                if nvs:
                    replies["nvs"] = link.request(p.CMD_NVS_DATA_SET, nvs)
                    with self.hub.config_lock:
                        self.hub.config["nvs"].update(nvs)
                    confirmed["nvs"] = nvs
                if ram:
                    replies["ram"] = link.request(p.CMD_RAM_DATA_SET_RESP, candidate["ram"])
                    with self.hub.config_lock:
                        self.hub.config["ram"] = candidate["ram"]
                    confirmed["ram"] = candidate["ram"]
                link.require_live()
            except AgentError as error:
                if error.code == "TIMEOUT" or confirmed:
                    link.fail("配置结果不完整，需重新握手")
                if confirmed:
                    raise AgentError("PARTIAL", str(error), confirmed=confirmed,
                                     cause=error.code, **error.details) from error
                raise
            with self.hub.config_lock:
                self.hub.config["host"] = candidate["host"]
            return dict(status="applied", responses=replies, data=self.hub.config_copy())

    def release_owner(self, owner):
        """连接退出时撤销它还持有的运动和水枪输出。"""
        link = self.link
        if link is not None:
            with link.condition:
                if link.alive:
                    control.expire(link, link.clock(), closed_owner=owner)

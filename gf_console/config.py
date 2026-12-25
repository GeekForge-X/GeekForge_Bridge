"""配置文件总览、加载、保存和原子另存。"""
import configparser
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from gf_agent.config import check_name, profiles_from, read_default, read_profile
from gf_agent.protocol import format_float32
from gf_client import GeekForgeError

from . import display

# ============================================================
# 1. 磁盘状态与读取
# ============================================================
FILE_ERRORS = (OSError, ValueError, KeyError, configparser.Error)


def disk_status(directory, config=None):
    """比较当前规范值与磁盘，并单独显示默认组合。"""
    state = {}
    default = None
    try:
        default = read_default(directory)
        state["开机默认"] = " / ".join(default[kind]["name"] for kind in ("chassis", "turret"))
    except FILE_ERRORS as error:
        state["开机默认"] = f"读取失败：{error}"
    if config is not None:
        for kind, profile in profiles_from(config["data"]).items():
            label = "未同步"
            if config["valid"]:
                label = "Unsaved"
                try:
                    if read_profile(directory, profile["name"]) == (kind, profile):
                        label = "Saved"
                except FILE_ERRORS:
                    pass
            state[kind] = f"{profile['name']} · {label}"
        if default is not None:
            host = config["data"]["host"]
            current = (host["chassis_name"], host["turret_name"])
            chosen = (default["chassis"]["name"], default["turret"]["name"])
            state["默认选择"] = "与当前组合一致"
            if current != chosen:
                state["默认选择"] = "与当前组合不同"
    return state


def show(gf, console, directory, args):
    """分别展示文件总览、磁盘 INI 或当前运行配置。"""
    if len(args) > 1:
        raise ValueError("config 只接受一个方案名")
    if args == ["current"]:
        config = gf.connect().get_config()
        console.print(display.rows("运行配置 · 同步 " + display.fmt(config["valid"]), config["data"]))
    elif args == ["default"]:
        profiles = read_default(directory)
        console.print(display.rows("开机默认", {key: item["name"] for key, item in profiles.items()}))
    elif args:
        kind, profile = read_profile(directory, args[0])
        console.print(display.rows(f"{kind} 磁盘配置", profile))
    else:
        config = None
        try:
            config = gf.connect().get_config()
        except GeekForgeError as error:
            console.print(f"Agent 不可用 · {error}", markup=False, style="yellow")
        console.print(display.rows("配置状态", disk_status(directory, config)))
        rows = []
        for path in sorted(directory.glob("*.ini")):
            if path.name == "default.ini":
                rows.append(("default", "开机选择"))
                continue
            try:
                kind, _ = read_profile(directory, path.stem)
            except FILE_ERRORS:
                kind = "文件无效"
            rows.append((path.stem, kind))
        console.print(display.table("方案文件", ("名称", "类型"), rows))


def load(gf, console, directory, args):
    """完整解析方案，再把值交给将负责停止和同步的 Agent。"""
    if not args or args == ["default"]:
        profiles = read_default(directory)
    else:
        if len(args) > 2:
            raise ValueError("最多加载一个底盘和一个炮塔")
        profiles = {}
        for name in args:
            kind, profile = read_profile(directory, name)
            if kind in profiles:
                raise ValueError("同类型的方案不能同时加载")
            profiles[kind] = profile
    display.result(console, gf.connect().apply_config(**profiles))

# ============================================================
# 2. 同目录锁及原子保存
# ============================================================
@contextmanager
def directory_lock(directory):
    """同一目录的 Console 文件修改串行执行。"""
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("配置目录无效")
    if os.name != "posix":
        yield
        return
    import fcntl

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write_profile(directory, kind, profile, new=False):
    """写允许字段。普通保存替换同类型文件，另存用原子链接拒绝覆盖。"""
    name = "default"
    parser = configparser.ConfigParser(interpolation=None)
    if kind == "default":
        parser["default"] = profile
    else:
        name = check_name(profile["name"])
        parser["profile"] = {"type": kind}
        if kind == "chassis":
            parser["chassis"] = dict(motor_count=str(profile["motor_count"]),
                                     motors=" ".join(profile["motor_names"]))
            parser["motor"] = dict(gear_ratio=format_float32(profile["motor_gear_ratio"]),
                                   pulses=str(profile["motor_pulses"]),
                                   max_rpm=str(profile["motor_max_rpm"]))
            parser["pid"] = dict(zip(("kp", "ki", "kd"),
                                     [format_float32(gain) for gain in profile["motor_pid"]]))
        else:
            for axis in ("pan", "pitch"):
                parser[axis] = {key: display.fmt(profile[axis + "_" + key])
                                for key in ("start_angle", "min_angle", "max_angle", "speed")}
            parser["pitch"]["angle_offset"] = f"{profile['pitch_angle_offset']:.1f}"
    path = directory / (name + ".ini")
    try:
        info = path.lstat()
    except FileNotFoundError:
        info = None
    if info is not None:
        if new or not stat.S_ISREG(info.st_mode) or not os.access(path, os.W_OK):
            raise ValueError(f"不能覆盖 {path}")
        if os.name == "posix" and info.st_gid != directory.stat().st_gid:
            raise ValueError(f"配置文件组归属不符：{path}")
        if kind != "default" and read_profile(directory, name)[0] != kind:
            raise ValueError("拒绝覆盖另一类型方案")
    elif not new and kind != "default":
        raise ValueError("当前方案文件不存在，请另存为新文件")

    fd, temporary = tempfile.mkstemp(dir=directory, prefix=".gf-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            parser.write(stream)
            stream.flush()
            os.chmod(temporary, 0o660)
            os.fsync(stream.fileno())
        if new:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
        if os.name == "posix":
            dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def save(gf, console, directory, args):
    """只保存已同步配置。另存后只更新当前名称，不发送硬件设置。"""
    with directory_lock(directory):
        config = gf.connect().get_config()
        if not config["valid"]:
            raise ValueError("配置未同步，无法保存")
        profiles = profiles_from(config["data"])
        if args == ["default"]:
            keys = {}
            for kind, profile in profiles.items():
                keys[kind] = profile["name"]
                disk_kind, disk = read_profile(directory, profile["name"])
                if disk_kind != kind:
                    raise ValueError("磁盘方案类型不匹配")
                if disk != profile:
                    console.print(f"{profile['name']} 参数未保存", markup=False, style="yellow")
            write_profile(directory, "default", keys)
            console.print("已保存开机默认组合", style="green")
            return
        if len(args) == 3 and args[0] in profiles and args[1] == "new":
            kind, _, name = args
            check_name(name)
            if name == "turret":
                raise ValueError("turret 是基础方案保留名")
            profile = dict(profiles[kind], name=name)
            write_profile(directory, kind, profile, new=True)
            console.print(f"已另存 {name}.ini", markup=False, style="green")
            gf.apply_config(**{kind: dict(profile, rename_only=True)})
            return
        selected = list(profiles)
        if args:
            if len(args) != 1:
                raise ValueError("用法为 save [名称] 或 save chassis/turret new 名称")
            name = args[0]
            if name in profiles:
                selected = [name]
            else:
                selected = [kind for kind, profile in profiles.items() if profile["name"] == name]
            if not selected:
                raise ValueError("只能保存当前加载的方案")
        errors = []
        for kind in selected:
            profile = profiles[kind]
            try:
                write_profile(directory, kind, profile)
                console.print(f"已保存 {profile['name']}.ini", markup=False, style="green")
            except FILE_ERRORS as error:
                errors.append(f"{profile['name']} 保存失败：{error}")
        if errors:
            raise ValueError("；".join(errors))

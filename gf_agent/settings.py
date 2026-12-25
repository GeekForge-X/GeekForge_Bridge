"""读取 Agent 设置，优先级为显式参数、环境、文件、默认。"""
import configparser
import os
from pathlib import Path

DEFAULTS = dict(port="/dev/ttyS3", baudrate=460800, socket="/run/geekforge/agent.sock",
                log_level="INFO", configs="/etc/geekforge/configs")
SAFETY_DEFAULTS = dict(motor_max_duration_ms=None, launcher_max_duration_ms=None,
                       laser_allowed=False)


def load_settings(path=None, overrides=None, environ=None):
    """读取串口、IPC 路径和可选安全上限，拒绝非协议波特率。"""
    env = os.environ
    if environ is not None:
        env = environ
    explicit = path is not None or "GF_CONFIG" in env
    if path is None:
        path = env.get("GF_CONFIG", "/etc/geekforge/agent.ini")
    result = DEFAULTS.copy()
    safety = SAFETY_DEFAULTS.copy()
    parser = configparser.ConfigParser(interpolation=None)
    if Path(path).exists():
        with open(path, encoding="utf-8") as stream:
            parser.read_file(stream)
        if (parser.defaults() or not set(parser.sections()) <= {"agent", "safety"}
                or "agent" not in parser):
            raise ValueError("agent.ini 配置段无效")
        values = dict(parser["agent"])
        if values.keys() - result.keys():
            raise ValueError("agent.ini 包含未知设置")
        result.update(values)
        if "safety" in parser:
            section = parser["safety"]
            if section.keys() - safety.keys():
                raise ValueError("agent.ini 包含未知安全设置")
            for key in ("motor_max_duration_ms", "launcher_max_duration_ms"):
                if key in section:
                    value = section.getint(key)
                    if not 1 <= value <= 2_147_483_647:
                        raise ValueError(f"{key} 必须为正整数毫秒")
                    safety[key] = value
            safety["laser_allowed"] = section.getboolean("laser_allowed", fallback=False)
    elif explicit:
        raise ValueError(f"配置文件不存在：{path}")
    for key in result:
        result[key] = env.get("GF_" + key.upper(), result[key])
    for key, value in (overrides or {}).items():
        if value is not None:
            result[key] = value
    result["baudrate"] = int(result["baudrate"])
    if result["baudrate"] != 460800:
        raise ValueError("固件波特率必须为 460800")
    for key in ("port", "socket", "configs"):
        if not str(result[key]).startswith("/") and not Path(result[key]).is_absolute():
            raise ValueError(f"{key} 需要绝对路径")
    result["log_level"] = result["log_level"].upper()
    if result["log_level"] not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ValueError("日志等级无效")
    result["safety"] = safety
    return result

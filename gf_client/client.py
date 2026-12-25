"""GeekForge IPC v2 客户端，只依赖 Python 标准库。"""
import json
import os
import socket
from threading import RLock

VERSION = 2
DEFAULT_SOCKET = "/run/geekforge/agent.sock"
MAX_LINE = 16 * 1024  # B，请求上限。
MAX_REPLY = 64 * 1024 # B，限制异常服务响应。

# ============================================================
# 1. 连接与消息
# ============================================================
class GeekForgeError(RuntimeError):
    def __init__(self, code, message, details=None):
        """保存 Agent 的错误码和回传详情。"""
        super().__init__(message)
        self.code = code
        self.details = details or {}


class GeekForgeClient:
    def __init__(self, path=None, timeout=5.0):
        """指定 Socket 地址与响应超时（秒），默认使用 GF_SOCKET 或生产地址。"""
        self.path = str(path or os.environ.get("GF_SOCKET") or DEFAULT_SOCKET)
        self.timeout = timeout
        self.sock = None
        self.reader = None
        self.lock = RLock()
        self.next_id = 0

    def connect(self):
        """打开持久连接，连接失败抛 GeekForgeError。返回自身。"""
        with self.lock:
            if self.sock is not None:
                return self
            if not hasattr(socket, "AF_UNIX"):
                raise GeekForgeError("CONNECTION", "当前 Python 不支持 Unix Socket")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.settimeout(min(2.0, self.timeout))
                sock.connect(self.path)
                sock.settimeout(self.timeout)
                self.reader = sock.makefile("rb")
                self.sock = sock
            except OSError as error:
                sock.close()
                raise GeekForgeError("CONNECTION", f"无法连接 Agent：{error}") from error
        return self

    def close(self):
        """释放连接，Agent 会撤销这条连接持有的运动输出。"""
        with self.lock:
            if self.reader is not None:
                self.reader.close()
                self.reader = None
            if self.sock is not None:
                self.sock.close()
                self.sock = None

    def __enter__(self):
        """进入上下文时连接 Agent。"""
        return self.connect()

    def __exit__(self, exc_type, exc, trace):
        """离开上下文时关闭连接。"""
        self.close()

    def call(self, method, **params):
        """顺序发送一个请求并核验应答。断链时从不自动重放。"""
        with self.lock:
            if self.sock is None:
                raise GeekForgeError("CONNECTION", "请先连接 Agent")
            self.next_id = (self.next_id + 1) % (1 << 53)
            request = dict(v=VERSION, id=self.next_id, method=method, params=params)
            try:
                line = json.dumps(request, allow_nan=False).encode("utf-8") + b"\n"
            except (ValueError, TypeError) as error:
                raise GeekForgeError("INVALID_DATA", str(error)) from error
            if len(line) > MAX_LINE:
                raise GeekForgeError("INVALID_DATA", "IPC 请求超长")
            try:
                self.sock.sendall(line)
                raw = self.reader.readline(MAX_REPLY + 1)
                if not raw or len(raw) > MAX_REPLY or not raw.endswith(b"\n"):
                    raise OSError("连接已断开或响应过长")
                reply = json.loads(raw)
                if type(reply) is not dict or reply.get("v") != VERSION:
                    raise GeekForgeError("VERSION_MISMATCH", "需要 IPC v2")
                if reply.get("id") != self.next_id or type(reply.get("ok")) is not bool:
                    raise GeekForgeError("PROTOCOL", "IPC 响应关联错误")
                if not reply["ok"]:
                    error = reply["error"].copy()
                    raise GeekForgeError(error.pop("code"), error.pop("message"), error)
                return reply["result"]
            except GeekForgeError as error:
                if error.code in ("VERSION_MISMATCH", "PROTOCOL"):
                    self.close()
                raise
            except (OSError, ValueError, TypeError, KeyError) as error:
                self.close()
                raise GeekForgeError("CONNECTION", f"IPC 响应失败，执行结果未知：{error}") from error
            except KeyboardInterrupt:
                self.close()
                raise

    # ========================================================
    # 2. 公共 API
    # ========================================================
    def get_target(self, fields=None):
        """读取 Host 目标字典。fields 可为单名或列表，UART 可离线。"""
        return self.call("get_target", fields=fields)

    def get_actual(self, fields=None):
        """读取反馈字典、有效性和数据年龄（ms），UART 可离线。"""
        return self.call("get_actual", fields=fields)

    def get_config(self, fields=None):
        """读取分组配置和同步标记，UART 可离线。"""
        return self.call("get_config", fields=fields)

    def get_status(self):
        """读取连接、事件、报告频率（Hz）和诊断计数。"""
        return self.call("get_status")

    def get_snapshot(self):
        """一次获取三表和诊断状态，UART 可离线。"""
        return self.call("get_snapshot")

    def set_target(self, values, duration_ms=None):
        """在线设置目标，返回接受值和确认状态。定时单位 ms。失败抛 GeekForgeError。"""
        return self.call("set_target", values=values, duration_ms=duration_ms)

    def set_config(self, values):
        """在线设置部分配置，以用户单位提交。返回有效配置或抛 GeekForgeError。"""
        return self.call("set_config", values=values)

    def apply_config(self, chassis=None, turret=None):
        """提交已解析的完整方案，需要在线。返回已应用值或抛 GeekForgeError。"""
        return self.call("apply_config", chassis=chassis, turret=turret)

    def stop(self):
        """撤销控制并尝试在线确认停止值。失败抛 GeekForgeError。"""
        return self.call("stop")

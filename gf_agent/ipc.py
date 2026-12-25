"""本地 Unix Socket JSON Lines v2，连接保持到客户端退出。"""
import errno
import json
import math
import os
import select
import socket
import socketserver
import stat
from pathlib import Path
from threading import BoundedSemaphore

from .uart import AgentError

VERSION = 2
MAX_LINE = 16 * 1024  # B，含换行。
SEND_TIMEOUT = 2.0    # 秒。慢读客户端只影响自己的处理线程。
MAX_CLIENTS = 32     # 限制并发处理线程与长连接。
METHODS = {
    "get_target": {"fields"}, "get_actual": {"fields"}, "get_config": {"fields"},
    "get_status": set(), "get_snapshot": set(), "stop": set(),
    "set_target": {"values", "duration_ms"}, "set_config": {"values"},
    "apply_config": {"chassis", "turret"},
}

# ============================================================
# 1. IPC 消息校验
# ============================================================
def unique_fields(items):
    """拒绝同一个 JSON 对象里的重复字段。"""
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"字段重复：{key}")
        result[key] = value
    return result


def finite_number(text):
    """拒绝 NaN、Infinity 和超出有限浮点表示的数。"""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("数值必须有限")
    return value


def dispatch(api, owner, line):
    """处理一行请求并返回带原 id 的成功或错误字典。"""
    reply = dict(v=VERSION, id=None, ok=False)
    try:
        request = json.loads(line.decode("utf-8"), object_pairs_hook=unique_fields,
                             parse_constant=finite_number, parse_float=finite_number)
        if type(request) is not dict:
            raise ValueError("请求必须为对象")
        request_id = request.get("id")
        if type(request_id) is int and 0 <= request_id <= (1 << 53) - 1:
            reply["id"] = request_id
        if type(request.get("v")) is not int or request["v"] != VERSION:
            raise AgentError("VERSION_MISMATCH", "需要 IPC v2")
        if reply["id"] is None or request.keys() != {"v", "id", "method", "params"}:
            raise ValueError("请求字段无效")
        method = request["method"]
        params = request["params"]
        if type(method) is not str or method not in METHODS:
            raise AgentError("UNKNOWN_METHOD", "未知 IPC 方法")
        if (type(params) is not dict or not params.keys() <= METHODS[method]
                or (method in ("set_target", "set_config") and "values" not in params)):
            raise ValueError("参数字段无效")
        if method == "set_target":
            result = api.set_target(owner=owner, **params)
        else:
            result = getattr(api, method)(**params)
        reply.update(ok=True, result=result)
    except AgentError as error:
        reply["error"] = dict(code=error.code, message=str(error), **error.details)
    except (ValueError, RecursionError) as error:
        reply["error"] = dict(code="INVALID_DATA", message=str(error))
    return reply

# ============================================================
# 2. 多客户端与连接归属
# ============================================================
class Connection(socketserver.StreamRequestHandler):
    def setup(self):
        """记录控制来源，供 TX 检查连接是否断开。"""
        super().setup()
        self.closed = False
        self.peer_poll = None
        if hasattr(select, "POLLRDHUP"):
            self.peer_poll = select.poll()
            self.peer_poll.register(self.connection, select.POLLRDHUP)

    def is_alive(self):
        """非阻塞检查来源。无需等一个正在处理的请求结束。"""
        if self.closed:
            return False
        try:
            # Linux 的半关闭标志即使有未读数据也能发现来源退出。
            if self.peer_poll is not None:
                return not self.peer_poll.poll(0)
            readable, _, _ = select.select([self.connection], [], [], 0)
            if readable and not self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT):
                return False
        except BlockingIOError:
            return True
        except (OSError, ValueError):
            return False
        return True

    def handle(self):
        """一条连接顺序处理多行请求，超长数据应答后断开。"""
        try:
            while True:
                line = self.rfile.readline(MAX_LINE + 1)
                if not line:
                    return
                too_long = len(line) > MAX_LINE or not line.endswith(b"\n")
                if too_long:
                    reply = dict(v=VERSION, id=None, ok=False, error={
                        "code": "INVALID_DATA", "message": "请求过长或缺少行结束符"})
                else:
                    reply = dispatch(self.server.api, self, line)
                body = json.dumps(reply, allow_nan=False, ensure_ascii=False).encode("utf-8")
                self.connection.settimeout(SEND_TIMEOUT)
                self.connection.sendall(body + b"\n")
                self.connection.settimeout(None)
                if too_long:
                    return
        except OSError:
            # 对端中断后由 finish 撤销控制来源。
            return

    def finish(self):
        """关闭后撤销该连接仍持有的运动和水枪输出。"""
        self.closed = True
        try:
            self.server.api.release_owner(self)
        finally:
            super().finish()


class IpcServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    address_family = getattr(socket, "AF_UNIX", None)
    allow_reuse_address = False

    def __init__(self, path, api):
        """绑定本地地址，核对旧 Socket 并设置 0660 权限。"""
        if self.address_family is None:
            raise OSError("当前 Python 不支持 Unix Socket")
        self.path = Path(path)
        self.api = api
        self.slots = BoundedSemaphore(MAX_CLIENTS)
        self.bound = False
        self.lock_file = None
        # Linux 上防止两个服务同时判断同一个残留 socket。
        if os.name == "posix":
            import fcntl

            fd = os.open(str(self.path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            self.lock_file = os.fdopen(fd, "rb")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.lock_file.close()
                raise
        try:
            self.remove_stale()
            super().__init__(str(path), Connection)
            self.bound = True
            os.chmod(path, 0o660)
        except BaseException:
            if self.bound:
                self.server_close()
            elif self.lock_file:
                self.lock_file.close()
            raise

    def server_bind(self):
        """绑定 Unix 路径，跳过 TCP 地址和端口初始化。"""
        self.socket.bind(self.server_address)

    def remove_stale(self):
        """只移除已拒绝连接的 Unix Socket，保留普通文件和活动服务。"""
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(info.st_mode):
            raise OSError("IPC 路径已被其他文件占用")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.2)
            try:
                probe.connect(str(self.path))
            except OSError as error:
                if error.errno != errno.ECONNREFUSED:
                    raise
            else:
                raise OSError("IPC 已有活动服务")
        self.path.unlink()

    def process_request(self, request, client_address):
        """超出连接数时立刻关闭，避免等待者累积。"""
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        """确保处理结束时归还客户端名额。"""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def server_close(self):
        """关闭监听并删除本进程创建的 Socket。"""
        super().server_close()
        if self.bound:
            self.path.unlink(missing_ok=True)
            self.bound = False
        if self.lock_file:
            self.lock_file.close()

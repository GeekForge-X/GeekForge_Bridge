"""Agent 启动、信号退出和自动重连。"""
import argparse
import configparser
import logging
import signal
from threading import Event, Thread

from . import __version__
from .api import DeviceAPI
from .config import load_startup, synchronize
from .data_hub import DataHub
from .ipc import IpcServer
from .settings import DEFAULTS, load_settings
from .uart import AgentError, RECONNECT_WAIT, Uart, open_serial

LOG = logging.getLogger("gf-agent")

# ============================================================
# 1. 串口生命周期
# ============================================================
def run_uart(api, settings, shutting_down, factory=open_serial):
    """打开串口，在线期间检查退出，断链后用当前配置重握手。"""
    next_seq = 0
    opened = False
    while not shutting_down.is_set():
        link = None
        try:
            port = factory(settings)
            link = Uart(api.hub, port, seq=next_seq)
            api.link = link
            link.start()
            if opened:
                with api.hub.target_lock:
                    api.hub.counts["reconnects"] += 1
            opened = True
            with api.mutation:
                synchronize(link)
            LOG.info("UART 在线，BOOT_ID=%s", api.hub.boot_id)
            while link.alive and not shutting_down.wait(0.1):
                pass
            if shutting_down.is_set() and link.alive:
                api.stop()
        except (AgentError, OSError, ValueError) as error:
            message = str(error)
            if link is not None:
                link.fail(message)
            else:
                with api.hub.target_lock:
                    api.hub.reason = message
        finally:
            if link is not None:
                next_seq = link.next_seq
                try:
                    link.close()
                except OSError:
                    LOG.warning("串口关闭失败", exc_info=True)
                api.link = None
        if not shutting_down.is_set():
            LOG.info("UART 离线：%s", api.hub.reason)
            shutting_down.wait(RECONNECT_WAIT)

# ============================================================
# 2. 命令行和服务入口
# ============================================================
def main(argv=None):
    """解析参数并运行服务，启动配置或 IPC 无效时返回非零。"""
    parser = argparse.ArgumentParser(description="GeekForge UART Agent")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", help="Agent INI 路径")
    parser.add_argument("--check-config", action="store_true", help="只校验配置")
    for name in DEFAULTS:
        parser.add_argument("--" + name.replace("_", "-"), dest=name)
    args = parser.parse_args(argv)
    try:
        overrides = {name: getattr(args, name) for name in DEFAULTS}
        settings = load_settings(args.config, overrides)
        config = load_startup(settings["configs"])
        if args.check_config:
            print("配置有效")
            return 0
        logging.basicConfig(level=settings["log_level"], format="%(levelname)s %(message)s")
        hub = DataHub(config, settings)
        api = DeviceAPI(hub, settings["safety"])
        server = IpcServer(settings["socket"], api)
    except (OSError, ValueError, KeyError, configparser.Error) as error:
        parser.exit(1, f"Agent 启动失败：{error}\n")

    shutdown = Event()

    def signal_stop(signum, frame):
        """信号处理只通知主循环，让 UART 有机会安全停止。"""
        shutdown.set()

    signal.signal(signal.SIGINT, signal_stop)
    signal.signal(signal.SIGTERM, signal_stop)
    ipc = Thread(target=server.serve_forever, name="ipc")
    ipc.start()
    try:
        run_uart(api, settings, shutdown)
    finally:
        server.shutdown()
        server.server_close()
        ipc.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

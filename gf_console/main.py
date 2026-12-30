"""gf 命令入口与帮助。串口只由 Agent 管理。"""
import argparse
import configparser
from pathlib import Path

from rich.console import Console

from gf_agent.settings import load_settings
from gf_client import GeekForgeClient, GeekForgeError

from . import ap, config, device, display, motor, servo, startup, syntax, wifi

# ============================================================
# 1. 全局和命令帮助
# ============================================================
HELP = {
    "wifi": "交互管理 wlan0，扫描、连接和管理已保存的 WiFi。",
    "ap": "交互管理 ap0 热点、频段、密码及开机自启动。",
    "startup": "交互管理以 geekforge 用户执行的 Shell 启动项。",
    "help": "显示全局帮助，也可用 -h。",
    "info": "查看整机运行信息。可用 info print 20Hz（1～50Hz，默认 10Hz）。",
    "stop": "撤销所有目标和定时，发出安全值。查询帮助用 stop -h。",
    "config": "config [方案名|default|current]。例如 config wheel 读取磁盘。",
    "load": "load [default|底盘名|炮塔名]。例如 load track turret；空参数加载默认组合。",
    "save": "save [default|chassis|turret|当前方案名]；save chassis new wheel_test。",
    "motor": ("motor <名称 ...|all> speed [RPM ...] [3000ms]。非零有符号整数 RPM 需要定时。"
              "\n公共参数 ratio pulses kp ki kd max。可组合，例如 motor kp 0.004 ki 0.0032。"
              "\n速度可实时查看，例如 motor lb rb speed print 20Hz。"),
    "servo": ("servo <pan|pitch|all> angle [角度 ...]。角度 0～180°，受当前限位限制。"
              "\n配置 start min max speed，可组合，例如 servo pitch min 75 max 115。"
              "\npitch 专用 offset（°），例如 servo pitch offset -2.5 或 servo pitch min 75 max 115 offset 5。"
              "\n速度单位 °/s。角度支持 print，例如 servo all angle print 20Hz。"),
    "led": "led [0～100] [3000ms]。数字为亮度百分比，0 关闭。可用 led print 20Hz。",
    "ir": "ir [0～100] [3000ms]。数字为亮度百分比，0 关闭。可用 ir print 20Hz。",
    "ir-cut": "ir-cut [on|off] [3000ms]，on 高电平，off 低电平。默认、定时到期和 gf stop 均为高电平。支持 print。",
    "laser": "laser [on|off] [3000ms]。开启需管理员确认安全条件。支持 print。",
    "launcher": "launcher [on 3000ms|off]。开启需定时并确认硬件上限。支持 print。",
    "battery": ("battery [voltage] [warning]。单位 V。"
                "\n设置例 battery warning 10.5，监控例 battery voltage print 20Hz。"),
}


def help_text(console, command=None, gf=None):
    """打印全局或单命令帮助。电机在线时显示动态名称。"""
    if command is None or command == "help":
        console.print("用法 · gf [--socket PATH] [--configs DIR] <命令> [参数]", markup=False)
        for name, line in HELP.items():
            console.print(f"  {name:10} {line.splitlines()[0]}", markup=False)
        return
    console.print(f"gf {command}\n{HELP[command]}", markup=False)
    if command == "motor":
        text = "wheel · lf lb rf rb  /  track · lb rb"
        if gf is not None:
            try:
                config = gf.connect().get_config()
                names = config["data"]["host"]["motor_names"]
                text = "当前接口 · " + " ".join(names)
            except GeekForgeError:
                pass
        console.print(text, markup=False)

# ============================================================
# 2. 入口与退出码
# ============================================================
def main(argv=None):
    """解析入口参数，执行命令，错误写到 stderr。"""
    parser = argparse.ArgumentParser(prog="gf", add_help=False)
    parser.add_argument("--socket")
    parser.add_argument("--configs")
    parser.add_argument("-h", "--help", action="store_true")
    parser.add_argument("command", nargs="?")
    parser.add_argument("args", nargs=argparse.REMAINDER)
    parsed = parser.parse_args(argv)
    console = Console(no_color=None)
    errors = Console(stderr=True)
    command = parsed.command
    args = parsed.args
    if parsed.help or command is None or command == "help":
        help_text(console)
        return 0
    if command not in HELP:
        errors.print(f"未知命令：{command}", markup=False)
        return 2
    help_requested = args in (["help"], ["-h"], ["--help"])
    if not args and command in ("motor", "servo"):
        help_requested = True
    if help_requested and command != "motor":
        help_text(console, command)
        return 0
    client = None
    try:
        system_menus = {"wifi": wifi.run, "ap": ap.run, "startup": startup.run}
        if command in system_menus:
            if args:
                raise ValueError(f"{command} 不接受参数")
            system_menus[command]()
            return 0
        settings = load_settings(overrides={"socket": parsed.socket, "configs": parsed.configs})
        directory = Path(settings["configs"])
        client = GeekForgeClient(settings["socket"])
        if help_requested:
            help_text(console, command, client)
        elif command == "config":
            config.show(client, console, directory, args)
        elif command == "load":
            config.load(client, console, directory, args)
        elif command == "save":
            config.save(client, console, directory, args)
        elif command == "info":
            tokens, hz, duration = syntax.options(args)
            if tokens or duration is not None:
                raise ValueError("用法为 info [print [20Hz]]")
            client.connect()
            initial = client.get_snapshot()
            disk = config.disk_status(directory, initial["config"])

            def render():
                """实时读取缓存，配置有变时再比较磁盘方案。"""
                nonlocal initial, disk
                current = client.get_snapshot()
                if current["config"] != initial["config"]:
                    initial = current
                    disk = config.disk_status(directory, current["config"])
                return display.info(current, disk, hz)

            display.show(console, render, hz)
        elif command == "stop":
            if args:
                raise ValueError("stop 不接受参数")
            display.result(console, client.connect().stop())
        elif command == "motor":
            motor.run(client.connect(), console, args)
        elif command == "servo":
            servo.run(client.connect(), console, args)
        elif command == "battery":
            device.battery(client.connect(), console, args)
        else:
            device.run(client.connect(), console, command, args)
    except KeyboardInterrupt:
        return 0
    except GeekForgeError as error:
        if help_requested:
            help_text(console, command)
            return 0
        errors.print(f"{error.code} · {error}", markup=False, style="red")
        if error.details:
            errors.print(display.rows("已知结果", error.details))
        return 1
    except (ValueError, OSError, KeyError, configparser.Error) as error:
        if help_requested:
            help_text(console, command)
            return 0
        errors.print(str(error), markup=False, style="red")
        return 2
    finally:
        if client is not None:
            client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# GeekForge_Bridge

RK3566 上的设备服务与 Python SDK。Agent 独占串口，Client 通过 Unix Socket 访问 Agent，Console 提供同一套接口的命令行入口。

## 环境与目录

使用运行 systemd 的 Debian 或 Ubuntu，准备 Python 3.10 以上版本、sudo、网络和连接 ESP32-S3 的串口。根目录的 `pyproject.toml` 声明 pyserial、rich 等依赖。

| 目录 | 用途 |
| --- | --- |
| `gf_agent/` | UART、设备数据和本机服务 |
| `gf_client/` | 可单独安装的 Python 客户端 |
| `gf_console/` | `gf` 命令行 |
| `configs/`、`deploy/` | 底盘与云台方案、服务配置及安装脚本 |
| `tests/` | 协议、服务和命令行测试 |

## 安装与检查

建议在板端用户主目录把仓库检出为 `GeekForge`，与 GeekForge_Web 的部署脚本保持一致。

```bash
cd "$HOME"
git clone https://github.com/GeekForge-X/GeekForge_Bridge GeekForge
cd GeekForge
sudo bash deploy/install.sh
systemctl status gf-agent --no-pager
```

安装前先核对 `deploy/agent.ini` 的串口和 `configs/default.ini` 的方案。默认使用 `/dev/ttyS3`、460800 baud 和轮式底盘。电机参数、方向和云台限位必须与硬件一致。首次启动会同步配置，请先断开执行器动力并固定设备。

安装器创建服务环境并把调用 sudo 的普通用户加入 `geekforge` 组。重新登录后执行只读检查。

```bash
gf info
gf config current
```

运行配置位于 `/etc/geekforge/`。重复安装保留已有配置。修改运行配置后用 `sudo systemctl restart gf-agent` 重启服务。用 `journalctl -u gf-agent -n 50` 查看最近日志。

## Python 示例

在同一台板上进入仓库根目录，为其他 Python 程序单独安装 Client。默认 Socket 为 `/run/geekforge/agent.sock`。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install ./gf_client
```

```python
from gf_client import GeekForgeClient

with GeekForgeClient() as client:
    print(client.get_status())
```

串口离线时仍可查询 Agent 状态。Agent 负责串口握手和状态同步，客户端通过本机 Socket 读取缓存。需要核对协议时，请查看 `gf_agent/protocol.py` 中的帧格式和命令定义。下位机使用 GeekForge_ESP32S3_Slave，GeekForge_Web 通过 Client 访问本服务。

## 仓库地址

预定地址（尚未创建） [GeekForge-X/GeekForge_Bridge](https://github.com/GeekForge-X/GeekForge_Bridge)

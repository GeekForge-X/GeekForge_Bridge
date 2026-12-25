# GeekForge Bridge

在 Linux 板上运行设备服务。Agent 独占串口，与 ESP32-S3 通信。Web、Python SDK 和命令行通过本机 Unix Socket 共享设备状态。

## 安装

使用运行 systemd 的 Debian 或 Ubuntu、Python 3.10 以上版本和有 sudo 权限的普通用户。以下示例将 Bridge、Media 和 Web 放在主目录下的同一级。私有仓库需使用已获授权的 GitHub 账户。

```bash
cd "$HOME"
git clone https://github.com/GeekForge-X/GeekForge_Bridge.git
cd GeekForge_Bridge
cat deploy/agent.ini configs/default.ini
```

首次启动会向下位机同步配置。安装前固定设备，断开执行器动力，核对串口、底盘类型、传动参数和舵机限位。默认串口为 `/dev/ttyS3`，460800 baud，默认底盘为轮式。按实际硬件核对 `configs/` 下的方案。

```bash
sudo bash deploy/install.sh
systemctl status gf-agent --no-pager
```

安装器创建独立 Python 环境，安装依赖，启用并启动 `gf-agent`，把执行 sudo 的普通用户加入 `geekforge` 组。安装后重新登录，使组权限生效。运行配置为 `/etc/geekforge/agent.ini` 和 `/etc/geekforge/configs/`。

## 查看状态

`gf_console` 安装后的命令为 `gf`，无需另启控制台服务。`gf-agent` 由 systemd 管理，请勿同时启动第二个实例。

```bash
gf -h
gf info
gf info print 1Hz
```

按 Ctrl+C 退出连续显示。未接下位机时 Agent 仍可运行，设备可能显示离线。连接失败时检查串口、用户组和 `/run/geekforge/agent.sock`。

## 服务管理与更新

```bash
sudo systemctl stop gf-agent
sudo systemctl start gf-agent
sudo systemctl restart gf-agent
journalctl -u gf-agent -n 50 --no-pager
```

上述命令按需选用。更新前停止设备动作，备份运行配置。重复安装保留已有配置。

```bash
cd "$HOME/GeekForge_Bridge"
git pull --ff-only
sudo bash deploy/install.sh
```

## Python 客户端

GeekForge Web 的安装脚本会自动安装相邻的 `gf_client`。其他应用可在同机独立虚拟环境中使用 SDK。

```bash
cd "$HOME/GeekForge_Bridge"
python3 -m venv .venv
source .venv/bin/activate
python -m pip install ./gf_client
python - <<'PY'
from gf_client import GeekForgeClient

with GeekForgeClient() as client:
    print(client.get_status())
PY
```

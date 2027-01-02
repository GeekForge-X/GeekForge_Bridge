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

## 交互式系统管理

安装或更新后，用普通登录账户直接运行以下任一命令。三个菜单独立于 Agent、串口和下位机，不需要额外的常驻进程。

```bash
gf wifi
gf ap
gf startup
```

适用于 SSH、Cockpit 网页终端和本地终端。输入数字后回车，子菜单输入 `0` 返回，主菜单输入 `0` 退出。密码输入不回显。按提示使用系统现有的 sudo 授权，普通查询优先直接读取，受限的热点配置、设备列表、系统日志等可能需要授权。不要给 Python、nmcli 或 systemctl 配置宽泛的免密权限。

目标板使用已有的 NetworkManager、nmcli、systemd、busctl、iw、hostapd 和 dnsmasq。安装器不安装或重新配置板上的网络服务。远程切换网络、停用热点或修改密码前，建议准备本地终端或备用连接。

### gf wifi

通过 NetworkManager 管理 `wlan0`。首页显示连接状态、SSID、IPv4、信号、实际频段和信道。

- `1` 主动扫描，等待 NetworkManager 更新后按编号连接。结果未更新时尝试提权重扫，仍未更新则提示重试。扫描不停止 AP。
- `2` 手动输入完整 SSID，支持隐藏网络。名称和密码直接输入，不需要加引号或转义。开放网络的密码留空。已有配置优先复用，首次连接由 nmcli 处理认证。
- `3` 断开 wlan0。`4` 选择已保存的网络。`5` 删除配置和已保存凭据。`6` 设置指定配置的自动连接。`7` 刷新。

同名网络可通过配置名及 UUID 前缀区分。如果路由器已更换密码，确认后删除对应旧配置，再重新连接。连接成功后查看新 IPv4。

**热点信道同步（CSA）** 仅在主动连接时执行。热点关闭或已经同信道时直接连接。扫描入口使用选中的接入点，手动和已保存入口只从缓存匹配唯一目标。同步后仅为本次激活指定 BSSID，不修改漫游设置或热点默认信道。

- 当 `wlan0` 未关联且设备允许发射时，支持 2.4 GHz 的 1 ↔ 6、2 ↔ 6、6 ↔ 11，以及 5 GHz 的 36 ↔ 44、36 ↔ 149、149 ↔ 157。同步期间可能短暂丢包。
- 需要 `iw`、`hostapd_cli` 和系统预先提供的 `/run/hostapd/ap0` 控制套接字。Bridge 不会自动配置这些服务。缺少接口、目标不明、已有 STA 且需换信道、未验证组合或同步失败时，输入 `1` 继续普通连接，`0` 取消。
- 扫描页显示热点实际频段、信道和固定地址，列表按接入点显示频段、信道和信号。确认热点无人连接时直接连接。有人连接或人数未知时，跨频段不执行 CSA，输入 `y` 或 `1` 继续，回车取消。
- 普通连接可能中断手机热点连接、SSH 或 Cockpit。必要时重新连接 GeekForge 热点。若运行信道已变，取消后续连接或 STA 激活失败不会自动切回，以免再次中断通信。

### gf ap

仅管理 `geekforge-ap.service`。沿用 `ap0`、固定 IP `10.1.1.1`、现有 MAC 命名脚本和随 AP 启停的 DHCP 服务。

- `1/2/3` 启动、关闭、重启。与 `7/8` 开启、关闭开机自启动相互独立。
- `4/5` 设置 2.4 GHz（g，信道 6）或 5 GHz（a，信道 36）。`6` 修改 WPA 密码，要求 8～63 个 UTF-8 字节的可打印字符。
- `9` 查看当前关联设备的 MAC 地址。

修改前会将 `/etc/geekforge-ap/hostapd.conf` 备份到同目录的 `hostapd.conf.bak`，只保留上一次备份。两者都含热点凭据，请妥善保管。运行中可选择立即重启，关闭时仅保存。首页“配置”读取文件，“实际”读取 `iw dev ap0 info`。AP6256 并发时可能跟随 wlan0 的信道，修改配置不会断开 STA。

### gf startup

输入 `1`，依次填写名称、脚本绝对路径、模式、是否自启动、是否立即执行。核对摘要后确认。名称仅限英文字母、数字、下划线和短横线。示例名称为 `demo`，路径为 `/home/geekforge/demo/start.sh`。有空格的路径直接输入，勿添加外层引号。脚本及上级目录须在开机时可供 geekforge 账户访问。

- 常驻运行使用 `Type=simple`，主程序应在前台运行，例如脚本的最后一行写 `exec python3 app.py`。失败后等待 3 秒重试。
- 开机执行一次使用 `Type=oneshot`，成功后保留“执行成功”状态，不循环重启。需要再执行时选 `7`。

服务保存在 `/etc/systemd/system/gf-startup-<名称>.service`。固定以普通账户 `geekforge` 在脚本所在目录用 `/bin/bash` 执行。脚本无需执行位，必须可读。脚本留在原处，下一次执行使用最新内容。服务不加载交互终端配置，脚本应自行准备所需环境。

选择 `2` 并确认会停止、禁用和删除启动项，保留脚本。`3/4` 管理开机自启动，`5/6/7` 立即启动、停止或重启，`8` 查看最近 30 行日志，`9` 查看详情。只管理模板和来源可核实的服务。手动修改单元、添加覆盖配置或使用同名外部服务会触发保护。卸载 Bridge 不会自动清除已注册的用户服务。

### RK3566 实机验收

1. 安装后重新登录，检查 `gf --help` 和已有 `gf info`。在下位机离线时分别进入三个菜单，测试无效编号与 `0` 返回。
2. 在有备用连接的情况下扫描并连接测试路由器，核对 IP、信号、信道。再测试隐藏网络、已保存配置复用、自动连接、断开和删除测试配置。确认扫描时 AP 保持运行。
3. 核对 AP 运行和自启动状态。分别在关闭和运行状态修改频段，检查备份、延迟生效和确认重启。连接手机，核对设备数量及 MAC。让 STA 连接另一信道，比较实际信道与驱动读数。验证改密重连并恢复原设置。
4. 使用两个可丢弃的脚本测试常驻和一次性任务，检查运行用户、目录、成功与失败状态、日志和重启。验证重复名称被拒绝、仅启用不立即执行、重启板后按设置运行。删除测试项后确认原脚本和其他服务未变。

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

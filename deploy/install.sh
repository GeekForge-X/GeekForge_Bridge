#!/usr/bin/env bash
# 准备依赖和 wheel，切换到全新固定路径环境，失败恢复旧安装。
set -Eeuo pipefail
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
source "$source_dir/deploy/common.sh"

# ============================================================
# 1. 检查系统、源码和缺失依赖
# ============================================================
check_platform
source /etc/os-release
case "${ID:-}" in
    debian|ubuntu) ;;
    *) die "当前安装器支持 Debian 或 Ubuntu" ;;
esac
command -v apt-get >/dev/null || die "找不到 apt-get"
case "$source_dir/" in
    "$install_root/"*|"$config_root/"*) die "源码不能放在安装或配置目录内" ;;
esac
for path in pyproject.toml gf_agent/main.py gf_client/client.py \
    gf_console/{main,system_menu,wifi,wifi_csa,ap,startup}.py \
    configs/{default,wheel,track,turret}.ini deploy/{agent.ini,gf-agent.service}; do
    [[ -f $source_dir/$path ]] || die "缺少项目文件：$path"
done
for partition in /opt /etc; do
    space=$(df -Pk "$partition" | awk 'NR==2 {print $4}')
    [[ $space =~ ^[0-9]+$ && $space -ge 131072 ]] || die "$partition 可用空间少于 128 MiB"
done

# flock 缺失时以已有系统安装包先补齐，再开始任何切换操作。
apt_updated=0
install_packages() {
    # 只有确实缺少工具时才更新索引和安装。
    if [[ $apt_updated == 0 ]]; then
        apt-get update
        apt_updated=1
    fi
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "$@"
}

if ! command -v flock >/dev/null; then
    install_packages util-linux
fi
lock_deploy
check_paths
missing=()
if ! command -v python3 >/dev/null; then
    missing+=(python3)
fi
if ! command -v pgrep >/dev/null; then
    missing+=(procps)
fi
if ! command -v runuser >/dev/null; then
    missing+=(util-linux)
fi
if (("${#missing[@]}")); then
    install_packages "${missing[@]}"
fi

python=python3
if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
    python=""
    for version in 3.14 3.13 3.12 3.11 3.10; do
        if command -v "python$version" >/dev/null; then
            python="python$version"
            break
        fi
    done
    if [[ -z $python ]]; then
        apt-get update
        apt_updated=1
        for version in 3.14 3.13 3.12 3.11 3.10; do
            if apt-cache show "python$version-venv" >/dev/null 2>&1; then
                install_packages "python$version" "python$version-venv"
                python="python$version"
                break
            fi
        done
    fi
fi
[[ -n $python ]] || die "发行版软件源没有可用的 Python ≥ 3.10"
if ! "$python" -c 'import ensurepip' >/dev/null 2>&1; then
    install_packages "$python-venv"
fi

# ============================================================
# 2. 备份及回退安排
# ============================================================
stage=$(mktemp -d /opt/.geekforge-install.XXXXXX)
switching=0
committed=0
old_active=0
old_enabled=0
old_env_moved=0
new_env_started=0
unit_changed=0
unit_touched=0
root_created=0
config_created=0
profiles_created=0
config_permissions_changed=0
created_files=()
changed_entries=()

restore() {
    # 按已执行的阶段恢复，记录所有恢复失败。
    local failed=0 path name item
    if [[ $unit_changed == 1 ]]; then
        systemctl disable --now "$unit" || failed=1
    fi
    for name in "${changed_entries[@]}"; do
        path="/usr/local/bin/$name"
        rm -f -- "$path" || failed=1
        if [[ -L $stage/$name ]]; then
            cp -a -- "$stage/$name" "$path" || failed=1
        fi
    done
    if [[ $new_env_started == 1 ]]; then
        rm -rf -- "$venv" || failed=1
    fi
    if [[ $old_env_moved == 1 ]]; then
        mv -- "$stage/venv" "$venv" || failed=1
    fi
    if [[ $unit_touched == 1 ]]; then
        if [[ -f $stage/$unit ]]; then
            cp -a -- "$stage/$unit" "$unit_path" || failed=1
        else
            rm -f -- "$unit_path" || failed=1
        fi
    fi
    for path in "${created_files[@]}"; do
        rm -f -- "$path" || failed=1
    done
    if [[ $config_permissions_changed == 1 ]]; then
        while IFS= read -r -d '' item; do
            IFS=' ' read -r group mode path <<< "$item"
            chgrp "$group" "$path" || failed=1
            chmod "$mode" "$path" || failed=1
        done < "$stage/permissions"
    fi
    if [[ $profiles_created == 1 ]]; then
        rmdir -- "$config_root/configs" || failed=1
    fi
    if [[ $config_created == 1 ]]; then
        rmdir -- "$config_root" || failed=1
    fi
    if [[ $root_created == 1 ]]; then
        rm -f -- "$marker" || failed=1
        rmdir -- "$install_root" || failed=1
    fi
    systemctl daemon-reload || failed=1
    if [[ $old_enabled == 1 ]]; then
        systemctl enable "$unit" || failed=1
        systemctl is-enabled --quiet "$unit" || failed=1
    fi
    if [[ $old_active == 1 ]]; then
        systemctl start "$unit" || failed=1
        systemctl is-active --quiet "$unit" || failed=1
        systemctl show -p MainPID --value "$unit" | grep -Eq '^[1-9][0-9]*$' || failed=1
    fi
    return "$failed"
}

cleanup() {
    # 失败时通过 EXIT 恢复，同步记录失败原因和保留备份位置。
    local status=$?
    trap - EXIT ERR INT TERM
    if [[ $committed == 0 && $switching == 1 ]]; then
        if restore; then
            printf '%s\n' "安装失败，已恢复旧部署状态" >&2
        else
            printf '安装失败，未能完整恢复。备份位置：%s\n' "$stage" >&2
            exit 1
        fi
    fi
    rm -rf -- "$stage"
    exit "$status"
}
trap cleanup EXIT
trap 'printf "安装步骤失败，行 %s：%s\n" "$LINENO" "$BASH_COMMAND" >&2' ERR
trap 'exit 130' INT
trap 'exit 143' TERM

# ============================================================
# 3. 下载、构建、校验与旧版检测
# ============================================================
mkdir -- "$stage/src" "$stage/wheels"
cp -a -- "$source_dir/pyproject.toml" "$source_dir/gf_agent" "$source_dir/gf_client" \
    "$source_dir/gf_console" "$stage/src/"
"$python" -m venv "$stage/prepare"
prepare="$stage/prepare/bin/python"
"$prepare" -m pip download --dest "$stage/wheels" 'pip>=23,<27' 'setuptools>=68,<82' 'wheel>=0.41,<1'
"$prepare" -m pip install --upgrade --no-index --find-links "$stage/wheels" 'pip>=23,<27' 'setuptools>=68,<82' 'wheel>=0.41,<1'
"$prepare" -m pip wheel --no-build-isolation --wheel-dir "$stage/wheels" "$stage/src"
"$prepare" -m pip install --no-index --find-links "$stage/wheels" 'geekforge-host==2.0.0'
for menu in wifi ap startup; do
    "$stage/prepare/bin/gf" "$menu" --help >/dev/null
done
mkdir -- "$stage/configs"
cp -- "$source_dir"/configs/*.ini "$stage/configs/"
cp -- "$source_dir/deploy/agent.ini" "$stage/agent.ini"
if [[ -d $config_root ]]; then
    if [[ -d $config_root/configs ]]; then
        exec 8<"$config_root/configs"
        flock -x 8
    fi
    cp -a -- "$config_root" "$stage/config-backup"
    if [[ -e $config_root/agent.ini || -L $config_root/agent.ini ]]; then
        [[ -f $config_root/agent.ini && ! -L $config_root/agent.ini ]] || die "agent.ini 路径无效"
        cp -- "$config_root/agent.ini" "$stage/agent.ini"
    fi
    if [[ -d $config_root/configs ]]; then
        for path in "$config_root/configs/"*.ini; do
            [[ -e $path || -L $path ]] || continue
            [[ -f $path && ! -L $path ]] || die "方案文件路径无效：$path"
            cp -- "$path" "$stage/configs/"
        done
    fi
fi
if ! "$stage/prepare/bin/gf-agent" --config "$stage/agent.ini" --configs "$stage/configs" --check-config; then
    die "现有配置与新版不兼容，旧配置仍在 $config_root。请按新版 INI 格式核对后重试"
fi
read_settings() {
    # 通过已安装包读取保存的 Agent 参数，排除安装进程的环境覆盖。
    "$prepare" -I -c 'from gf_agent.settings import load_settings; import sys; print(load_settings(sys.argv[1], environ={})[sys.argv[2]])' "$stage/agent.ini" "$1"
}
port=$(read_settings port)
socket_path=$(read_settings socket)
[[ $(read_settings configs) == "$config_root/configs" ]] ||
    die "生产方案目录应为 $config_root/configs，现有配置保留"
[[ $socket_path == "$runtime/"* && $(dirname -- "$socket_path") == "$runtime" ]] ||
    die "生产 Socket 必须直接位于 $runtime 下，现有配置保留"
if [[ $port == /dev/ttyS4 ]]; then
    printf '%s\n' "现有配置使用 /dev/ttyS4，请核对实际接线。新版默认 /dev/ttyS3" >&2
fi
serial_group=dialout
if [[ -e $port ]]; then
    serial_group=$(stat -Lc %G "$port")
    [[ $serial_group != root && $serial_group != UNKNOWN ]] || die "串口组无效：$port"
fi

login_user=${SUDO_USER:-root}
for command in gf gf-agent; do
    type -a "$command" 2>/dev/null || printf '%s\n' "当前 shell 尚未安装 $command"
done
if [[ $login_user != root ]]; then
    printf '检查 %s 的登录 PATH\n' "$login_user"
    runuser -l "$login_user" -s /bin/bash -c 'type -a gf; type -a gf-agent; exit 0'
fi
if [[ -f $unit_path ]]; then
    cp -a -- "$unit_path" "$stage/$unit"
    if systemctl is-active --quiet "$unit"; then
        old_active=1
    fi
    if enabled=$(systemctl is-enabled "$unit" 2>/dev/null); then
        :
    fi
    case "$enabled" in
        enabled) old_enabled=1 ;;
        disabled) ;;
        *) die "旧服务启用状态不支持自动迁移：$enabled" ;;
    esac
fi
for command in gf gf-agent; do
    if [[ -L /usr/local/bin/$command ]]; then
        cp -a -- "/usr/local/bin/$command" "$stage/$command"
    fi
done

# ============================================================
# 4. 停止旧服务并切换
# ============================================================
switching=1
if [[ -f $unit_path ]]; then
    # 旧 Agent 收到 SIGTERM 后自行停止硬件。
    systemctl stop "$unit"
    if systemctl is-active --quiet "$unit"; then
        die "旧 Agent 未停止"
    fi
fi
check_agent_exited
if [[ -d $venv ]]; then
    [[ $(stat -c %d "$venv") == "$(stat -c %d "$stage")" ]] ||
        die "旧环境跨文件系统，无法安全移动备份"
    mv -- "$venv" "$stage/venv"
    old_env_moved=1
fi
if [[ ! -d $install_root ]]; then
    install -d -m 0755 "$install_root"
    root_created=1
fi
touch "$marker"
new_env_started=1
"$python" -m venv "$venv"
"$venv/bin/python" -m pip install --upgrade --no-index --find-links "$stage/wheels" 'pip>=23,<27' 'setuptools>=68,<82' 'wheel>=0.41,<1'
"$venv/bin/python" -m pip install --no-index --find-links "$stage/wheels" 'geekforge-host==2.0.0'
"$venv/bin/python" -m pip check

if ! getent group geekforge >/dev/null; then
    groupadd --system geekforge
fi
if ! getent group dialout >/dev/null; then
    groupadd --system dialout
fi
if ! id geekforge >/dev/null 2>&1; then
    useradd --system --gid geekforge --home-dir /nonexistent --shell /usr/sbin/nologin geekforge
fi
[[ $(id -u geekforge) != 0 ]] || die "geekforge 服务用户不可为 root"
usermod -a -G "dialout,$serial_group" geekforge
if [[ $login_user != root ]]; then
    usermod -a -G geekforge "$login_user"
fi

if [[ ! -d $config_root ]]; then
    install -d -m 0755 "$config_root"
    config_created=1
fi
if [[ ! -d $config_root/configs ]]; then
    install -d -m 2750 "$config_root/configs"
    profiles_created=1
fi
backup_permission() {
    # 记录原有模式及组，失败时恢复。
    stat --printf='%g %a %n\0' "$1" >> "$stage/permissions"
}
touch "$stage/permissions"
config_permissions_changed=1
if [[ $profiles_created == 0 ]]; then
    backup_permission "$config_root/configs"
fi
chgrp geekforge "$config_root/configs"
chmod 2770 "$config_root/configs"
if [[ ! -f $config_root/agent.ini ]]; then
    created_files+=("$config_root/agent.ini")
    install -m 0640 -g geekforge "$stage/agent.ini" "$config_root/agent.ini"
else
    backup_permission "$config_root/agent.ini"
    chgrp geekforge "$config_root/agent.ini"
    chmod 0640 "$config_root/agent.ini"
fi
for path in "$stage/configs/"*.ini; do
    name=${path##*/}
    destination="$config_root/configs/$name"
    if [[ ! -e $destination ]]; then
        created_files+=("$destination")
        install -m 0660 -g geekforge "$path" "$destination"
    else
        backup_permission "$destination"
        chgrp geekforge "$destination"
        chmod 0660 "$destination"
    fi
done
for command in gf gf-agent; do
    changed_entries+=("$command")
    ln -sfn -- "$venv/bin/$command" "/usr/local/bin/$command"
done
unit_touched=1
install -m 0644 "$source_dir/deploy/$unit" "$unit_path"
systemctl daemon-reload
unit_changed=1
systemctl enable --now "$unit"

# ============================================================
# 5. 验证入口、包和在线 IPC
# ============================================================
"$venv/bin/python" -I -c '
from pathlib import Path
import sys, gf_agent, gf_client, gf_console
root = Path(sys.prefix)
for module in (gf_agent, gf_client, gf_console):
    assert root in Path(module.__file__).parents
assert gf_agent.__version__ == gf_client.__version__ == "2.0.0"
'
for command in gf gf-agent; do
    [[ $(readlink -f "/usr/local/bin/$command") == "$venv/bin/$command" ]] || die "入口路径错误：$command"
    "/usr/local/bin/$command" -h >/dev/null
done
if [[ $login_user != root ]]; then
    runuser -l "$login_user" -s /bin/bash -c '
        for name in gf gf-agent; do
            found=$(command -v "$name")
            if [[ $found != "/usr/local/bin/$name" ]]; then
                printf "旧入口或 shell 配置遮挡 %s：%s\n" "$name" "$found" >&2
                exit 1
            fi
        done
    ' || die "请核对登录用户的 PATH、alias、虚拟环境或 shell 缓存"
fi
systemctl is-enabled --quiet "$unit"
systemctl is-active --quiet "$unit"
effective_start=$(systemctl show -p ExecStart --value "$unit")
[[ $effective_start == *"path=$venv/bin/gf-agent "* ]] ||
    die "systemd 实际入口与新版本不符：$effective_start"
if ! "$venv/bin/python" -I - "$socket_path" <<'PYTHON'
# 等待服务就绪并走真实 IPC v2，硬件可离线。
import sys
import time
from gf_client import GeekForgeClient, GeekForgeError

for attempt in range(20):
    try:
        with GeekForgeClient(sys.argv[1], timeout=1) as client:
            status = client.get_status()
        assert status["version"] == "2.0.0"
        assert status["state"] in ("ONLINE", "OFFLINE", "SYNCING")
        print("IPC v2 正常，UART", status["state"])
        break
    except GeekForgeError:
        if attempt == 19:
            raise
        time.sleep(0.25)
PYTHON
then
    die "新版 IPC 验证失败，请查看 journalctl -u gf-agent"
fi
systemctl is-active --quiet "$unit"
committed=1
printf '%s\n' "GeekForge 安装完成。请重新登录以加载组权限；使用 gf -h 查看命令"

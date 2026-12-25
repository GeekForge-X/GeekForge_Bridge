#!/usr/bin/env bash
# 安装与卸载共用的固定路径、所有权及调用检查。

# ============================================================
# 1. 安装路径和环境
# ============================================================
install_root=/opt/geekforge
config_root=/etc/geekforge
venv="$install_root/venv"
marker="$install_root/.geekforge-host"
unit=gf-agent.service
unit_path="/etc/systemd/system/$unit"
runtime=/run/geekforge

die() {
    # 显示关键失败原因，交给调用方的退出处理。
    printf '%s\n' "$*" >&2
    exit 1
}

check_platform() {
    # 安装和卸载都需要真正的 Linux 系统服务。
    [[ $(id -u) == 0 ]] || die "请使用 sudo 执行"
    [[ -d /run/systemd/system ]] || die "需要正在运行的 systemd"
    command -v systemctl >/dev/null || die "找不到 systemctl"
    systemctl show -p Version --value >/dev/null || die "systemd 管理器不可用"
}

lock_deploy() {
    # 安装和卸载互斥，固定锁置于 root 管理的运行目录。
    [[ ! -L /run/lock/geekforge-install.lock ]] || die "部署锁路径无效"
    exec 9>/run/lock/geekforge-install.lock
    flock -n 9 || die "另一项 GeekForge 部署正在进行"
}

# ============================================================
# 2. 归属检查
# ============================================================
check_paths() {
    # 拒绝覆盖未知目录、符号链接、同名服务或命令。
    for path in "$install_root" "$config_root" "$config_root/configs" "$venv" "$unit_path" "$marker" "$runtime"; do
        [[ ! -L $path ]] || die "拒绝使用符号链接：$path"
    done
    if [[ -e $install_root ]]; then
        [[ -d $install_root && -f $marker && $(stat -c %u "$marker") == 0 &&
           $(stat -c %u "$install_root") == 0 ]] || die "安装目录归属不明：$install_root"
    fi
    for path in "$config_root" "$config_root/configs"; do
        if [[ -e $path ]]; then
            [[ -d $path && $(stat -c %u "$path") == 0 ]] || die "配置目录归属不明：$path"
        fi
    done
    local fragment
    if ! fragment=$(systemctl show -p FragmentPath --value "$unit"); then
        [[ ! -e $unit_path ]] || die "无法查询现有服务：$unit"
        [[ -z $(systemctl list-unit-files "$unit" --no-legend --no-pager) ]] ||
            die "发现无法加载的同名服务：$unit"
    fi
    if [[ -n $fragment && $fragment != "$unit_path" ]]; then
        die "发现其他同名服务：$fragment"
    fi
    if [[ -e $unit_path ]]; then
        [[ -f $marker && -f $unit_path && $(stat -c %u "$unit_path") == 0 ]] ||
            die "服务归属不明：$unit_path"
        grep -Eq '^ExecStart=/opt/geekforge/venv/bin/gf-agent( |$)' "$unit_path" ||
            die "服务入口归属不明：$unit_path"
    fi
    local command path
    for command in gf gf-agent; do
        path="/usr/local/bin/$command"
        if [[ -e $path || -L $path ]]; then
            [[ -f $marker && -L $path && $(readlink "$path") == "$venv/bin/$command" ]] ||
                die "命令归属不明：$path"
        fi
    done
}

check_agent_exited() {
    # 只检查固定项目入口，不终止其他进程。
    local result
    if pgrep -f '^(/opt/geekforge/venv/bin/python[0-9.]* )?/opt/geekforge/venv/bin/gf-agent( |$)' >/dev/null; then
        die "旧 Agent 仍在运行，请核对启动来源"
    else
        result=$?
        [[ $result == 1 ]] || die "无法检查旧 Agent 进程"
    fi
}

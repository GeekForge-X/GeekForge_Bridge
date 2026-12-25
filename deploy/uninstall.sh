#!/usr/bin/env bash
# 卸载已确认归属的部署。默认保留用户方案和系统账户。
set -euo pipefail
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
source "$source_dir/common.sh"

# ============================================================
# 1. 参数和归属检查
# ============================================================
purge=0
if [[ $# == 1 && ( $1 == --purge || $1 == --purge-config ) ]]; then
    purge=1
elif [[ $# != 0 ]]; then
    die "用法：sudo bash deploy/uninstall.sh [--purge]"
fi
check_platform
command -v flock >/dev/null || die "缺少 util-linux (flock)"
lock_deploy
check_paths
[[ -f $marker ]] || die "未找到 GeekForge 安装标记"

# ============================================================
# 2. 关停并移除本项目安装
# ============================================================
if [[ -f $unit_path ]]; then
    systemctl disable --now "$unit"
    if systemctl is-active --quiet "$unit"; then
        die "Agent 仍在运行"
    fi
    check_agent_exited
    rm -- "$unit_path"
else
    check_agent_exited
fi
for command in gf gf-agent; do
    entry="/usr/local/bin/$command"
    if [[ -L $entry ]]; then
        rm -- "$entry"
    fi
done
rm -rf -- "$install_root/venv"
rm -- "$marker"
rmdir -- "$install_root"
if [[ -d $runtime ]]; then
    for file in agent.sock agent.sock.lock; do
        path="$runtime/$file"
        if [[ -S $path || ( -f $path && ! -L $path ) ]]; then
            rm -- "$path"
        fi
    done
    rmdir -- "$runtime"
fi
systemctl daemon-reload
if [[ $purge == 1 ]]; then
    rm -rf -- "$config_root"
    printf '%s\n' "GeekForge 已卸载，配置已清除"
else
    printf '%s\n' "GeekForge 已卸载，配置保留在 $config_root"
fi

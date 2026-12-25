#!/usr/bin/env bash
# 在一次性 systemd-nspawn 容器内验证固定位置安装和回退。
set -euo pipefail

# ============================================================
# 1. 隔离条件与测试输入
# ============================================================
[[ $(id -u) == 0 && ${GF_TEST_DISPOSABLE:-} == 1 ]]
# WSL 内套容器时 detect-virt 可能先报告 WSL，直接检查容器 PID 1 的标记。
grep -zFxq 'container=systemd-nspawn' /proc/1/environ
[[ ! -e /opt/geekforge && ! -e /etc/geekforge ]]
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
wheelhouse=${1:?需要能离线安装项目的 wheel 目录}
export PIP_NO_INDEX=1
export PIP_FIND_LINKS="$wheelhouse"
unset SUDO_USER
work=$(mktemp -d /tmp/gf-deploy-test.XXXXXX)
trap 'rm -rf -- "$work"' EXIT
cd -- "$work"

# ============================================================
# 2. 首装和重复安装
# ============================================================
test_login=gf-smoke-user
useradd -m -s /bin/bash "$test_login"
SUDO_USER="$test_login" bash "$source_dir/deploy/install.sh"
runuser -l "$test_login" -s /bin/bash -c 'gf info' >/dev/null
systemctl is-active --quiet gf-agent
systemctl is-enabled --quiet gf-agent
/usr/local/bin/gf -h
/usr/local/bin/gf info
grep -Fx 'gear_ratio = 21.3' /etc/geekforge/configs/track.ini
grep -Fx 'max_rpm = 625' /etc/geekforge/configs/wheel.ini
cp /etc/geekforge/configs/track.ini /etc/geekforge/configs/track_test.ini
sed -i 's/max_rpm = 282/max_rpm = 250/' /etc/geekforge/configs/track_test.ini
cp /etc/geekforge/configs/track_test.ini "$work/profile"
sed -i 's/^angle_offset = 0.0$/angle_offset = -2.5/' /etc/geekforge/configs/turret.ini
grep -Fx 'angle_offset = -2.5' /etc/geekforge/configs/turret.ini
cp /etc/geekforge/configs/turret.ini "$work/turret.ini"
touch /opt/geekforge/venv/old-test-marker
bash "$source_dir/deploy/install.sh"
cmp "$work/turret.ini" /etc/geekforge/configs/turret.ini
cmp "$work/profile" /etc/geekforge/configs/track_test.ini
[[ ! -e /opt/geekforge/venv/old-test-marker ]]
systemctl is-active --quiet gf-agent

# ============================================================
# 3. 模拟切换失败和未知入口冲突
# ============================================================
mkdir "$work/bin"
cat > "$work/bin/systemctl" <<'SH'
#!/usr/bin/env bash
# 只拦截测试触发的新服务启用，其他调用交给容器 systemd。
if [[ $1 == enable && ${2:-} == --now ]]; then
    exit 77
fi
exec /usr/bin/systemctl "$@"
SH
chmod +x "$work/bin/systemctl"
touch /opt/geekforge/venv/rollback-test-marker
if PATH="$work/bin:$PATH" bash "$source_dir/deploy/install.sh"; then
    printf '%s\n' '安装没有按预期失败' >&2
    exit 1
fi
[[ -f /opt/geekforge/venv/rollback-test-marker ]]
cmp "$work/turret.ini" /etc/geekforge/configs/turret.ini
cmp "$work/profile" /etc/geekforge/configs/track_test.ini
systemctl is-active --quiet gf-agent
systemctl is-enabled --quiet gf-agent
/usr/local/bin/gf info >/dev/null

mv /usr/local/bin/gf "$work/gf"
printf '%s\n' 'unknown owner' > /usr/local/bin/gf
if bash "$source_dir/deploy/install.sh"; then
    printf '%s\n' '未知同名入口未被拒绝' >&2
    exit 1
fi
grep -Fx 'unknown owner' /usr/local/bin/gf
mv -f "$work/gf" /usr/local/bin/gf
systemctl is-active --quiet gf-agent

# ============================================================
# 4. 卸载和清除
# ============================================================
bash "$source_dir/deploy/uninstall.sh"
cmp "$work/turret.ini" /etc/geekforge/configs/turret.ini
cmp "$work/profile" /etc/geekforge/configs/track_test.ini
[[ ! -e /usr/local/bin/gf && ! -e /opt/geekforge ]]
bash "$source_dir/deploy/install.sh"
cmp "$work/turret.ini" /etc/geekforge/configs/turret.ini
cmp "$work/profile" /etc/geekforge/configs/track_test.ini
bash "$source_dir/deploy/uninstall.sh" --purge
[[ ! -e /usr/local/bin/gf && ! -e /opt/geekforge && ! -e /etc/geekforge ]]
printf '%s\n' '隔离部署通过'

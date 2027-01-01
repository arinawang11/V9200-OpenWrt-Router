#!/bin/sh
# hwm-power 免编译安装 (在 OpenWrt 容器内以 root 运行)
# 用法: sh install.sh
set -e

cd "$(dirname "$0")"

cp hwm-power /usr/sbin/hwm-power
cp hwm-power.init /etc/init.d/hwm-power
[ -f /etc/config/hwm-power ] || cp hwm-power.config /etc/config/hwm-power
chmod +x /usr/sbin/hwm-power /etc/init.d/hwm-power

/etc/init.d/hwm-power enable
/etc/init.d/hwm-power restart

echo "安装完成。验证:"
echo "  hwm-power selftest   # 自检"
echo "  hwm-power read       # 单次读数"
echo "  hwm-power status     # daemon 状态"

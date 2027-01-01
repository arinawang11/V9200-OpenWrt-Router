#!/bin/sh
# 在容器内执行: 把当前 root 密码哈希写入持久卷 /data/etc/root.hash
# 不打印哈希本身, 只输出文件大小与权限。
set -e

OUT=/data/etc/root.hash
H=$(awk -F: '$1=="root"{print $2}' /etc/shadow)

if [ -z "$H" ]; then
    echo "ERROR: root hash empty"
    exit 1
fi

printf '%s\n' "$H" > "$OUT"
chmod 600 "$OUT"
echo "root.hash written: bytes=$(wc -c < "$OUT") mode=$(ls -l "$OUT" | cut -d' ' -f1)"

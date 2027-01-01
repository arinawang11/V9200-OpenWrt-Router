#!/bin/sh
# Web UI 公共库 —— 所有 /api/* CGI 脚本 source 本文件
# 运行环境: OpenWrt 容器内 /bin/sh (BusyBox ash), 由 uhttpd 以 CGI 调用
#
# 约定:
#   * 只输出 JSON, 头部必须含 Content-Type
#   * 除 login/logout 外所有端点都要求有效会话 cookie (v9200_auth)
#   * 会话落在 /tmp (tmpfs), 重启即失效, 属于预期行为

DATA=/data
[ -f "$DATA/etc/v9200.env" ] && . "$DATA/etc/v9200.env"
LAN_IP=${LAN_IP:-192.168.10.1}
LAN_NET3=$(printf '%s' "$LAN_IP" | awk -F. '{print $1"."$2"."$3}')
SESSDIR=/tmp/v9200sess
SESS_TTL=28800          # 8 小时
PASSFILE=$DATA/etc/webui.pass

mkdir -p "$SESSDIR" 2>/dev/null

# ---------- JSON ----------
json_esc() {
    printf '%s' "$1" | awk 'BEGIN{ORS=""}
    {
        gsub(/\\/, "\\\\"); gsub(/"/, "\\\"")
        gsub(/\r/, ""); gsub(/\t/, " "); gsub(/\n/, "\\n")
        print
    }'
}

# 输出 JSON 字符串字面量(含引号)
jstr() { printf '"%s"' "$(json_esc "$1")"; }

send_json() {
    printf 'Content-Type: application/json\r\nCache-Control: no-store\r\n\r\n%s\n' "$1"
}

die_json() { send_json "{\"error\":\"$(json_esc "$1")\"}"; exit 0; }

# ---------- URL 解码 / 表单 ----------
# BusyBox sed 无 \x 转义, 用 awk 手算十六进制
url_decode() {
    printf '%s' "$1" | awk '
    function hx(c,  i) {
        i = index("0123456789abcdef", tolower(c))
        return i > 0 ? i - 1 : -1
    }
    {
        s = $0; out = ""
        while (match(s, /%[0-9A-Fa-f][0-9A-Fa-f]/)) {
            out = out substr(s, 1, RSTART - 1)
            code = substr(s, RSTART + 1, 2)
            out = out sprintf("%c", hx(substr(code, 1, 1)) * 16 + hx(substr(code, 2, 1)))
            s = substr(s, RSTART + 3)
        }
        out = out s
        gsub(/\+/, " ", out)
        printf "%s", out
    }'
}

read_body() {
    if [ -n "${CONTENT_LENGTH:-}" ] && [ "$CONTENT_LENGTH" -gt 0 ] 2>/dev/null; then
        BODY=$(cat)
    else
        BODY=""
    fi
}

# 从表单体里取一个键 (未做 URL 解码的原值)
raw_val() {
    printf '%s' "$BODY" | tr '&' '\n' | grep "^$1=" | head -1 | cut -d= -f2-
}

# 取键并解码
form_val() {
    V=$(raw_val "$1")
    [ -n "$V" ] && url_decode "$V"
}

# ---------- 会话 ----------
# 严格校验 32 位小写十六进制 token，杜绝 Cookie 路径穿越（鉴权绕过 / 任意文件删除）
valid_token() {
    case "$1" in
        ''|*[!0-9a-f]*) return 1 ;;
    esac
    [ "${#1}" -eq 32 ]
}

cookie_token() {
    _t=$(printf '%s' "${HTTP_COOKIE:-}" | tr ';' '\n' | sed -n 's/^ *v9200_auth=//p' | head -1 | tr -d '\r\n ')
    valid_token "$_t" && printf '%s' "$_t"
}

require_auth() {
    T=$(cookie_token)
    valid_token "$T" || die_json "unauthorized"
    [ -f "$SESSDIR/$T" ] || die_json "unauthorized"
    EXP=$(cat "$SESSDIR/$T" 2>/dev/null | tr -d '\r\n ')
    case "$EXP" in
        ''|*[!0-9]*)
            rm -f "$SESSDIR/$T"
            die_json "unauthorized"
            ;;
    esac
    NOW=$(date +%s)
    if [ "$EXP" -le "$NOW" ]; then
        rm -f "$SESSDIR/$T"
        die_json "unauthorized"
    fi
}

# 生成会话文件并回写 cookie（顺手清理已过期会话文件）
new_session() {
    NOW=$(date +%s)
    for _sf in "$SESSDIR"/[0-9a-f]*; do
        [ -f "$_sf" ] || continue
        _ex=$(cat "$_sf" 2>/dev/null | tr -d '\r\n ')
        case "$_ex" in
            ''|*[!0-9]*) rm -f "$_sf" ;;
            *) [ "$_ex" -le "$NOW" ] && rm -f "$_sf" ;;
        esac
    done
    T=$( (date +%s; cat /proc/sys/kernel/random/uuid 2>/dev/null || echo $$) | sha256sum | cut -c1-32)
    EXP=$(( NOW + SESS_TTL ))
    echo "$EXP" > "$SESSDIR/$T"
    printf 'Set-Cookie: v9200_auth=%s; Path=/; Max-Age=%s; HttpOnly; SameSite=Strict\r\n' "$T" "$SESS_TTL"
}

# ---------- 通用工具 ----------
# 读取 /proc 里的单值
procval() { cat "$1" 2>/dev/null; }

# 字节数 -> 人类可读
hsize() {
    awk -v b="$1" 'BEGIN{
        split("B KB MB GB TB", u, " ");
        i = 1;
        while (b >= 1024 && i < 5) { b /= 1024; i++ }
        printf (i == 1 ? "%.0f %s" : "%.1f %s"), b, u[i]
    }'
}

# 秒 -> "Nd Nh Nm"
hup() {
    awk -v s="$1" 'BEGIN{
        d = int(s / 86400); h = int(s % 86400 / 3600); m = int(s % 3600 / 60);
        out = "";
        if (d > 0) out = out d "d ";
        if (h > 0 || d > 0) out = out h "h ";
        out = out m "m";
        print out
    }'
}

# 进程是否在跑 (按命令行子串)
# 注意: 本函数的调用方是 CGI 脚本, 自身命令行不含被查进程名, 故排除 grep 即可
proc_alive() {
    ps w 2>/dev/null | grep -v "grep" | grep -q -- "$1"
}

# ---------- 网络取值校验 ----------
# DHCP 静态租约只允许 LAN 内、且避开 .1(网关)/.2(交换机 SVI) 的地址
valid_dhcp_ip() {
    case "$1" in
        "${LAN_NET3}".*) ;;
        *) return 1 ;;
    esac
    printf '%s' "$1" | awk -F. '
        NF != 4 { exit 1 }
        { for (i = 1; i <= 4; i++)
              if ($i !~ /^[0-9]+$/ || $i < 0 || $i > 255) exit 1 }
        { exit ($4 < 3 || $4 > 254) }'
}

valid_ipv4() {
    printf '%s' "$1" | awk -F. '
        NF != 4 { exit 1 }
        { for (i = 1; i <= 4; i++)
              if ($i !~ /^[0-9]+$/ || $i < 0 || $i > 255) exit 1 }
        { exit 0 }'
}

valid_mac() {
    printf '%s' "$1" | grep -Eq '^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$'
}

norm_mac() { printf '%s' "$1" | tr 'A-F' 'a-f'; }

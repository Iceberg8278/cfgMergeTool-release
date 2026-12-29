#!/bin/sh
# Linux 启动脚本，由根目录的 Run-Linux 调用。首次运行下载 linux-x86_64.lock 中固定版本的依赖，之后直接启动。
# 不带参数打开界面；带参数时是命令行模式，参数与 src/cfgmerge.py 相同。
set -eu
here=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
app=$(dirname "$here")
lock=$here/linux-x86_64.lock

window=
if [ "${1:-}" = --window ]; then window=1; shift; fi

finish() {
    code=$?
    [ -z "${tmp:-}" ] || rm -rf "$tmp"
    if [ -n "$window" ] && [ $code != 0 ]; then printf '\n按回车键关闭窗口'; read -r _ || true; fi
    exit $code
}
trap finish EXIT
trap 'exit 130' INT TERM HUP

fail() {
    echo "$1" >&2
    if command -v python3 >/dev/null 2>&1 && python3 -c 'import sys, tkinter, yaml; from google.protobuf.message_factory import GetMessageClass; assert sys.version_info >= (3, 9)' 2>/dev/null; then
        echo "改用本机已安装的 Python。" >&2
        py=python3; return
    fi
    exit 1
}

fetch() {   # 地址 文件
    if command -v curl >/dev/null 2>&1; then
        curl -fL --progress-bar --connect-timeout 10 --speed-limit 10000 --speed-time 20 -o "$2" "$1"
    elif command -v wget >/dev/null 2>&1; then
        wget -q --show-progress --timeout=20 --tries=1 -O "$2" "$1"
    else
        echo "需要 curl 或 wget 才能下载，请先安装其中一个。" >&2; return 1
    fi
}

install() {
    echo "首次运行或依赖有更新，正在下载依赖（约 35 MB，只需一次）……" >&2
    mkdir -p "$base"
    tmp=$(mktemp -d "$base/tmp.XXXXXX")
    while read -r name sum urls; do
        [ "$name" != id ] || continue
        echo "  $name" >&2
        got=
        for u in $urls; do
            if fetch "$u" "$tmp/$name" && echo "$sum  $tmp/$name" | sha256sum -c --status; then got=1; break; fi
            echo "  这个地址下载失败，换下一个" >&2
        done
        [ -n "$got" ] || return 1
    done < "$lock"
    echo "正在安装……" >&2
    tar -xzf "$tmp/python.tar.gz" -C "$tmp" && "$tmp/python/bin/python3" -I "$here/setup.py" "$tmp" || return 1
    chmod 755 "$tmp"
    mv -T "$tmp" "$dir" 2>/dev/null || [ -x "$dir/python/bin/python3" ] || return 1       # 同时启动两个时，先完成的为准
    rm -rf "$tmp"; tmp=
}

id=$(sed -n 's/^id //p' "$lock")
base=$app/.runtime
if [ ! -d "$base/$id" ] && ! { mkdir -p "$base" && [ -w "$base" ]; } 2>/dev/null; then
    base=${XDG_CACHE_HOME:-$HOME/.cache}/cfgMergeTool           # 软件目录不可写时放到用户缓存
fi
dir=$base/$id
py=$dir/python/bin/python3
if [ ! -x "$py" ] && [ -z "$window" ] && [ $# = 0 ] && ! [ -t 1 ] && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    for t in gnome-terminal x-terminal-emulator konsole xfce4-terminal xterm; do        # 双击启动又要下载时，打开终端窗口显示进度
        command -v $t >/dev/null 2>&1 || continue
        case $t in
            gnome-terminal) exec $t --title=cfgMergeTool -- sh "$here/start.sh" --window ;;
            xfce4-terminal) exec $t -x sh "$here/start.sh" --window ;;
            *) exec $t -e sh "$here/start.sh" --window ;;
        esac
    done
fi
if [ "$(uname -sm)" != "Linux x86_64" ]; then
    fail "自动安装依赖只支持 64 位 x86 Linux，当前是 $(uname -sm)。其他平台请先安装 Python 3.9+（含 tkinter）、protobuf 和 pyyaml。"
elif [ ! -x "$py" ]; then
    install || fail "依赖安装失败，请检查网络后重新启动。原因见上。"
fi
command -v git >/dev/null 2>&1 || echo "没有找到 git，请先安装，例如：sudo apt install git" >&2
if [ -n "$window" ]; then                                       # 下载用的终端窗口可以关掉，界面独立运行
    setsid "$py" -s -E "$app/cfgmerge.pyw" >/dev/null 2>&1 </dev/null &
    sleep 1
elif [ $# = 0 ]; then
    trap - EXIT INT TERM HUP; exec "$py" -s -E "$app/cfgmerge.pyw"
else
    trap - EXIT INT TERM HUP; exec "$py" -s -E "$app/src/cfgmerge_app.py" "$@"
fi

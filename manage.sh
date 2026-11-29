#!/bin/sh
# Host-side entry point. A shortcut symlink may be invoked from any directory.
set -eu

script_path=$0
while [ -L "$script_path" ]; do
    link_dir=$(CDPATH= cd -- "$(dirname -- "$script_path")" && pwd -P)
    link_target=$(readlink "$script_path")
    case "$link_target" in
        /*) script_path=$link_target ;;
        *) script_path=$link_dir/$link_target ;;
    esac
done
script_dir=$(CDPATH= cd -- "$(dirname -- "$script_path")" && pwd -P)
cd "$script_dir"

fail() { printf '%s\n' "$*" >&2; exit 1; }

install_shortcut() {
    shortcut_dir=${AUTOSIGN_SHORTCUT_DIR:-}
    if [ -z "$shortcut_dir" ]; then
        if [ "$(id -u)" -eq 0 ]; then shortcut_dir=/usr/local/bin
        else shortcut_dir=${HOME:?}/.local/bin; fi
    fi
    case "$shortcut_dir" in /*) ;; *) fail '快捷命令目录必须是绝对路径。' ;; esac
    mkdir -p -- "$shortcut_dir" || return 1
    chmod 755 "$script_dir/manage.sh" || return 1
    for shortcut_name in q qd; do
        shortcut_path=$shortcut_dir/$shortcut_name
        if [ -L "$shortcut_path" ] && [ "$(readlink "$shortcut_path")" = "$script_dir/manage.sh" ]; then
            :
        elif [ -e "$shortcut_path" ] || [ -L "$shortcut_path" ] || command -v "$shortcut_name" >/dev/null 2>&1; then
            continue
        else
            ln -s "$script_dir/manage.sh" "$shortcut_path" || return 1
        fi
        (umask 077; printf '%s\n' "$shortcut_path" > .shortcut-path) || return 1
        case :$PATH: in
            *:"$shortcut_dir":*) printf '%s\n' "快捷命令已就绪：下次登录服务器后输入 $shortcut_name，即可显示网页地址和管理菜单。" ;;
            *) printf '%s\n' "快捷命令已安装：$shortcut_path" "当前 PATH 未包含 $shortcut_dir；可直接运行上述完整路径。" ;;
        esac
        return 0
    done
    printf '%s\n' 'q 和 qd 已被其他命令使用，未覆盖。仍可在安装目录运行 sh manage.sh。' >&2
    return 1
}

case "${1:-menu}" in
    -h|--help)
        printf '%s\n' '用法：q [address | start | status | logs]' \
            '不带参数：显示网页地址和管理菜单。' \
            'address 查看地址；start 启动已部署的服务；status 查看状态；logs 查看最近日志。' \
            '安装快捷命令：在原安装目录执行 sh manage.sh --install-shortcut。'
        exit 0 ;;
esac
[ "$#" -le 1 ] || fail '参数过多，请运行 sh manage.sh --help。'
[ -f compose.yaml ] && [ -f .env ] || fail '未找到原 compose.yaml 或 .env，请确认项目安装目录。'
if [ "${1:-}" = --install-shortcut ]; then install_shortcut; exit $?; fi
case "${1:-menu}" in menu|address|start|status|logs) ;; *) fail '未知操作，请运行 sh manage.sh --help。' ;; esac
command -v docker >/dev/null 2>&1 || fail '未找到 Docker，请先启动服务器上的 Docker。'
compose() { docker compose -f compose.yaml "$@"; }

address() {
    if ! compose exec -T app python -c 'from deployment import access_url, config_from_stdin; env = config_from_stdin(); print("网页链接：" + access_url(env)); port = env.get("PORT", "8080"); print("SSH 私有访问：请先在自己电脑建立原 SSH 隧道，或运行 ssh -L " + port + ":127.0.0.1:" + port + " 用户@服务器IP，再打开上方地址。") if env.get("AUTOSIGN_ACCESS_MODE", "private") == "private" else None' < .env; then
        printf '%s\n' '未能读取地址。请先查看服务状态；服务已停止时选择「启动服务」。' >&2
        return 1
    fi
}
start() {
    compose start || return 1
    address || { printf '%s\n' '服务尚未就绪，请查看状态和日志；容器已被卸载时需在原目录运行 sh setup.sh。' >&2; return 1; }
}

case "${1:-menu}" in
    address) address; exit $? ;;
    start) start; exit $? ;;
    status) compose ps -a; exit $? ;;
    logs) compose logs --tail=50 app updater; exit $? ;;
esac

printf '%s\n' '签到助手 · 服务器管理' "安装目录：$script_dir"
address || true
printf '%s\n' '在电脑浏览器打开上方地址；日常签到和版本更新都在网页操作。'
[ -t 0 ] || exit 0
while :; do
    printf '\n%s\n' '1) 查看网页地址' '2) 启动服务' '3) 查看运行状态' '4) 查看最近日志' '0) 退出（后台签到继续运行）'
    printf '请选择 [0-4]：'
    IFS= read -r choice || exit 0
    case "$choice" in
        1) address || true ;;
        2) start || true ;;
        3) compose ps -a || true ;;
        4) compose logs --tail=50 app updater || true ;;
        0) exit 0 ;;
        *) printf '%s\n' '请输入 0、1、2、3 或 4。' ;;
    esac
done

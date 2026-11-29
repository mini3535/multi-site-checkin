#!/bin/sh
# Download deployment files only. Docker builds run in GitHub Actions.
set -eu

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

case "${1:-}" in
    -h|--help)
        printf '%s\n' '用法：sh install.sh [安装目录] [setup.sh 参数]' \
            '默认安装到当前目录下的 multi-site-checkin。需提前安装 Docker Engine、Compose 2.24.0+ 和 curl。' \
            '卸载已有部署：sh install.sh 原安装目录 --uninstall；追加 --purge 会删除数据、项目镜像和整个安装目录，需终端确认。'
        exit 0
        ;;
    -*) fail '安装目录不能以 - 开头；可使用 ./目录名。' ;;
esac

command -v curl >/dev/null 2>&1 || fail '未找到 curl，请先安装。'
command -v docker >/dev/null 2>&1 || fail '未找到 Docker，请先安装 Docker Engine 和 Docker Compose 插件。'

install_dir=${1:-./multi-site-checkin}
if [ "$#" -gt 0 ]; then shift; fi
uninstall=false
purge=false
for option in "$@"; do
    if [ "$option" = --uninstall ]; then uninstall=true; fi
done
if [ "$uninstall" = true ]; then
    for option in "$@"; do
        case "$option" in
            --uninstall) ;;
            --purge) purge=true ;;
            *) fail '卸载只能使用 --uninstall 和 --purge，不能混用部署参数。' ;;
        esac
    done
    [ -f "$install_dir/compose.yaml" ] || fail '原目录没有 compose.yaml，请确认实际安装目录；未创建新部署。'
fi
umask 077
mkdir -p -- "$install_dir"
cd -- "$install_dir"
install_dir=$(pwd -P)
staging_dir=$(mktemp -d .autosign-install.XXXXXX)
trap 'rm -rf -- "$staging_dir"' 0
trap 'exit 1' HUP INT TERM

download_root=https://raw.githubusercontent.com/mini3535/multi-site-checkin/main
deployment_files='compose.yaml Caddyfile seccomp_profile.json setup.sh manage.sh uninstall.sh .env.example README.md PLATFORMS.md docs/OPERATIONS.md browser-extension/README.md browser-extension/PRIVACY.md LICENSE THIRD_PARTY_NOTICES.md LICENSES/Apache-2.0.txt LICENSES/workbuddy-signin-MIT.txt'
if [ "$uninstall" = true ]; then
    # Keep the original deployment configuration so custom resources are removed.
    deployment_files=uninstall.sh
fi
printf '%s\n' "正在下载部署文件到 $install_dir"
for file in $deployment_files; do
    mkdir -p -- "$staging_dir/$(dirname -- "$file")"
    curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
        --connect-timeout 15 --max-time 120 --retry 2 \
        "$download_root/$file" -o "$staging_dir/$file" || fail "下载 $file 失败，部署文件尚未更新。请检查 GitHub 连通性。"
    [ -s "$staging_dir/$file" ] || fail "下载的 $file 为空，部署文件尚未更新。"
done
for file in $deployment_files; do
    [ ! -d "$file" ] || fail "$file 是目录，无法写入部署文件。"
    parent=$(dirname -- "$file")
    [ ! -e "$parent" ] || [ -d "$parent" ] || fail "$parent 不是目录，部署文件尚未更新。"
done
for file in $deployment_files; do
    mkdir -p -- "$(dirname -- "$file")"
    chmod 644 "$staging_dir/$file"
    if [ "$file" = manage.sh ]; then chmod 755 "$staging_dir/$file"; fi
    mv -f -- "$staging_dir/$file" "$file"
done

if [ "$uninstall" = true ]; then
    printf '%s\n' '已更新卸载器，将使用原部署配置清理。'
    if [ "$purge" = true ]; then
        sh ./uninstall.sh --purge
    else
        sh ./uninstall.sh
    fi
    exit 0
fi
printf '%s\n' "部署目录：$install_dir" '部署成功后，常规更新请登录网页，打开「系统更新」→「检查更新」→「立即更新」。' '旧版首次启用、完整终端更新和异常恢复请看「使用指引 → 更新与排障」。'
sh ./setup.sh "$@"

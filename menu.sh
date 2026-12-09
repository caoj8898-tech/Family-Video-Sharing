#!/bin/bash
# 视频分享 VPS 菜单 - 命令: fv
# 装好后在服务器上跑 fv 就进菜单
APP_DIR="${VS_DIR:-/opt/video-share}"
BINDIR="${VS_BINDIR:-/usr/local/bin}"
SERVICE="video-share"
REPO="caoj8898-tech/Family-Video-Sharing"
RAW_BASE="${VS_RAW:-https://raw.githubusercontent.com/$REPO/main}"
BACKUP_DIR="${VS_BACKUP_DIR:-/root}"
# 菜单文字: 黄字加粗 (v1.12)
Y=$'\033[1;33m'
N=$'\033[0m'
say() { printf '%s%s%s\n' "$Y" "$*" "$N"; }


need_root() {
    if [ "$(id -u)" != "0" ]; then say "请用 root 跑: sudo fv"; return 1; fi
    return 0
}

cfg_val() {
    python3 -c "import json;print(json.load(open('$APP_DIR/data/config.json')).get('$1',''))" 2>/dev/null
}

cur_ver() {
    if [ -f "$APP_DIR/VERSION" ]; then cat "$APP_DIR/VERSION"; else say "未知"; fi
}

health_ok() {
    local port uuid
    port="$(cfg_val port)"; [ -z "$port" ] && port=8090
    uuid="$(cfg_val path_uuid)"
    [ -z "$uuid" ] && return 1
    curl -fsS --max-time 3 "http://127.0.0.1:$port/$uuid/health" >/dev/null 2>&1
}

do_status() {
    local port uuid n free st
    port="$(cfg_val port)"; [ -z "$port" ] && port=8090
    uuid="$(cfg_val path_uuid)"
    n=$(ls "$APP_DIR/data/videos" 2>/dev/null | wc -l)
    free=$(df -h "$APP_DIR" 2>/dev/null | awk 'NR==2{print $4}')
    st=$(systemctl is-active "$SERVICE" 2>/dev/null || say "未知")
    say "版本: $(cur_ver)"
    say "服务: $st"
    say "端口: $port"
    say "视频: $n 个"
    say "磁盘剩余: ${free:-未知}"
    if health_ok; then say "网页: 正常 (http://127.0.0.1:$port/$uuid/health 通)"; else say "网页: 没响应 (服务可能没起来, 或还没做第一次设置)"; fi
}

do_login() {
    local port uuid ip domain
    port="$(cfg_val port)"; [ -z "$port" ] && port=8090
    uuid="$(cfg_val path_uuid)"
    ip=$(hostname -I 2>/dev/null | awk '{print $1}')
    domain="$(cfg_val domain)"
    if [ -z "$uuid" ]; then say "还没做第一次设置: 先打开 http://$ip:$port/ 设密码和 UUID"; return; fi
    say "登录地址 (只发给家里人):"
    say "  http://$ip:$port/$uuid/"
    [ -n "$domain" ] && say "  http://$domain:$port/$uuid/"
}

do_backup() {
    local f dir
    read -p "${Y}备份保存到哪个目录? [默认 $BACKUP_DIR]: ${N}" dir
    [ -z "$dir" ] && dir="$BACKUP_DIR"
    f="$dir/video-share-backup-$(date +%Y%m%d-%H%M).tar.gz"
    mkdir -p "$dir" || { say "建不了目录 $dir"; return; }
    tar czf "$f" -C "$APP_DIR" data && say "备份好了: $f" && ls -lh "$f"
}

do_upgrade() {
    need_root || return
    local tmp ver zip sha cur
    tmp=$(mktemp -d)
    say "正在检查最新版..."
    curl -fsSL "$RAW_BASE/latest.json" -o "$tmp/latest.json" || { say "下不到 latest.json: 仓库是公开的吗? 服务器联网吗? 地址: $RAW_BASE/latest.json"; rm -rf "$tmp"; return; }
    ver=$(python3 -c "import json;print(json.load(open('$tmp/latest.json')).get('version',''))")
    zip=$(python3 -c "import json;print(json.load(open('$tmp/latest.json')).get('zip',''))")
    sha=$(python3 -c "import json;print(json.load(open('$tmp/latest.json')).get('sha256',''))")
    cur=$(cur_ver)
    if [ -z "$ver" ] || [ -z "$zip" ]; then say "latest.json 里没有 version / zip, 升级不了"; rm -rf "$tmp"; return; fi
    if [ "$ver" = "$cur" ]; then say "已经是最新版 $cur"; rm -rf "$tmp"; return; fi
    say "当前 $cur, 最新 $ver, 开始升级..."
    curl -fsSL "$RAW_BASE/$zip" -o "$tmp/pkg.zip" || { say "下载失败: $RAW_BASE/$zip"; rm -rf "$tmp"; return; }
    if [ -n "$sha" ]; then
        echo "$sha  $tmp/pkg.zip" | sha256sum -c - >/dev/null 2>&1 || { say "zip 校验不对, 停在这里, 没动旧版"; rm -rf "$tmp"; return; }
    fi
    mkdir -p "$tmp/new" && unzip -qo "$tmp/pkg.zip" -d "$tmp/new" || { say "解压失败"; rm -rf "$tmp"; return; }
    # 包里是 video-share-<版本>/ 这一层
    local src
    src=$(find "$tmp/new" -maxdepth 2 -name app.py -print -quit | xargs dirname)
    [ -z "$src" ] && { say "包里没找到 app.py"; rm -rf "$tmp"; return; }
    mkdir -p "$tmp/backup"
    for f in app.py requirements.txt menu.sh uninstall.sh README.md VERSION; do [ -e "$APP_DIR/$f" ] && cp -r "$APP_DIR/$f" "$tmp/backup/"; done
    [ -d "$APP_DIR/static" ] && cp -r "$APP_DIR/static" "$tmp/backup/"
    cp "$src/app.py" "$src/requirements.txt" "$src/menu.sh" "$src/uninstall.sh" "$src/README.md" "$src/VERSION" "$APP_DIR/" 2>/dev/null
    rm -rf "$APP_DIR/static" && cp -r "$src/static" "$APP_DIR/"
    chmod +x "$APP_DIR/menu.sh" "$APP_DIR/uninstall.sh"
    cp "$APP_DIR/menu.sh" "$BINDIR/fv" && chmod +x "$BINDIR/fv"
    rm -f "$BINDIR/sp"  # 旧命令清理
    "$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt" 2>/dev/null || say "pip 装依赖失败, 先继续, 重启后看状态"
    systemctl restart "$SERVICE"
    sleep 2
    local ok=0
    for i in 1 2 3; do health_ok && { ok=1; break; }; sleep 2; done
    if [ "$ok" = "1" ]; then
        say "升级完成: $cur -> $ver, 网页正常"
    else
        say "升级后网页没响应, 回滚到旧版..."
        for f in app.py requirements.txt menu.sh uninstall.sh README.md VERSION; do [ -e "$tmp/backup/$f" ] && cp -r "$tmp/backup/$f" "$APP_DIR/"; done
        [ -d "$tmp/backup/static" ] && { rm -rf "$APP_DIR/static"; cp -r "$tmp/backup/static" "$APP_DIR/"; }
        cp "$APP_DIR/menu.sh" "$BINDIR/fv" 2>/dev/null
        systemctl restart "$SERVICE"
        say "已回滚到 $cur, 看日志: journalctl -u $SERVICE -f"
    fi
    rm -rf "$tmp"
}

do_uninstall() {
    need_root || return
    local c kv ks
    read -p "${Y}确定卸载视频分享吗? 程序会被删掉 [y/N]: ${N}" c
    [ "$c" != "y" ] && [ "$c" != "Y" ] && { say "已取消"; return; }
    say "服务器上的东西怎么办? (都默认保留)"
    say "  视频文件: 视频、封面"
    say "  用户设置: 密码、成员、网站名字、UUID、标签、端口"
    read -p "${Y}视频文件: 1) 保留  2) 删除 [1/2, 默认 1]: ${N}" kv
    read -p "${Y}用户设置: 1) 保留  2) 删除 [1/2, 默认 1]: ${N}" ks
    systemctl stop "$SERVICE" 2>/dev/null || true
    systemctl disable "$SERVICE" 2>/dev/null || true
    rm -f "/etc/systemd/system/$SERVICE.service"
    systemctl daemon-reload 2>/dev/null || true
    rm -rf "$APP_DIR/app.py" "$APP_DIR/static" "$APP_DIR/venv" "$APP_DIR/requirements.txt" "$APP_DIR/menu.sh" "$APP_DIR/install.sh" "$APP_DIR/uninstall.sh" "$APP_DIR/README.md" "$APP_DIR/VERSION"
    rm -f "$BINDIR/fv" "$BINDIR/sp"  # 旧命令一起清理
    [ "$kv" = "2" ] && { rm -rf "$APP_DIR/data/videos" "$APP_DIR/data/thumbs"; printf '[]' > "$APP_DIR/data/videos.json" 2>/dev/null || true; }
    [ "$ks" = "2" ] && rm -f "$APP_DIR/data/config.json"
    if [ "$kv" = "2" ] && [ "$ks" = "2" ]; then
        rm -rf "$APP_DIR/data"
        rmdir "$APP_DIR" 2>/dev/null || true
        say "已卸载, 视频和设置都删掉了."
    else
        say "已卸载."
        [ "$kv" != "2" ] && say "视频保留在 $APP_DIR/data/videos"
        [ "$ks" != "2" ] && say "用户设置保留在 $APP_DIR/data/config.json"
    fi
    say "记得在 port-guard 里把 8090 端口的放行删掉."
}

while true; do
    echo ""
    say "== 视频分享 $(cur_ver) =="
    say "1) 查看状态"
    say "2) 重启服务"
    say "3) 升级到最新版"
    say "4) 备份数据"
    say "5) 查看登录地址"
    say "6) 一键卸载"
    say "0) 退出"
    read -p "${Y}选一个 [0-6]: ${N}" n
    case "$n" in
        1) do_status ;;
        2) need_root && { systemctl restart "$SERVICE"; sleep 2; do_status; } ;;
        3) do_upgrade ;;
        4) do_backup ;;
        5) do_login ;;
        6) do_uninstall; exit 0 ;;
        0) exit 0 ;;
        *) say "没有这个选项" ;;
    esac
done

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
R=$'\033[1;31m'
N=$'\033[0m'
say() { printf '%s%s%s\n' "$Y" "$*" "$N"; }
sayr() { printf '%s%s%s\n' "$R" "$*" "$N"; }

# 隧道 (v1.13): family-video 的 cloudflared 接入, 做成独立服务, 不碰已有的 cloudflared 服务
TUNNEL_SERVICE="cloudflared-family-video"
TUNNEL_ENV="$APP_DIR/data/tunnel.env"
TUNNEL_UNIT="${VS_TUNNEL_UNIT:-/etc/systemd/system/$TUNNEL_SERVICE.service}"


need_root() {
    if [ "$(id -u)" != "0" ]; then say "请用 root 跑: sudo fv"; return 1; fi
    return 0
}

cfg_val() {
    python3 -c "import json;print(json.load(open('$APP_DIR/data/config.json')).get('$1',''))" 2>/dev/null
}

cfg_set() {
    # 改 config.json 里的一个值 (只改这个键, 别的原样不动)
    python3 -c "import json,sys; p='$APP_DIR/data/config.json'; c=json.load(open(p)); c[sys.argv[1]]=sys.argv[2]; json.dump(c, open(p,'w'), ensure_ascii=False, indent=2)" "$1" "$2" 2>/dev/null
}

gen_uuid() {
    # 随机生成一个标准 UUID
    if [ -r /proc/sys/kernel/random/uuid ]; then
        cat /proc/sys/kernel/random/uuid
    else
        python3 -c "import uuid; print(uuid.uuid4())" 2>/dev/null
    fi
}

valid_uuid() {
    [[ "$1" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]]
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
    sayr "磁盘剩余: ${free:-未知}"
    if health_ok; then say "网页: 正常"; else say "网页: 没响应 (服务可能没起来, 或还没做第一次设置)"; fi
}

# 登录地址子菜单 (v1.19): 1 只看地址 (不问改不改), 2 改 UUID, 0 回主菜单
do_login_show() {
    local port uuid ip domain thost
    port="$(cfg_val port)"; [ -z "$port" ] && port=8090
    uuid="$(cfg_val path_uuid)"
    ip=$(hostname -I 2>/dev/null | awk '{print $1}')
    domain="$(cfg_val domain)"
    thost="$(tunnel_env_val TUNNEL_HOST)"
    if [ -z "$uuid" ]; then say "还没做第一次设置: 先打开 http://$ip:$port/ 设密码和 UUID"; return; fi
    say "登录地址 (只发给家里人):"
    [ -n "$thost" ] && say "  https://$thost/$uuid/  (隧道, 推荐: 家人用这个, 能装 App、能收提醒)"
    say "  http://$ip:$port/$uuid/"
    [ -n "$domain" ] && say "  http://$domain:$port/$uuid/"
}

do_uuid_change() {
    need_root || return
    local old new input
    old="$(cfg_val path_uuid)"
    if [ -z "$old" ]; then say "还没做第一次设置: 先打开网页设密码和 UUID"; return; fi
    say "当前 UUID: $old"
    read -p "${Y}新 UUID (直接回车随机生成一个, 或粘贴一个标准 UUID): ${N}" input
    if [ -z "$input" ]; then
        new="$(gen_uuid)"
    else
        new="$(printf '%s' "$input" | tr -d '[:space:]' | tr 'A-F' 'a-f')"
    fi
    if ! valid_uuid "$new"; then say "UUID 格式不对, 没改 (要 8-4-4-4-12 位十六进制, 比如 550e8400-e29b-41d4-a716-446655440000)"; return; fi
    if [ "$new" = "$old" ]; then say "和原来的一样, 没改"; return; fi
    cfg_set path_uuid "$new" || { say "写 config.json 失败, 没改"; return; }
    say "UUID 已改! 新登录地址:"
    do_login_show
    say "旧地址已失效, 密码不变。把新地址只发给家里人。"
}

login_menu() {
    while true; do
        echo ""
        say "== 登录地址 =="
        say "1) 查看登录地址"
        say "2) 改登录地址 UUID"
        say "0) 返回主菜单"
        read -p "${Y}选一个 [0-2]: ${N}" t
        case "$t" in
            1) do_login_show; read -p "${Y}按回车回登录地址菜单${N}" ;;
            2) do_uuid_change; read -p "${Y}按回车回登录地址菜单${N}" ;;
            0) return ;;
            *) say "没有这个选项" ;;
        esac
    done
}

do_backup() {
    local f dir
    read -p "${Y}备份保存到哪个目录? [默认 $BACKUP_DIR]: ${N}" dir
    [ -z "$dir" ] && dir="$BACKUP_DIR"
    f="$dir/video-share-backup-$(date +%Y%m%d-%H%M).tar.gz"
    mkdir -p "$dir" || { say "建不了目录 $dir"; return; }
    tar czf "$f" -C "$APP_DIR" data && say "备份好了: $f" && ls -lh "$f"
}

# 日志备份 (v1.40): 只备小文件 (配置、视频清单、观看日志、隧道 Token), 不备视频/缩略图/临时上传片.
# 备到 data/log-backups/, 文件名带北京时间. 定时备 (sched-) 留最近 2 个, 升级前备 (upgrade-) 留最近 1 个, 总共不超过 3 个, 旧的自动删.
LOG_BACKUP_DIR="$APP_DIR/data/log-backups"
LAST_LOG_BACKUP=""
backup_logs() {
    local tag="$1"   # sched (定时) 或 upgrade (升级前)
    local dir="$LOG_BACKUP_DIR"
    mkdir -p "$dir" || return 1
    local ts out files f n base
    ts=$(TZ=Asia/Shanghai date +%Y%m%d-%H%M%S)
    out="$dir/$tag-$ts.tar.gz"
    # 同一秒备两次会同名: 已存在就加 -1 / -2, 不互相覆盖
    n=0; base="$out"
    while [ -e "$out" ]; do n=$((n+1)); out="${base%.tar.gz}-$n.tar.gz"; done
    files=""
    for f in config.json videos.json watchlog.json tunnel.env; do
        [ -f "$APP_DIR/data/$f" ] && files="$files data/$f"
    done
    if [ -z "$files" ]; then say "日志备份: 没有可备的小文件"; return 1; fi
    # shellcheck disable=SC2086
    tar czf "$out" -C "$APP_DIR" $files 2>/dev/null || { say "日志备份失败"; return 1; }
    LAST_LOG_BACKUP="$out"
    say "日志备份好了: $out ($(du -h "$out" | cut -f1))"
    prune_log_backups
    return 0
}
prune_log_backups() {
    local dir="$LOG_BACKUP_DIR"
    [ -d "$dir" ] || return 0
    local f
    # 定时备份留最近 2 个, 升级前备份留最近 1 个, 总共不超过 3 个
    ls -t "$dir"/sched-*.tar.gz 2>/dev/null | tail -n +3 | while read -r f; do rm -f "$f"; done
    ls -t "$dir"/upgrade-*.tar.gz 2>/dev/null | tail -n +2 | while read -r f; do rm -f "$f"; done
}
# 定时日志备份的 cron (v1.40): 每天北京时间 02:00 / 10:00 / 17:00 / 22:00, 对应 UTC 18:00 / 02:00 / 09:00 / 14:00 (服务器是 UTC).
install_log_backup_cron() {
    need_root || return 1
    local line="0 2,9,14,18 * * * $BINDIR/fv backup-logs >/dev/null 2>&1"
    (crontab -l 2>/dev/null | grep -v 'fv backup-logs'; echo "$line") | crontab - 2>/dev/null \
        && say "定时日志备份已设好: 每天北京时间 02:00 / 10:00 / 17:00 / 22:00" \
        || say "注意: 定时日志备份的 cron 没装上, 手动装: crontab -e, 加一行: $line"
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
    # 升级前备一次日志 (v1.40): 只备小文件 (配置、视频清单、观看日志、隧道 Token), 不备视频 (视频 2.1G, 升级不动它, 备它又大又慢).
    # 四个小文件加起来 < 10MB 才备; 太大就不备, 改用最近一次定时备份当恢复源.
    local data_bak=""
    local small_size
    small_size=$(du -sb "$APP_DIR/data/config.json" "$APP_DIR/data/videos.json" "$APP_DIR/data/watchlog.json" "$APP_DIR/data/tunnel.env" 2>/dev/null | awk '{s+=$1} END {print s+0}')
    if [ "$small_size" -lt 10485760 ]; then
        LAST_LOG_BACKUP=""
        backup_logs upgrade
        data_bak="$LAST_LOG_BACKUP"
    else
        say "注意: 日志文件太大 (${small_size} 字节), 升级前不备份"
    fi
    if [ -z "$data_bak" ]; then
        data_bak=$(ls -t "$LOG_BACKUP_DIR"/*.tar.gz 2>/dev/null | head -n 1)
        [ -n "$data_bak" ] && say "用最近一次日志备份当恢复源: $data_bak" || say "注意: 没有可用的日志备份, 升级继续 (data/ 不会被动)"
    fi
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
    # 升级后验 data/ 完整性: 配置、视频清单、观看日志都在且是合法 JSON, 否则从升级前备份原样恢复.
    # 这样升级永远不丢数据, 观看日志升级前后不断档.
    local data_ok=1
    for f in config.json videos.json watchlog.json; do
        if [ ! -f "$APP_DIR/data/$f" ]; then data_ok=0; say "注意：升级后 data/$f 不见了, 从备份恢复..."; fi
    done
    if [ "$data_ok" = "1" ]; then
        for f in config.json videos.json watchlog.json; do
            python3 -c "import json;json.load(open('$APP_DIR/data/$f'))" 2>/dev/null || { data_ok=0; say "注意：升级后 data/$f 损坏了, 从备份恢复..."; }
        done
    fi
    if [ "$data_ok" = "0" ]; then
        if [ -n "$data_bak" ] && [ -f "$data_bak" ]; then
            tar xzf "$data_bak" -C "$APP_DIR" 2>/dev/null && say "数据已从日志备份恢复 (配置、视频清单、观看日志都在)" || say "注意：数据恢复失败, 备份在 $data_bak, 手动解开恢复"
        else
            say "注意：升级后 data/ 有问题, 但没有可用的日志备份, 请手动检查"
        fi
    fi
    if [ "$ok" = "1" ]; then
        say "升级完成: $cur -> $ver, 网页正常, 数据已保留 (配置、视频清单、观看日志都在)"
        install_log_backup_cron
    else
        say "升级后网页没响应, 回滚到旧版..."
        for f in app.py requirements.txt menu.sh uninstall.sh README.md VERSION; do [ -e "$tmp/backup/$f" ] && cp -r "$tmp/backup/$f" "$APP_DIR/"; done
        [ -d "$tmp/backup/static" ] && { rm -rf "$APP_DIR/static"; cp -r "$tmp/backup/static" "$APP_DIR/"; }
        if [ -n "$data_bak" ] && [ -f "$data_bak" ]; then tar xzf "$data_bak" -C "$APP_DIR" 2>/dev/null && say "回滚时数据也已恢复 (配置、视频清单、观看日志都在)"; fi
        cp "$APP_DIR/menu.sh" "$BINDIR/fv" 2>/dev/null
        systemctl restart "$SERVICE"
        say "已回滚到 $cur, 看日志: journalctl -u $SERVICE -f"
    fi
    rm -rf "$tmp"
}

# 一键加速/修复视频: 给已有 MP4 补 faststart (moov 移文件头), 不用重新传;
# 下载的那种分片式 MP4 (顶层有 moof 片段盒子, 播放器时长显示错) 也一并拼成普通 MP4.
# 检测用 MP4 box 解析 (扫顶层 box), 不用字符串搜索,
# 避免 moov 字样出现在视频数据里造成误判 (之前传的视频被误判成已加速)
do_faststart_all() {
    local dir="$APP_DIR/data/videos" n=0 fixed=0 already=0 fail=0 f
    [ -d "$dir" ] || { say "视频目录不存在"; return; }
    for f in "$dir"/*.mp4; do
        [ -e "$f" ] || continue
        n=$((n+1))
        if python3 - "$f" <<'PYEOF' 2>/dev/null
import struct, sys
path = sys.argv[1]
# 退出码 0 = 已经正常 (moov 在 mdat 前面且不是分片式), 1 = 需要修复
try:
    moov_first = False
    seen_mdat = False
    with open(path, "rb") as fp:
        for _ in range(100000):
            hdr = fp.read(8)
            if len(hdr) < 8:
                break
            size = struct.unpack(">I", hdr[0:4])[0]
            typ = hdr[4:8]
            if typ == b"moof":
                sys.exit(1)
            if typ == b"moov" and not seen_mdat:
                moov_first = True
            if typ == b"mdat":
                seen_mdat = True
            if size == 1:
                ext = fp.read(8)
                if len(ext) < 8:
                    sys.exit(1)
                size = struct.unpack(">Q", ext)[0]
                hlen = 16
            elif size == 0:
                break
            else:
                hlen = 8
            if size < hlen:
                sys.exit(1)
            fp.seek(size - hlen, 1)
    sys.exit(0 if moov_first else 1)
except SystemExit:
    raise
except Exception:
    sys.exit(1)
PYEOF
        then
            already=$((already+1))
        else
            if ffmpeg -y -v error -i "$f" -map 0:v? -map 0:a? -c copy -movflags +faststart "$f.faststart.mp4" 2>/dev/null && [ -s "$f.faststart.mp4" ]; then
                mv -f "$f.faststart.mp4" "$f"
                fixed=$((fixed+1))
            else
                rm -f "$f.faststart.mp4"
                fail=$((fail+1))
                say "修复失败: $(basename "$f")"
            fi
        fi
    done
    say "共 $n 个 MP4: 已正常 $already 个, 本次修复 $fixed 个, 失败 $fail 个"
}

do_uninstall() {
    need_root || return
    local c kv ks
    read -p "${Y}确定卸载视频分享吗? 程序会被删掉 [y/N]: ${N}" c
    [ "$c" != "y" ] && [ "$c" != "Y" ] && { say "已取消"; return; }
    say "服务器上的东西怎么办? (都默认保留)"
    say "  视频文件: 视频、封面"
    say "  用户设置: 密码、成员、网站名字、UUID、标签、端口、隧道 Token"
    read -p "${Y}视频文件: 1) 保留  2) 删除 [1/2, 默认 1]: ${N}" kv
    read -p "${Y}用户设置: 1) 保留  2) 删除 [1/2, 默认 1]: ${N}" ks
    systemctl stop "$SERVICE" 2>/dev/null || true
    systemctl disable "$SERVICE" 2>/dev/null || true
    rm -f "/etc/systemd/system/$SERVICE.service"
    # 隧道服务也一起停掉删掉 (Token 在 data/tunnel.env 里, 按用户设置保留/删除走)
    systemctl stop "$TUNNEL_SERVICE" 2>/dev/null || true
    systemctl disable "$TUNNEL_SERVICE" 2>/dev/null || true
    rm -f "$TUNNEL_UNIT"
    systemctl daemon-reload 2>/dev/null || true
    rm -rf "$APP_DIR/app.py" "$APP_DIR/static" "$APP_DIR/venv" "$APP_DIR/requirements.txt" "$APP_DIR/menu.sh" "$APP_DIR/install.sh" "$APP_DIR/uninstall.sh" "$APP_DIR/README.md" "$APP_DIR/VERSION"
    rm -f "$BINDIR/fv" "$BINDIR/sp"  # 旧命令一起清理
    [ "$kv" = "2" ] && { rm -rf "$APP_DIR/data/videos" "$APP_DIR/data/thumbs"; printf '[]' > "$APP_DIR/data/videos.json" 2>/dev/null || true; }
    [ "$ks" = "2" ] && rm -f "$APP_DIR/data/config.json" "$APP_DIR/data/tunnel.env"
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

# ---------- 隧道管理 (v1.13) ----------
tunnel_env_val() {
    # 从 tunnel.env 里读一个键
    [ -f "$TUNNEL_ENV" ] || return 1
    grep "^$1=" "$TUNNEL_ENV" 2>/dev/null | cut -d= -f2-
}

tunnel_status() {
    local host uuid code st
    say "--- 隧道状态 ---"
    if command -v cloudflared >/dev/null 2>&1; then
        say "cloudflared: 已安装 ($(command -v cloudflared))"
    else
        say "cloudflared: 没装 (先装 cloudflared 才能用隧道)"
        return
    fi
    st=$(systemctl is-active "$TUNNEL_SERVICE" 2>/dev/null || echo "未安装")
    say "隧道服务 ($TUNNEL_SERVICE): $st"
    if pgrep -f "cloudflared tunnel run" >/dev/null 2>&1; then
        say "cloudflared 进程: 在跑"
        [ "$st" != "active" ] && say "  注意: 有个手动前台跑的进程, 不是服务; 关掉那个终端它就没了, 建议选 5 做成服务"
    else
        say "cloudflared 进程: 没在跑"
    fi
    host="$(tunnel_env_val TUNNEL_HOST)"
    uuid="$(cfg_val path_uuid)"
    if [ -n "$host" ] && [ -n "$uuid" ]; then
        code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 "https://$host/$uuid/" 2>/dev/null || echo "000")
        if [ "$code" = "200" ] || [ "$code" = "302" ]; then
            say "隧道地址: 通 (https://$host/$uuid/ 返回 $code)"
        else
            say "隧道地址: 不通 (https://$host/$uuid/ 返回 $code, 1033/530 就是隧道进程没连上)"
        fi
    elif [ -z "$host" ]; then
        say "隧道地址: 还没设置 Token, 先选 5 填 Token"
    fi
    if health_ok; then say "本地程序: 正常"; else say "本地程序: 没响应 (先检查视频分享本身)"; fi
}

tunnel_start() {
    need_root || return
    if [ ! -f "$TUNNEL_UNIT" ]; then say "隧道服务还没装, 先选 5 填 Token 做成服务"; return; fi
    systemctl start "$TUNNEL_SERVICE" 2>/dev/null
    sleep 2
    say "隧道服务: $(systemctl is-active "$TUNNEL_SERVICE" 2>/dev/null)"
}

tunnel_stop() {
    need_root || return
    systemctl stop "$TUNNEL_SERVICE" 2>/dev/null || true
    # 顺手停掉手动前台跑的 cloudflared (如果有)
    pkill -f "cloudflared tunnel run" 2>/dev/null || true
    sleep 1
    say "隧道已停 (服务 + 手动进程都停了)"
}

tunnel_restart() {
    need_root || return
    if [ ! -f "$TUNNEL_UNIT" ]; then say "隧道服务还没装, 先选 5 填 Token 做成服务"; return; fi
    systemctl restart "$TUNNEL_SERVICE" 2>/dev/null
    sleep 2
    say "隧道服务: $(systemctl is-active "$TUNNEL_SERVICE" 2>/dev/null)"
}

tunnel_setup() {
    need_root || return
    local cf host token h
    cf=$(command -v cloudflared 2>/dev/null)
    if [ -z "$cf" ]; then
        say "没找到 cloudflared, 先装它:"
        say "  官方下载: https://github.com/cloudflare/cloudflared/releases"
        say "  或: sudo apt install cloudflared (要先加 Cloudflare 的源)"
        return
    fi
    say "cloudflared: $cf"
    host="$(tunnel_env_val TUNNEL_HOST)"
    [ -z "$host" ] && host="family-video.corg.cc.cd"
    read -p "${Y}隧道域名 [默认 $host]: ${N}" h
    [ -n "$h" ] && host="$h"
    say "去 Cloudflare 后台 > Zero Trust > Networks > Tunnels > 你的隧道 > Configure, 复制 Token (只显示一次, 别发给别人)"
    read -s -p "${Y}粘贴 Token (输入时不显示, 粘贴后回车): ${N}" token
    echo ""
    token="$(printf '%s' "$token" | tr -d '[:space:]')"
    if [ -z "$token" ]; then say "Token 是空的, 没改"; return; fi
    # Token 只存 600 文件, 只有 root 能看; 备份 data 时会一起带走, 重装不用重新填
    mkdir -p "$(dirname "$TUNNEL_ENV")"
    printf 'TUNNEL_TOKEN=%s\nTUNNEL_HOST=%s\n' "$token" "$host" > "$TUNNEL_ENV"
    chmod 600 "$TUNNEL_ENV"
    cat > "$TUNNEL_UNIT" <<EOF
[Unit]
Description=Cloudflare Tunnel family-video
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=$TUNNEL_ENV
ExecStart=$cf tunnel run --token \${TUNNEL_TOKEN}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable "$TUNNEL_SERVICE" 2>/dev/null || true
    systemctl restart "$TUNNEL_SERVICE" 2>/dev/null
    sleep 3
    say "隧道服务: $(systemctl is-active "$TUNNEL_SERVICE" 2>/dev/null)"
    tunnel_status
}

tunnel_logs() {
    if [ ! -f "$TUNNEL_UNIT" ]; then say "隧道服务还没装"; return; fi
    journalctl -u "$TUNNEL_SERVICE" -n 50 --no-pager 2>/dev/null || say "看不到日志 (journalctl 不可用)"
}

tunnel_remove() {
    need_root || return
    local c
    read -p "${Y}确定删掉隧道服务吗? Token 还留在 $TUNNEL_ENV, 重装时不用重新填 [y/N]: ${N}" c
    [ "$c" != "y" ] && [ "$c" != "Y" ] && { say "已取消"; return; }
    systemctl stop "$TUNNEL_SERVICE" 2>/dev/null || true
    systemctl disable "$TUNNEL_SERVICE" 2>/dev/null || true
    rm -f "$TUNNEL_UNIT"
    systemctl daemon-reload 2>/dev/null || true
    say "隧道服务已删掉. Token 还在, 想再用就选 5 重新做成服务."
}

tunnel_menu() {
    while true; do
        echo ""
        say "== 隧道管理 =="
        say "1) 查看隧道状态"
        say "2) 启动隧道"
        say "3) 停止隧道"
        say "4) 重启隧道"
        say "5) 填 Token / 做成开机自启"
        say "6) 查看隧道日志"
        say "7) 删除隧道服务"
        say "0) 返回主菜单"
        read -p "${Y}选一个 [0-7]: ${N}" t
        case "$t" in
            1) tunnel_status ;;
            2) tunnel_start ;;
            3) tunnel_stop ;;
            4) tunnel_restart ;;
            5) tunnel_setup ;;
            6) tunnel_logs ;;
            7) tunnel_remove ;;
            0) return ;;
            *) say "没有这个选项" ;;
        esac
    done
}

# 非交互命令 (供 cron / 脚本调用): fv backup-logs (定时备日志), fv install-log-backup-cron (装定时备份)
case "$1" in
    backup-logs) backup_logs sched; exit $? ;;
    install-log-backup-cron) install_log_backup_cron; exit $? ;;
esac

while true; do
    echo ""
    say "== 视频分享 $(cur_ver) =="
    say "1) 查看状态"
    say "2) 重启服务"
    say "3) 一键加速/修复视频"
    say "4) 查看/改变登陆地址"
    say "5) 隧道管理"
    say "6) 备份数据"
    say "7) 升级到最新版"
    say "8) 一键卸载"
    say "0) 退出"
    read -p "${Y}选一个 [0-8]: ${N}" n
    case "$n" in
        1) do_status ;;
        2) need_root && { systemctl restart "$SERVICE"; sleep 2; do_status; } ;;
        3) do_faststart_all ;;
        4) login_menu ;;
        5) tunnel_menu ;;
        6) do_backup ;;
        7) do_upgrade ;;
        8) do_uninstall; exit 0 ;;
        0) exit 0 ;;
        *) say "没有这个选项" ;;
    esac
done

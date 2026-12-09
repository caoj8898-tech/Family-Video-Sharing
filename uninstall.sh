#!/bin/bash
# 视频分享一键卸载 - 在 DD 上跑
# 停服务、删程序, 卸载时会问视频资料保留还是删除
set -e
# 菜单文字: 黄字加粗 (v1.12)
Y=$'\033[1;33m'
N=$'\033[0m'
say() { printf '%s%s%s\n' "$Y" "$*" "$N"; }

if [ "$(id -u)" != "0" ]; then say "请用 root 跑: sudo bash uninstall.sh"; exit 1; fi
read -p "${Y}确定卸载视频分享吗? 程序会被删掉 [y/N]: ${N}" c
[ "$c" != "y" ] && [ "$c" != "Y" ] && say "已取消" && exit 0
say "服务器上的东西怎么办? (都默认保留)"
say "  视频文件: 视频、封面"
say "  用户设置: 密码、成员、网站名字、UUID、标签、端口、隧道 Token"
read -p "${Y}视频文件: 1) 保留  2) 删除 [1/2, 默认 1]: ${N}" kv
read -p "${Y}用户设置: 1) 保留  2) 删除 [1/2, 默认 1]: ${N}" ks
systemctl stop video-share 2>/dev/null || true
systemctl disable video-share 2>/dev/null || true
rm -f /etc/systemd/system/video-share.service
# 隧道服务也一起停掉删掉 (Token 在 data/tunnel.env 里, 按用户设置保留/删除走)
systemctl stop cloudflared-family-video 2>/dev/null || true
systemctl disable cloudflared-family-video 2>/dev/null || true
rm -f /etc/systemd/system/cloudflared-family-video.service
systemctl daemon-reload
rm -rf /opt/video-share/app.py /opt/video-share/static /opt/video-share/venv /opt/video-share/requirements.txt /opt/video-share/menu.sh /opt/video-share/install.sh /opt/video-share/uninstall.sh /opt/video-share/README.md /opt/video-share/VERSION
rm -f /usr/local/bin/fv /usr/local/bin/sp
[ "$kv" = "2" ] && { rm -rf /opt/video-share/data/videos /opt/video-share/data/thumbs; printf '[]' > /opt/video-share/data/videos.json 2>/dev/null || true; }
[ "$ks" = "2" ] && rm -f /opt/video-share/data/config.json /opt/video-share/data/tunnel.env
if [ "$kv" = "2" ] && [ "$ks" = "2" ]; then
    rm -rf /opt/video-share/data
    rmdir /opt/video-share 2>/dev/null || true
    say "已卸载, 视频和设置都删掉了."
else
    say "已卸载."
    [ "$kv" != "2" ] && say "视频保留在 /opt/video-share/data/videos"
    [ "$ks" != "2" ] && say "用户设置保留在 /opt/video-share/data/config.json"
fi
say "记得在 port-guard 里把 8090 端口的放行删掉."

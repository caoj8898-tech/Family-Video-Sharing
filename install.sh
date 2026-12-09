#!/bin/bash
# 视频分享 v1.11 安装脚本 - 在 DD 上跑
# 用法: 解压后 cd family-video-sharing-v1.11 && bash install.sh
# 仓库: https://github.com/caoj8898-tech/Family-Video-Sharing
set -e
cd "$(dirname "$0")"
APP_DIR=/opt/video-share
PORT=8090
echo "== 视频分享 v1.11 安装 =="
if [ "$(id -u)" != "0" ]; then echo "请用 root 跑: sudo bash install.sh"; exit 1; fi
apt-get update -qq 2>/dev/null || true
apt-get install -y -qq python3 python3-venv python3-pip ffmpeg unzip curl 2>/dev/null || yum install -y python3 ffmpeg unzip curl 2>/dev/null || true
mkdir -p "$APP_DIR"
cp -r app.py requirements.txt static menu.sh uninstall.sh README.md "$APP_DIR/"
echo "v1.11" > "$APP_DIR/VERSION"
chmod +x "$APP_DIR/menu.sh" "$APP_DIR/uninstall.sh"
cp "$APP_DIR/menu.sh" /usr/local/bin/fv && chmod +x /usr/local/bin/fv
rm -f /usr/local/bin/sp  # 旧命令清理
mkdir -p "$APP_DIR/data/videos" "$APP_DIR/data/thumbs"
# 已有数据不覆盖: 只在没有配置时才全新安装
if [ ! -f "$APP_DIR/data/config.json" ]; then echo "首次安装,稍后打开网页设密码"; fi
python3 -m venv "$APP_DIR/venv" 2>/dev/null || python3 -m venv --without-pip "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
cat > /etc/systemd/system/video-share.service <<EOF
[Unit]
Description=视频分享 v1.11
After=network.target
[Service]
Type=simple
WorkingDirectory=$APP_DIR
Environment=VIDEO_SHARE_HOME=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python app.py
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable video-share
systemctl restart video-share
sleep 2
echo ""
echo "安装完成."
echo "1) 防火墙放行: 跑 portguard, 菜单 4 手动放行, 填 $PORT 保存"
echo "   (没放行的话外面打不开, 本机 curl 能通也不代表外面能通)"
echo "2) 浏览器打开: http://$(hostname -I | awk '{print $1}'):$PORT/"
echo "3) 第一次打开会让你设: 网站名字 / 家人密码 / 管理密码 / 登录地址 UUID (点随机生成)"
echo "4) 以后改域名、改密码、换服务器, 都在网页右上角 管理 -> 迁移备份 里做"
echo "5) 新视频提醒要 HTTPS: 去 Cloudflare 后台, 在跑 vps-panel 的那个隧道上加一个"
echo "   公开主机名 (比如 family-video.corg.cc.cd, 服务填 http://localhost:8090), 再用"
echo "   https://family-video.corg.cc.cd/UUID/ 打开; 纯 http://IP:8090 上角标和推送跑不起来"
echo "菜单: fv  (状态/重启/升级/备份/登录地址/一键卸载)"
echo "状态: systemctl status video-share"
echo "日志: journalctl -u video-share -f"

#!/bin/bash
# 视频分享一键卸载 - 在 DD 上跑
# 停服务、删程序, 卸载时会问视频资料保留还是删除
set -e
if [ "$(id -u)" != "0" ]; then echo "请用 root 跑: sudo bash uninstall.sh"; exit 1; fi
read -p "确定卸载视频分享吗? 程序会被删掉 [y/N]: " c
[ "$c" != "y" ] && [ "$c" != "Y" ] && echo "已取消" && exit 0
echo "服务器上的视频资料怎么办?"
echo "  1) 保留视频和设置 (默认, 只删程序)"
echo "  2) 全部删除 (视频、封面、设置都删掉)"
read -p "请选择 [1/2, 默认 1]: " k
systemctl stop video-share 2>/dev/null || true
systemctl disable video-share 2>/dev/null || true
rm -f /etc/systemd/system/video-share.service
systemctl daemon-reload
rm -rf /opt/video-share/app.py /opt/video-share/static /opt/video-share/venv /opt/video-share/requirements.txt /opt/video-share/menu.sh /opt/video-share/install.sh /opt/video-share/uninstall.sh /opt/video-share/README.md /opt/video-share/VERSION
rm -f /usr/local/bin/fv /usr/local/bin/sp
if [ "$k" = "2" ]; then
    rm -rf /opt/video-share/data
    rmdir /opt/video-share 2>/dev/null || true
    echo "已卸载, 视频资料也删掉了."
else
    echo "已卸载. 视频还在 /opt/video-share/data/videos, 不要了就 rm -rf /opt/video-share"
fi
echo "记得在 port-guard 里把 8090 端口的放行删掉."

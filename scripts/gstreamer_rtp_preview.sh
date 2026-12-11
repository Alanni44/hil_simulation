#!/usr/bin/env bash
# 接收项目 RTP/H.264 并以 GStreamer 显示；不输出 SEI 或验证同步。
set -euo pipefail
if [ "$#" -ne 2 ]; then
    echo '用法：bash scripts/gstreamer_rtp_preview.sh 本机IPv4 端口' >&2
    exit 2
fi
bind_address="$1"
bind_port="$2"
if ! command -v gst-launch-1.0 >/dev/null; then
    echo '未找到 gst-launch-1.0；请先确认已安装所需的 GStreamer 组件。' >&2
    exit 1
fi
echo 'GStreamer 视频预览：不解析 SEI，不验证模型同步或算法消费；Ctrl+C 停止。' >&2
exec gst-launch-1.0 -e udpsrc address="$bind_address" port="$bind_port" buffer-size=4194304 \
    'caps=application/x-rtp,media=video,encoding-name=H264,payload=96,clock-rate=90000' \
    ! rtpjitterbuffer latency=50 ! rtph264depay ! 'video/x-h264,stream-format=byte-stream,alignment=au' \
    ! avdec_h264 ! videoconvert ! autovideosink sync=false

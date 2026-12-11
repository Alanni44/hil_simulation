"""双机图像注入 + NanoDet 实时目标检测可视化适配器。

供 `video_injection.target_algorithm_cli --processor demo_nanodet_visualizer:detect_and_display`
调用：在模型机侧对收到的真实解码帧执行 NanoDet 推理，叠加目标框与 SEI 元数据后，
通过 ffplay 实时输出到桌面预览窗口。不修改任何核心视频注入模块。
"""

import atexit
import os
import subprocess
import time

import cv2
import numpy as np

import hil_nanodet

_player = None
_player_closed = False
_frame_count = 0
_start_ts = None

# 按常见目标类别区分画框颜色（BGR）
_CLASS_COLORS = {
    "person": (0, 140, 255),
    "car": (0, 230, 80),
    "truck": (0, 200, 255),
    "bus": (255, 180, 0),
    "motorcycle": (255, 80, 180),
    "bicycle": (255, 120, 80),
}
_DEFAULT_COLOR = (220, 220, 0)


def _close_player():
    global _player, _player_closed
    _player_closed = True
    if _player is not None:
        try:
            if _player.stdin is not None:
                _player.stdin.close()
        except OSError:
            pass
        try:
            _player.wait(timeout=3)
        except subprocess.TimeoutExpired:
            _player.terminate()
        _player = None


atexit.register(_close_player)


def _ensure_player(width, height, title="HIL Dual-Host Aerial Injection + NanoDet Detection", fps=30):
    global _player, _player_closed
    if _player_closed or _player is not None:
        return _player
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    cmd = [
        "ffplay",
        "-loglevel", "error",
        "-f", "rawvideo",
        "-pixel_format", "bgr24",
        "-video_size", f"{width}x{height}",
        "-framerate", str(fps),
        "-window_title", title,
        "-fflags", "nobuffer",
        "-flags", "low_delay",
        "-an", "-sn", "-autoexit",
        "-i", "-",
    ]
    _player = subprocess.Popen(cmd, stdin=subprocess.PIPE, env=env)
    return _player


def _draw_overlay(bgr, header, result, fps):
    h, w = bgr.shape[:2]
    detections = result.get("detections") or []
    for det in detections:
        x1, y1, x2, y2 = [int(round(v)) for v in det["bbox_xyxy"]]
        x1 = max(0, min(w - 1, x1))
        y1 = max(0, min(h - 1, y1))
        x2 = max(0, min(w - 1, x2))
        y2 = max(0, min(h - 1, y2))
        cls_name = str(det.get("class", "obj"))
        conf = float(det.get("confidence", 0.0))
        color = _CLASS_COLORS.get(cls_name, _DEFAULT_COLOR)
        cv2.rectangle(bgr, (x1, y1), (x2, y2), color, 2)
        label = f"{cls_name} {conf:.2f}"
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.55, 2)
        ty = max(th + 6, y1)
        cv2.rectangle(bgr, (x1, ty - th - 6), (x1 + tw + 6, ty), color, -1)
        cv2.putText(bgr, label, (x1 + 3, ty - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (15, 15, 15), 2, cv2.LINE_AA)

    meta = header.get("metadata") or {}
    frame_idx = meta.get("frame_index", "-")
    model_step = meta.get("model_step", "-")
    sei_ok = "OK" if header.get("sei_json_sha256") else "MISSING"
    infer_ms = result.get("model_inference_ns", 0) / 1e6

    # 左上角半透明状态栏
    bar_w, bar_h = 540, 74
    overlay = bgr.copy()
    cv2.rectangle(overlay, (10, 10), (10 + bar_w, 10 + bar_h), (20, 20, 20), -1)
    cv2.addWeighted(overlay, 0.65, bgr, 0.35, 0, bgr)

    line1 = f"HIL Dual-Host -> NanoDet | Frame: {frame_idx} | Step: {model_step} | SEI: {sei_ok}"
    line2 = f"Objects: {len(detections)} | Infer: {infer_ms:.1f} ms | Live FPS: {fps:.1f}"
    cv2.putText(bgr, line1, (20, 38), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (240, 240, 240), 1, cv2.LINE_AA)
    cv2.putText(bgr, line2, (20, 66), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (100, 255, 140), 2, cv2.LINE_AA)
    return bgr


def detect_and_display(header, pixels):
    """执行 NanoDet 目标检测并实时渲染画框到桌面窗口。"""
    global _frame_count, _start_ts, _player_closed
    result = hil_nanodet.detect(header, pixels)
    _frame_count += 1
    now = time.monotonic()
    if _start_ts is None:
        _start_ts = now
    elapsed = max(now - _start_ts, 1e-3)
    fps = _frame_count / elapsed

    if not _player_closed:
        width, height = header["width"], header["height"]
        yuv = np.frombuffer(pixels, dtype=np.uint8).reshape(height * 3 // 2, width)
        bgr = cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420)
        _draw_overlay(bgr, header, result, fps)
        player = _ensure_player(width, height)
        if player is not None and player.stdin is not None:
            try:
                player.stdin.write(bgr.tobytes())
                player.stdin.flush()
            except (BrokenPipeError, OSError):
                _close_player()
    return result


def display_flight(header, pixels):
    """实时展示由飞行动力学模型驱动的 Gazebo 虚拟相机画面与 SEI 飞行遥测。"""
    global _frame_count, _start_ts
    _frame_count += 1
    now = time.monotonic()
    if _start_ts is None:
        _start_ts = now
    fps = _frame_count / max(now - _start_ts, 1e-3)

    meta = header.get("metadata") or {}
    sampled = meta.get("gazebo_sampled_state") or {}
    render_pose = sampled.get("render_pose") or {}
    pose = render_pose.get("position") or sampled.get("state") or []
    model_info = sampled.get("model") or {}
    model_name = model_info.get("name") or meta.get("model_version") or "quadrotor_hil_rt"
    model_step = model_info.get("step") if model_info.get("step") is not None else meta.get("model_step", "-")
    model_state = model_info.get("state") or []
    speed_mps = (model_state[3] ** 2 + model_state[4] ** 2 + model_state[5] ** 2) ** 0.5 if len(model_state) >= 6 else None
    sim_ns = sampled.get("frame_sim_time_ns")
    sim_time = sim_ns / 1e9 if isinstance(sim_ns, (int, float)) else None
    frame_idx = meta.get("frame_index", "-")
    sei_ok = "OK" if header.get("sei_json_sha256") else "MISSING"

    if not _player_closed:
        width, height = header["width"], header["height"]
        yuv = np.frombuffer(pixels, dtype=np.uint8).reshape(height * 3 // 2, width)
        bgr = cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420)

        bar_w, bar_h = 740, 96
        overlay = bgr.copy()
        cv2.rectangle(overlay, (10, 10), (10 + bar_w, 10 + bar_h), (20, 20, 20), -1)
        cv2.addWeighted(overlay, 0.65, bgr, 0.35, 0, bgr)

        line1 = f"HIL Real-Flow ({model_name}) | Model Step: {model_step} | SEI: {sei_ok}"
        if len(pose) >= 3:
            spd_str = f"  Speed={speed_mps:.1f} m/s" if speed_mps is not None else ""
            line2 = f"Pos ENU (m): X={pose[0]:.1f}  Y={pose[1]:.1f}  Alt={pose[2]:.1f}{spd_str}"
        else:
            line2 = f"C-Core Real-Time 1ms Flight -> Pose Bridge -> Gazebo Virtual Camera"
        sim_str = f"{sim_time:.2f}s" if sim_time is not None else f"{model_step / 1000.0:.2f}s" if isinstance(model_step, int) else "-"
        line3 = f"Frame: {frame_idx} | SimTime: {sim_str} | Live FPS: {fps:.1f}"

        cv2.putText(bgr, line1, (20, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.56, (100, 230, 255), 2, cv2.LINE_AA)
        cv2.putText(bgr, line2, (20, 64), cv2.FONT_HERSHEY_SIMPLEX, 0.56, (100, 255, 140), 2, cv2.LINE_AA)
        cv2.putText(bgr, line3, (20, 92), cv2.FONT_HERSHEY_SIMPLEX, 0.54, (240, 240, 240), 1, cv2.LINE_AA)

        player = _ensure_player(width, height, title="HIL Flight Model + Gazebo Virtual Camera (Dual-Host)", fps=15)
        if player is not None and player.stdin is not None:
            try:
                player.stdin.write(bgr.tobytes())
                player.stdin.flush()
            except (BrokenPipeError, OSError):
                _close_player()

    return {
        "mode": "gazebo_flight_hud",
        "model_name": model_name,
        "sim_time_sec": sim_time,
        "pose_enu_xyz": pose[:3] if len(pose) >= 3 else None,
    }

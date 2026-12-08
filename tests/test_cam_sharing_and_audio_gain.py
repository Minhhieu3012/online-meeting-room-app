"""Regression tests for Windows single-webcam SharedMemory sharing, locked black-camera rejection,
TX mic pre-amp + noise-gated AGC + soft-knee limiter (with & without NumPy), and GUI aspect-fit / gain wiring.
"""
from __future__ import annotations

from array import array
import math
from multiprocessing import shared_memory
import os
import socket
import struct
import sys
import threading
import time
import tkinter as tk
import uuid
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import pytest

import Client.gui_room as gui_room
from Client.gui_room import RoomView, compute_aspect_fit
import Client.meeting_gui_client as meeting_gui_client
from Client.meeting_gui_client import MeetingApp
from advanced_feature import video_call, voice_chat
from advanced_feature.video_call import (
    MSG_VIDEO,
    VideoCallClient,
    _SharedCameraCapture,
    _SharedFrameBroadcaster,
    _parse as parse_video_hph1,
)
from advanced_feature.voice_chat import (
    AGCState,
    AUDIO_RATE,
    FRAME_SAMPLES,
    VoiceChatClient,
    process_mic_pcm,
    scale_playback_pcm,
)
from server.udp_server import UDPServer


# ============================================================================
# Helpers
# ============================================================================


def _unique_shm_name(tag: str) -> str:
    return f"hph_test_{tag}_{os.getpid()}_{uuid.uuid4().hex[:10]}"


def _assert_shm_not_leaked(shm_name: str) -> None:
    """Verify no open SharedMemory handles remain for `shm_name`."""
    try:
        leaked = shared_memory.SharedMemory(name=shm_name, create=False)
    except FileNotFoundError:
        return
    try:
        leaked.close()
    finally:
        pytest.fail(f"SharedMemory segment {shm_name!r} was leaked (handle still open)!")


def _make_patterned_bgr_frame(seed_offset: int = 0) -> np.ndarray:
    """Create a bright, high-contrast 640x360 BGR test frame (non-black, max > 220)."""
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    xs = np.linspace(30, 235, 640, dtype=np.uint8)
    ys = np.linspace(40, 220, 360, dtype=np.uint8)
    frame[:, :, 0] = xs[np.newaxis, :]
    frame[:, :, 1] = ys[:, np.newaxis]
    frame[:, :, 2] = np.uint8(180)
    bar_x = (seed_offset * 25) % 520
    frame[80:280, bar_x : bar_x + 100] = (40, 240, 250)
    return frame


def _pcm_from_samples(samples: List[int]) -> bytes:
    arr = array("h", (max(-32768, min(32767, int(round(s)))) for s in samples))
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def _samples_from_pcm(pcm: bytes) -> List[int]:
    arr = array("h")
    arr.frombytes(pcm)
    if sys.byteorder != "little":
        arr.byteswap()
    return list(arr)


def _rms(samples: List[int]) -> float:
    if not samples:
        return 0.0
    return math.sqrt(sum(float(x) * float(x) for x in samples) / float(len(samples)))


def _sine_pcm(
    amplitude: float,
    freq_hz: float = 440.0,
    num_samples: int = FRAME_SAMPLES,
    phase_offset: int = 0,
    dc_offset: float = 0.0,
) -> bytes:
    vals = [
        dc_offset
        + amplitude * math.sin(2.0 * math.pi * freq_hz * (phase_offset + i) / AUDIO_RATE)
        for i in range(num_samples)
    ]
    return _pcm_from_samples([int(round(v)) for v in vals])


# ============================================================================
# Test 1 — Locked / Black Camera Rejection (Windows DirectShow CAP_DSHOW trap)
# ============================================================================


def test_locked_black_camera_rejected_without_streaming_black_frames(monkeypatch):
    """When cv2.VideoCapture opens (isOpened()=True) but yields all-zero black frames,
    VideoCallClient.set_cam_enabled(True) must reject it (return False, cam_visible=False)
    when no shared camera feed exists, release every capture handle, and stream 0 video packets.
    """
    shm_name = _unique_shm_name("black_reject")
    created_captures: List[Any] = []

    class LockedBlackCapture:
        def __init__(self, index: int, backend: Optional[int] = None) -> None:
            self.index = index
            self.backend = backend
            self.released = False
            created_captures.append(self)

        def isOpened(self) -> bool:
            return True

        def set(self, _prop: int, _val: float) -> bool:
            return True

        def read(self) -> Tuple[bool, np.ndarray]:
            return True, np.zeros((360, 640, 3), dtype=np.uint8)

        def release(self) -> None:
            self.released = True

    monkeypatch.setattr(cv2, "VideoCapture", LockedBlackCapture)
    # Speed up warmup sleep in unit test while exercising full 10-frame probe logic
    monkeypatch.setattr(video_call, "WARMUP_MAX_FRAMES", 4)

    udp_listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp_listener.bind(("127.0.0.1", 0))
    udp_listener.settimeout(0.15)
    port = udp_listener.getsockname()[1]

    errors: List[str] = []
    client = VideoCallClient(
        "127.0.0.1",
        port,
        on_error=errors.append,
        target_fps=25.0,
        shared_cam_name=shm_name,
    )
    try:
        assert client.set_cam_enabled(True) is False
        assert client.cam_visible is False
        assert client.is_shared_camera is False
        assert client._cap is None
        assert created_captures, "Expected VideoCallClient to probe cv2.VideoCapture"
        assert all(c.released for c in created_captures), "All probed captures must be released"
        assert any("Camera error" in e for e in errors)

        # Starting with cam_enabled=True on a locked black camera must NOT transmit black MSG_VIDEO
        client.start("room_locked", "huy", cam_enabled=True)
        assert client.cam_visible is False
        time.sleep(0.18)

        video_packets = []
        while True:
            try:
                pkt, _ = udp_listener.recvfrom(65535)
            except socket.timeout:
                break
            parsed = parse_video_hph1(pkt)
            if parsed and parsed[0] == MSG_VIDEO:
                video_packets.append(parsed)

        assert video_packets == [], "Locked black camera MUST NOT transmit black MSG_VIDEO frames"
    finally:
        client.stop()
        udp_listener.close()
        _assert_shm_not_leaked(shm_name)


# ============================================================================
# Test 2 — Two Clients on Same PC Share Live Webcam via SharedMemory + Live UDP
# ============================================================================


def test_two_clients_same_pc_share_webcam_via_shared_memory_and_live_udp_relay(monkeypatch):
    """Simulate a 1-webcam Windows PC with two VideoCallClients connected to a live UDPServer:
    - Client A acquires physical webcam 0 -> streams non-black frames & publishes to SharedMemory.
    - Client B hits DirectShow locked black physical camera (np.zeros) -> automatically attaches
      to Client A's SharedMemory feed and streams non-black frames back through live UDPServer!
    - Both Client A and Client B receive valid non-black remote JPEG frames (decoded.max() > 30).
    - Client A disables camera (unlocking physical cam) -> Client B seamlessly auto-promotes to
      the physical webcam and keeps streaming without crashing or leaking SharedMemory handles!
    """
    shm_name = _unique_shm_name("dual_cam")
    hw_lock = threading.Lock()
    hw_state: Dict[str, Any] = {"owner": None, "frame_counter": 0}

    class SinglePCWebcamCapture:
        def __init__(self, index: int, backend: Optional[int] = None) -> None:
            self.index = index
            self.backend = backend
            self.released = False
            self.owns_hardware = False
            if index == 0:
                with hw_lock:
                    if hw_state["owner"] is None:
                        hw_state["owner"] = self
                        self.owns_hardware = True

        def isOpened(self) -> bool:
            # Index 0 behaves like Windows CAP_DSHOW: returns True even when locked by another client!
            return self.index == 0 and not self.released

        def set(self, _prop: int, _val: float) -> bool:
            return True

        def read(self) -> Tuple[bool, Optional[np.ndarray]]:
            if self.released or self.index != 0:
                return False, None
            if not self.owns_hardware:
                # DirectShow locked-camera trap: returns (True, all-zero black frame)
                return True, np.zeros((360, 640, 3), dtype=np.uint8)
            with hw_lock:
                hw_state["frame_counter"] += 1
                cnt = hw_state["frame_counter"]
            return True, _make_patterned_bgr_frame(cnt)

        def release(self) -> None:
            if not self.released:
                self.released = True
                if self.owns_hardware:
                    with hw_lock:
                        if hw_state["owner"] is self:
                            hw_state["owner"] = None
                    self.owns_hardware = False

    monkeypatch.setattr(cv2, "VideoCapture", SinglePCWebcamCapture)
    monkeypatch.setattr(video_call, "WARMUP_MAX_FRAMES", 3)

    srv = UDPServer(host="127.0.0.1", voice_port=0, video_port=0)
    srv.voice.start()
    srv.video.start()

    rx_lock = threading.Lock()
    a_received: List[np.ndarray] = []
    b_received: List[np.ndarray] = []
    a_got_evt = threading.Event()
    b_got_evt = threading.Event()

    def on_a_remote(user: str, jpeg_bytes: bytes) -> None:
        if user != "huy":
            return
        decoded = cv2.imdecode(np.frombuffer(jpeg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if decoded is not None:
            with rx_lock:
                a_received.append(decoded)
            a_got_evt.set()

    def on_b_remote(user: str, jpeg_bytes: bytes) -> None:
        if user != "hieu":
            return
        decoded = cv2.imdecode(np.frombuffer(jpeg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if decoded is not None:
            with rx_lock:
                b_received.append(decoded)
            b_got_evt.set()

    errors_a: List[str] = []
    errors_b: List[str] = []
    client_a = VideoCallClient(
        "127.0.0.1",
        srv.video.port,
        on_remote_frame=on_a_remote,
        on_error=errors_a.append,
        target_fps=20.0,
        shared_cam_name=shm_name,
    )
    client_b = VideoCallClient(
        "127.0.0.1",
        srv.video.port,
        on_remote_frame=on_b_remote,
        on_error=errors_b.append,
        target_fps=20.0,
        shared_cam_name=shm_name,
    )

    try:
        # 1. Start both clients in the same room
        client_a.start("demo_room", "hieu", cam_enabled=False)
        client_b.start("demo_room", "huy", cam_enabled=False)
        time.sleep(0.08)

        # 2. Client A enables camera first -> gets real physical camera & publishes SharedMemory
        assert client_a.set_cam_enabled(True) is True
        assert client_a.cam_visible is True
        assert client_a.is_shared_camera is False

        # 3. Client B enables camera second -> physical cam returns np.zeros, attaches to SharedMemory!
        assert client_b.set_cam_enabled(True) is True
        assert client_b.cam_visible is True
        assert client_b.is_shared_camera is True

        # 4. Assert BOTH Client A and Client B receive non-black JPEG video frames via live UDPServer
        assert b_got_evt.wait(timeout=3.0), "Client B did not receive live UDP video from Client A"
        assert a_got_evt.wait(timeout=3.0), "Client A did not receive shared-cam UDP video from Client B"

        with rx_lock:
            frame_from_a = b_received[-1]
            frame_from_b = a_received[-1]

        assert frame_from_a.shape == (360, 640, 3)
        assert frame_from_b.shape == (360, 640, 3)
        assert int(frame_from_a.max()) > 30, f"Expected non-black frame from A, max={frame_from_a.max()}"
        assert int(frame_from_b.max()) > 30, f"Expected non-black frame from B, max={frame_from_b.max()}"
        assert float(frame_from_a.mean()) > 25.0
        assert float(frame_from_b.mean()) > 25.0

        # 5. Stop Client A's camera (unlocking physical webcam) -> Client B auto-promotes!
        assert client_a.set_cam_enabled(False) is False
        assert client_a.cam_visible is False
        assert client_a._broadcaster is None

        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            if not client_b.is_shared_camera and client_b.cam_visible:
                break
            time.sleep(0.05)

        assert client_b.cam_visible is True
        assert client_b.is_shared_camera is False, "Client B failed to auto-promote to physical webcam"

        # Verify Client A continues receiving live non-black frames from promoted Client B
        with rx_lock:
            a_received.clear()
            a_got_evt.clear()

        assert a_got_evt.wait(timeout=2.5), "Promoted Client B stopped streaming frames to Client A"
        with rx_lock:
            promoted_frame = a_received[-1]
        assert int(promoted_frame.max()) > 30

        assert errors_a == []
        assert errors_b == []
    finally:
        client_a.stop()
        client_b.stop()
        srv.stop()

    with hw_lock:
        assert hw_state["owner"] is None, "Physical camera lock was not released on stop()"
    _assert_shm_not_leaked(shm_name)


def test_shared_camera_seqlock_has_no_torn_frames_and_dead_feed_disables_cleanly(monkeypatch):
    """1) Concurrent seqlock writer/reader stress test verifies zero torn frames.
    2) When publisher disappears and NO physical camera exists, shared reader disables cam cleanly.
    """
    shm_name = _unique_shm_name("seqlock")
    broadcaster = _SharedFrameBroadcaster(name=shm_name)
    frame_low = np.full((360, 640, 3), 64, dtype=np.uint8)
    frame_high = np.full((360, 640, 3), 212, dtype=np.uint8)

    assert broadcaster.publish(frame_low) is True
    reader = _SharedCameraCapture.open_if_fresh(name=shm_name, max_age_ms=1000)
    assert reader is not None

    stop_writer = threading.Event()
    torn_errors: List[str] = []

    def writer_loop() -> None:
        toggle = False
        while not stop_writer.is_set():
            toggle = not toggle
            broadcaster.publish(frame_high if toggle else frame_low)

    wt = threading.Thread(target=writer_loop, daemon=True)
    wt.start()
    try:
        valid_reads = 0
        for _ in range(80):
            ok, arr = reader.read(max_age_ms=1000)
            if ok and arr is not None:
                valid_reads += 1
                mn, mx = int(arr.min()), int(arr.max())
                if mn != mx or mn not in (64, 212):
                    torn_errors.append(f"Torn frame detected: min={mn}, max={mx}")
                    break
        assert valid_reads >= 40
        assert torn_errors == []
    finally:
        stop_writer.set()
        wt.join(timeout=1.5)
        reader.release()
        broadcaster.close()

    _assert_shm_not_leaked(shm_name)

    # Part 2: Dead shared feed with permanently unavailable physical webcam disables cleanly
    shm_dead = _unique_shm_name("dead_feed")
    ext_pub = _SharedFrameBroadcaster(name=shm_dead)

    class NoWebcamCapture:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def isOpened(self) -> bool:
            return False

        def release(self) -> None:
            pass

    monkeypatch.setattr(cv2, "VideoCapture", NoWebcamCapture)
    monkeypatch.setattr(video_call, "SHARED_DEAD_TIMEOUT", 0.25)

    udp_sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp_sink.bind(("127.0.0.1", 0))
    errors: List[str] = []
    client = VideoCallClient(
        "127.0.0.1",
        udp_sink.getsockname()[1],
        on_error=errors.append,
        target_fps=25.0,
        shared_cam_name=shm_dead,
    )
    try:
        assert ext_pub.publish(_make_patterned_bgr_frame(1)) is True
        client.start("dead_room", "viewer", cam_enabled=True)
        assert client.cam_visible is True
        assert client.is_shared_camera is True

        # Publisher stops and no physical camera exists -> client must auto-disable cam_visible
        ext_pub.close()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and client.cam_visible:
            time.sleep(0.05)

        assert client.cam_visible is False
        assert client.is_shared_camera is False
        assert errors, "Expected error notification when shared feed dies with no physical camera"
    finally:
        ext_pub.close()
        client.stop()
        udp_sink.close()
        _assert_shm_not_leaked(shm_dead)


# ============================================================================
# Test 3 — Mic Pre-Amp + Noise-Gated AGC + Soft Limiter (+ No-NumPy Fallback)
# ============================================================================


def _exercise_dsp_pipeline_assertions() -> Tuple[bytes, bytes, bytes, bytes]:
    """Run all TX mic AGC/gate/limiter & RX playback assertions and return output byte buffers."""
    # 1) Quiet speech sine wave (amplitude 1200 int16, +1200 DC offset to also verify DC removal!)
    quiet_state = AGCState()
    raw_quiet_no_dc = _sine_pcm(amplitude=1200.0, freq_hz=440.0)
    in_rms = _rms(_samples_from_pcm(raw_quiet_no_dc))
    assert 800.0 <= in_rms <= 900.0

    out_quiet = b""
    for frame_idx in range(8):
        quiet_frame = _sine_pcm(
            amplitude=1200.0,
            freq_hz=440.0,
            phase_offset=frame_idx * FRAME_SAMPLES,
            dc_offset=1200.0,
        )
        out_quiet = process_mic_pcm(quiet_frame, state=quiet_state, mic_gain=1.8, agc_enabled=True)

    quiet_samples = _samples_from_pcm(out_quiet)
    out_rms = _rms(quiet_samples)
    out_mean = sum(quiet_samples) / float(len(quiet_samples))
    out_peak = max(abs(s) for s in quiet_samples)

    assert abs(out_mean) < 50.0, f"DC offset was not removed: mean={out_mean}"
    assert out_rms >= 3.5 * in_rms, (
        f"Quiet speech RMS was not boosted >= 3.5x: in_rms={in_rms:.1f}, out_rms={out_rms:.1f}"
    )
    assert out_peak < 32000, f"Quiet speech should not clip: peak={out_peak}"

    # 2) Low ambient noise (amplitude 40 int16 across 30 frames) -> noise gate prevents AGC boost
    noise_state = AGCState()
    out_noise = b""
    for frame_idx in range(30):
        noise_frame = _sine_pcm(
            amplitude=40.0,
            freq_hz=310.0,
            phase_offset=frame_idx * FRAME_SAMPLES,
            dc_offset=450.0,  # even with DC bias on laptop mic, post-DC RMS < 140 stays gated!
        )
        out_noise = process_mic_pcm(noise_frame, state=noise_state, mic_gain=1.8, agc_enabled=True)

    noise_samples = _samples_from_pcm(out_noise)
    noise_peak = max(abs(s) for s in noise_samples)
    assert noise_state.current_gain == pytest.approx(1.0, abs=0.05)
    assert noise_peak < 250, f"Ambient noise floor amplified too high: peak={noise_peak}"

    # 3) High-amplitude speech (amplitude 28000 int16 with mic_gain=3.0) -> soft-limited cleanly
    loud_in = _sine_pcm(amplitude=28000.0, freq_hz=440.0)
    loud_in_samples = _samples_from_pcm(loud_in)
    out_loud = process_mic_pcm(loud_in, state=AGCState(), mic_gain=3.0, agc_enabled=True)
    loud_out_samples = _samples_from_pcm(out_loud)

    assert max(loud_out_samples) <= 32767
    assert min(loud_out_samples) >= -32768
    assert max(loud_out_samples) > 24000
    # Strictly verify zero sign-flip integer overflow on all strong positive/negative samples
    for src_s, dst_s in zip(loud_in_samples, loud_out_samples):
        if src_s > 12000:
            assert dst_s > 24000, f"Sign-flip or collapse on positive peak: {src_s} -> {dst_s}"
        elif src_s > 2000:
            assert dst_s > 0, f"Sign-flip on positive sample: {src_s} -> {dst_s}"
        elif src_s < -12000:
            assert dst_s < -24000, f"Sign-flip or collapse on negative peak: {src_s} -> {dst_s}"
        elif src_s < -2000:
            assert dst_s < 0, f"Sign-flip on negative sample: {src_s} -> {dst_s}"

    # 4) Playback volume scaling & soft limiter
    pb_in = _sine_pcm(amplitude=20000.0, freq_hz=440.0)
    pb_in_samples = _samples_from_pcm(pb_in)
    out_pb = scale_playback_pcm(pb_in, volume=2.5)
    pb_out_samples = _samples_from_pcm(out_pb)
    assert max(pb_out_samples) <= 32767
    assert min(pb_out_samples) >= -32768
    assert max(pb_out_samples) > 26000
    for src_s, dst_s in zip(pb_in_samples, pb_out_samples):
        if src_s > 2000:
            assert dst_s > 0
        elif src_s < -2000:
            assert dst_s < 0
    assert scale_playback_pcm(pb_in, volume=0.0) == b"\x00" * len(pb_in)
    assert scale_playback_pcm(pb_in, volume=1.0) == pb_in

    return out_quiet, out_noise, out_loud, out_pb


def test_mic_preamp_noise_gated_agc_soft_limiter_with_and_without_numpy(monkeypatch):
    """Verify TX mic pre-amp, DC removal, noise-gated AGC, and soft-knee limiting both WITH NumPy
    and WITH NumPy monkeypatched out (pure-Python array('h') + math.tanh fallback).
    """
    assert voice_chat._get_np() is not None, "NumPy should be active for primary pass"
    np_outputs = _exercise_dsp_pipeline_assertions()

    # Monkeypatch numpy out in both sys.modules and voice_chat.np
    monkeypatch.setitem(sys.modules, "numpy", None)
    monkeypatch.setattr(voice_chat, "np", None)
    assert voice_chat._get_np() is None, "NumPy must be disabled for pure-Python fallback pass"

    py_outputs = _exercise_dsp_pipeline_assertions()

    # Verify NumPy and pure-Python DSP pipelines match within <= 1 int16 LSB
    for buf_np, buf_py in zip(np_outputs, py_outputs):
        s_np = _samples_from_pcm(buf_np)
        s_py = _samples_from_pcm(buf_py)
        assert len(s_np) == len(s_py)
        max_diff = max(abs(a - b) for a, b in zip(s_np, s_py))
        assert max_diff <= 1, f"NumPy vs pure-Python mismatch > 1 LSB: max_diff={max_diff}"


# ============================================================================
# Test 4 — Aspect-Ratio Fit & GUI Audio Gain Persistence / Propagation
# ============================================================================


def test_compute_aspect_fit_preserves_16_by_9_without_stretching():
    # Exact required case: 640x360 inside portrait 340x500 cell -> 340x191 centered vertically
    fit_w, fit_h, off_x, off_y = compute_aspect_fit(640, 360, 340, 500)
    assert (fit_w, fit_h) == (340, 191)
    assert off_x == 0
    assert off_y == (500 - 191) // 2 == 154
    assert RoomView.compute_aspect_fit(640, 360, 340, 500) == (340, 191, 0, 154)

    # Landscape wide box -> pillarboxed horizontally, height preserved
    assert compute_aspect_fit(640, 360, 800, 360) == (640, 360, 80, 0)

    # Local PiP box (208x117) -> exact 16:9 fit
    assert compute_aspect_fit(640, 360, 208, 117) == (208, 117, 0, 0)

    # Degenerate zero/negative dimensions never divide by zero or return < 1px
    for bad_args in ((0, 0, 0, 0), (-10, 0, 5, -3), (640, 360, 1, 1)):
        fw, fh, ox, oy = compute_aspect_fit(*bad_args)
        assert fw >= 1 and fh >= 1
        assert ox >= 0 and oy >= 0


def test_meeting_app_and_room_view_gain_persistence_and_voice_propagation(monkeypatch):
    """Verify MeetingApp mic_gain (1.8 = 180%) & playback_volume (1.5 = 150%) defaults,
    clamping, live propagation to active VoiceChatClient, persistence across room join & mic toggle,
    and RoomView slider / camera-sync UI wiring.
    """
    assert gui_room.DEFAULT_MIC_GAIN_PCT == 180
    assert gui_room.DEFAULT_SPK_VOL_PCT == 150

    created_voices: List[Any] = []

    class DummyVoiceClient:
        def __init__(self, host: str, port: int, on_error=None) -> None:
            self.host = host
            self.port = port
            self.on_error = on_error
            self.mic_gain = voice_chat.DEFAULT_MIC_GAIN
            self.volume_playback = voice_chat.DEFAULT_PLAYBACK_VOLUME
            self.mic_enabled = False
            self.started_args: Optional[Tuple[str, str, bool]] = None
            created_voices.append(self)

        def set_mic_gain(self, gain: float) -> float:
            self.mic_gain = max(voice_chat.MIN_MIC_GAIN, min(voice_chat.MAX_MIC_GAIN, float(gain)))
            return self.mic_gain

        def set_playback_volume(self, vol: float) -> float:
            self.volume_playback = max(
                voice_chat.MIN_PLAYBACK_VOLUME, min(voice_chat.MAX_PLAYBACK_VOLUME, float(vol))
            )
            return self.volume_playback

        def start(self, room: str, user: str, mic_enabled: bool = False) -> None:
            self.started_args = (room, user, mic_enabled)
            self.mic_enabled = bool(mic_enabled)

        def set_mic_enabled(self, enabled: bool) -> bool:
            self.mic_enabled = bool(enabled)
            return self.mic_enabled

        def stop(self) -> None:
            self.mic_enabled = False

    monkeypatch.setattr(voice_chat, "VoiceChatClient", DummyVoiceClient)

    # Construct MeetingApp state without opening a network socket
    app = MeetingApp.__new__(MeetingApp)
    app.client = type("FakeTCP", (), {"host": "127.0.0.1", "port": 8888})()
    app.username = "hieu"
    app.room = "audio_room"
    app.voice = None
    app.mic_on = False
    app.mic_gain = 1.8
    app.playback_volume = 1.5
    app.views = {}

    # 1) Adjust gain/volume BEFORE voice client starts -> persisted and applied on _start_room_media()
    app.set_mic_gain(2.4)
    app.set_playback_volume(2.1)
    assert app.mic_gain == pytest.approx(2.4)
    assert app.playback_volume == pytest.approx(2.1)

    app._start_room_media()
    assert app.voice is not None
    assert app.voice.mic_gain == pytest.approx(2.4)
    assert app.voice.volume_playback == pytest.approx(2.1)

    # 2) Live updates while in room propagate immediately to active VoiceChatClient (with clamping)
    app.set_mic_gain(3.2)
    app.set_playback_volume(2.75)
    assert app.voice.mic_gain == pytest.approx(3.2)
    assert app.voice.volume_playback == pytest.approx(2.75)

    app.set_mic_gain(99.0)
    app.set_playback_volume(-5.0)
    assert app.mic_gain == pytest.approx(5.0)
    assert app.playback_volume == pytest.approx(0.0)
    assert app.voice.mic_gain == pytest.approx(5.0)
    assert app.voice.volume_playback == pytest.approx(0.0)

    # 3) If voice was absent and toggle_mic() creates a new VoiceChatClient, persisted settings apply
    app.voice = None
    app.mic_on = False
    app.set_mic_gain(2.25)
    app.set_playback_volume(1.75)
    assert app.toggle_mic() is True
    assert app.voice is not None
    assert app.voice.mic_enabled is True
    assert app.voice.mic_gain == pytest.approx(2.25)
    assert app.voice.volume_playback == pytest.approx(1.75)

    # 4) Verify real VoiceChatClient methods set_mic_gain / set_playback_volume clamp & update state
    real_vc = VoiceChatClient.__new__(VoiceChatClient)
    real_vc.mic_gain = 1.8
    real_vc.volume_playback = 1.5
    assert real_vc.set_mic_gain(2.8) == pytest.approx(2.8)
    assert real_vc.set_playback_volume(2.2) == pytest.approx(2.2)
    app.voice = real_vc
    app.set_mic_gain(3.1)
    app.set_playback_volume(1.9)
    assert real_vc.mic_gain == pytest.approx(3.1)
    assert real_vc.volume_playback == pytest.approx(1.9)

    # 5) Exercise RoomView slider widgets & async cam-disable sync if Tcl/Tk display is available
    root = None
    try:
        root = tk.Tk()
        root.withdraw()
    except tk.TclError:
        root = None

    if root is not None:
        try:
            app.mic_gain = 1.8
            app.playback_volume = 1.5
            rv = RoomView(root, app=app)
            assert rv.lbl_mic_gain.cget("text") == "180%"
            assert rv.lbl_spk_vol.cget("text") == "150%"

            rv._on_mic_gain_slider("260")
            rv._on_playback_volume_slider("210")
            assert rv.lbl_mic_gain.cget("text") == "260%"
            assert rv.lbl_spk_vol.cget("text") == "210%"
            assert real_vc.mic_gain == pytest.approx(2.6)
            assert real_vc.volume_playback == pytest.approx(2.1)

            # Simulate async shared-camera disconnect on vclient -> _render_loop resets cam_visible & button
            rv._in_room = True
            rv.cam_visible = True
            rv.btn_cam.configure(text="🎥  Tắt cam")
            rv.vclient = type("FakeVC", (), {"cam_visible": False})()
            rv._render_loop()
            rv._stop_render_loop()
            assert rv.cam_visible is False
            assert "Bật cam" in rv.btn_cam.cget("text")
        finally:
            root.destroy()

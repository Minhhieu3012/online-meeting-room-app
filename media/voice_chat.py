from __future__ import annotations

import math
import socket
import struct
import sys
import threading
import time
from array import array
from dataclasses import dataclass
from typing import Callable, Optional

from server.utils import aes_decrypt, aes_encrypt

try:
    import pyaudio
except Exception:
    pyaudio = None

try:
    import numpy as _initial_np
except Exception:
    _initial_np = None

np = _initial_np

MAGIC = b"HPH1"
HDR_FMT = "!4sBHHI"  # magic, type, room_len, user_len, seq
HDR_SIZE = struct.calcsize(HDR_FMT)

MSG_VOICE = 1
MSG_VIDEO = 2
MSG_JOIN = 10
MSG_LEAVE = 11
MSG_KEEPALIVE = 12

# PCM 16kHz mono 16-bit, frame 20ms (320 samples = 640 bytes)
AUDIO_RATE = 16000
AUDIO_CH = 1
SAMPLE_WIDTH = 2
FRAME_MS = 20
FRAME_SAMPLES = int(AUDIO_RATE * FRAME_MS / 1000)  # 320
FRAME_BYTES = FRAME_SAMPLES * SAMPLE_WIDTH         # 640
KEEPALIVE_INTERVAL = 5.0
INITIAL_KEEPALIVE_DELAY = 0.5
UDP_SOCKET_BUF_BYTES = 512 * 1024

# Audio pre-amp, noise-gated AGC & soft-knee limiter defaults
DEFAULT_MIC_GAIN = 1.8
MIN_MIC_GAIN = 0.2
MAX_MIC_GAIN = 6.0

DEFAULT_PLAYBACK_VOLUME = 1.5
MIN_PLAYBACK_VOLUME = 0.0
MAX_PLAYBACK_VOLUME = 4.0

AGC_NOISE_GATE_RMS = 140.0
AGC_TARGET_RMS = 7500.0
AGC_MAX_AUTO_GAIN = 6.0
AGC_ATTACK_ALPHA = 0.40
AGC_RELEASE_ALPHA = 0.12
AGC_GATE_DECAY_ALPHA = 0.08

MIC_LIMITER_KNEE = 24000.0
PLAYBACK_LIMITER_KNEE = 26000.0
LIMITER_CEILING = 32600.0


def _get_np():
    if np is None:
        return None
    if sys.modules.get("numpy", _initial_np) is None:
        return None
    return np


def _configure_udp_socket(sock: socket.socket) -> None:
    for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, UDP_SOCKET_BUF_BYTES)
        except Exception:
            pass


# ============== helpers ==============
def _media_aad(mtype: int, room: str, user: str, seq: int) -> bytes:
    room_b = room.encode("utf-8")
    user_b = user.encode("utf-8")
    header = struct.pack(
        HDR_FMT, MAGIC, mtype, len(room_b), len(user_b), seq & 0xFFFFFFFF
    )
    return header + room_b + user_b


def _pack(mtype: int, room: str, user: str, seq: int, payload: bytes) -> bytes:
    return _media_aad(mtype, room, user, seq) + payload


def _parse(data: bytes):
    if len(data) < HDR_SIZE:
        return None
    magic, mtype, rlen, ulen, seq = struct.unpack(HDR_FMT, data[:HDR_SIZE])
    if magic != MAGIC or rlen == 0 or ulen == 0:
        return None
    if HDR_SIZE + rlen + ulen > len(data):
        return None
    off = HDR_SIZE
    try:
        room = data[off:off + rlen].decode("utf-8")
        off += rlen
        user = data[off:off + ulen].decode("utf-8")
        off += ulen
    except Exception:
        return None
    payload = data[off:]
    return mtype, room, user, seq, payload


@dataclass
class AGCState:
    """Per-stream state for DC-offset removal and noise-gated Automatic Gain Control."""

    current_gain: float = 1.0
    dc_estimate: float = 0.0
    noise_gate_rms: float = AGC_NOISE_GATE_RMS
    target_rms: float = AGC_TARGET_RMS
    max_auto_gain: float = AGC_MAX_AUTO_GAIN
    attack_alpha: float = AGC_ATTACK_ALPHA
    release_alpha: float = AGC_RELEASE_ALPHA
    gate_decay_alpha: float = AGC_GATE_DECAY_ALPHA


def _update_agc_gain(rms: float, state: AGCState, agc_enabled: bool) -> float:
    if not agc_enabled:
        return 1.0
    if rms < state.noise_gate_rms:
        # Quiet room noise floor: decay auto-gain smoothly back toward 1.0x (never boost hiss!)
        state.current_gain += state.gate_decay_alpha * (1.0 - state.current_gain)
        if abs(state.current_gain - 1.0) < 1e-3:
            state.current_gain = 1.0
    else:
        desired = state.target_rms / max(rms, 1.0)
        desired = max(1.0, min(state.max_auto_gain, desired))
        alpha = (
            state.attack_alpha
            if desired < state.current_gain
            else state.release_alpha
        )
        state.current_gain += alpha * (desired - state.current_gain)
    return state.current_gain


def process_mic_pcm(
    pcm_bytes: bytes,
    state: Optional[AGCState] = None,
    mic_gain: float = DEFAULT_MIC_GAIN,
    agc_enabled: bool = True,
) -> bytes:
    """Process 16-bit mono PCM microphone audio:
    1. Removes DC offset so laptop mic bias doesn't eat headroom or fool RMS detection.
    2. Applies noise-gated AGC (quiet floor < 140 RMS decays toward 1.0x; speech targets ~7500 RMS up to 6x).
    3. Multiplies by user `mic_gain` pre-amp.
    4. Applies smooth tanh soft-knee limiting above 24000 into [24000, 32600] to prevent hard clipping.
    Works with NumPy when available, or pure-Python `array('h')` + `math.tanh` fallback.
    """
    if not pcm_bytes or (len(pcm_bytes) % SAMPLE_WIDTH) != 0:
        return pcm_bytes

    if state is None:
        state = AGCState()

    user_gain = max(0.0, min(float(mic_gain), 10.0))
    nplib = _get_np()

    if nplib is not None:
        samples = nplib.frombuffer(pcm_bytes, dtype="<i2").astype(nplib.float32)
        if samples.size == 0:
            return pcm_bytes

        if samples.size >= 8:
            mean_val = float(samples.mean())
            state.dc_estimate = mean_val
            if abs(mean_val) > 0.5:
                samples = samples - mean_val

        rms = float(nplib.sqrt(nplib.mean(samples * samples)))
        auto_gain = _update_agc_gain(rms, state, agc_enabled)
        total_gain = auto_gain * user_gain
        scaled = samples * total_gain

        abs_x = nplib.abs(scaled)
        over_mask = abs_x > MIC_LIMITER_KNEE
        if nplib.any(over_mask):
            span = LIMITER_CEILING - MIC_LIMITER_KNEE
            compressed = MIC_LIMITER_KNEE + span * nplib.tanh(
                (abs_x[over_mask] - MIC_LIMITER_KNEE) / span
            )
            scaled = scaled.copy()
            scaled[over_mask] = nplib.sign(scaled[over_mask]) * compressed

        out = nplib.clip(nplib.rint(scaled), -32768.0, 32767.0).astype("<i2")
        return out.tobytes()

    # Pure-Python fallback (when numpy is absent or blocked)
    arr = array("h")
    arr.frombytes(pcm_bytes)
    if sys.byteorder != "little":
        arr.byteswap()
    n = len(arr)
    if n == 0:
        return pcm_bytes

    if n >= 8:
        mean_val = sum(arr) / float(n)
        state.dc_estimate = mean_val
    else:
        mean_val = 0.0

    if abs(mean_val) > 0.5:
        floats = [x - mean_val for x in arr]
    else:
        floats = [float(x) for x in arr]

    rms = math.sqrt(sum(v * v for v in floats) / float(n))
    auto_gain = _update_agc_gain(rms, state, agc_enabled)
    total_gain = auto_gain * user_gain
    span = LIMITER_CEILING - MIC_LIMITER_KNEE

    out_arr = array("h")
    out_vals = []
    for v in floats:
        y = v * total_gain
        ay = abs(y)
        if ay > MIC_LIMITER_KNEE:
            comp = MIC_LIMITER_KNEE + span * math.tanh((ay - MIC_LIMITER_KNEE) / span)
            y = comp if y >= 0.0 else -comp
        yi = int(round(y))
        if yi > 32767:
            yi = 32767
        elif yi < -32768:
            yi = -32768
        out_vals.append(yi)

    out_arr.extend(out_vals)
    if sys.byteorder != "little":
        out_arr.byteswap()
    return out_arr.tobytes()


def scale_playback_pcm(pcm_bytes: bytes, volume: float) -> bytes:
    """Scale 16-bit mono PCM playback audio with soft-knee limiting above 26000 when volume > 1.0."""
    if not pcm_bytes or (len(pcm_bytes) % SAMPLE_WIDTH) != 0:
        return pcm_bytes

    vol = max(0.0, min(float(volume), 6.0))
    if vol == 0.0:
        return b"\x00" * len(pcm_bytes)
    if abs(vol - 1.0) < 1e-6:
        return pcm_bytes

    nplib = _get_np()
    if nplib is not None:
        samples = nplib.frombuffer(pcm_bytes, dtype="<i2").astype(nplib.float32)
        if samples.size == 0:
            return pcm_bytes
        scaled = samples * vol
        if vol > 1.0:
            abs_x = nplib.abs(scaled)
            over_mask = abs_x > PLAYBACK_LIMITER_KNEE
            if nplib.any(over_mask):
                span = LIMITER_CEILING - PLAYBACK_LIMITER_KNEE
                compressed = PLAYBACK_LIMITER_KNEE + span * nplib.tanh(
                    (abs_x[over_mask] - PLAYBACK_LIMITER_KNEE) / span
                )
                scaled = scaled.copy()
                scaled[over_mask] = nplib.sign(scaled[over_mask]) * compressed
        out = nplib.clip(nplib.rint(scaled), -32768.0, 32767.0).astype("<i2")
        return out.tobytes()

    # Pure-Python fallback
    arr = array("h")
    arr.frombytes(pcm_bytes)
    if sys.byteorder != "little":
        arr.byteswap()
    if len(arr) == 0:
        return pcm_bytes

    use_limiter = vol > 1.0
    span = LIMITER_CEILING - PLAYBACK_LIMITER_KNEE
    out_arr = array("h")
    out_vals = []
    for x in arr:
        y = float(x) * vol
        if use_limiter:
            ay = abs(y)
            if ay > PLAYBACK_LIMITER_KNEE:
                comp = PLAYBACK_LIMITER_KNEE + span * math.tanh(
                    (ay - PLAYBACK_LIMITER_KNEE) / span
                )
                y = comp if y >= 0.0 else -comp
        yi = int(round(y))
        if yi > 32767:
            yi = 32767
        elif yi < -32768:
            yi = -32768
        out_vals.append(yi)

    out_arr.extend(out_vals)
    if sys.byteorder != "little":
        out_arr.byteswap()
    return out_arr.tobytes()


class VoiceChatClient:
    """
    UDP voice client: sends/receives PCM 16kHz mono 16-bit audio.
    - start(room, user, mic_enabled=False): opens speaker, joins room, starts TX/RX.
    - set_mic_enabled(enabled): toggles mic capture without stopping speaker/receiver.
    - set_mic_gain(gain): sets TX microphone pre-amp multiplier (clamped 0.2..6.0, default 1.8).
    - set_playback_volume(vol): sets RX speaker boost multiplier (clamped 0.0..4.0, default 1.5).
    - stop(): sends LEAVE, closes socket and PortAudio streams cleanly.
    """

    def __init__(
        self,
        host: str,
        port: int,
        on_error: Optional[Callable[[str], None]] = None,
        mic_gain: float = DEFAULT_MIC_GAIN,
        volume_playback: float = DEFAULT_PLAYBACK_VOLUME,
        agc_enabled: bool = True,
        token: str = "",
        media_key: Optional[bytes] = None,
    ) -> None:
        if pyaudio is None:
            raise RuntimeError("PyAudio is not installed")
        self.host = host
        self.port = int(port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _configure_udp_socket(self.sock)
        self.sock.settimeout(0.5)

        self.room = "default"
        self.user = "user"
        self.token: str = token or ""
        self.media_key: Optional[bytes] = media_key
        self._alive = False
        self._seq = 0

        self._tx_thread: Optional[threading.Thread] = None
        self._rx_thread: Optional[threading.Thread] = None

        self._pa = None
        self._mic = None   # input stream
        self._spk = None   # output stream
        self._pa_lock = threading.Lock()
        self._mic_lock = threading.Lock()
        self._spk_lock = threading.Lock()

        self.mic_enabled = False
        self.mic_gain: float = max(MIN_MIC_GAIN, min(MAX_MIC_GAIN, float(mic_gain)))
        self.volume_playback: float = max(
            MIN_PLAYBACK_VOLUME, min(MAX_PLAYBACK_VOLUME, float(volume_playback))
        )
        self.agc_enabled: bool = bool(agc_enabled)
        self._agc_state: AGCState = AGCState()
        self.on_error = on_error

    def set_mic_gain(self, gain: float) -> float:
        """Set TX microphone boost multiplier (clamped to [0.2, 6.0])."""
        self.mic_gain = max(MIN_MIC_GAIN, min(MAX_MIC_GAIN, float(gain)))
        return self.mic_gain

    def set_playback_volume(self, vol: float) -> float:
        """Set RX speaker playback multiplier (clamped to [0.0, 4.0])."""
        self.volume_playback = max(
            MIN_PLAYBACK_VOLUME, min(MAX_PLAYBACK_VOLUME, float(vol))
        )
        return self.volume_playback

    def set_agc_enabled(self, enabled: bool) -> bool:
        """Enable or disable noise-gated Automatic Gain Control on TX microphone frames."""
        self.agc_enabled = bool(enabled)
        if not self.agc_enabled and getattr(self, "_agc_state", None) is not None:
            self._agc_state.current_gain = 1.0
        return self.agc_enabled

    def _report_error(self, message: str) -> None:
        if self.on_error:
            try:
                self.on_error(message)
            except Exception:
                pass

    def _ensure_pa(self):
        with self._pa_lock:
            if self._pa is None:
                self._pa = pyaudio.PyAudio()
            return self._pa

    def _open_mic(self):
        pa = self._ensure_pa()
        fmt = pa.get_format_from_width(SAMPLE_WIDTH)
        return pa.open(
            format=fmt,
            channels=AUDIO_CH,
            rate=AUDIO_RATE,
            input=True,
            frames_per_buffer=FRAME_SAMPLES,
        )

    def _open_speaker(self):
        pa = self._ensure_pa()
        fmt = pa.get_format_from_width(SAMPLE_WIDTH)
        return pa.open(
            format=fmt,
            channels=AUDIO_CH,
            rate=AUDIO_RATE,
            output=True,
            frames_per_buffer=FRAME_SAMPLES,
        )

    def _token_bytes(self) -> bytes:
        return (getattr(self, "token", "") or "").encode("utf-8")

    # ---------- lifecycle ----------
    def start(
        self,
        room: str,
        user: str,
        mic_enabled: bool = False,
        token: Optional[str] = None,
        media_key: Optional[bytes] = None,
    ) -> None:
        self.room = room
        self.user = user
        if token is not None:
            self.token = token
        if media_key is not None:
            self.media_key = media_key
        self._alive = True
        self.mic_enabled = False
        self._agc_state = AGCState()

        # Open speaker stream safely; do not crash if no audio output device exists
        with self._spk_lock:
            if self._spk is None:
                try:
                    self._spk = self._open_speaker()
                except Exception as e:
                    self._spk = None
                    self._report_error(f"Speaker unavailable: {e}")

        # Open mic only if requested
        if mic_enabled:
            self.set_mic_enabled(True)

        # Send JOIN twice for fast, resilient UDP registration
        join_pkt = _pack(MSG_JOIN, self.room, self.user, 0, self._token_bytes())
        for _ in range(2):
            try:
                self.sock.sendto(join_pkt, (self.host, self.port))
            except Exception as e:
                self._report_error(f"JOIN error: {e}")
                break

        # threads
        self._tx_thread = threading.Thread(target=self._tx_loop, daemon=True)
        self._rx_thread = threading.Thread(target=self._rx_loop, daemon=True)
        self._tx_thread.start()
        self._rx_thread.start()

    def set_mic_enabled(self, enabled: bool) -> bool:
        """Enable/disable microphone transmission without stopping speaker/RX."""
        want = bool(enabled)
        with self._mic_lock:
            if not want:
                self.mic_enabled = False
                mic = self._mic
                self._mic = None
                if mic is not None:
                    try:
                        mic.stop_stream()
                    except Exception:
                        pass
                    try:
                        mic.close()
                    except Exception:
                        pass
                return False

            if self._mic is None:
                try:
                    self._mic = self._open_mic()
                    self._agc_state = AGCState()
                except Exception as e:
                    self._mic = None
                    self.mic_enabled = False
                    self._report_error(f"Microphone unavailable: {e}")
                    return False

            self.mic_enabled = True
            return True

    def stop(self) -> None:
        self._alive = False
        self.mic_enabled = False
        try:
            self.sock.sendto(
                _pack(MSG_LEAVE, self.room, self.user, 0, self._token_bytes()),
                (self.host, self.port),
            )
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

        current = threading.current_thread()
        for t in (self._tx_thread, self._rx_thread):
            if t is not None and t is not current and t.is_alive():
                t.join(timeout=0.5)
        self._tx_thread = None
        self._rx_thread = None

        with self._mic_lock:
            mic = self._mic
            self._mic = None
            if mic is not None:
                try:
                    mic.stop_stream()
                except Exception:
                    pass
                try:
                    mic.close()
                except Exception:
                    pass

        with self._spk_lock:
            spk = self._spk
            self._spk = None
            if spk is not None:
                try:
                    spk.stop_stream()
                except Exception:
                    pass
                try:
                    spk.close()
                except Exception:
                    pass

        with self._pa_lock:
            pa = self._pa
            self._pa = None
            if pa is not None:
                try:
                    pa.terminate()
                except Exception:
                    pass

    # ---------- loops ----------
    def _tx_loop(self) -> None:
        frame_interval = FRAME_MS / 1000.0
        next_keep = time.monotonic() + min(INITIAL_KEEPALIVE_DELAY, KEEPALIVE_INTERVAL)
        while self._alive:
            try:
                now = time.monotonic()
                if now >= next_keep:
                    self.sock.sendto(
                        _pack(MSG_KEEPALIVE, self.room, self.user, 0, self._token_bytes()),
                        (self.host, self.port),
                    )
                    next_keep = now + KEEPALIVE_INTERVAL

                if not self.mic_enabled or self._mic is None:
                    time.sleep(frame_interval)
                    continue

                frame = None
                with self._mic_lock:
                    mic = self._mic
                    if self.mic_enabled and mic is not None:
                        try:
                            frame = mic.read(FRAME_SAMPLES, exception_on_overflow=False)
                        except Exception as e:
                            self._report_error(f"Mic read error: {e}")
                            frame = None

                if not frame:
                    time.sleep(frame_interval)
                    continue

                agc_state = getattr(self, "_agc_state", None)
                if agc_state is None:
                    agc_state = AGCState()
                    self._agc_state = agc_state
                mic_gain = float(getattr(self, "mic_gain", DEFAULT_MIC_GAIN))
                agc_on = bool(getattr(self, "agc_enabled", True))
                try:
                    frame = process_mic_pcm(
                        frame,
                        state=agc_state,
                        mic_gain=mic_gain,
                        agc_enabled=agc_on,
                    )
                except Exception as e:
                    self._report_error(f"Mic audio processing error: {e}")

                self._seq = (self._seq + 1) & 0xFFFFFFFF
                payload = frame
                media_key = getattr(self, "media_key", None)
                if media_key is not None:
                    payload = aes_encrypt(
                        payload,
                        media_key,
                        aad=_media_aad(MSG_VOICE, self.room, self.user, self._seq),
                    )
                pkt = _pack(MSG_VOICE, self.room, self.user, self._seq, payload)
                self.sock.sendto(pkt, (self.host, self.port))

            except Exception as e:
                if not self._alive:
                    break
                self._report_error(f"TX error: {e}")
                time.sleep(frame_interval)

    def _rx_loop(self) -> None:
        while self._alive:
            try:
                data, _ = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except ConnectionResetError:
                if not self._alive:
                    break
                continue
            except OSError as e:
                if not self._alive:
                    break
                self._report_error(f"RX socket error: {e}")
                break
            except Exception as e:
                if not self._alive:
                    break
                self._report_error(f"RX socket error: {e}")
                break

            if not self._alive:
                break

            parsed = _parse(data)
            if not parsed:
                continue
            mtype, room, user, seq, payload = parsed
            if mtype != MSG_VOICE or room != self.room or user == self.user:
                continue

            if not payload:
                continue

            media_key = getattr(self, "media_key", None)
            if media_key is not None:
                try:
                    payload = aes_decrypt(
                        payload,
                        media_key,
                        aad=_media_aad(mtype, room, user, seq),
                    )
                except Exception:
                    continue
                if not payload:
                    continue

            vol = float(getattr(self, "volume_playback", DEFAULT_PLAYBACK_VOLUME))
            if abs(vol - 1.0) > 1e-6 and (len(payload) % SAMPLE_WIDTH) == 0:
                try:
                    payload = scale_playback_pcm(payload, vol)
                except Exception as e:
                    self._report_error(f"Volume scaling error: {e}")

            with self._spk_lock:
                spk = self._spk
                if spk is not None:
                    try:
                        spk.write(payload)
                    except Exception as e:
                        if self._alive:
                            self._report_error(f"Playback error: {e}")

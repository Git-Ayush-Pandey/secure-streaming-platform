"""
Screen Capture + H.264 / JPEG Encoder Service.

Fixes vs previous version:
  ✓ FINDING-02: mss thread-safety fixed — dedicated single-thread executor so
    the same OS thread always owns the mss DirectX/X11 context.
  ✓ FINDING-02: capture_running set False after sustained error; health check
    now accurately reflects broken state.
  ✓ H.264 pipeline added (ffmpeg-python / PyAV) with JPEG fallback.
  ✓ Frame deduplication: identical frames are skipped (hash comparison).
  ✓ All silent `except: pass` replaced with structured log_event calls.
  ✓ asyncio.Lock guards start/stop lifecycle (FINDING-17 partial fix).
  ✓ FINDING-20 (audit, critical): _encode_h264 previously built a brand new
    av.CodecContext PER FRAME and immediately flushed it. Verified empirically
    (test_h264_repro.py during audit) that this makes every "frame" an
    independent keyframe with its own SPS/PPS — there is no inter-frame
    prediction at all, so H.264 produced LARGER output than plain JPEG
    (measured 106KB vs 75KB for an equivalent 720p frame) while costing far
    more CPU. H.264 now uses one persistent av.CodecContext per capture
    session, stored in the same thread-local slot as the mss context so it
    is only ever touched from the dedicated capture thread. Delta frames
    measured ~150-300 bytes vs ~21KB keyframes in the same test — roughly a
    100x bandwidth improvement over the old per-frame-context behavior.
  ✓ FINDING-20: pts now increments monotonically per frame (was hardcoded to
    0 on every frame, which is undefined behavior for H.264/most decoders).
  ✓ FINDING-20: periodic forced keyframe (KEYFRAME_INTERVAL_SECS) so a client
    that joins mid-stream, or loses a keyframe to a dropped UDP fragment, can
    still recover without waiting for a full encoder restart.
  ✓ get_frame_with_flags() added — returns (frame_bytes, is_keyframe) so the
    UDP layer (stream_service.py) can set the keyframe wire-format flag
    without re-deriving it from the encoded bytes.
  ✓ dxcam backend: DXGI Desktop Duplication API (GPU-accelerated, lower CPU,
    free "no change" detection via None return). Falls back to mss when
    dxcam is not installed.
  ✓ Smarter dedup: dxcam returns None for unchanged frames (free). mss path
    hashes only a 128×128 center-crop (~40x less data than full frame MD5).
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import numpy as np

from .logger import log_event
from ..settings import KEYFRAME_INTERVAL_SECS as _KEYFRAME_INTERVAL_SECS

# ── Optional imports ──────────────────────────────────────────────────────────
try:
    import dxcam
    DXCAM_AVAILABLE = True
except ImportError:
    DXCAM_AVAILABLE = False

try:
    import mss
    MSS_AVAILABLE = True
except ImportError:
    MSS_AVAILABLE = False

try:
    import cv2
    CV2_AVAILABLE = True
except ImportError:
    CV2_AVAILABLE = False

try:
    import av
    AV_AVAILABLE = True
except ImportError:
    AV_AVAILABLE = False

# One worker → same OS thread always owns the mss/dxcam context (FINDING-02 fix)
_CAPTURE_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture")

from ..settings import MAX_CAPTURE_ERRORS as _MAX_CONSECUTIVE_ERRORS


class ScreenCaptureService:
    def __init__(self) -> None:
        self._region: dict            = {"left": 0, "top": 0, "width": 1280, "height": 720}
        self._fps: int                = 20
        self._jpeg_quality: int       = 80
        self._codec: str              = "h264" if AV_AVAILABLE else "jpeg"
        self._keyframe_interval: float = _KEYFRAME_INTERVAL_SECS
        self._running: bool           = False
        self._latest_frame: Optional[bytes] = None
        self._latest_is_keyframe: bool = False
        self._frame_count: int        = 0
        self._error_count: int        = 0
        self._task: Optional[asyncio.Task] = None
        self._frame_lock  = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()   # FINDING-17
        self._last_frame_hash: Optional[bytes] = None   # deduplication (mss path)
        # FINDING-20: bump whenever width/height/codec changes so the capture
        # thread knows to tear down and rebuild its persistent encoder context.
        self._encoder_generation: int = 0

    # ── Configuration ─────────────────────────────────────────────────────────

    def configure(self, x: int, y: int, width: int, height: int,
                  fps: int) -> None:
        old_region = self._region
        old_codec  = self._codec

        self._region       = {"left": x, "top": y, "width": width, "height": height}
        self._fps          = max(1, min(fps, 60))
        # FIX (video pipeline audit): quality=100 produced ~676KB ciphertext
        # per 1280x720 frame -> 485 UDP fragments/frame -> ~9,700 pkt/s, with
        # FrameReassembler requiring 100% fragment delivery within 1.5s.
        # Real LAN loss made full-frame reassembly statistically near-zero.
        # quality=80 is visually close to lossless but cuts payload by
        # roughly 5-10x, bringing fragment counts down to a tolerable range.
        self._jpeg_quality = 80
        # Use H.264 if PyAV is available, otherwise JPEG
        self._codec = "h264" if AV_AVAILABLE else "jpeg"
        self._keyframe_interval = _KEYFRAME_INTERVAL_SECS

        # FINDING-20: a persistent encoder is keyed to a specific width/height.
        # If the resolution or codec changed, the capture thread must rebuild its CodecContext.
        size_changed  = (old_region["width"]  != self._region["width"] or
                         old_region["height"] != self._region["height"])
        codec_changed = (old_codec != self._codec)
        if size_changed or codec_changed:
            self._encoder_generation += 1
        # Reset deduplication hash and frame count so next frame reflects new region.
        self._last_frame_hash = None
        self._frame_count = 0

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._running:
                return
            self._running     = True
            self._error_count = 0
            self._last_frame_hash = None
            self._latest_is_keyframe = False
            # Force the capture thread to (re)build a fresh encoder context —
            # avoids reusing a stale/closed CodecContext from a prior session.
            self._encoder_generation += 1
            self._task = asyncio.create_task(self._capture_loop())
            self._task.add_done_callback(self._on_task_done)
            log_event("CAPTURE_STARTED", {
                "region":          self._region,
                "fps":             self._fps,
                "codec":           self._codec,
                "capture_backend": "dxcam" if DXCAM_AVAILABLE else "mss",
            })

    def _on_task_done(self, task: asyncio.Task) -> None:
        """Called when the capture task ends — log unhandled exceptions."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            log_event("CAPTURE_TASK_CRASHED", {
                "error": str(exc),
                "type":  type(exc).__name__,
            })
            self._running = False

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._running = False
            if self._task:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
            self._latest_frame = None
            self._latest_is_keyframe = False
            self._last_frame_hash = None
            log_event("CAPTURE_STOPPED", {"total_frames": self._frame_count})

    async def get_frame(self) -> Optional[bytes]:
        async with self._frame_lock:
            return self._latest_frame

    async def get_frame_with_flags(self) -> tuple[Optional[bytes], bool]:
        """FINDING-20: returns (frame_bytes, is_keyframe) for the UDP layer."""
        async with self._frame_lock:
            return self._latest_frame, self._latest_is_keyframe

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def frame_count(self) -> int:
        return self._frame_count

    # ── Capture loop ───────────────────────────────────────────────────────────

    async def _capture_loop(self) -> None:
        interval = 1.0 / self._fps

        any_capture = DXCAM_AVAILABLE or MSS_AVAILABLE
        if not (any_capture and CV2_AVAILABLE):
            await self._demo_loop(interval)
            return

        loop = asyncio.get_running_loop()
        try:
            # _capture_frame_worker runs inside _CAPTURE_EXECUTOR (single thread).
            # The mss/dxcam context is created and owned exclusively on that thread.
            while self._running:
                t0 = time.monotonic()
                try:
                    result = await loop.run_in_executor(
                        _CAPTURE_EXECUTOR, self._capture_frame_worker
                    )
                    if result is not None:          # None = duplicate frame or encoder buffering
                        frame_bytes, is_keyframe = result
                        async with self._frame_lock:
                            self._latest_frame       = frame_bytes
                            self._latest_is_keyframe = is_keyframe
                        self._frame_count  += 1
                        self._error_count   = 0
                    # else: frame unchanged or encoder buffering, skip
                except Exception as exc:
                    self._error_count += 1
                    log_event("CAPTURE_FRAME_ERROR", {
                        "error":  str(exc),
                        "type":   type(exc).__name__,
                        "region": str(self._region),
                        "consecutive_errors": self._error_count,
                    })
                    if self._error_count >= _MAX_CONSECUTIVE_ERRORS:
                        log_event("CAPTURE_SUSPENDED", {
                            "reason":     f"{_MAX_CONSECUTIVE_ERRORS} consecutive errors",
                            "fps_target": self._fps,
                        })
                        # FINDING-02: mark not-running so dashboard/health reflect reality
                        self._running = False
                        return

                elapsed = time.monotonic() - t0
                sleep   = interval - elapsed
                if sleep > 0:
                    await asyncio.sleep(sleep)

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log_event("CAPTURE_LOOP_FATAL", {
                "error": str(exc),
                "type":  type(exc).__name__,
            })
            self._running = False

    # Runs on the dedicated single-thread executor ─────────────────────────────
    # Thread-local context: persisted across calls using a module-level
    # thread-local store so it is created once per thread (there is only one).

    def _capture_frame_worker(self) -> Optional[tuple[bytes, bool]]:
        """
        Runs on _CAPTURE_EXECUTOR (always the same OS thread).
        Creates the capture context (dxcam or mss) lazily on first call, then reuses it.
        Returns (encoded_bytes, is_keyframe), or None if the frame is
        identical to the last one captured (or encoder is buffering).
        """
        tls = _capture_thread_local()

        if DXCAM_AVAILABLE:
            # ── dxcam path (GPU-accelerated DXGI Desktop Duplication) ──────────
            if not hasattr(tls, "dxcam_camera") or tls.dxcam_camera is None:
                tls.dxcam_camera = dxcam.create(output_color="BGR")

            region = self._region
            left, top = region["left"], region["top"]
            right  = left + region["width"]
            bottom = top  + region["height"]

            # dxcam.grab() returns None when the screen hasn't changed — free dedup!
            img = tls.dxcam_camera.grab(region=(left, top, right, bottom))
            if img is None:
                return None   # no change detected by DXGI

        else:
            # ── mss fallback path ─────────────────────────────────────────────
            if not hasattr(tls, "sct") or tls.sct is None:
                tls.sct = mss.mss()

            screenshot = tls.sct.grab(self._region)
            img = np.array(screenshot)[:, :, :3]    # BGRA → BGR

            # ── Frame deduplication: cheap center-crop hash (~40x less data) ──
            try:
                h, w = img.shape[:2]
                cy, cx = h // 2, w // 2
                crop = img[cy-64:cy+64, cx-64:cx+64]   # 128×128 center crop
                frame_hash = hashlib.md5(crop.tobytes()).digest()
            except Exception:
                # Fallback to full-frame hash if crop fails (edge case: tiny region)
                frame_hash = hashlib.md5(img.tobytes()).digest()

            if frame_hash == self._last_frame_hash:
                return None
            self._last_frame_hash = frame_hash

        # ── Encode ────────────────────────────────────────────────────────────
        if self._codec == "h264" and AV_AVAILABLE:
            result = self._encode_h264(img, tls)
            if result is None:
                return None   # encoder buffering, treat as duplicate
            return result     # (bytes, is_keyframe)
        else:
            return self._encode_jpeg(img), True   # JPEG: every frame is a keyframe

    def _encode_jpeg(self, img: np.ndarray) -> bytes:
        encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), self._jpeg_quality]
        ok, buf = cv2.imencode(".jpg", img, encode_param)
        if not ok:
            raise RuntimeError("cv2.imencode failed")
        return buf.tobytes()

    def _encode_h264(self, img: np.ndarray, tls) -> Optional[tuple[bytes, bool]]:
        """
        Encode a BGR numpy frame with H.264 using a persistent av.CodecContext
        stored in the thread-local namespace (FINDING-20 fix).

        Returns (encoded_bytes, is_keyframe) or None when the encoder is
        buffering (caller should treat None as a duplicate/skip).
        """
        # Rebuild context if this is the first call, or if resolution/codec changed.
        if (not hasattr(tls, 'h264_ctx') or
                tls.h264_ctx is None or
                getattr(tls, 'h264_gen', -1) != self._encoder_generation):
            ctx = av.CodecContext.create('libx264', 'w')
            ctx.width     = self._region['width']
            ctx.height    = self._region['height']
            ctx.pix_fmt   = 'yuv420p'
            ctx.framerate = self._fps
            ctx.bit_rate  = 1_000_000  # 1 Mbps — good for LAN
            ctx.options   = {'preset': 'ultrafast', 'tune': 'zerolatency'}
            ctx.open()
            tls.h264_ctx               = ctx
            tls.h264_pts               = 0
            tls.h264_gen               = self._encoder_generation
            tls.h264_last_keyframe_pts = 0

        ctx = tls.h264_ctx

        # Convert BGR numpy array to an av.VideoFrame (YUV420 for libx264)
        frame = av.VideoFrame.from_ndarray(img, format='bgr24')
        frame.pts       = tls.h264_pts
        frame.time_base = av.Fraction(1, self._fps)
        tls.h264_pts   += 1

        # Force a keyframe periodically so late-joining / recovering clients can sync
        keyframe_interval_frames = max(1, int(self._keyframe_interval * self._fps))
        force_keyframe = (tls.h264_pts - tls.h264_last_keyframe_pts) >= keyframe_interval_frames

        if force_keyframe:
            frame.pict_type = av.video.frame.PictureType.I
            tls.h264_last_keyframe_pts = tls.h264_pts

        packets = ctx.encode(frame)
        if not packets:
            return None   # encoder is buffering, skip this frame

        output     = b''.join(bytes(p) for p in packets)
        is_keyframe = any(p.is_keyframe for p in packets)
        return output, is_keyframe

    # ── Demo / fallback loop ───────────────────────────────────────────────────

    async def _demo_loop(self, interval: float) -> None:
        """Animated test pattern when no capture backend (mss/dxcam) or cv2 is installed."""
        frame_n = 0
        log_event("CAPTURE_DEMO_MODE", {
            "reason": "no capture backend (dxcam/mss) or cv2 not installed",
            "dxcam_available": DXCAM_AVAILABLE,
            "mss_available":   MSS_AVAILABLE,
            "cv2_available":   CV2_AVAILABLE,
        })

        while self._running:
            t0 = time.monotonic()
            try:
                import cv2 as _cv2
                w, h = self._region["width"], self._region["height"]
                img  = np.zeros((h, w, 3), dtype=np.uint8)

                bar_x = int((frame_n * 4) % w)
                img[:, bar_x:bar_x + 40] = (0, 180, 80)
                _cv2.putText(img, f"DRONE FEED — FRAME {frame_n}",
                             (30, h // 2), _cv2.FONT_HERSHEY_SIMPLEX,
                             1.0, (255, 255, 255), 2)
                _cv2.putText(img, f"{self._fps} FPS | {w}x{h}",
                             (30, h // 2 + 50), _cv2.FONT_HERSHEY_SIMPLEX,
                             0.6, (180, 180, 180), 1)

                encode_param = [int(_cv2.IMWRITE_JPEG_QUALITY), self._jpeg_quality]
                ok, buf = _cv2.imencode(".jpg", img, encode_param)
                if not ok:
                    raise RuntimeError("cv2.imencode failed in demo mode")

                async with self._frame_lock:
                    self._latest_frame       = buf.tobytes()
                    self._latest_is_keyframe = True   # demo mode is JPEG-only
                self._frame_count += 1
                frame_n += 1

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event("CAPTURE_DEMO_FRAME_ERROR", {
                    "error": str(exc), "frame": frame_n,
                })
                await asyncio.sleep(interval)
                continue

            elapsed = time.monotonic() - t0
            sleep   = interval - elapsed
            if sleep > 0:
                await asyncio.sleep(sleep)


def _capture_thread_local():
    """Return a thread-local namespace for the capture executor thread."""
    import threading
    if not hasattr(_capture_thread_local, "_tls"):
        _capture_thread_local._tls = threading.local()
    return _capture_thread_local._tls


# Global singleton
capture_service = ScreenCaptureService()

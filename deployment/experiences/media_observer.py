"""Private CPU-only hub observer. Never requests client camera activation."""

import base64
import io
import json
import select
import sys
import time

_FRESH_US = 2_000_000
_MAX_PIXELS = 16_777_216
_IDLE_SECONDS = 15


def jpeg_frame(frame):
    """Encode a bounded thumbnail from an existing packed hub frame."""
    import numpy as np
    from PIL import Image

    width, height = frame.width, frame.height
    if (
        not isinstance(width, int)
        or not isinstance(height, int)
        or not 1 <= width <= 8192
        or not 1 <= height <= 8192
        or width * height > _MAX_PIXELS
    ):
        raise ValueError("Unsupported received video dimensions")
    fmt = int(frame.fmt)
    channels = {2: 3, 3: 4, 4: 4}.get(fmt)
    expected = width * height * channels if channels else width * height * 3 // 2
    if fmt not in (0, 1, 2, 3, 4) or len(frame.data) != expected:
        raise ValueError("Unsupported received video pixel layout")
    data = np.frombuffer(frame.data, dtype=np.uint8)
    step = max(1, (width + 319) // 320, (height + 179) // 180)
    if channels:
        pixels = data.reshape(height, width, channels)[::step, ::step, :3]
        if fmt == 4:
            pixels = pixels[:, :, ::-1]
        image = Image.fromarray(pixels, "RGB")
    else:
        if width % 2 or height % 2:
            raise ValueError("Unsupported odd YUV frame dimensions")
        y_size = width * height
        ys, xs = np.arange(0, height, step), np.arange(0, width, step)
        y = data[:y_size].reshape(height, width)[np.ix_(ys, xs)]
        if fmt == 0:
            size = y_size // 4
            u = data[y_size : y_size + size].reshape(height // 2, width // 2)
            v = data[y_size + size :].reshape(height // 2, width // 2)
        else:
            uv = data[y_size:].reshape(height // 2, width // 2, 2)
            u, v = uv[:, :, 0], uv[:, :, 1]
        # Match the hub tools' limited-range BT.601 conversion, after sampling.
        y = y.astype(np.float32) - 16
        u = u[np.ix_(ys // 2, xs // 2)].astype(np.float32) - 128
        v = v[np.ix_(ys // 2, xs // 2)].astype(np.float32) - 128
        rgb = np.stack(
            (
                1.164 * y + 1.596 * v,
                1.164 * y - 0.392 * u - 0.813 * v,
                1.164 * y + 2.017 * u,
            ),
            axis=2,
        )
        image = Image.fromarray(np.clip(rgb, 0, 255).astype(np.uint8), "RGB")
    image.thumbnail((320, 180))
    target = io.BytesIO()
    image.save(target, format="JPEG", quality=65)
    encoded = target.getvalue()
    if len(encoded) > 128 * 1024:
        raise ValueError("Received video preview is too large")
    return encoded


class Observer:
    def __init__(self, pub, push):
        import zmq
        import xr_ai_hub as sdk

        self.zmq, self.sdk = zmq, sdk
        self.context = zmq.Context()
        self.sub = self.context.socket(zmq.SUB)
        self.sub.setsockopt(zmq.RCVHWM, 16)
        self.sub.setsockopt(zmq.MAXMSGSIZE, 4096)
        # VIDEO's SDK subscription also receives pixels requested by other agents.
        # Metadata-only observation deliberately excludes video_data subscriptions.
        for prefix in (b"video.", b"participant"):
            self.sub.setsockopt(zmq.SUBSCRIBE, prefix)
        self.sub.connect(pub)
        self.push = self.context.socket(zmq.PUSH)
        self.push.setsockopt(zmq.SNDHWM, 2)
        self.push.setsockopt(zmq.SNDTIMEO, 100)
        self.push.connect(push)
        self.pub, self.frames = pub, {}

    def _receive(self):
        for _ in range(128):
            if not self.sub.poll(0):
                break
            parts = self.sub.recv_multipart()
            if len(parts) != 2:
                continue
            try:
                kind, message = self.sdk.decode(parts[1])
                if kind == self.sdk.MsgType.PARTICIPANT_EVENT and not message.joined:
                    self.frames.pop(message.participant_id, None)
                elif kind == self.sdk.MsgType.FRAME_SIGNAL:
                    age = time.time_ns() // 1000 - message.pts_us
                    if (
                        0 <= age <= _FRESH_US
                        and 0 < message.width <= 8192
                        and 0 < message.height <= 8192
                        and len(message.participant_id) <= 160
                    ):
                        self.frames[message.participant_id] = message
                        if len(self.frames) > 16:
                            del self.frames[next(iter(self.frames))]
            except (ValueError, TypeError, KeyError, AttributeError):
                continue

    def status(self):
        self._receive()
        now = time.time_ns() // 1000
        return dict(
            participants=[
                dict(
                    id=pid,
                    track_id=signal.track_id,
                    receiving=0 <= now - signal.pts_us <= _FRESH_US,
                    age_ms=max(0, (now - signal.pts_us) // 1000),
                    width=signal.width,
                    height=signal.height,
                )
                for pid, signal in self.frames.items()
            ]
        )

    def frame(self, participant, track_id):
        if not isinstance(participant, str) or not 1 <= len(participant) <= 160:
            raise ValueError("Choose one video participant")
        self._receive()
        signal = self.frames.get(participant)
        if signal is not None and signal.track_id != track_id:
            raise ValueError("Video source changed; enable preview again")
        if (
            signal is None
            or not 0 <= time.time_ns() // 1000 - signal.pts_us <= _FRESH_US
        ):
            raise ValueError("No recent received video for this participant")
        pixels = self.context.socket(self.zmq.SUB)
        pixels.setsockopt(self.zmq.RCVHWM, 1)
        pixels.setsockopt(self.zmq.MAXMSGSIZE, _MAX_PIXELS * 4 + 4096)
        topic = f"video_data.{participant}.{signal.track_id}".encode()
        pixels.setsockopt(self.zmq.SUBSCRIBE, topic)
        pixels.connect(self.pub)
        try:
            # Retry the passive snapshot request across the SUB slow-joiner window.
            deadline = time.monotonic() + 0.8
            while time.monotonic() < deadline:
                self.push.send(
                    self.sdk.encode(
                        self.sdk.MsgType.FRAME_REQUEST,
                        self.sdk.FrameRequest(
                            participant_id=participant, track_id=signal.track_id
                        ),
                    )
                )
                if not pixels.poll(80):
                    continue
                parts = pixels.recv_multipart()
                if len(parts) != 2 or parts[0] != topic:
                    continue
                kind, frame = self.sdk.decode(parts[1])
                if (
                    kind != self.sdk.MsgType.FRAME_DATA
                    or frame.participant_id != participant
                    or frame.track_id != signal.track_id
                    or frame.seq < signal.seq
                    or not 0 <= time.time_ns() // 1000 - frame.pts_us <= _FRESH_US
                ):
                    continue
                encoded = jpeg_frame(frame)
                return dict(
                    jpeg=base64.b64encode(encoded).decode(),
                    participant_id=participant,
                    track_id=frame.track_id,
                    pts_us=frame.pts_us,
                    seq=frame.seq,
                    width=frame.width,
                    height=frame.height,
                )
            raise ValueError("Received video frame is unavailable")
        finally:
            pixels.close(linger=0)

    def close(self):
        self.sub.close(linger=0)
        self.push.close(linger=0)
        self.context.term()


def run(pub, push):
    observer = Observer(pub, push)
    try:
        idle = time.monotonic() + _IDLE_SECONDS
        while time.monotonic() < idle:
            observer._receive()
            if not select.select([sys.stdin], [], [], 0.1)[0]:
                continue
            line = sys.stdin.buffer.readline(2049)
            if not line or len(line) > 2048:
                break
            idle = time.monotonic() + _IDLE_SECONDS
            try:
                request = json.loads(line)
                action = request.get("action")
                if action == "status":
                    result = observer.status()
                elif action == "frame":
                    result = observer.frame(
                        request.get("participant"), request.get("track_id")
                    )
                else:
                    raise ValueError("Unsupported video observer request")
            except (ValueError, TypeError, KeyError, OSError, ImportError) as exc:
                result = dict(error=str(exc))
            print(json.dumps(result), flush=True)
            del result
    finally:
        observer.close()


if __name__ == "__main__":
    run(*sys.argv[1:])

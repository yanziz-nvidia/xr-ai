"""Own one local, passive media observer; pixels are requested only explicitly."""

import base64
import hashlib
import json
import os
import re
import select
import subprocess
import threading
import time
from pathlib import Path

import yaml

_RESPONSE_LIMIT = 200_000
_JPEG_LIMIT = 128 * 1024


class PreviewRateLimited(ValueError):
    """The shared passive sampling budget is exhausted; retry later."""


class Media:
    def __init__(self, state, observer):
        self.state, self.observer = Path(state), Path(observer)
        self.lock = threading.Lock()
        self.child, self.key = None, None
        self.last_request = 0

    def _identity(self):
        root = Path((self.state / "runtime-root").read_text().strip())
        run = (self.state / "sample.run").read_text().strip()
        sample = (self.state / "sample.current").read_text().strip()
        if (
            not root.is_absolute()
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", sample)
            or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", run)
        ):
            raise ValueError("No active sample for video observation")
        interpreter = root / "agent-samples" / sample / "worker/.venv/bin/python"
        if not interpreter.is_file():
            raise ValueError("Sample worker environment is not ready")
        raw = (self.state / "hub.yaml").read_bytes()
        if len(raw) > 65536:
            raise ValueError("Hub configuration is too large")
        config = yaml.safe_load(raw) or {}
        if not isinstance(config, dict):
            raise ValueError("Invalid hub configuration")
        addresses = [
            config.get(key, default)
            for key, default in (
                ("hub_sub_addr", "ipc:///tmp/xr_hub_pub"),
                ("hub_push_addr", "ipc:///tmp/xr_hub_in"),
            )
        ]
        if any(
            not isinstance(value, str)
            or not value.startswith("ipc:///")
            or "\0" in value
            or len(value) > 256
            for value in addresses
        ):
            raise ValueError("Video observer requires local IPC hub addresses")
        return (
            str(root),
            run,
            sample,
            hashlib.sha256(raw).hexdigest(),
            str(interpreter),
        ), addresses

    def _stop(self):
        child, self.child = self.child, None
        self.key = None
        if child is not None:
            try:
                child.stdin.close()
            except OSError:
                pass
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                child.terminate()
                try:
                    child.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=1)
            child.stdout.close()

    def close(self):
        with self.lock:
            self._stop()

    def _rpc(self, action, participant, running, *, run_id="", sample="", track_id=""):
        if not running:
            self._stop()
            raise ValueError("Sample is stopped")
        key, addresses = self._identity()
        if action == "frame" and (key[1] != run_id or key[2] != sample):
            raise ValueError("Video source changed; enable preview again")
        if key != self.key or self.child is None or self.child.poll() is not None:
            self._stop()
            self.child = subprocess.Popen(
                [key[-1], "-u", str(self.observer), *addresses],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            self.key = key
        request = (
            json.dumps(
                dict(action=action, participant=participant, track_id=track_id)
            ).encode()
            + b"\n"
        )
        try:
            self.child.stdin.write(request)
            self.child.stdin.flush()
            response, deadline = b"", time.monotonic() + 2
            while b"\n" not in response:
                remaining = deadline - time.monotonic()
                if (
                    remaining <= 0
                    or not select.select(
                        [self.child.stdout], [], [], max(0, remaining)
                    )[0]
                ):
                    raise ValueError("Video observer timed out")
                chunk = os.read(
                    self.child.stdout.fileno(),
                    min(65536, _RESPONSE_LIMIT + 1 - len(response)),
                )
                if not chunk or len(response) + len(chunk) > _RESPONSE_LIMIT:
                    raise ValueError("Invalid video observer response")
                response += chunk
            result = json.loads(response)
            if not isinstance(result, dict) or self._identity()[0] != key:
                raise ValueError("Video source changed; retry")
            if result.get("error"):
                raise ValueError(str(result["error"]))
            return result | dict(run_id=key[1], sample=key[2])
        except (OSError, ValueError, subprocess.SubprocessError):
            self._stop()
            raise

    def status(self, *, running):
        with self.lock:
            try:
                result = self._rpc("status", "", running)
                result.pop("jpeg", None)
                return result | dict(available=True)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self._stop()
                return dict(
                    available=False,
                    participants=[],
                    error=str(exc),
                    run_id="",
                    sample="",
                )

    def frame(self, participant, *, run_id, sample, track_id, running):
        if (
            not isinstance(participant, str)
            or not 1 <= len(participant) <= 160
            or any(c in participant for c in "\0\r\n")
        ):
            raise ValueError("Choose one video participant")
        if any(
            not isinstance(value, str)
            or not 1 <= len(value) <= 160
            or any(c in value for c in "\0\r\n")
            for value in (run_id, sample, track_id)
        ):
            raise ValueError("Preview requires an exact run, sample, and camera track")
        with self.lock:
            if not running:
                self._stop()
                raise ValueError("Sample is stopped")
            try:
                key = self._identity()[0]
            except (OSError, ValueError):
                self._stop()
                raise
            if key[1] != run_id or key[2] != sample:
                raise ValueError("Video source changed; enable preview again")
            if key != self.key:
                self._stop()
            now = time.monotonic()
            if now - self.last_request < 0.5:
                raise PreviewRateLimited("Preview is limited to two samples per second")
            self.last_request = now
            result = self._rpc(
                "frame",
                participant,
                running,
                run_id=run_id,
                sample=sample,
                track_id=track_id,
            )
            encoded = result.pop("jpeg", "")
            if not isinstance(encoded, str):
                self._stop()
                raise ValueError("Invalid video preview")
            jpeg = base64.b64decode(encoded, validate=True)
            if (
                not jpeg.startswith(b"\xff\xd8")
                or len(jpeg) > _JPEG_LIMIT
                or result.get("participant_id") != participant
                or result.get("track_id") != track_id
            ):
                self._stop()
                raise ValueError("Invalid video preview")
            stamp = result.get("pts_us")
            if not isinstance(stamp, int) or isinstance(stamp, bool):
                self._stop()
                raise ValueError("Invalid received video timestamp")
            age = time.time_ns() // 1000 - stamp
            if not 0 <= age <= 2_000_000:
                raise ValueError("Received video frame is stale")
            return jpeg, result

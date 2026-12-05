# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tab-scoped control lease for local deployment; not an authentication boundary."""

import os
import secrets
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from activity import Activity
from media import Media, PreviewRateLimited


class Control:
    def __init__(self):
        self.lock = threading.Lock()
        self.controller, self.deadline, self.operation = "", 0, ""

    @property
    def busy(self):
        return bool(self.operation)

    def control(self, token, action="status"):
        # Releasing the lease never releases an in-flight operation's exclusion.
        with self.lock:
            now = time.monotonic()
            if not self.busy and now >= self.deadline:
                self.controller = ""
            mine = bool(token) and token == self.controller
            if action == "done":
                if not token or token != self.operation:
                    raise PermissionError("Operation ownership mismatch")
                self.operation = ""
                if mine:
                    self.deadline = now + 60
            elif action != "status":
                if action == "take" and not self.controller and not token:
                    self.controller = token = secrets.token_hex(24)
                    mine = True
                if not mine:
                    raise PermissionError(
                        "Take control first; another session may be controlling"
                    )
                if action == "run" and self.busy:
                    raise PermissionError("Action in progress")
                if action == "release":
                    self.controller, mine = "", False
                if action == "run":
                    self.operation = token
                self.deadline = now + 60
            value = dict(mine=mine, locked=bool(self.controller), busy=self.busy)
            if action == "take":
                value["token"] = token
            return value


def local_chooser(chooser, handler):
    """Extend the shared HTTP service only for the local installation."""

    class LocalHandler(handler):
        def end_headers(self):
            for name, value in getattr(self, "video_headers", {}).items():
                self.send_header(name, value)
            self.video_headers = {}
            super().end_headers()

        def do_GET(self):
            route = urlparse(self.path).path
            if route in {"/api/video", "/api/video/frame"}:
                if route.endswith("/frame") and not self.valid_request():
                    return self.send(
                        dict(error="Marked same-origin preview request required"), 403
                    )
                running = self.server.status()["state"] in {"starting", "ready"}
                if route == "/api/video":
                    return self.send(self.server.media.status(running=running))
                query = parse_qs(urlparse(self.path).query)
                participant = query.get("participant", [""])[0]
                try:
                    jpeg, metadata = self.server.media.frame(
                        participant,
                        running=running,
                        run_id=query.get("run", [""])[0],
                        sample=query.get("sample", [""])[0],
                        track_id=query.get("track", [""])[0],
                    )
                    self.video_headers = {
                        "X-XR-AI-Run": metadata["run_id"],
                        "X-XR-AI-Sample": metadata["sample"],
                        "X-XR-AI-Track": metadata["track_id"],
                        "X-XR-AI-Frame-Age": str(
                            max(
                                0, (time.time_ns() // 1000 - metadata["pts_us"]) // 1000
                            )
                        ),
                    }
                    return self.send(jpeg, mime="image/jpeg")
                except PreviewRateLimited as exc:
                    self.video_headers = {"Retry-After": "1"}
                    return self.send(dict(error=str(exc)), 429)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    return self.send(dict(error=str(exc)), 503)
            if route == "/activity.js":
                return self.send(
                    self.server.activity_script, mime="text/javascript; charset=utf-8"
                )
            if route == "/api/activity":
                try:
                    return self.send(
                        self.server.activity.snapshot(
                            self.server.state,
                            running=self.server.status()["state"]
                            in {"starting", "ready"},
                        )
                    )
                except (OSError, ValueError) as exc:
                    return self.send(dict(error=str(exc)), 503)
            if route == "/api/control":
                return self.send(
                    self.server.control(self.headers.get("X-XR-AI-Control", ""))
                )
            return super().do_GET()

        def do_POST(self):
            route = urlparse(self.path).path
            if not self.valid_request():
                return super().do_POST()
            token = self.headers.get("X-XR-AI-Control", "")
            try:
                if route in {"/api/control", "/api/control/release"}:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 <= length <= 4096 or self.headers.get("Transfer-Encoding"):
                        return self.send(dict(error="invalid request size"), 413)
                    self.rfile.read(length)
                    return self.send(
                        self.server.control(
                            token, "release" if route.endswith("/release") else "take"
                        )
                    )
                self.server.control(token, "run")
            except PermissionError as exc:
                return self.send(dict(error=str(exc)), 409)
            except ValueError as exc:
                return self.send(dict(error=str(exc)), 400)
            try:
                if route == "/api/start":
                    return self.deploy()
                return super().do_POST()
            finally:
                self.server.control(token, "done")

        def deploy(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= 4096 or self.headers.get("Transfer-Encoding"):
                    return self.send(dict(error="invalid request size"), 413)
                form = parse_qs(
                    self.rfile.read(length).decode(), keep_blank_values=True
                )
                result = subprocess.run(
                    ["bash", self.server.app, "start", form.get("sample", [""])[0]],
                    capture_output=True,
                    text=True,
                    timeout=120,
                    env=os.environ
                    | {
                        "HF_TOKEN": form.get("h", [""])[0],
                    },
                )
                return self.send(
                    {
                        "error"
                        if result.returncode
                        else "message": result.stderr.strip()
                        or result.stdout.strip()
                        or "done"
                    },
                    409 if result.returncode else 200,
                )
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                return self.send(dict(error=str(exc)), 400)

    class LocalChooser(chooser):
        def __init__(self, app, page, state, port):
            super().__init__(app, page, state, port, handler=LocalHandler)
            self.lease = Control()
            self.activity = Activity()
            self.media = Media(state, Path(page).with_name("media_observer.py"))
            self.activity_script = Path(page).with_name("activity.js").read_bytes()
            style = self.page.split(b"<style>", 1)[1].split(b"</style>", 1)[0]
            script = self.page.split(b"<script>", 1)[1].split(b"</script>", 1)[0]
            script = script.replace(
                b"/* LOCAL_CONTROL */", Path(page).with_name("control.js").read_bytes()
            )
            self.page = (
                Path(page)
                .with_name("local.html")
                .read_bytes()
                .replace(b"/* SHARED_STYLE */", style)
                .replace(b"/* SHARED_SCRIPT */", script)
            )

        def control(self, token, action="status"):
            return self.lease.control(token, action)

        def server_close(self):
            if hasattr(self, "media"):
                self.media.close()
            super().server_close()

    return LocalChooser

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Private chooser HTTP backend; not an XR AI runtime service."""

import hashlib
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


proxy = build_opener(ProxyHandler({}), NoRedirect)


class Chooser(ThreadingHTTPServer):
    def __init__(self, app, page, state, port, handler=None):
        self.app, self.page, self.state = str(app), Path(page).read_bytes(), Path(state)
        self.cache, self.updated, self.cache_key = {}, 0, ""
        self.cache_lock = threading.Lock()
        bind = os.environ.get("XR_AI_UI_BIND") or "127.0.0.1"
        mode = os.environ.get("XR_AI_UI_AUTH") or "none"
        trusted = os.environ.get("XR_AI_TRUST_PROXY") == "1"
        if mode not in {"proxy", "none"} or (mode == "proxy" and not trusted):
            raise ValueError("check XR_AI_UI_AUTH and XR_AI_TRUST_PROXY")
        if bind not in {"127.0.0.1", "::1"} and not os.environ.get("XR_AI_UI_AUTH"):
            raise ValueError("public binding requires proxy or XR_AI_UI_AUTH=none")
        self.address_family = socket.AF_INET6 if ":" in bind else socket.AF_INET
        super().__init__((bind, int(port)), handler or Handler)

    def read(self, name):
        try:
            return (self.state / name).read_text().splitlines()[0]
        except (OSError, IndexError):
            return ""

    def redact(self, text):
        secret = self.read("hf")
        if secret:
            text = text.replace(secret, "[REDACTED]")
        return re.sub(r"hf_[A-Za-z0-9]+", "[REDACTED]", text)

    def status(self):
        pid = self.read("sample.pid")
        try:
            running = int(pid) > 0 and os.kill(int(pid), 0) is None
        except (ValueError, OSError):
            running = False
        run_id = self.read("sample.run")
        ready = bool(run_id) and self.read("sample.ready") == run_id
        health = self.read("sample.health")
        details = {}
        if running and health not in {"", "0"}:
            ready = False
            if health.isdigit() and 1 <= int(health) <= 65535:
                try:
                    with proxy.open(
                        f"http://127.0.0.1:{health}/healthz", timeout=0.5
                    ) as response:
                        details = json.loads(response.read(16384))
                        ready = (
                            response.status == 200
                            and isinstance(details, dict)
                            and details.get("status") == "ready"
                        )
                except (OSError, ValueError):
                    pass
        # Scan independently of the bounded UI tail: first access can be hours later.
        if running and not ready and health in {"", "0"}:
            marker, pending = b"XR_AI_SAMPLE_START", b""
            try:
                with (self.state / "sample.log").open("rb") as stream:
                    while chunk := stream.read(65536):
                        pending += chunk
                        if marker in pending:
                            if marker == b"All processes ready":
                                ready = True
                                break
                            pending = pending.partition(marker)[2]
                            marker = b"All processes ready"
                            if marker in pending:
                                ready = True
                                break
                        pending = pending[-(len(marker) - 1) :]
            except OSError:
                pass
            if ready:
                (self.state / "sample.ready").write_text(run_id)
        status = (
            ("ready" if ready else "starting")
            if running
            else (
                "failed"
                if pid and self.read("sample.exit") not in {"", "0"}
                else "stopped"
            )
        )
        return dict(
            sample=self.read("sample.current"),
            models=bool(self.read("models.active")),
            state=status,
            anonymous=not bool(self.read("hf")),
            health=details,
        )

    def inventory(self):
        key = self.read("runtime-root")
        with self.cache_lock:
            if self.cache_key != key or time.monotonic() - self.updated > 30:
                result = subprocess.run(
                    ["bash", self.app, "catalog"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if result.returncode:
                    raise ValueError(result.stderr.strip() or "catalog failed")
                self.cache, self.updated, self.cache_key = (
                    json.loads(result.stdout),
                    time.monotonic(),
                    key,
                )
            value = dict(self.cache)
        value.update(
            public_host=self.read("public-ip"), revision=self.read("runtime-ref")
        )
        try:
            der = ssl.PEM_cert_to_DER_cert(
                (Path.home() / ".local/share/xr-ai/root-ca.crt").read_text()
            )
            value["root_ca_sha256"] = ":".join(
                re.findall("..", hashlib.sha256(der).hexdigest().upper())
            )
        except (OSError, ValueError):
            value["root_ca_sha256"] = ""
        return value

    def sources(self):
        values = {"combined": ("Combined", self.state / "sample.log")}
        run_id = self.read("sample.run")
        if re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", run_id):
            for path in sorted((self.state / "logs").glob(f"log_*_{run_id}/*.log")):
                values[path.relative_to(self.state / "logs").as_posix()] = (
                    path.stem,
                    path,
                )
        return values


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def send(self, value, status=200, mime="application/json"):
        payload = (
            value
            if isinstance(value, bytes)
            else self.server.redact(json.dumps(value)).encode()
        )
        self.send_response(status)
        for name, content in {
            "Content-Type": mime,
            "Content-Length": str(len(payload)),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }.items():
            self.send_header(name, content)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        route, query = urlparse(self.path).path, parse_qs(urlparse(self.path).query)
        try:
            if route == "/":
                return self.send(self.server.page, mime="text/html; charset=utf-8")
            if route == "/api/status":
                return self.send(
                    dict(
                        inventory=self.server.inventory(), process=self.server.status()
                    )
                )
            if route == "/api/logs":
                return self.send(
                    dict(
                        sources=[
                            dict(id=key, name=name)
                            for key, (name, _) in self.server.sources().items()
                        ]
                    )
                )
            if route == "/api/log":
                source = self.server.sources().get(query.get("id", ["combined"])[0])
                if not source:
                    return self.send(dict(error="unknown log source"), 404)
                path = source[1]
                size = path.stat().st_size if path.exists() else 0
                offset = max(0, int(query.get("offset", [max(0, size - 80000)])[0]))
                if offset > size:
                    offset = 0
                with (
                    path.open("rb") if path.exists() else open(os.devnull, "rb")
                ) as stream:
                    stream.seek(offset)
                    data = stream.read(65536)
                    return self.send(
                        dict(
                            text=data.decode(errors="replace"),
                            offset=stream.tell(),
                            size=size,
                        )
                    )
            if route in {"/events", "/e", "/api/events", "/app.js", "/style.css"}:
                path = {"/events": "/", "/e": "/healthz"}.get(route, route)
                with proxy.open(
                    "http://127.0.0.1:8092"
                    + path
                    + ("?" + urlparse(self.path).query if query else ""),
                    timeout=1,
                ) as response:
                    return self.send(
                        self.server.redact(response.read(1048576).decode()).encode(),
                        mime=response.headers["Content-Type"],
                    )
            self.send(dict(error="not found"), 404)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self.send(dict(error=str(exc)), 503)

    def valid_request(self):
        return self.headers.get("X-XR-AI-Request") == "1" and not (
            self.headers.get("Origin")
            and urlparse(self.headers["Origin"]).netloc != self.headers.get("Host")
        )

    def do_POST(self):
        if not self.valid_request():
            return self.send(
                dict(error="cross-origin or unmarked request rejected"), 403
            )
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 4096 or self.headers.get("Transfer-Encoding"):
                return self.send(dict(error="invalid request size"), 413)
            form = parse_qs(self.rfile.read(length).decode())
            route = urlparse(self.path).path
            if route == "/api/start":
                args = ["start", form.get("sample", [""])[0]]
            elif route == "/api/commit":
                args = ["commit", form.get("c", [""])[0]]
            elif route == "/api/stop":
                args = ["forget-token" if form.get("forget") == ["1"] else "stop"]
            else:
                return self.send(dict(error="not found"), 404)
            result = subprocess.run(
                ["bash", self.server.app, *args],
                capture_output=True,
                text=True,
                timeout=120,
                env=os.environ | {"HF_TOKEN": form.get("h", [""])[0]},
            )
            self.send(
                {
                    "error" if result.returncode else "message": result.stderr.strip()
                    or result.stdout.strip()
                    or "done"
                },
                409 if result.returncode else 200,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self.send(dict(error=str(exc)), 400)

    def log_message(self, fmt, *args):
        sys.stderr.write("ui: " + fmt % args + "\n")


if __name__ == "__main__":
    if Path(__file__).with_name("control.py").exists():
        from control import local_chooser

        Chooser = local_chooser(Chooser, Handler)
    with Chooser(*sys.argv[1:]) as server:
        (server.state / "ui.pid").write_text(str(os.getpid()))
        server.serve_forever()

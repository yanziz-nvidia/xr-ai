# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Adapt released sample layouts without modifying XR AI implementation code."""

import ast
import ipaddress
import re
import socket
import subprocess
import sys
import tomllib
from pathlib import Path
from runpy import run_path

import yaml


def model_project(root: Path, project: str = "") -> Path:
    candidates = [root / project / "model-servers"] if project else []
    candidates += [
        root / "model-server-samples/model-servers",
    ]
    for path in candidates:
        if (path / "pyproject.toml").is_file():
            return path
    raise ValueError("no model-server project found")


def command(project: Path) -> str:
    scripts = tomllib.loads((project / "pyproject.toml").read_text())["project"][
        "scripts"
    ]
    if len(scripts) != 1:
        raise ValueError(f"{project}: expected exactly one console command")
    name = next(iter(scripts))
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        raise ValueError(f"{project}: invalid console command")
    return name


def cli_flags(project: Path) -> set[str]:
    entry = project / "main.py"
    if not entry.is_file():
        return set()
    return {
        arg.value
        for node in ast.walk(ast.parse(entry.read_text()))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        for arg in node.args
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
    }


def model_configs(root: Path, project: Path, profile: str) -> dict:
    project.relative_to(root)
    # Internal adapter: use the selected revision's composer, never duplicate
    # merge/path rules. Contract tests qualify this private integration seam.
    from xr_ai_model_server_stack._stack import _configs

    services = run_path(str(project / "main.py"))["_SERVICES"]
    return _configs(project, services, profile)


def switch_models(
    root: Path, previous: Path, target: Path, old_profile: str, profile: str
) -> bool:
    # Reuse is limited to immutable, reviewed layouts with upstream Docker
    # fingerprint checks. Native services are restarted rather than guessed compatible.
    try:
        # Legacy samples receive host networking through their tracked hub YAML.
        # Those files do not configure model services; all other edits invalidate reuse.
        if subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "diff",
                "--quiet",
                "HEAD",
                "--",
                ".",
                ":!agent-samples/*/yaml/*_hub.yaml",
            ],
            check=False,
        ).returncode:
            return False
        sys.path[:0] = [
            str(path) for path in (root / "utils").iterdir() if path.is_dir()
        ]
        from xr_ai_vllm._lifecycle import health_ok
        from xr_ai_vllm._docker import launch_fingerprint
        from xr_ai_vllm import stop_persistent_servers

        old = model_configs(root, previous, old_profile)
        new = model_configs(root, target, profile)
        if not callable(launch_fingerprint):
            return False
    except (
        ImportError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        SyntaxError,
    ):
        return False

    stopped = [
        (name, cfg["port"])
        for name, cfg in old.items()
        if not (
            cfg.get("vllm_backend") == "docker"
            and cfg == new.get(name)
            and health_ok(f"http://127.0.0.1:{cfg['port']}/health")
        )
    ]
    if not stop_persistent_servers(stopped):
        raise RuntimeError("model shutdown failed")
    return True


def health_port(project: Path) -> int:
    if "--health-port" not in cli_flags(project):
        return 0
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def network_overrides(host: str, ports: list[str]) -> dict:
    external = ipaddress.IPv4Address(host).is_global
    if len(ports) != 5 or any(not 1 <= int(port) <= 65535 for port in ports):
        raise ValueError("expected five ports in 1..65535")
    return dict(
        zip(
            (
                "lk_port_ws",
                "lk_port_tcp",
                "lk_port_udp",
                "web_server_port",
                "token_server_port",
            ),
            map(int, ports),
        )
    ) | {
        "lk_use_external_ip": external,
        "lk_skip_external_ip_validation": external,
        "web_server_extra_sans": [host],
        "cert_file": "",
        "key_file": "",
    }


def configure(
    root: Path, project: str, host: str, ports: list[str], output: Path
) -> bool:
    folder = root / project / "yaml"
    hub = next(
        (
            folder / name
            for name in ("device_io_hub.yaml", "xr_media_hub.yaml")
            if (folder / name).is_file()
        ),
        None,
    )
    if hub is None:
        raise ValueError(f"{folder}: no supported hub configuration")
    data = yaml.safe_load(hub.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError("hub configuration must be a YAML mapping")
    # Paths retain their meaning when the deployment YAML lives outside the sample.
    for key in ("web_client_dir", "browser_dir"):
        if data.get(key):
            data[key] = str((hub.parent / data[key]).resolve())
    data.update(network_overrides(host, ports))
    explicit = "--hub-config" in cli_flags(root / project)
    if not explicit:
        # Released runtimes predate listener-derived URL defaults and --hub-config.
        data["lk_internal_url"] = f"ws://127.0.0.1:{ports[0]}"
        data["token_server_url"] = f"https://localhost:{ports[4]}"
    output.write_text(yaml.safe_dump(data, sort_keys=False))
    if not explicit:
        hub.write_text(output.read_text())
    return explicit


def main(args: list[str]) -> None:
    action, *values = args
    if action == "models":
        print(model_project(Path(values[0]), values[1]))
    elif action == "command":
        print(command(Path(values[0])))
    elif action == "health":
        print(health_port(Path(values[0])))
    elif action == "switch":
        root, previous, target, old_profile, profile = values
        if not switch_models(
            Path(root), Path(previous), Path(target), old_profile, profile
        ):
            raise SystemExit(2)
    elif action == "revision":
        if re.fullmatch(r"v0\.[0-2]\..*|v0\.3\.0-alpha.*", values[0]):
            raise ValueError("minimum supported release is v0.3.0-beta")
    elif action == "configure":
        root, project, host, output, *ports = values
        print(
            "explicit"
            if configure(Path(root), project, host, ports, Path(output))
            else "legacy"
        )
    else:
        raise ValueError(f"unknown compatibility action: {action}")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from exc

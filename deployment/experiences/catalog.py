# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Internal chooser policy over sample metadata and XR AI's public GPU APIs."""

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from compat import command, model_project


def run(argv, timeout=8, **kwargs):
    return subprocess.check_output(
        argv, text=True, stderr=subprocess.PIPE, timeout=timeout, **kwargs
    ).strip()


def hardware(root):
    # A separate interpreter isolates imports when the UI switches runtime revisions.
    script = """
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path[:0] = [str(root / 'utils/xr-ai-launcher'), str(root / 'utils/xr-ai-gpu')]
from xr_ai_launcher import detect_gpu_config
devices = None
if (root / 'utils/xr-ai-gpu').is_dir():
    from xr_ai_gpu import query_gpu_inventory
    devices = [dict(index=g.index, uuid=g.uuid, name=g.name, memory_mib=None if g.total_memory_gib is None else g.total_memory_gib*1024) for g in query_gpu_inventory(timeout=8)]
try:
    profile, error = detect_gpu_config(), ''
except RuntimeError as exc:
    profile, error = '', str(exc)
print(json.dumps(dict(gpus=devices, profile=profile, error=error)))
"""
    value = json.loads(run([sys.executable, "-c", script, str(root)], timeout=20))
    if value["gpus"] is None:
        # Old releases have no public inventory API. Do not import private launcher code.
        rows = run(
            [
                "nvidia-smi",
                "--query-gpu=index,uuid,name,memory.total",
                "--format=csv,noheader,nounits",
            ]
        )
        value["gpus"] = []
        for row in rows.splitlines():
            index, uuid, name, memory = (part.strip() for part in row.split(","))
            try:
                memory = float(memory)
            except ValueError:
                memory = None
            value["gpus"].append(
                dict(index=int(index), uuid=uuid, name=name, memory_mib=memory)
            )
    return value


def catalog(root):
    root = root.resolve()
    common, gpus, profile, driver = [], [], "", ""
    if not sys.platform.startswith("linux"):
        common.append("Linux is required")
    try:
        info = hardware(root)
        gpus, profile = info["gpus"], info["profile"]
        if info["error"]:
            common.append(info["error"])
        driver = run(
            ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"]
        ).splitlines()[0]
        if int(driver.split(".")[0]) < 570:
            common.append("NVIDIA driver 570+ is required")
        for gpu in gpus:
            # Opening a real encode session avoids NVML/session-count false positives.
            try:
                run(
                    [
                        sys.executable,
                        "-c",
                        "import PyNvVideoCodec as n; n.GetEncoderCaps(0, 'h264')",
                    ],
                    env=os.environ | {"CUDA_VISIBLE_DEVICES": gpu["uuid"]},
                    timeout=15,
                )
                gpu["nvenc"] = True
            except (OSError, subprocess.SubprocessError):
                gpu["nvenc"] = False
        if not any(gpu["nvenc"] for gpu in gpus):
            common.append(
                "H.264 NVENC probe failed; check GPU support and video driver libraries"
            )
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
        common.append(f"GPU inspection failed: {exc}")
    try:
        for name in ("libnvidia-encode.so.1", "libnvcuvid.so.1"):
            ctypes.CDLL(name)
        version = run(["docker", "version", "--format", "{{.Server.Version}}"])
        if int(version.split(".")[0]) < 24:
            common.append("Docker 24+ is required")
        if "nvidia" not in json.loads(
            run(["docker", "info", "--format", "{{json .Runtimes}}"])
        ):
            common.append("Docker NVIDIA runtime is unavailable")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        common.append(f"GPU container prerequisites unavailable: {exc}")

    demos = []
    for path in sorted((root / "agent-samples").glob("*/pyproject.toml")):
        if path.parent.name == "model-servers":
            continue
        sample = path.parent.name
        item = dict(
            id=sample,
            name=sample,
            description="",
            project=f"agent-samples/{sample}",
            command="",
            web_port=int(os.environ.get("XR_AI_WEB_PORT") or "8080"),
        )
        blockers = list(common)
        try:
            metadata = tomllib.loads(path.read_text())["project"]
            if not metadata.get("scripts"):
                continue
            item.update(
                name=metadata["name"],
                description=metadata.get("description", ""),
                command=command(path.parent),
            )
            models = model_project(root, item["project"])
            fits = (
                (models / "yaml" / f"{profile}.yaml").is_file()
                if models.parent == path.parent
                else (models / "yaml" / profile).is_dir() and bool(profile)
            )
            if not fits and profile:
                blockers.append("No model configuration for this GPU profile")
            if sample == "xr-render-demo" and not all(
                shutil.which(name) for name in ("node", "npm")
            ):
                blockers.append("XR Render needs Node.js and npm on PATH")
        except (OSError, ValueError, KeyError, SyntaxError) as exc:
            blockers.append(f"Sample metadata: {exc}")
        item.update(blockers=blockers, runnable=not blockers)
        demos.append(item)
    recommended = next(
        (d["id"] for d in demos if d["id"] == "simple-vlm-example" and d["runnable"]),
        "",
    )
    return dict(
        commit=run(["git", "-C", str(root), "rev-parse", "HEAD"]),
        driver_version=driver,
        profile=profile,
        gpus=gpus,
        demos=demos,
        recommended=recommended,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--resolve")
    args = parser.parse_args()
    result = catalog(args.root)
    if args.resolve is None:
        print(json.dumps(result))
        return
    sample = result["recommended"] if args.resolve == "auto" else args.resolve
    selected = next((d for d in result["demos"] if d["id"] == sample), None)
    if not selected or not selected["runnable"]:
        raise SystemExit(
            "; ".join(selected["blockers"])
            if selected
            else "no compatible sample selected"
        )
    print(
        "\t".join(str(selected[key]) for key in ("id", "project", "command"))
        + "\t"
        + result["profile"]
    )


if __name__ == "__main__":
    main()

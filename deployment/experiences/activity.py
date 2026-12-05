"""Bounded local presentation of operational Relay events; never event payloads."""

import json
import os
import re
import stat
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path

_READ = 256 * 1024
_LINE = 64 * 1024
_LIMIT = 256
_STALE = 30
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:/ -]{1,160}\Z")
_OPAQUE = re.compile(r"[A-Za-z0-9_.:-]{1,160}\Z")
_OPERATION = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}\Z")


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


class Activity:
    def __init__(self):
        self.lock = threading.Lock()
        self.key = None
        self.files = {}
        self.nodes = OrderedDict()
        self.events = deque(maxlen=40)
        self.seen = OrderedDict()
        self.partial = False
        self.latest = ""

    def _invalidate(self, source=None):
        for key, node in self.nodes.items():
            if node["status"] == "running" and (
                source is None or key.startswith(source + ":")
            ):
                node["status"] = "unknown"

    def _consume(self, raw, source):
        if not isinstance(raw, dict):
            return
        kind, phase = raw.get("kind"), raw.get("scope_category")
        if kind == "scope" and phase in ("start", "end"):
            category = raw.get("category")
            if category not in ("agent", "llm", "tool", "function"):
                return
        elif kind == "mark":
            category, phase = "function", "event"
        else:
            return
        name, uid, stamp = raw.get("name"), raw.get("uuid"), raw.get("timestamp")
        if (
            any(
                not isinstance(value, str) or not _IDENTIFIER.fullmatch(value)
                for value in (name, uid)
            )
            or _timestamp(stamp) is None
        ):
            return
        if _timestamp(stamp) > time.time() + 5:
            return
        metadata = raw.get("metadata") or {}
        if not isinstance(metadata, dict):
            return
        key = source + ":" + uid
        previous = self.nodes.get(key)
        participant = metadata.get("participant_id")
        missing_participant = "participant_id" not in metadata
        if missing_participant and previous and not previous["_participant_missing"]:
            participant, missing_participant = previous["participant_id"], False
        if participant is not None and (
            not isinstance(participant, str) or not 1 <= len(participant) <= 160
        ):
            return
        event_key = (key, phase, stamp)
        if event_key in self.seen:
            return
        # A delayed/duplicate start must not revive a scope whose end was observed.
        if phase == "start" and previous is not None:
            return
        if previous and previous["participant_id"] != participant:
            return
        self.seen[event_key] = None
        if len(self.seen) > _LIMIT * 2:
            self.seen.popitem(last=False)
        status = "running" if phase == "start" else "completed"
        if phase == "end" and metadata.get("otel.status_code") == "ERROR":
            status = (
                "cancelled"
                if metadata.get("otel.status_description") in ("cancelled", "canceled")
                else "failed"
            )
        node = dict(previous or {}) | dict(
            id=key,
            source_id=source,
            name=name,
            category=category,
            participant_id=participant,
            _participant_missing=missing_participant,
            status=status,
            timestamp=stamp,
        )
        parent = raw.get("parent_uuid")
        node.setdefault("parent_id", None)
        if _matches(_OPAQUE, parent) and parent != uid:
            node["parent_id"] = source + ":" + parent
        # A runtime handler can serve connection lifecycle events, not inference.
        if name.startswith("agent:") and _matches(_OPAQUE, metadata.get("topic")):
            node["topic"] = metadata["topic"]
        for field in (
            "correlation_id",
            "message_id",
            "parent_message_id",
            "turn_id",
            "response_id",
        ):
            value = metadata.get(field)
            if _matches(_OPAQUE, value):
                node[field] = value
        if name in {
            "conversation.response-started",
            "conversation.intent-acknowledgment-emitted",
            "routing.control-output",
        } and _matches(_OPERATION, metadata.get("destination")):
            node["destination"] = metadata["destination"]
        if name == "voice.response" and _matches(_OPERATION, metadata.get("source")):
            node["source"] = metadata["source"]
        if kind == "mark" and name == "conversation.destination-route-choice":
            data = raw.get("data")
            if isinstance(data, dict):
                selected, eligible = (
                    data.get("selected_destination"),
                    data.get("eligible_destinations"),
                )
                if "selected_destination" in data and (
                    selected is None or _matches(_OPERATION, selected)
                ):
                    node["selected_destination"] = selected
                if (
                    isinstance(eligible, list)
                    and len(eligible) <= 16
                    and all(_matches(_OPERATION, value) for value in eligible)
                ):
                    node["eligible_destinations"] = eligible
        if phase != "event":
            self.nodes[key] = node
            self.nodes.move_to_end(key)
            if len(self.nodes) > _LIMIT:
                self.nodes.popitem(last=False)
                self.partial = True
        self.events.append(node | {"phase": phase})
        if not self.latest or _timestamp(stamp) > _timestamp(self.latest):
            self.latest = stamp

    def _tail(self, path, source, since=0):
        # Nonblocking open and descriptor validation also cover a replaced FIFO.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Relay activity source must be a regular file")
            previous = self.files.get(source)
            identity = (info.st_dev, info.st_ino)
            if (
                previous is None
                or previous[:2] != identity
                or info.st_size < previous[2]
            ):
                self._invalidate(source)
                offset = max(0, info.st_size - _READ)
                self.partial |= bool(offset or previous)
                previous = (*identity, offset, b"", bool(offset))
            _, _, offset, pending, dropping = previous
            stream.seek(offset)
            chunk = stream.read(_READ)
            offset = stream.tell()
        parts = (pending + chunk).split(b"\n")
        pending = parts.pop()
        for line in parts:
            if dropping:
                dropping = False
                continue
            if len(line) > _LINE:
                self.partial = True
                self._invalidate(source)
                continue
            try:
                raw = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                self.partial = True
                self._invalidate(source)
                continue
            if (
                since
                and isinstance(raw, dict)
                and (_timestamp(raw.get("timestamp")) or 0) < since
            ):
                continue
            self._consume(raw, source)
        if len(pending) > _LINE:
            pending, dropping = b"", True
            self.partial = True
            self._invalidate(source)
        self.files[source] = (*identity, offset, pending, dropping)

    def snapshot(self, state, *, running):
        """Return a fresh sanitized snapshot for the selected run, under one lock."""
        state = Path(state)
        with self.lock:
            try:
                run = (state / "sample.run").read_text().strip()
                sample = (state / "sample.current").read_text().strip()
            except OSError:
                run, sample = "", ""
            if self.key != (run, sample):
                self.key = run, sample
                self.files.clear()
                self.nodes.clear()
                self.events.clear()
                self.seen.clear()
                self.partial, self.latest = False, ""
            paths = []
            logs = state / "logs"
            if re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", run) and not logs.is_symlink():
                paths = [
                    (path, path.parent.name, 0)
                    for path in sorted(logs.glob(f"log_*_{run}/relay-events.jsonl"))[:8]
                ]
                try:
                    since = (
                        datetime.strptime(run, "%Y%m%dT%H%M%SZ")
                        .replace(tzinfo=timezone.utc)
                        .timestamp()
                    )
                    root = Path((state / "runtime-root").read_text().strip())
                    if root.is_absolute() and re.fullmatch(
                        r"[A-Za-z0-9_-]{1,100}", sample
                    ):
                        folder = root / "agent-samples" / sample
                        artifact = folder / "artifacts/relay-events.jsonl"
                        if (
                            not any(
                                path.is_symlink()
                                for path in (
                                    root,
                                    root / "agent-samples",
                                    folder,
                                    artifact.parent,
                                    artifact,
                                )
                            )
                            and artifact.is_file()
                            and artifact.stat().st_mtime >= since
                        ):
                            paths.append((artifact, "artifact:" + sample, since))
                except (OSError, ValueError):
                    pass
            available = set()
            for path, source, since in paths:
                if path.is_symlink() or path.parent.is_symlink():
                    continue
                try:
                    self._tail(path, source, since)
                    available.add(source)
                except OSError:
                    self._invalidate(source)
            for source in self.files.keys() - available:
                self._invalidate(source)
                del self.files[source]
            now = time.time()
            for node in self.nodes.values():
                if node["status"] == "running" and (
                    not running or now - _timestamp(node["timestamp"]) > _STALE
                ):
                    node["status"] = "unknown"

            def participant(node):
                seen = set()
                while node.get("_participant_missing"):
                    if node["id"] in seen or len(seen) >= 32:
                        return None
                    seen.add(node["id"])
                    node = self.nodes.get(node.get("parent_id"))
                    if node is None:
                        return None
                return node["participant_id"]

            def projected(node):
                result = dict(node)
                result.pop("_participant_missing", None)
                result["participant_id"] = participant(node)
                parent = self.nodes.get(node.get("parent_id"))
                if parent and participant(parent) != result["participant_id"]:
                    result["parent_id"] = None
                return result

            nodes = [projected(node) for node in self.nodes.values()]
            events = [projected(node) for node in self.events]
            participants = sorted(
                {node["participant_id"] for node in (*nodes, *events)},
                key=lambda value: (value is not None, value or ""),
            )
            return dict(
                run_id=run,
                sample=sample,
                state="stopped"
                if not running
                else "live"
                if available
                else "unavailable",
                participants=participants,
                nodes=nodes,
                events=events,
                partial=self.partial,
                latest_timestamp=self.latest,
                message=(
                    "Some activity is unavailable; unmatched starts are not proof of execution."
                    if self.partial
                    else "Observed Relay activity; model requests are not GPU execution."
                    if available
                    else "No activity source yet; this sample may not publish Relay events."
                ),
            )

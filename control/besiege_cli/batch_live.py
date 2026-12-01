"""Relay ordinary live SDK controllers into one shared Besiege simulation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from controller_sdk.action_codec import decode_action
from controller_sdk.channel_bindings import BINDINGS_FILE, ENV_CONTROL_BINDINGS
from controller_sdk.client import ControllerClient
from controller_sdk.profiles import MACHINE_FIELD_BITS
from controller_sdk.protocol import (
    ARMED_FLAG_FILE,
    BLOCK_TABLE_FILE,
    CONTROL_PROTOCOL_ERROR_FILE,
    CONTROL_PROTOCOL_ERROR_SCHEMA,
    ENV_CHANNEL_CATALOG,
    ENV_MACHINE_BSG,
    ENV_MOD_DATA_DIR,
    ENV_RUN_DIR,
    ENV_RUN_ID,
    PROTOCOL_VERSION,
    SUBSCRIPTION_FILE,
    TELEMETRY_BUFFER_FILES,
    TELEMETRY_MAGIC,
    TELEMETRY_PUBLISH_FILE,
    action_file_name,
    atomic_write_bytes,
    atomic_write_json,
    read_json_retry,
    read_shared_bytes,
)
from controller_sdk.snapshot import SnapshotUnavailableError
from controller_sdk.telemetry_codec import (
    FIELD_POSITION,
    HEADER,
    HEADER_SIZE,
    TelemetryFrame,
    encode_machine_section,
    encode_telemetry_marker,
)
from .batch_env import member_environment

ALIVE_COUNT = MACHINE_FIELD_BITS["alive_block_count"]


@dataclass
class LiveMember:
    request_id: str
    controller: Path
    run_dir: Path
    bsg: Path
    offset: tuple[float, float, float]
    # A reverse map projects the shared runtime's rows into the original BSG.
    original_guids: dict[str, str]
    original_indices: dict[int, int]
    tracked_guids: frozenset[str]
    timeout: float
    cwd: Path | None
    env: dict[str, str | None]
    process: subprocess.Popen | None = None
    deadline: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None
    exit_code: int | None = None
    error: str | None = None
    target_indices: dict[int, int] = field(default_factory=dict)
    channel_indices: dict[int, int] = field(default_factory=dict)
    snapshot: list[tuple[int, float]] = field(default_factory=list)
    acknowledgements: deque[tuple[int, int]] = field(default_factory=deque)
    forwarded: int = 0
    applied: int = 0
    keepalive: int = 0
    can_count_alive: bool = False

    @classmethod
    def from_plan(cls, member: dict[str, Any]) -> LiveMember:
        return cls(
            request_id=member["request_id"],
            controller=Path(member["controller"]),
            run_dir=Path(member["run_dir"]),
            bsg=Path(member["bsg"]),
            offset=tuple(member["offset"]),
            original_guids={new.lower(): old.lower() for old, new in member["guid_map"].items()},
            original_indices={int(new): int(old) for old, new in member["block_index_map"].items()},
            tracked_guids=frozenset(guid.lower() for guid in member.get("tracked_guids", ())),
            timeout=float(member["timeout"]),
            cwd=Path(member["cwd"]) if member.get("cwd") else None,
            env=dict(member.get("env", {})),
        )

    @property
    def protocol_dir(self) -> Path:
        return self.run_dir / "batch_protocol" / self.request_id

    def attach(
        self,
        table: dict[str, Any],
        bindings: dict[str, Any],
        first_frame: TelemetryFrame,
        usable_channel_indices: set[int],
        env_names: set[str],
    ) -> None:
        targets = []
        for target in table["targets"]:
            original_guid = self.original_guids.get(target["guid"].lower())
            if original_guid is None or self.tracked_guids and original_guid not in self.tracked_guids:
                continue
            local_index = len(targets)
            targets.append({"guid": original_guid, "index": local_index})
            self.target_indices[target["index"]] = local_index
        valid_indices = set(first_frame.records["target_index"][first_frame.records["valid"] != 0])
        self.can_count_alive = (
            first_frame.machine.alive_block_count is not None
            and len(targets) == len(self.original_guids)
            and set(self.target_indices).issubset(valid_indices)
        )

        channels = []
        for channel in table["channels"]:
            original_guid = self.original_guids.get(channel["block_guid"].lower())
            if original_guid is None:
                continue
            member_index = len(channels)
            channels.append({
                **channel,
                "block_guid": original_guid,
                "index": member_index,
                "local_index": self.original_indices[channel["local_index"]],
            })
            if channel["index"] in usable_channel_indices:
                self.channel_indices[member_index] = channel["index"]

        block_bindings = [
            {**row, "guid": self.original_guids[row["guid"].lower()],
             "local_index": self.original_indices[row["local_index"]]}
            for row in bindings["blocks"]
            if row["guid"].lower() in self.original_guids
        ]
        atomic_write_json(
            self.protocol_dir / BLOCK_TABLE_FILE,
            {"schema": table["schema"], "run_id": self.request_id, "targets": targets, "channels": channels},
            durable=False,
        )
        path = self.run_dir / BINDINGS_FILE
        atomic_write_json(
            path, {**bindings, "run_id": self.request_id, "blocks": block_bindings}, durable=False
        )
        self.started_at = first_frame.simulation_time
        self.deadline = time.monotonic() + self.timeout
        if self.process is None:
            self.launch(env_names)

    def launch(self, env_names: set[str], *, ready_path: Path | None = None) -> None:
        environment = member_environment(env_names, self.env)
        environment.pop("BUILDARENA_CONTROLLER_READY", None)
        if ready_path is not None:
            environment["BUILDARENA_CONTROLLER_READY"] = str(ready_path)
        environment.update({
            ENV_RUN_ID: self.request_id,
            ENV_MOD_DATA_DIR: str(self.protocol_dir),
            ENV_MACHINE_BSG: str(self.bsg),
            ENV_RUN_DIR: str(self.run_dir),
            ENV_CONTROL_BINDINGS: str(self.run_dir / BINDINGS_FILE),
            ENV_CHANNEL_CATALOG: os.environ[ENV_CHANNEL_CATALOG],
            "BUILDARENA_MANUAL_CAMERA_COUNT": "0",
        })
        control_root = Path(__file__).resolve().parents[1]
        paths = [str(control_root), environment.get("PYTHONPATH", ""), str(control_root.parent)]
        environment["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(filter(None, paths)))
        log_path = self.run_dir / "logs" / "controller.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w", encoding="utf-8") as log:
            self.process = subprocess.Popen(
                [sys.executable, str(self.controller)],
                cwd=self.cwd,
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
            )

    def finish(self, exit_code: int, current_time: float | None, error: str | None = None) -> None:
        self.exit_code = exit_code
        self.finished_at = current_time
        self.error = error
        if error is not None and self.process is not None and self.process.poll() is None:
            self.process.terminate()
        if error is not None:
            print(f"Batch controller {self.request_id}: {error}", flush=True)

    def observe_exit(self, frame: TelemetryFrame) -> None:
        if self.exit_code is not None or self.process is None:
            return
        code = self.process.poll()
        if code is not None:
            self.finish(
                code, frame.simulation_time, None if code == 0 else f"Controller exited with code {code}."
            )
        elif time.monotonic() >= self.deadline:
            self.finish(1, frame.simulation_time, f"Controller exceeded {self.timeout:g}s.")
        elif (self.protocol_dir / SUBSCRIPTION_FILE).exists():
            self.finish(1, frame.simulation_time, "Changing the live telemetry subscription requires an individual run.")

    def accept_action(self) -> tuple[bool, bool]:
        if self.exit_code is not None or not (self.protocol_dir / ARMED_FLAG_FILE).is_file():
            changed = bool(self.snapshot)
            self.snapshot.clear()
            return changed, False

        sequence = self.forwarded + 1
        path = self.protocol_dir / action_file_name(sequence)
        try:
            raw = read_shared_bytes(path)
        except OSError:
            # A controller publishes immutable actions atomically, but Windows
            # or an antivirus scanner can retain a short-lived exclusive file
            # handle after the rename. Treat that as "not ready" and retry on
            # the next relay poll instead of failing only this batch member.
            return False, False
        action = decode_action(raw)
        if action.sequence != sequence:
            raise ValueError(f"Unexpected controller action sequence {action.sequence}; expected {sequence}.")
        self.snapshot = [(self.channel_indices[row.channel_index], row.value) for row in action.records]
        heartbeat = action.keepalive > self.keepalive
        self.keepalive = action.keepalive
        self.forwarded = sequence
        return True, heartbeat

    def publish(self, frame: TelemetryFrame) -> None:
        while self.acknowledgements and self.acknowledgements[0][0] <= frame.sequence_applied:
            _, self.applied = self.acknowledgements.popleft()
        selected_rows = [
            (position, self.target_indices[int(index)])
            for position, index in enumerate(frame.records["target_index"])
            if int(index) in self.target_indices
        ]
        records = frame.records[np.asarray([row[0] for row in selected_rows], dtype=np.intp)]
        records["target_index"] = [row[1] for row in selected_rows]
        valid = records["valid"] != 0
        if frame.field_mask & FIELD_POSITION:
            records["position"][valid] -= np.asarray(self.offset, dtype=np.float32)
        machine_mask = ALIVE_COUNT if self.can_count_alive else 0
        machine = encode_machine_section(
            machine_field_mask=machine_mask, alive_block_count=int(valid.sum())
        )
        header = HEADER.pack(
            TELEMETRY_MAGIC, PROTOCOL_VERSION, HEADER_SIZE, frame.sequence, frame.episode,
            self.applied, frame.simulation_time, len(records), frame.field_mask,
            records.dtype.itemsize, frame.slot, int(frame.simulating), machine_mask, len(machine), 0, 0,
        )
        atomic_write_bytes(
            self.protocol_dir / TELEMETRY_BUFFER_FILES[frame.slot], header + machine + records.tobytes()
        )
        atomic_write_bytes(
            self.protocol_dir / TELEMETRY_PUBLISH_FILE,
            encode_telemetry_marker(
                sequence=frame.sequence, slot=frame.slot, simulating=frame.simulating,
                sequence_applied=self.applied,
            ),
        )

    def result(self) -> dict[str, Any]:
        omitted = ["machine_integrity"]
        if not self.can_count_alive:
            omitted.append("alive_block_count")
        return {
            "exit_code": self.exit_code,
            "error": self.error,
            "finished_at": self.finished_at,
            "start_at": self.started_at,
            "machine_fields_omitted": omitted,
        }


def _relay(client: ControllerClient, members: list[LiveMember], frame: TelemetryFrame) -> None:
    published_sequence = None
    while True:
        for member in members:
            member.observe_exit(frame)
        if all(member.exit_code is not None for member in members):
            return

        changed = False
        heartbeat = False
        forwarded = []
        for member in members:
            previous = member.forwarded
            try:
                updated, keepalive = member.accept_action()
            except Exception as exc:
                member.finish(1, frame.simulation_time, f"Cannot relay controller action: {exc}")
                updated, keepalive = member.accept_action()
            changed |= updated
            heartbeat |= keepalive
            if member.forwarded != previous:
                forwarded.append(member)

        if changed:
            records = [record for member in members for record in member.snapshot]
            global_sequence = client.send_indexes(records, keepalive=heartbeat)
            for member in forwarded:
                member.acknowledgements.append((global_sequence, member.forwarded))

        if published_sequence != frame.sequence:
            for member in members:
                if member.exit_code is None:
                    try:
                        member.publish(frame)
                    except (OSError, RuntimeError, ValueError) as exc:
                        member.finish(1, frame.simulation_time, f"Cannot publish controller telemetry: {exc}")
            published_sequence = frame.sequence

        client._raise_protocol_error()
        try:
            frame = client.observe(timeout=0.01)
        except SnapshotUnavailableError:
            pass
        time.sleep(0.003)


def run_live_batch(plan_path: Path) -> int:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    members = [LiveMember.from_plan(member) for member in plan["members"]]
    env_names = set(plan.get("env_names", ())).union(*(member.env for member in members))
    results = Path(plan["results"])
    client: ControllerClient | None = None
    common_error: str | None = None
    try:
        client = ControllerClient.from_environment(poll_interval=0.005)
        client.arm()
        ready_path = os.environ.get("BUILDARENA_CONTROLLER_READY")
        if ready_path:
            from .run import _wait_controller_ready

            pending = [(member, member.protocol_dir / "controller_ready.json") for member in members]
            for member, path in pending:
                member.launch(env_names, ready_path=path)
            deadline = time.monotonic() + 12.0
            for member, path in pending:
                _wait_controller_ready(path, run_id=member.request_id, process=member.process,
                                       timeout=max(0.0, deadline - time.monotonic()))
            atomic_write_json(
                Path(ready_path),
                {"schema": "buildarena.controller_ready.v1", "run_id": client.run_id},
                durable=False,
            )
        first_frame = client.wait_until_running(timeout=60)
        client.load_block_table()
        table = read_json_retry(client.block_table_path)
        bindings = read_json_retry(Path(os.environ[ENV_CONTROL_BINDINGS]))
        usable = {channel.index for channel in (*client.channels, *client.sliders)}
        for member in members:
            try:
                member.attach(table, bindings, first_frame, usable, env_names)
            except Exception as exc:
                member.finish(1, first_frame.simulation_time, f"Cannot start controller: {exc}")
        _relay(client, members, first_frame)
    except (Exception, KeyboardInterrupt) as exc:
        common_error = str(exc) or type(exc).__name__
    finally:
        for member in members:
            if member.exit_code is None:
                member.finish(1, None, common_error or "Shared controller stopped.")
                atomic_write_json(
                    member.protocol_dir / CONTROL_PROTOCOL_ERROR_FILE,
                    {"schema": CONTROL_PROTOCOL_ERROR_SCHEMA, "run_id": member.request_id,
                     "code": "batch_controller_error", "detail": member.error},
                    durable=False,
                )
            if member.process is not None:
                try:
                    member.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    member.process.kill()
                    member.process.wait(timeout=1)
        atomic_write_json(results, {"members": {member.request_id: member.result() for member in members}})
        if client is not None:
            try:
                client.close()
            except RuntimeError as exc:
                common_error = common_error or str(exc)
    if common_error:
        print(f"Shared controller failed: {common_error}", file=sys.stderr, flush=True)
    return int(common_error is not None)

from contextlib import contextmanager
from pathlib import Path
import socketserver
from struct import pack, pack_into
from threading import Condition, Thread
from time import monotonic, sleep

from fastapi.testclient import TestClient
from perfetto.protos.perfetto.trace.perfetto_trace_pb2 import Trace, TrackEvent
import pytest

from rtos_trace.app import create_app
from rtos_trace.capture import Controller
from rtos_trace.probe import (HEADER, MAGIC, MASK, RECORD, SAMPLE, SPAN_BEGIN, SPAN_END, TELEMETRY,
                              Channel, Event, ProbeError, Ring, Tcl, project_image)
from rtos_trace.trace import encode

BASE = 0x20000000
HZ = 1_000_000


class Target:
    def __init__(self, capacity=16, *, base=BASE, project=None):
        self.base = base
        self.project = project
        self.capacity = capacity
        self.memory = bytearray(HEADER.pack(MAGIC, capacity, HZ, 0) + bytes(capacity * RECORD.size))
        self.seq = 0
        self.reads = 0
        self.condition = Condition()
        self.after_records = None

    def write(self, tick, task, kind, name_or_payload):
        with self.condition:
            self.seq = (self.seq + 1) & MASK
            offset = HEADER.size + ((self.seq - 1) & (self.capacity - 1)) * RECORD.size
            payload = name_or_payload.encode() if isinstance(name_or_payload, str) else name_or_payload
            RECORD.pack_into(self.memory, offset, self.seq, tick, task, kind, payload)
            pack_into("<I", self.memory, 12, self.seq)

    def read(self, address, n):
        with self.condition:
            if address == self.base and n == HEADER.size:
                self.reads += 1
                self.condition.notify_all()
            offset = address - self.base
            data = bytes(self.memory[offset:offset + n])
        if offset >= HEADER.size and self.after_records:
            callback, self.after_records = self.after_records, None
            callback()
        return data

    def wait_for_capture(self):
        with self.condition:
            assert self.condition.wait_for(lambda: self.reads > 0, timeout=1)

    @contextmanager
    def client(self):
        target = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                command = bytearray()
                while byte := self.rfile.read(1):
                    if byte != b"\x1a":
                        command.extend(byte)
                        continue
                    line = command.decode()
                    if line.startswith("return -level 0 -code exit ["):
                        line = line.partition("[")[2][:-1]
                    fields = line.split()
                    if fields[0] == "read_memory":
                        data = target.read(int(fields[1], 0), 4 * int(fields[3]))
                        reply = " ".join(hex(int.from_bytes(data[i:i + 4], "little")) for i in range(0, len(data), 4))
                    elif fields == ["set", "rtos_trace_project"]:
                        reply = str(target.project)
                    elif fields == ["info", "exists", "rtos_trace_ready"]:
                        reply = "1"
                    elif fields == ["list"]:
                        reply = ""
                    else:
                        raise AssertionError(f"Unexpected Tcl command: {line}")
                    self.wfile.write(reply.encode() + b"\x1a")
                    command.clear()

        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            tcl = Tcl(server.server_address)
            try:
                yield tcl
            finally:
                tcl.close()
                server.shutdown()
                thread.join()


def test_ring_checks_overwrite_during_read_and_unwraps_target_ticks():
    target = Target(capacity=8)
    with target.client() as tcl:
        ring = Ring(tcl, BASE, len(target.memory))
        for i in range(10):
            target.write((MASK - 7 + i) & MASK, i, 1, f"T{i}")
        target.after_records = lambda: target.write(2, 10, 1, "T10")
        lost, events = ring.poll()
        assert lost == 4
        assert [(event.task, event.tick) for event in events] == [(i, i - 4) for i in range(4, 10)]
        lost, events = ring.poll()
        assert lost == 0 and [(event.task, event.tick) for event in events] == [(10, 6)]
        target.seq = 0
        pack_into("<I", target.memory, 12, 0)
        with pytest.raises(ProbeError, match="reset"):
            ring.poll()


def test_relocated_project_and_ambiguous_build(tmp_path):
    root = tmp_path / "different folder"
    (root / "Debug").mkdir(parents=True)
    (root / ".project").write_text("<projectDescription><name>renamed</name></projectDescription>")
    elf = root / "Debug" / "renamed.elf"
    elf.touch()
    assert project_image(root, None, None) == ("renamed", elf)
    (root / "Release").mkdir()
    (root / "Release" / "renamed.elf").touch()
    with pytest.raises(ValueError, match="found 2"):
        project_image(root, None, None)
    assert project_image(root, None, "Debug") == ("renamed", elf)


def wait_status(client, phase):
    deadline = monotonic() + 2
    while monotonic() < deadline:
        status = client.get("/api/status").json()
        if status["phase"] == phase:
            return status
        sleep(0.01)
    pytest.fail(f"expected {phase}, got {status}")


@pytest.mark.parametrize(("mode", "duration"), [("manual", None), ("manual", 0.2), ("timed", 0.15), ("triggered", None)])
def test_workshop_capture_reaches_perfetto_export(tmp_path, mode, duration):
    target = Target()
    options = {"mode": mode, "event_kind": "marker", "event_name": "display_cycle",
               "pre": 0.02, "post": 0.1, "timeout": 0.3}
    if duration is not None:
        options["duration"] = duration
    with target.client() as tcl, TestClient(create_app(Controller(tcl, BASE, len(target.memory),
                                                                   "workshop_test", Path("workshop_test.elf"),
                                                                   tmp_path)), base_url="http://127.0.0.1") as client:
        assert client.get("/api/trace").status_code == 404
        assert client.post("/api/start", json=options, headers={"Origin": "https://example.org"}).status_code == 403
        assert client.post("/api/start", json=options).is_success
        target.wait_for_capture()
        target.write(100_000, 1, 1, "LowPrioTask")
        target.write(101_000, 1, 2, "LowPrioTask")
        target.write(102_000, 2, 1, "HighPrioTask")
        target.write(105_000, 0, 3, "display_cycle")
        target.write(106_000, 2, 2, "HighPrioTask")
        target.write(210_000, 3, 3, "outside_window")
        if mode == "manual" and duration is None:
            assert client.post("/api/stop").is_success
        status = wait_status(client, "done")
        if mode == "manual":
            assert status["detail"] == ("Manual time limit reached" if duration is not None else "Capture stopped")
        assert status["dropped"] == 0
        response = client.get("/api/trace")
        trace = Trace.FromString(response.content)
        slices = [(packet.timestamp, packet.track_event.name) for packet in trace.packet
                  if packet.track_event.type == TrackEvent.TYPE_SLICE_BEGIN]
        assert slices == [(0, "LowPrioTask"), (2_000_000, "HighPrioTask")]
        marks = {p.track_event.name: p.timestamp for p in trace.packet if p.track_event.type == TrackEvent.TYPE_INSTANT}
        assert marks["display_cycle"] == 5_000_000
        if mode == "triggered":
            assert marks == {"Trigger": 5_000_000, "display_cycle": 5_000_000}
        assert len(list(tmp_path.glob("*.pftrace"))) == 1


def test_capture_exports_signed_samples_and_pairs_nested_spans_per_task(tmp_path):
    target = Target()
    channels = (Channel(SAMPLE, "Joystick X", "ADC counts"), Channel(SPAN_BEGIN, "Display update", ""))
    span = TELEMETRY.pack(1, 0)
    controller_args = (BASE, len(target.memory), "workshop_test", Path("workshop_test.elf"), tmp_path, channels)
    with target.client() as tcl, TestClient(create_app(Controller(tcl, *controller_args)),
                                           base_url="http://127.0.0.1") as client:
        assert client.post("/api/start", json={"mode": "manual"}).is_success
        target.wait_for_capture()
        target.write(100, 1, SPAN_BEGIN, span)
        target.write(101, 1, SPAN_BEGIN, span)
        target.write(102, 2, SPAN_BEGIN, span)
        target.write(103, 1, SAMPLE, TELEMETRY.pack(0, -123))
        target.write(104, 1, SPAN_END, span)
        target.write(105, 2, SPAN_END, span)
        target.write(106, 1, SPAN_END, span)
        target.write(107, 1, SAMPLE, TELEMETRY.pack(0, 0))
        target.write(108, 1, SPAN_BEGIN, span)  # Still open at the end of capture.
        assert client.post("/api/stop").is_success
        assert wait_status(client, "done")["dropped"] == 0
        trace = Trace.FromString(client.get("/api/trace").content)

    tracks = {p.track_descriptor.name: p.track_descriptor for p in trace.packet if p.HasField("track_descriptor")}
    counter = tracks["Joystick X"]
    assert counter.counter.unit_name == "ADC counts"
    assert [(p.timestamp, p.track_event.counter_value) for p in trace.packet
            if p.track_event.track_uuid == counter.uuid] == [(3000, -123), (7000, 0)]
    for owner, timestamps, types in ((1, (0, 1000, 4000, 6000), (1, 1, 2, 2)),
                                     (2, (2000, 5000), (1, 2))):
        uuid = tracks[f"Display update (Task {owner})"].uuid
        assert [(p.timestamp, p.track_event.type) for p in trace.packet
                if p.track_event.track_uuid == uuid] == list(zip(timestamps, types, strict=True))


def test_loss_discards_open_spans_without_discarding_later_spans():
    trace = Trace.FromString(encode(
        [Event(0, 1, SPAN_BEGIN, ""), Event(1, 3, 0, ""), Event(2, 1, SPAN_END, ""),
         Event(3, 1, SPAN_BEGIN, ""), Event(4, 1, SPAN_END, "")],
        HZ, None, (Channel(SPAN_BEGIN, "Work", ""),),
    ))
    assert [(p.timestamp, p.track_event.name) for p in trace.packet
            if p.track_event.type == TrackEvent.TYPE_SLICE_BEGIN] == [(3000, "Work")]


@pytest.mark.parametrize("channels", [(), (Channel(SPAN_BEGIN, "Work", ""),)])
def test_sample_rejects_mismatched_elf_channels(channels):
    target = Target()
    with target.client() as tcl:
        ring = Ring(tcl, BASE, len(target.memory), channels)
        target.write(1, 1, SAMPLE, TELEMETRY.pack(0, 42))
        with pytest.raises(ProbeError, match="flash the matching firmware"):
            ring.poll()


@pytest.mark.parametrize(("kind", "sequence", "detail"), [
    (7, 1, "Unsupported trace event type 7"),
    (1, 0, "Trace sequence mismatch \\(expected 1, got 0\\)"),
])
def test_incompatible_records_identify_the_mismatch(kind, sequence, detail):
    target = Target()
    with target.client() as tcl:
        ring = Ring(tcl, BASE, len(target.memory))
        target.write(1, 1, kind, "Task")
        pack_into("<I", target.memory, HEADER.size, sequence)
        with pytest.raises(ProbeError, match=detail):
            ring.poll()


def test_trigger_timeout_and_cancel_leave_no_trace(tmp_path):
    target = Target()
    with target.client() as tcl, TestClient(create_app(Controller(tcl, BASE, len(target.memory),
                                                                   "workshop_test", Path("workshop_test.elf"),
                                                                   tmp_path)), base_url="http://127.0.0.1") as client:
        assert client.post("/api/start", json={"mode": "triggered", "event_name": "  "}).status_code == 422
        assert client.post("/api/start", json={"mode": "triggered", "event_name": "never", "timeout": 0.1}).is_success
        assert wait_status(client, "cancelled")["detail"] == "Timed out waiting for trigger"
        assert client.post("/api/start", json={"mode": "manual"}).is_success
        assert client.post("/api/cancel").is_success
        assert client.get("/api/trace").status_code == 404
        assert not list(tmp_path.glob("*.pftrace"))

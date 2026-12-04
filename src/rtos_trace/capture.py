from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event as Signal, Lock, Thread
from time import monotonic, time_ns
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from .probe import Channel, Event, ProbeError, Ring, Tcl
from .trace import encode

POLL_SECONDS = 0.025
MAX_EVENTS = 200_000
Seconds = Annotated[float, Field(ge=0.1, le=300, allow_inf_nan=False)]


class Request(BaseModel):
    mode: Literal["manual", "timed", "triggered"]
    duration: Seconds | None = None
    event_kind: Literal["switch_in", "marker"] = "switch_in"
    event_name: Annotated[str, StringConstraints(max_length=16, strip_whitespace=True)] = ""
    pre: Annotated[float, Field(ge=0, le=60, allow_inf_nan=False)] = 0.1
    post: Annotated[float, Field(ge=0.1, le=60, allow_inf_nan=False)] = 0.5
    timeout: Seconds = 15

    @model_validator(mode="after")
    def validate_options(self):
        if self.mode == "timed" and self.duration is None:
            self.duration = 5
        if self.mode == "triggered" and not self.event_name:
            raise ValueError("A trigger event name is required")
        return self


@dataclass(slots=True)
class Capture:
    id: int
    options: Request
    phase: str
    detail: str
    began: float = 0
    records: deque[Event] = field(default_factory=deque)
    dropped: int = 0
    trigger: int | None = None
    trigger_wall: float = 0
    path: Path | None = None

    def append(self, event: Event, hz: int, now: float) -> None:
        if self.phase == "armed":
            cutoff = event.tick - round(self.options.pre * hz)
            while self.records and self.records[0].tick < cutoff:
                self.records.popleft()
            if len(self.records) == MAX_EVENTS:
                self.records.popleft()
                self.dropped += 1
            kind = 1 if self.options.event_kind == "switch_in" else 3
            if event.kind == kind and event.name == self.options.event_name:
                self.trigger = event.tick
                self.trigger_wall = now
                self.phase = "recording"
                self.detail = f"Triggered on {event.name}"
        self.records.append(event)

    def add_batch(self, lost: int, events: list[Event], ring: Ring, now: float) -> str | None:
        if lost:
            self.dropped += lost
            tick = events[0].tick if events else ring.tick
            self.append(Event(tick, lost, 0, ""), ring.hz, now)
        for event in events:
            if self.trigger is not None and event.tick > self.trigger + round(self.options.post * ring.hz):
                return "Trigger window complete"
            self.append(event, ring.hz, now)
            if self.phase == "recording" and len(self.records) >= MAX_EVENTS:
                return "Capture event limit reached"
        if self.phase == "armed" and now - self.began >= self.options.timeout:
            self.phase = "cancelled"
            self.detail = "Timed out waiting for trigger"
        elif (self.options.mode != "triggered" and self.options.duration is not None
              and now - self.began >= self.options.duration):
            return "Manual time limit reached" if self.options.mode == "manual" else "Timed capture complete"
        elif self.trigger is not None and now - self.trigger_wall >= self.options.post + POLL_SECONDS:
            # If no events arrive at the end of the window, do not wait forever for an MCU timestamp.
            return "Trigger window complete"
        return None


class Controller:
    def __init__(self, tcl: Tcl, address: int, size: int, project: str, elf: Path, output: Path,
                 channels: tuple[Channel, ...] = ()):
        self.tcl, self.address, self.size = tcl, address, size
        self.project, self.elf, self.output = project, elf, output
        self.channels = channels
        self.lock = Lock()
        self.shutdown = Signal()
        self.disconnected = Signal()
        self.wakeup = Signal()
        self.thread = Thread(target=self.run, name="SWD capture", daemon=True)
        self.capture: Capture | None = None
        self.counter = 0
        self.stopping = False
        self.probe_error = ""

    def status(self) -> dict:
        with self.lock:
            capture = self.capture
            return {
                "project": self.project, "elf": str(self.elf), "capture_id": capture.id if capture else 0,
                "phase": capture.phase if capture else ("error" if self.probe_error else "idle"),
                "detail": capture.detail if capture else self.probe_error or "Connected to OpenOCD",
                "events": len(capture.records) if capture else 0, "dropped": capture.dropped if capture else 0,
            }

    def start(self, options: Request) -> None:
        with self.lock:
            if self.disconnected.is_set():
                raise ValueError(self.probe_error)
            if self.capture and self.capture.phase in ("armed", "recording"):
                raise ValueError("A capture is already active")
            self.counter += 1
            armed = options.mode == "triggered"
            self.capture = Capture(self.counter, options, "armed" if armed else "recording",
                                   "Waiting for trigger" if armed else "Recording")
            self.stopping = False
            self.wakeup.set()

    def stop(self, *, cancel: bool) -> None:
        with self.lock:
            if not self.capture or self.capture.phase not in ("armed", "recording"):
                raise ValueError("No active capture")
            if cancel or self.capture.phase == "armed":
                self.capture.phase = "cancelled"
                self.capture.detail = "Capture cancelled"
            else:
                self.stopping = True
            self.wakeup.set()

    def completed_path(self) -> Path | None:
        with self.lock:
            if self.capture and self.capture.phase == "done":
                return self.capture.path
            return None

    def _save(self, capture: Capture, hz: int, detail: str) -> None:
        try:
            trace = encode(capture.records, hz, capture.trigger, self.channels)
            with self.lock:
                if capture.phase != "recording" or self.shutdown.is_set():
                    return
                self.output.mkdir(parents=True, exist_ok=True)
                path = self.output / f"capture-{time_ns()}.pftrace"
                path.write_bytes(trace)
                capture.path, capture.phase, capture.detail = path, "done", detail
        except (OSError, ValueError) as ex:
            with self.lock:
                if capture.phase == "recording":
                    capture.phase, capture.detail = "error", str(ex)

    def run(self) -> None:
        current = None
        ring = None
        try:
            while not self.shutdown.is_set():
                poll_start = monotonic()
                with self.lock:
                    capture = self.capture
                    active = capture is not None and capture.phase in ("armed", "recording")
                if active:
                    assert capture is not None
                    try:
                        if capture is not current:
                            ring = Ring(self.tcl, self.address, self.size, self.channels)
                            current = capture
                            capture.began = monotonic()
                        assert ring is not None
                        lost, events = ring.poll()
                        with self.lock:
                            if capture is self.capture and capture.phase in ("armed", "recording"):
                                detail = capture.add_batch(lost, events, ring, monotonic())
                                if self.stopping and capture.phase == "recording":
                                    detail = "Capture stopped"
                            else:
                                detail = None
                        if detail:
                            self._save(capture, ring.hz, detail)
                    except ProbeError as ex:
                        with self.lock:
                            if capture.phase in ("armed", "recording"):
                                capture.phase, capture.detail = "error", str(ex)
                        # Distinguish bad target data from a closed debugger session.
                        self.tcl.check_connection()
                else:
                    self.tcl.check_connection()
                # Pace polls start-to-start so slow reads do not add another full gap.
                interval = POLL_SECONDS if active else 0.25
                self.wakeup.wait(max(0, interval - (monotonic() - poll_start)))
                self.wakeup.clear()
        except ProbeError as ex:
            with self.lock:
                self.probe_error = str(ex)
            self.disconnected.set()
        finally:
            self.tcl.close()

    def close(self) -> None:
        self.shutdown.set()
        self.wakeup.set()
        self.thread.join(timeout=2)

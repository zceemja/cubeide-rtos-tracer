from dataclasses import dataclass
from pathlib import Path
import socket
from struct import Struct
import time
from xml.etree import ElementTree

from elftools.elf.elffile import ELFFile

HEADER = Struct("<4I")
RECORD = Struct("<4I16s")
TELEMETRY = Struct("<Ii")
CHANNEL = Struct("<I48s16s")
SAMPLE, SPAN_BEGIN, SPAN_END = 4, 5, 6
MAGIC = 0x31535452
MASK = 0xFFFFFFFF
HALF = 1 << 31


class ProbeError(RuntimeError):
    pass


def project_image(project: Path, image: Path | None, build_config: str | None) -> tuple[str, Path]:
    project = project.resolve()
    name = ElementTree.parse(project / ".project").getroot().findtext("name")
    if not name or Path(name).name != name:
        raise ValueError(f"Invalid Eclipse project name in {project / '.project'}")
    if image is not None:
        image = project / image
    elif build_config is not None:
        image = project / build_config / f"{name}.elf"
    else:
        images = sorted(project.glob(f"*/{name}.elf"))
        if len(images) != 1:
            raise ValueError(f"Expected one built {name}.elf, found {len(images)}; use --build-config or --elf")
        image = images[0]
    return name, image.resolve(strict=True)


@dataclass(frozen=True, slots=True)
class Channel:
    kind: int
    name: str
    unit: str


def trace_image(image: Path) -> tuple[int, int, tuple[Channel, ...]]:
    with image.open("rb") as stream:
        elf = ELFFile(stream)
        if not elf.little_endian or elf.header["e_machine"] != "EM_ARM":
            raise ValueError(f"Expected a little-endian ARM ELF: {image}")
        symbols = elf.get_section_by_name(".symtab")
        ring = next((symbol for symbol in (symbols.get_symbol_by_name("rtos_trace_buffer") or ())
                     if symbol["st_shndx"] != "SHN_UNDEF"), None) if symbols else None
        if ring is None:
            raise ValueError(f"{image} has no rtos_trace_buffer symbol; build the trace-enabled firmware")
        registry = symbols.get_symbol_by_name("rtos_trace_channels")
        if not registry:
            return ring["st_value"], ring["st_size"], ()
        symbol, = registry
        section = elf.get_section(symbol["st_shndx"])
        offset = symbol["st_value"] - section["sh_addr"]
        data = section.data()[offset:offset + symbol["st_size"]]
        if not data or len(data) != symbol["st_size"] or len(data) % CHANNEL.size:
            raise ValueError(f"Invalid trace channel registry in {image}")
        channels = tuple(Channel(kind, name.partition(b"\0")[0].decode(), unit.partition(b"\0")[0].decode())
                         for kind, name, unit in CHANNEL.iter_unpack(data))
        if any(channel.kind not in (SAMPLE, SPAN_BEGIN) or not channel.name for channel in channels):
            raise ValueError(f"Invalid trace channel registry in {image}")
        return ring["st_value"], ring["st_size"], channels


class Tcl:
    """One non-concurrent connection to the OpenOCD Tcl RPC service."""

    def __init__(self, endpoint: tuple[str, int]):
        self.sock = socket.create_connection(endpoint, timeout=1)
        self.pending = bytearray()

    def close(self) -> None:
        self.sock.close()

    def command(self, command: str) -> str:
        try:
            self.sock.sendall(command.encode("ascii") + b"\x1a")
            while (end := self.pending.find(b"\x1a")) < 0:
                chunk = self.sock.recv(8192)
                if not chunk:
                    raise ProbeError("OpenOCD closed the connection")
                self.pending.extend(chunk)
            reply = self.pending[:end].decode("utf-8", "replace")
            del self.pending[:end + 1]
            return reply
        except OSError as ex:
            raise ProbeError(f"OpenOCD connection failed: {ex}") from ex

    def query(self, command: str) -> str:
        # OpenOCD sends top-level Tcl results to both the console and the RPC
        # socket. A top-level JIM_EXIT returns the value only on the socket;
        # it does not stop OpenOCD.
        return self.command(f"return -level 0 -code exit [{command}]")

    def check_connection(self) -> None:
        self.command("list")  # Empty Tcl result: nothing to print.

    def read(self, address: int, size: int) -> bytes:
        reply = self.query(f"read_memory 0x{address:x} 32 {size // 4}")
        try:
            words = [int(word, 0) for word in reply.split()]
            if len(words) == size // 4:
                return b"".join(word.to_bytes(4, "little") for word in words)
        except (ValueError, OverflowError):
            pass
        raise ProbeError(f"OpenOCD could not read {size} bytes at 0x{address:x}: {reply[:160]}")


def connect(endpoint: tuple[str, int], *, wait_ready: bool, timeout: float) -> Tcl:
    deadline = time.monotonic() + timeout
    while True:
        client = None
        try:
            client = Tcl(endpoint)
            if not wait_ready or client.query("info exists rtos_trace_ready").strip() == "1":
                return client
            error = "CubeIDE has not completed the firmware download"
        except (OSError, ProbeError) as ex:
            error = str(ex)
        if client is not None:
            client.close()
        if not wait_ready or time.monotonic() >= deadline:
            raise ProbeError(f"OpenOCD at {endpoint[0]}:{endpoint[1]}: {error}")
        time.sleep(0.1)


@dataclass(frozen=True, slots=True)
class Event:
    tick: int
    task: int
    kind: int
    name: str
    channel: int = 0
    value: int = 0


class Ring:
    def __init__(self, tcl: Tcl, address: int, size: int, channels: tuple[Channel, ...] = ()):
        self.tcl = tcl
        self.address = address
        self.channels = channels
        magic, self.capacity, self.hz, self.cursor = HEADER.unpack(tcl.read(address, HEADER.size))
        if (magic != MAGIC or self.capacity < 2 or self.capacity & (self.capacity - 1)
                or HEADER.size + RECORD.size * self.capacity != size or not self.hz):
            raise ProbeError("Trace ring is uninitialized or does not match the ELF ABI; resume the matching firmware")
        self.last_tick: int | None = None
        self.tick = 0

    def _published(self) -> int:
        return int.from_bytes(self.tcl.read(self.address + 12, 4), "little")

    def tail(self) -> None:
        self.cursor = self._published()
        self.last_tick = None
        self.tick = 0

    def poll(self) -> tuple[int, list[Event]]:
        head = self._published()
        lag = (head - self.cursor) & MASK
        if lag >= HALF:
            raise ProbeError("Target reset during capture")
        if not lag:
            return 0, []

        # Leave the oldest slot out: the producer may be replacing it before it
        # publishes the next head. Recheck after the read for further overwrites.
        count = min(lag, self.capacity - 1)
        first = (head - count + 1) & MASK
        offset = (first - 1) & (self.capacity - 1)
        raw = bytearray()
        remaining = count
        while remaining:
            batch = min(remaining, self.capacity - offset, 128)
            raw.extend(self.tcl.read(self.address + HEADER.size + offset * RECORD.size, batch * RECORD.size))
            remaining -= batch
            offset = (offset + batch) & (self.capacity - 1)
        latest = self._published()
        advanced = (latest - head) & MASK
        if advanced >= HALF:
            raise ProbeError("Target reset during capture")
        overwritten = min(count, max(0, advanced + count - (self.capacity - 1)))
        self.cursor = head
        events = []
        for i in range(overwritten, count):
            seq, tick, task, kind, payload = RECORD.unpack_from(raw, i * RECORD.size)
            expected_seq = (first + i) & MASK
            if seq != expected_seq:
                raise ProbeError(f"Trace sequence mismatch (expected {expected_seq}, got {seq}); "
                                 "check that the ELF matches the flashed firmware")
            if not 1 <= kind <= SPAN_END:
                raise ProbeError(f"Unsupported trace event type {kind}; "
                                 "use the recorder version that matches the firmware")
            if self.last_tick is not None:
                self.tick += (tick - self.last_tick) & MASK
            self.last_tick = tick
            if kind >= SAMPLE:
                channel, value = TELEMETRY.unpack_from(payload)
                expected = SAMPLE if kind == SAMPLE else SPAN_BEGIN
                if channel >= len(self.channels) or self.channels[channel].kind != expected:
                    raise ProbeError(f"Trace channel {channel} does not match the ELF; flash the matching firmware")
                events.append(Event(self.tick, task, kind, "", channel, value if kind == SAMPLE else 0))
            else:
                events.append(Event(self.tick, task, kind, payload.partition(b"\0")[0].decode("utf-8", "replace")))
        return lag - count + overwritten, events

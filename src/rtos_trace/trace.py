from collections.abc import Iterable

from perfetto.protos.perfetto.trace.perfetto_trace_pb2 import Trace, TrackEvent

from .probe import Event


def encode(events: Iterable[Event], hz: int, trigger: int | None) -> bytes:
    trace = Trace()
    tracks: set[int] = set()
    active: Event | None = None

    def track(uuid: int, name: str) -> None:
        if uuid not in tracks:
            descriptor = trace.packet.add().track_descriptor
            descriptor.uuid = uuid
            descriptor.name = name
            tracks.add(uuid)

    def emit(tick: int, uuid: int, kind: int, name: str = "") -> None:
        packet = trace.packet.add(timestamp=tick * 1_000_000_000 // hz, trusted_packet_sequence_id=1)
        packet.track_event.track_uuid = uuid
        packet.track_event.type = kind
        if name:
            packet.track_event.name = name

    track(1, "Capture events")
    for event in events:
        if trigger is not None and event.tick >= trigger:
            emit(trigger, 1, TrackEvent.TYPE_INSTANT, "Trigger")
            trigger = None
        if event.kind == 0:
            active = None
            emit(event.tick, 1, TrackEvent.TYPE_INSTANT, f"Lost {event.task} events")
        elif event.kind == 3:
            emit(event.tick, 1, TrackEvent.TYPE_INSTANT, event.name)
        elif event.kind == 1:
            active = event
        elif active is not None:
            if event.task == active.task:
                name = active.name or f"Task {active.task}"
                uuid = active.task + 2
                track(uuid, name)
                emit(active.tick, uuid, TrackEvent.TYPE_SLICE_BEGIN, name)
                emit(event.tick, uuid, TrackEvent.TYPE_SLICE_END)
            active = None
    if trigger is not None:
        emit(trigger, 1, TrackEvent.TYPE_INSTANT, "Trigger")
    return trace.SerializeToString()

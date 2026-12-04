from collections.abc import Iterable

from perfetto.protos.perfetto.trace.perfetto_trace_pb2 import Trace, TrackEvent

from .probe import Channel, Event, SAMPLE, SPAN_BEGIN, SPAN_END


def encode(events: Iterable[Event], hz: int, trigger: int | None, channels: tuple[Channel, ...]) -> bytes:
    trace = Trace()
    tracks: dict[int, str] = {}
    spans: dict[tuple[int, int], list[tuple[int, int]]] = {}
    span_tracks: dict[tuple[int, int], int] = {}
    span_edges: list[tuple[int, int, int, int, str]] = []
    active: Event | None = None

    def track(uuid: int, name: str, unit: str | None = None) -> None:
        if uuid not in tracks:
            descriptor = trace.packet.add().track_descriptor
            descriptor.uuid = uuid
            descriptor.name = name
            if unit is not None:
                descriptor.counter.unit_name = unit
            tracks[uuid] = name

    def emit(tick: int, uuid: int, kind: int, name: str = "", value: int | None = None) -> None:
        packet = trace.packet.add(timestamp=tick * 1_000_000_000 // hz, trusted_packet_sequence_id=1)
        packet.track_event.track_uuid = uuid
        packet.track_event.type = kind
        if name:
            packet.track_event.name = name
        if value is not None:
            packet.track_event.counter_value = value

    track(1, "Capture events")
    for index, event in enumerate(events):
        if trigger is not None and event.tick >= trigger:
            emit(trigger, 1, TrackEvent.TYPE_INSTANT, "Trigger")
            trigger = None
        if event.kind == 0:
            active = None
            spans.clear()
            emit(event.tick, 1, TrackEvent.TYPE_INSTANT, f"Lost {event.task} events")
        elif event.kind == 3:
            emit(event.tick, 1, TrackEvent.TYPE_INSTANT, event.name)
        elif event.kind == 1:
            active = event
        elif event.kind == 2 and active is not None:
            if event.task == active.task:
                name = active.name or f"Task {active.task}"
                uuid = active.task + 2
                track(uuid, name)
                emit(active.tick, uuid, TrackEvent.TYPE_SLICE_BEGIN, name)
                emit(event.tick, uuid, TrackEvent.TYPE_SLICE_END)
            active = None
        elif event.kind == SAMPLE:
            channel = channels[event.channel]
            uuid = (1 << 33) + event.channel
            track(uuid, channel.name, channel.unit)
            emit(event.tick, uuid, TrackEvent.TYPE_COUNTER, value=event.value)
        elif event.kind == SPAN_BEGIN:
            spans.setdefault((event.task, event.channel), []).append((index, event.tick))
        elif event.kind == SPAN_END:
            key = (event.task, event.channel)
            if starts := spans.get(key):
                start_index, start_tick = starts.pop()
                if not starts:
                    del spans[key]
                uuid = span_tracks.get(key)
                if uuid is None:
                    uuid = (1 << 34) + len(span_tracks)
                    span_tracks[key] = uuid
                name = channels[event.channel].name
                span_edges.append((start_index, start_tick, uuid, TrackEvent.TYPE_SLICE_BEGIN, name))
                span_edges.append((index, event.tick, uuid, TrackEvent.TYPE_SLICE_END, ""))
    if trigger is not None:
        emit(trigger, 1, TrackEvent.TYPE_INSTANT, "Trigger")
    for (task, channel_id), uuid in span_tracks.items():
        owner = tracks.get(task + 2, f"Task {task}")
        track(uuid, f"{channels[channel_id].name} ({owner})")
    # Match before emitting so a lost or incomplete span cannot leave a dangling
    # slice. Preserve source order for nested edges with identical timestamps.
    for _, tick, uuid, kind, name in sorted(span_edges):
        emit(tick, uuid, kind, name)
    return trace.SerializeToString()

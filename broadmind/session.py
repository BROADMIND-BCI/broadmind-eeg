"""Session and event model — ENGINE-CONTRACT §7.

The event stream is how the UI, the logger and the file writer stay consistent: all three consume
the same events, so a dropped sample is reported once and written once.

This module is deliberately free of I/O, threads and clock reads. Every number it reports is derived
from the sample sequence itself, so the same byte stream always produces the same events — which is
what makes it pinnable with golden vectors, and what lets the Android and iOS ports be diffed against
it.

Integer sample numbering is 8-bit on the wire (§2.3); gaps, replays and wraps are all handled with
modular arithmetic, never with wall-clock time.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, ClassVar, Mapping, Sequence

__all__ = [
    "SessionState",
    "LEGAL_TRANSITIONS",
    "Event",
    "SessionStarted",
    "SessionStopped",
    "TransportLost",
    "TransportReconnected",
    "ProtocolReset",
    "SamplesDropped",
    "Saturation",
    "SessionError",
    "SessionTracker",
    "PACKET_BYTES",
]

#: Bytes per sample on the wire (§2), used for the byte accounting in stop summaries.
PACKET_BYTES: int = 33

#: The 8-bit sample-number space (§2.3).
_SAMPLE_MODULUS: int = 256


class SessionState(str, Enum):
    """The states in §7, as values that survive JSON round-trips."""

    IDLE = "idle"
    CONNECTING = "connecting"
    STREAMING = "streaming"
    PAUSED = "paused"
    STOPPING = "stopping"
    LOST = "lost"
    RECONNECTING = "reconnecting"


#: The only legal transitions (§7). Anything else raises :class:`SessionError`.
LEGAL_TRANSITIONS: dict[SessionState, frozenset[SessionState]] = {
    SessionState.IDLE: frozenset({SessionState.CONNECTING}),
    SessionState.CONNECTING: frozenset({SessionState.STREAMING, SessionState.IDLE}),
    SessionState.STREAMING: frozenset(
        {SessionState.PAUSED, SessionState.STOPPING, SessionState.LOST}
    ),
    SessionState.PAUSED: frozenset({SessionState.STREAMING, SessionState.STOPPING}),
    SessionState.STOPPING: frozenset({SessionState.IDLE}),
    SessionState.LOST: frozenset({SessionState.RECONNECTING, SessionState.IDLE}),
    SessionState.RECONNECTING: frozenset({SessionState.STREAMING, SessionState.IDLE}),
}


class SessionError(RuntimeError):
    """Raised for an illegal state transition or a malformed observation."""


@dataclass(frozen=True)
class Event:
    """Base class for everything a session reports."""

    kind: ClassVar[str] = "event"


@dataclass(frozen=True)
class SessionStarted(Event):
    kind: ClassVar[str] = "session_started"
    transport: str
    gain: float
    sampling_rate: float
    n_channels: int
    filter_settings: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SessionStopped(Event):
    kind: ClassVar[str] = "session_stopped"
    duration_s: float
    samples: int
    bytes_written: int
    samples_dropped: int
    duplicates_ignored: int


@dataclass(frozen=True)
class TransportLost(Event):
    kind: ClassVar[str] = "transport_lost"
    reason: str
    last_sample_number: int


@dataclass(frozen=True)
class TransportReconnected(Event):
    kind: ClassVar[str] = "transport_reconnected"
    gap_estimate: int


@dataclass(frozen=True)
class ProtocolReset(Event):
    kind: ClassVar[str] = "protocol_reset"
    bytes_discarded: int


@dataclass(frozen=True)
class SamplesDropped(Event):
    kind: ClassVar[str] = "samples_dropped"
    count: int


@dataclass(frozen=True)
class Saturation(Event):
    kind: ClassVar[str] = "saturation"
    per_channel: tuple[int, ...]


class SessionTracker:
    """Consumes sample numbers and emits §7 events.

    Parameters
    ----------
    sampling_rate:
        Sample rate in Hz, used to turn a sample count into a duration.
    expected_channels:
        Channel count the transport is expected to deliver; recorded in
        :class:`SessionStarted` and checked against observations that carry one.

    Notes
    -----
    ``observe`` takes the 8-bit wire sample number, not a Sample object: the
    tracker must work for every transport, including ones that never decode a
    packet into Python objects.
    """

    def __init__(self, sampling_rate: float = 250.0, expected_channels: int = 8) -> None:
        sampling_rate = float(sampling_rate)
        if sampling_rate <= 0:
            raise ValueError(f"sampling_rate must be positive, got {sampling_rate}")
        self.sampling_rate = sampling_rate
        self.expected_channels = int(expected_channels)
        self.state: SessionState = SessionState.IDLE
        self.samples: int = 0
        self.samples_dropped: int = 0
        self.duplicates_ignored: int = 0
        self.bytes_discarded: int = 0
        self.saturation_per_channel: list[int] = [0] * self.expected_channels
        self._last_sample_number: int | None = None
        self._lost_at: int | None = None
        self._started: SessionStarted | None = None

    # -- transitions -----------------------------------------------------------------
    def _transition(self, target: SessionState) -> None:
        allowed = LEGAL_TRANSITIONS[self.state]
        if target not in allowed:
            raise SessionError(f"illegal transition {self.state.value} -> {target.value}")
        self.state = target

    def start(
        self,
        transport: str,
        gain: float = 5.0,
        n_channels: int | None = None,
        filter_settings: Mapping[str, Any] | None = None,
    ) -> tuple[Event, ...]:
        """Begin a session. Emits :class:`SessionStarted` immediately (§7)."""
        self._transition(SessionState.CONNECTING)
        n = self.expected_channels if n_channels is None else int(n_channels)
        if n != self.expected_channels:
            raise SessionError(
                f"transport reports {n} channels, tracker expects {self.expected_channels}"
            )
        started = SessionStarted(
            transport=str(transport),
            gain=float(gain),
            sampling_rate=self.sampling_rate,
            n_channels=n,
            filter_settings=dict(filter_settings or {}),
        )
        self._started = started
        self._transition(SessionState.STREAMING)
        return (started,)

    def pause(self) -> tuple[Event, ...]:
        self._transition(SessionState.PAUSED)
        return ()

    def resume(self) -> tuple[Event, ...]:
        self._transition(SessionState.STREAMING)
        return ()

    def stop(self) -> tuple[Event, ...]:
        """End the session. Emits any pending saturation, then :class:`SessionStopped`."""
        self._transition(SessionState.STOPPING)
        events: list[Event] = []
        if any(self.saturation_per_channel):
            events.append(Saturation(per_channel=tuple(self.saturation_per_channel)))
        events.append(
            SessionStopped(
                duration_s=self.duration_s,
                samples=self.samples,
                bytes_written=self.samples * PACKET_BYTES,
                samples_dropped=self.samples_dropped,
                duplicates_ignored=self.duplicates_ignored,
            )
        )
        self._transition(SessionState.IDLE)
        return tuple(events)

    # -- observations ----------------------------------------------------------------
    def observe(self, sample_number: int) -> tuple[Event, ...]:
        """Feed one sample number. Returns events caused by it."""
        if self.state not in (SessionState.STREAMING, SessionState.PAUSED):
            raise SessionError(f"cannot observe a sample in state {self.state.value}")
        number = int(sample_number)
        if not 0 <= number < _SAMPLE_MODULUS:
            # Accept a full counter and reduce it: transports may pass an unwrapped 32-bit counter.
            number %= _SAMPLE_MODULUS

        events: list[Event] = []
        if self._last_sample_number is not None:
            delta = (number - self._last_sample_number) % _SAMPLE_MODULUS
            if delta == 0:
                self.duplicates_ignored += 1        # replayed frame: report nothing new
                return ()
            if delta > 1:
                missing = delta - 1
                self.samples_dropped += missing
                events.append(SamplesDropped(count=missing))
        self._last_sample_number = number
        self.samples += 1
        return tuple(events)

    def observe_saturation(self, per_channel: Sequence[int]) -> None:
        """Record clamped samples per channel (counts, not booleans)."""
        counts = list(per_channel)
        if len(counts) != self.expected_channels:
            raise SessionError(
                f"expected {self.expected_channels} channel counts, got {len(counts)}"
            )
        for i, value in enumerate(counts):
            if value < 0:
                raise SessionError(f"negative saturation count on channel {i}")
            self.saturation_per_channel[i] += int(value)

    # -- link events -----------------------------------------------------------------
    def mark_lost(self, reason: str = "disconnected") -> tuple[Event, ...]:
        self._transition(SessionState.LOST)
        last = -1 if self._last_sample_number is None else self._last_sample_number
        self._lost_at = self.samples
        return (TransportLost(reason=str(reason), last_sample_number=last),)

    def mark_reconnected(self) -> tuple[Event, ...]:
        self._transition(SessionState.RECONNECTING)
        gap = self.samples_dropped
        events = (TransportReconnected(gap_estimate=int(gap)),)
        self._transition(SessionState.STREAMING)
        return events

    def reset_framing(self, bytes_discarded: int = 0) -> tuple[Event, ...]:
        """Report a framing loss (§1 rule 1). Legal while streaming or lost."""
        discarded = int(bytes_discarded)
        if discarded < 0:
            raise SessionError(f"bytes_discarded must be >= 0, got {discarded}")
        self.bytes_discarded += discarded
        return (ProtocolReset(bytes_discarded=discarded),)

    # -- derived ---------------------------------------------------------------------
    @property
    def duration_s(self) -> float:
        return self.samples / self.sampling_rate

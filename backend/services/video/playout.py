"""Live playout buffer and HLS playlist rendering for DTN video streams.

Pure logic, no I/O — unit-tested in ``backend/tests/test_video.py``.

A DTN path delivers segments late, out of order, in bursts (after an outage)
or never (TTL expiry). Live HLS, however, needs an append-only, in-order list.
:class:`LivePlayout` bridges the two with a playout (jitter) buffer:

* Segments are published strictly in sequence order.
* When the next segment is missing but a LATER one has already arrived, we wait
  up to ``playout_delay`` seconds (measured from that later arrival) for the gap
  to fill, then skip it and mark a discontinuity.
* A segment that arrives after its slot was skipped is counted as *late*: it is
  too late for the live view but still part of the full recording (the replay
  playlist), which is DTN's store-and-forward promise.
* Segments the sender reports as dropped at the source are skipped immediately.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass
class SegmentInfo:
    seq: int
    duration: float
    received: float          # wall-clock arrival at the receiver
    sent: float | None = None
    size: int = 0


@dataclass
class Published:
    seq: int
    duration: float
    discontinuity: bool = False


@dataclass
class LivePlayout:
    playout_delay: float
    window: int = 30
    received: dict[int, SegmentInfo] = field(default_factory=dict)
    published: list[Published] = field(default_factory=list)
    next_seq: int = 0
    skipped: set[int] = field(default_factory=set)
    late: set[int] = field(default_factory=set)
    abandoned: set[int] = field(default_factory=set)
    duplicates: int = 0
    expected_total: int | None = None   # set when the sender has finished
    closed: bool = False                # receiver done: nothing more will come
    _pending_discontinuity: bool = False

    # ── Inputs ────────────────────────────────────────────────────

    def add(self, info: SegmentInfo) -> bool:
        """Register an arrived segment. Returns False for a duplicate."""
        if info.seq in self.received:
            self.duplicates += 1
            return False
        self.received[info.seq] = info
        if self.expected_total is not None and info.seq >= self.expected_total:
            self.expected_total = info.seq + 1   # the sender's count was stale
        if info.seq < self.next_seq and info.seq in self.skipped:
            self.late.add(info.seq)
        return True

    def abandon(self, seq: int) -> None:
        """The sender dropped ``seq`` before it ever entered the network."""
        if seq not in self.received:
            self.abandoned.add(seq)

    def finish(self, total: int) -> None:
        """The sender is done; ``total`` segments (0..total-1) exist."""
        self.expected_total = total

    def close(self) -> None:
        """No further segments can arrive (receiver stopped)."""
        self.closed = True

    # ── Scheduling ────────────────────────────────────────────────

    def tick(self, now: float) -> int:
        """Advance the playout point. Returns how many segments were published."""
        published = 0
        while True:
            seq = self.next_seq
            if self.expected_total is not None and seq >= self.expected_total:
                break
            if seq in self.received:
                info = self.received[seq]
                self.published.append(Published(seq, info.duration,
                                                self._pending_discontinuity))
                self._pending_discontinuity = False
                self.next_seq += 1
                published += 1
                continue
            if seq in self.abandoned:
                self._skip(seq)
                continue
            if self.closed:
                # Nothing more will arrive: skip remaining gaps, but only up to
                # what is known to exist (never loop past the last segment).
                upper = (self.expected_total if self.expected_total is not None
                         else (max(self.received) + 1 if self.received else 0))
                if seq < upper:
                    self._skip(seq)
                    continue
                break
            later =[s.received for s in self.received.values() if s.seq > seq]
            if not later:
                break               # nothing beyond the gap yet: keep waiting
            if now - min(later) >= self.playout_delay:
                self._skip(seq)
                continue
            break
        return published

    def _skip(self, seq: int) -> None:
        self.skipped.add(seq)
        self._pending_discontinuity = bool(self.published)
        self.next_seq += 1

    @property
    def complete(self) -> bool:
        """True once every expected segment has been published or skipped."""
        if self.closed:
            return True
        return self.expected_total is not None and self.next_seq >= self.expected_total

    # ── Playlists ─────────────────────────────────────────────────

    def live_playlist(self, uri_prefix: str = "segments/") -> str | None:
        """Sliding-window live playlist, or None before the first segment."""
        if not self.published:
            return None
        window = self.published[-self.window:]
        first_index = len(self.published) - len(window)
        disc_before = sum(1 for p in self.published[:first_index] if p.discontinuity)
        target = max(1, math.ceil(max(p.duration for p in window)))
        lines = ["#EXTM3U", "#EXT-X-VERSION:3",
                 f"#EXT-X-TARGETDURATION:{target}",
                 f"#EXT-X-MEDIA-SEQUENCE:{first_index}"]
        if disc_before:
            lines.append(f"#EXT-X-DISCONTINUITY-SEQUENCE:{disc_before}")
        for p in window:
            if p.discontinuity:
                lines.append("#EXT-X-DISCONTINUITY")
            lines.append(f"#EXTINF:{p.duration:.3f},")
            lines.append(f"{uri_prefix}{p.seq}.ts")
        if self.complete:
            lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    def replay_playlist(self, uri_prefix: str = "segments/") -> str | None:
        """VOD snapshot of EVERYTHING received so far, in sequence order —
        including segments that arrived too late for the live view."""
        seqs = sorted(self.received)
        if not seqs:
            return None
        target = max(1, math.ceil(max(self.received[s].duration for s in seqs)))
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-PLAYLIST-TYPE:VOD",
                 f"#EXT-X-TARGETDURATION:{target}", "#EXT-X-MEDIA-SEQUENCE:0"]
        prev = None
        for s in seqs:
            if prev is not None and s != prev + 1:
                lines.append("#EXT-X-DISCONTINUITY")
            lines.append(f"#EXTINF:{self.received[s].duration:.3f},")
            lines.append(f"{uri_prefix}{s}.ts")
            prev = s
        lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"


def latency_summary(values_ms: list[float]) -> dict:
    """min / avg / p50 / p95 / max / last of a latency series (milliseconds)."""
    if not values_ms:
        return {"count": 0}
    ordered = sorted(values_ms)

    def pct(p: float) -> float:
        idx = min(len(ordered) - 1, max(0, math.ceil(p * len(ordered)) - 1))
        return ordered[idx]

    return {
        "count": len(values_ms),
        "last": round(values_ms[-1]),
        "min": round(ordered[0]),
        "avg": round(sum(values_ms) / len(values_ms)),
        "p50": round(pct(0.50)),
        "p95": round(pct(0.95)),
        "max": round(ordered[-1]),
    }

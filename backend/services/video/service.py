"""Video streaming over DTN: orchestrates dtnvideo agents on ION nodes.

Lifecycle of a stream ``S`` from node A to node B::

    create   validate path + node image, install the agent, declare the
             ION endpoints ipn:A.(1000+S) / ipn:B.(1000+S), start the receiver
             on B, then the sender on A.
    sync     (background, ~1 s) pull new tx/rx events from both agents, copy
             newly received segments into the host cache, advance the playout
             buffer, compute status + statistics.
    stop     stop the sender (it flushes its last segment); the receiver keeps
             DRAINING bundles still in the network until all arrived or the
             bundle lifetime (TTL) has passed, then stops.
    delete   stop both agents, remove endpoints, node dirs and host cache.

Design invariant (same as DockerManager): the nodes are the source of truth.
Each agent writes a manifest, so :meth:`reconcile` re-adopts running streams
after a backend restart instead of orphaning them.
"""

from __future__ import annotations

import hashlib
import secrets
import json
import shutil
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from backend import settings
from backend.errors import (
    BackendTimeout,
    CapacityError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from backend.services.video.playout import LivePlayout, SegmentInfo, latency_summary
from backend.services.video.uploads import UploadStore

AGENT_SOURCE = (Path(__file__).resolve().parents[3]
                / "docker" / "dtnvideo" / "dtnvideo.py")
SERVICE_BASE = 1000
RESOLUTIONS = {"320x180": (320, 180), "640x360": (640, 360),
               "854x480": (854, 480), "1280x720": (1280, 720)}
PATTERNS = ("testsrc2", "testsrc", "smptehdbars", "smptebars",
            "rgbtestsrc", "mandelbrot", "life")
ACTIVE = {"starting", "streaming", "stalled", "stopping", "draining"}
DRAIN_GRACE_SECONDS = 15
FETCH_PER_TICK = 20
IMAGE_HINT = ("Rebuild the node image (./start.sh --rebuild) and recreate the "
              "nodes (Export -> Clear All -> Import keeps your topology).")


# ── Configuration ────────────────────────────────────────────────

@dataclass
class StreamConfig:
    src: int
    dst: int
    source: str = "testsrc"          # "testsrc" | "file"
    pattern: str = "testsrc2"
    upload_id: str | None = None
    loop: bool = True
    resolution: str = "640x360"
    fps: int = 15
    bitrate_kbps: int = 400
    segment_seconds: float = 2.0
    duration_seconds: int = 120      # 0 = until stopped (capped)
    ttl_seconds: int = 600
    priority: int = 1                # 0 bulk, 1 standard, 2 expedited
    audio: bool = False
    playout_delay_seconds: float | None = None
    auto_route: bool = True

    def validate(self) -> None:
        if self.src == self.dst:
            raise ValidationError("Source and destination must be different nodes")
        if self.source not in ("testsrc", "file"):
            raise ValidationError(f"Unknown source '{self.source}'")
        if self.source == "testsrc" and self.pattern not in PATTERNS:
            raise ValidationError(f"Unknown test pattern '{self.pattern}'")
        if self.source == "file" and not self.upload_id:
            raise ValidationError("A video file source needs an upload_id")
        if self.resolution not in RESOLUTIONS:
            raise ValidationError(f"Unsupported resolution '{self.resolution}'")
        checks = [
            (1 <= self.fps <= 30, "fps must be 1-30"),
            (50 <= self.bitrate_kbps <= 4000, "bitrate must be 50-4000 kbit/s"),
            (0.5 <= self.segment_seconds <= 10, "segment must be 0.5-10 s"),
            (0 <= self.duration_seconds <= settings.MAX_STREAM_SECONDS,
             f"duration must be 0-{settings.MAX_STREAM_SECONDS} s"),
            (5 <= self.ttl_seconds <= 86400, "TTL must be 5-86400 s"),
            (self.priority in (0, 1, 2), "priority must be 0, 1 or 2"),
        ]
        for ok, msg in checks:
            if not ok:
                raise ValidationError(msg)
        if self.playout_delay_seconds is not None and \
                not 0 <= self.playout_delay_seconds <= 600:
            raise ValidationError("playout delay must be 0-600 s")

    @property
    def effective_duration(self) -> int:
        return self.duration_seconds or settings.MAX_STREAM_SECONDS

    @property
    def playout_delay(self) -> float:
        if self.playout_delay_seconds is not None:
            return float(self.playout_delay_seconds)
        return 3 * float(self.segment_seconds)

    @classmethod
    def from_dict(cls, data: dict) -> "StreamConfig":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


# ── Runtime record ───────────────────────────────────────────────

@dataclass
class VideoStream:
    id: int
    config: StreamConfig
    created: float
    path: list[int] = field(default_factory=list)
    token: str = field(default_factory=lambda: secrets.token_hex(6))
    status: str = "starting"
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    started: float | None = None
    playout: LivePlayout = None  # type: ignore[assignment]
    tx_offset: int = 0
    rx_offset: int = 0
    sender_state: dict = field(default_factory=dict)
    receiver_state: dict = field(default_factory=dict)
    sender_alive: bool = False
    receiver_alive: bool = False
    sender_final: bool = False
    receiver_final: bool = False
    receiver_stop_issued: bool = False
    stop_requested: bool = False
    stop_delivered: bool = False      # the sender agent acknowledged the stop
    starting: bool = True             # create() is still spawning the agents
    sent: dict = field(default_factory=dict)          # seq -> tx event
    dropped: set = field(default_factory=set)
    send_failures: int = 0
    corrupt: int = 0
    foreign: int = 0
    pending: deque = field(default_factory=deque)     # rx events awaiting fetch
    latencies_ms: list = field(default_factory=list)
    beyond_ttl: int = 0
    bytes_received: int = 0
    last_rx: float | None = None
    last_sent: float | None = None
    sender_done_at: float | None = None
    finished_at: float | None = None
    ffmpeg_log: str | None = None
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def __post_init__(self):
        if self.playout is None:
            self.playout = LivePlayout(playout_delay=self.config.playout_delay)

    @property
    def service(self) -> int:
        return SERVICE_BASE + self.id


def shortest_path(adj: dict[int, set[int]], src: int, dst: int) -> list[int]:
    """BFS path src -> dst over the link graph ([] when unreachable)."""
    prev = {src: None}
    queue = deque([src])
    while queue:
        cur = queue.popleft()
        if cur == dst:
            break
        for nb in sorted(adj.get(cur, ())):
            if nb not in prev:
                prev[nb] = cur
                queue.append(nb)
    if dst not in prev:
        return []
    path, cur = [], dst
    while cur is not None:
        path.append(cur)
        cur = prev[cur]
    return path[::-1]


# ── Service ──────────────────────────────────────────────────────

class VideoStreamService:
    """Owns all video streams. ``provider`` is the topology (DockerManager in
    production): has_node, node_ids, adjacency, ensure_routes, node_io."""

    def __init__(self, provider, media_dir, uploads: UploadStore | None = None,
                 agent_source: Path = AGENT_SOURCE, clock=time.time):
        self.provider = provider
        self.media_dir = Path(media_dir)
        self.cache_root = self.media_dir / "streams"
        self.uploads = uploads or UploadStore(self.media_dir / "uploads",
                                              settings.MAX_VIDEO_UPLOAD_BYTES)
        self._agent_bytes = Path(agent_source).read_bytes()
        self._agent_sha = hashlib.sha256(self._agent_bytes).hexdigest()
        self._clock = clock
        self._lock = threading.RLock()        # guards self.streams / ids
        self._sync_lock = threading.Lock()    # one sync/teardown at a time
        self.streams: dict[int, VideoStream] = {}
        self._next_id = 1

    # ── Queries ───────────────────────────────────────────────────

    def list(self) -> list[dict]:
        with self._lock:
            streams = sorted(self.streams.values(), key=lambda s: s.id)
        return [self.to_dict(s) for s in streams]

    def get(self, stream_id: int) -> VideoStream:
        with self._lock:
            stream = self.streams.get(stream_id)
        if stream is None:
            raise NotFoundError(f"Stream {stream_id} does not exist")
        return stream

    # ── Create ────────────────────────────────────────────────────

    def create(self, cfg: StreamConfig) -> VideoStream:
        cfg.validate()
        if not self.provider.has_node(cfg.src):
            raise NotFoundError(f"Node {cfg.src} does not exist")
        if not self.provider.has_node(cfg.dst):
            raise NotFoundError(f"Node {cfg.dst} does not exist")
        if cfg.source == "file":
            self.uploads.get(cfg.upload_id)   # 404 / 400 early
        path = shortest_path(self.provider.adjacency(), cfg.src, cfg.dst)
        if not path:
            raise ValidationError(
                f"No path from N{cfg.src} to N{cfg.dst}: link the nodes first")

        with self._lock:
            active = sum(1 for s in self.streams.values() if s.status in ACTIVE)
            if active >= settings.MAX_STREAMS:
                raise CapacityError(
                    f"Stream cap reached (MAX_STREAMS={settings.MAX_STREAMS})")
            sid = self._allocate_id()
            stream = VideoStream(id=sid, config=cfg, created=self._clock(), path=path)
            self.streams[sid] = stream     # reserve the id

        try:
            self._start(stream)
        except Exception:
            self._teardown(stream)
            with self._lock:
                self.streams.pop(sid, None)
            raise
        finally:
            with stream.lock:
                stream.starting = False
                stop_now = stream.stop_requested and not stream.stop_delivered
        if stop_now:
            # Stop was pressed while the agents were starting: the sender did
            # not exist yet, so deliver the stop now.
            self._send_stop(stream)
        return stream

    def _allocate_id(self) -> int:
        """Never reuse an id, not even across backend restarts after a delete:
        segment URLs (/api/streams/<id>/segments/<n>.ts) are cacheable, so a
        reused id could show a deleted stream's video. The counter is kept in
        the media directory."""
        cached = []
        if self.cache_root.is_dir():
            cached = [int(p.name) for p in self.cache_root.iterdir() if p.name.isdigit()]
        sid = max([self._next_id, self._stored_next_id(), *(i + 1 for i in cached),
                   *(i + 1 for i in self.streams)])
        self._next_id = sid + 1
        self._store_next_id()
        return sid

    def _stored_next_id(self) -> int:
        try:
            return int((self.cache_root / ".next_id").read_text().strip())
        except (OSError, ValueError):
            return 1

    def _store_next_id(self) -> None:
        try:
            self.cache_root.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_root / ".next_id.tmp"
            tmp.write_text(str(self._next_id))
            tmp.replace(self.cache_root / ".next_id")
        except OSError:
            pass

    def _ensure_agent(self, io) -> None:
        if getattr(io, "agent_preinstalled", False):
            return
        res = io.run(["sha256sum", io.agent_path])
        if res.returncode == 0 and res.stdout.split()[:1] == [self._agent_sha]:
            return
        io.put_file(io.agent_path, self._agent_bytes, mode=0o755)

    def _check_tools(self, io, node: int, sender: bool) -> None:
        try:
            probe = io.agent_json("probe", timeout=40)
        except Exception as e:
            raise ValidationError(
                f"N{node} cannot run the video agent (python3 missing?). "
                f"{IMAGE_HINT} [{e}]")
        tools = probe.get("tools", {})
        missing = [t for t in ("bpsendfile", "bprecvfile", "bpadmin") if not tools.get(t)]
        if sender and not tools.get("ffmpeg"):
            missing.append("ffmpeg")
        if missing:
            raise ValidationError(
                f"N{node} lacks {', '.join(missing)}. {IMAGE_HINT}")
        if sender and not probe.get("libx264"):
            raise ValidationError(f"ffmpeg on N{node} has no H.264 encoder (libx264).")

    def _start(self, stream: VideoStream) -> None:
        cfg = stream.config
        if len(stream.path) > 2 and cfg.auto_route:
            errors = self.provider.ensure_routes()
            if errors:
                stream.warnings.append(
                    "Route setup reported: " + "; ".join(errors[:3]))
        src_io = self.provider.node_io(cfg.src)
        dst_io = self.provider.node_io(cfg.dst)
        for io, node, sender in ((src_io, cfg.src, True), (dst_io, cfg.dst, False)):
            self._ensure_agent(io)
            self._check_tools(io, node, sender)

        svc = stream.service
        for io, node in ((src_io, cfg.src), (dst_io, cfg.dst)):
            io.ion_admin("bpadmin", f"a endpoint ipn:{node}.{svc} q")

        cache = self.cache_root / str(stream.id)
        shutil.rmtree(cache, ignore_errors=True)
        cache.mkdir(parents=True, exist_ok=True)
        manifest = json.dumps({"stream": stream.id, "service": svc, "token": stream.token,
                               "created": stream.created, "path": stream.path,
                               "config": asdict(cfg)}, separators=(",", ":"))

        src_dir, dst_dir = src_io.stream_dir(stream.id), dst_io.stream_dir(stream.id)
        # A leftover directory with this id (e.g. from a crash) would replay
        # stale logs into the new stream: start from empty directories.
        for io, d in ((src_io, src_dir), (dst_io, dst_dir)):
            io.run(io.agent_argv("rm", "--root", io.video_root, "--dir", d))
        file_arg: list[str] = []
        if cfg.source == "file":
            local = self.uploads.path(cfg.upload_id)
            remote = f"{src_dir}/source{local.suffix}"
            src_io.put_local_file(remote, str(local))
            file_arg = ["--file", remote] + (["--loop"] if cfg.loop else [])

        # Receiver first, so no bundle is sent before someone listens.
        dst_io.spawn(dst_io.agent_argv(
            "recv", "--dir", dst_dir, "--stream", str(stream.id),
            "--service", str(svc), "--node", str(cfg.dst),
            "--ion-log", dst_io.ion_log, "--manifest", manifest,
            "--token", stream.token))
        self._wait_status(dst_io, dst_dir, "recv", {"receiving"})

        w, h = RESOLUTIONS[cfg.resolution]
        label = f"#{stream.id} N{cfg.src} -> N{cfg.dst}"
        src_io.spawn(src_io.agent_argv(
            "send", "--dir", src_dir, "--stream", str(stream.id),
            "--service", str(svc), "--src", str(cfg.src), "--dst", str(cfg.dst),
            "--width", str(w), "--height", str(h), "--fps", str(cfg.fps),
            "--bitrate", str(cfg.bitrate_kbps),
            "--segment", f"{cfg.segment_seconds:g}",
            "--duration", str(cfg.effective_duration),
            "--ttl", str(cfg.ttl_seconds), "--priority", str(cfg.priority),
            "--source", cfg.source, "--pattern", cfg.pattern, *file_arg,
            *(["--audio"] if cfg.audio else []), "--label", label,
            "--ion-log", src_io.ion_log, "--manifest", manifest,
            "--token", stream.token))
        self._wait_status(src_io, src_dir, "send", {"streaming", "finished", "stopped"})
        with stream.lock:
            stream.status = "stopping" if stream.stop_requested else "streaming"
            stream.started = self._clock()

    def _wait_status(self, io, directory: str, role: str, wanted: set,
                     timeout: float = 15) -> None:
        deadline = time.time() + timeout
        last = {}
        while time.time() < deadline:
            try:
                res = io.agent_json("poll", "--dir", directory, "--role", role,
                                    "--max-bytes", "0")
            except Exception:
                res = {}
            last = res.get("state") or {}
            if last.get("status") in wanted:
                return
            if last.get("status") == "error":
                detail = last.get("error") or res.get("ffmpeg_log") or "unknown error"
                raise ValidationError(f"{role} agent failed: {detail}")
            time.sleep(0.3)
        raise BackendTimeout(
            f"{role} agent did not start in {timeout:.0f}s "
            f"(last status {last.get('status')!r})")

    # ── Stop / delete ─────────────────────────────────────────────

    def stop(self, stream_id: int) -> VideoStream:
        stream = self.get(stream_id)
        with stream.lock:
            if stream.sender_final:
                # Already draining: "stop" means stop waiting for stragglers.
                if stream.receiver_final or stream.receiver_stop_issued:
                    return stream
                stream.stop_requested = True
                stream.receiver_stop_issued = True
                finish_now = True
            else:
                finish_now = False
                stream.stop_requested = True
                if stream.status in ACTIVE:
                    stream.status = "stopping"
                if stream.starting or stream.stop_delivered:
                    return stream     # create() delivers it once the sender exists
        if finish_now:
            if not self._agent_stop(stream, stream.config.dst, "recv"):
                with stream.lock:
                    stream.receiver_stop_issued = False   # let a later stop retry
            return stream
        self._send_stop(stream)
        return stream

    def _send_stop(self, stream: VideoStream) -> None:
        if self._agent_stop(stream, stream.config.src, "send"):
            with stream.lock:
                stream.stop_delivered = True

    def _agent_stop(self, stream: VideoStream, node: int, role: str) -> bool:
        """Ask an agent to stop. False (with a warning) if it was not reached,
        so the caller can let a later stop() try again."""
        try:
            io = self.provider.node_io(node)
            res = io.run(io.agent_argv("stop", "--dir", io.stream_dir(stream.id),
                                       "--role", role), timeout=40)
            if res.returncode == 0:
                return True
            detail = (res.stderr or res.stdout or "").strip()[-200:] or f"exit {res.returncode}"
        except Exception as e:
            detail = str(e)
        with stream.lock:
            msg = f"stopping the {'sender' if role == 'send' else 'receiver'} failed " \
                  f"(press Stop again to retry): {detail}"
            stream.warnings = (stream.warnings + [msg])[-5:]
        return False

    def delete(self, stream_id: int) -> None:
        stream = self.get(stream_id)
        with stream.lock:
            if stream.starting:
                raise ConflictError(f"Stream {stream_id} is still starting; delete it in a moment")
        with self._sync_lock:
            self._teardown(stream)
            with self._lock:
                self.streams.pop(stream_id, None)
            shutil.rmtree(self.cache_root / str(stream_id), ignore_errors=True)

    def _teardown(self, stream: VideoStream) -> None:
        """Best-effort: stop agents, delete endpoints and node directories."""
        cfg = stream.config
        for node, role in ((cfg.src, "send"), (cfg.dst, "recv")):
            if not self.provider.has_node(node):
                continue
            try:
                io = self.provider.node_io(node)
                d = io.stream_dir(stream.id)
                io.run(io.agent_argv("stop", "--dir", d, "--role", role,
                                     "--timeout", "8"), timeout=20)
                io.ion_admin("bpadmin", f"d endpoint ipn:{node}.{stream.service}")
                io.run(io.agent_argv("rm", "--root", io.video_root, "--dir", d))
            except Exception:
                pass

    def on_node_deleted(self, node_id: int) -> None:
        """A node is going away: end every stream that touches it."""
        with self._lock:
            affected = [s for s in self.streams.values()
                        if node_id in (s.config.src, s.config.dst)]
        with self._sync_lock:
            for stream in affected:
                cfg = stream.config
                other = cfg.dst if node_id == cfg.src else cfg.src
                role = "recv" if other == cfg.dst else "send"
                try:
                    io = self.provider.node_io(other)
                    d = io.stream_dir(stream.id)
                    io.run(io.agent_argv("stop", "--dir", d, "--role", role,
                                         "--timeout", "8"), timeout=20)
                    if other == cfg.dst and stream.pending:
                        # The receiver survives: keep what already arrived.
                        while stream.pending:
                            before = len(stream.pending)
                            self._fetch_segments(stream, io)
                            if len(stream.pending) == before:
                                break
                    io.ion_admin("bpadmin", f"d endpoint ipn:{other}.{stream.service}")
                except Exception:
                    pass
                with stream.lock:
                    stream.sender_final = stream.receiver_final = True
                    stream.pending.clear()   # their node is gone: unreachable
                    stream.playout.close()
                    stream.playout.tick(self._clock())
                    if stream.status in ACTIVE:
                        stream.status = "error"
                        stream.error = f"Node N{node_id} was deleted"
                    stream.finished_at = stream.finished_at or self._clock()

    def drop_all(self) -> None:
        """Topology wiped: forget all streams (containers die with their agents)."""
        with self._sync_lock:
            with self._lock:
                ids = list(self.streams)
                self.streams.clear()
            for sid in ids:
                shutil.rmtree(self.cache_root / str(sid), ignore_errors=True)

    # ── Background sync ───────────────────────────────────────────

    def sync_all(self) -> None:
        with self._sync_lock:
            with self._lock:
                streams = list(self.streams.values())
            for stream in streams:
                if stream.sender_final and stream.receiver_final and not stream.pending:
                    continue
                try:
                    self._sync(stream)
                except Exception as e:
                    with stream.lock:
                        msg = f"sync: {type(e).__name__}: {e}"[:300]
                        if msg not in stream.warnings:
                            stream.warnings = (stream.warnings + [msg])[-5:]

    def _sync(self, stream: VideoStream) -> None:
        cfg = stream.config
        now = self._clock()

        if not stream.sender_final:
            io = self.provider.node_io(cfg.src)
            res = io.agent_json("poll", "--dir", io.stream_dir(stream.id),
                                "--role", "send", "--offset", str(stream.tx_offset))
            with stream.lock:
                self._apply_tx(stream, res, now)

        dst_io = None
        if not stream.receiver_final:
            dst_io = self.provider.node_io(cfg.dst)
            res = dst_io.agent_json("poll", "--dir", dst_io.stream_dir(stream.id),
                                    "--role", "recv", "--offset", str(stream.rx_offset))
            with stream.lock:
                self._apply_rx(stream, res)

        if stream.pending:
            dst_io = dst_io or self.provider.node_io(cfg.dst)
            # Once the receiver is done, catch up on the whole backlog.
            for _ in range(50 if stream.receiver_final else 1):
                before = len(stream.pending)
                self._fetch_segments(stream, dst_io)
                if not stream.pending or len(stream.pending) == before:
                    break

        with stream.lock:
            if stream.receiver_final and not stream.pending:
                stream.playout.close()
            stream.playout.tick(now)

        self._maybe_finish_receiver(stream, now)
        with stream.lock:
            self._update_status(stream, now)

    def _apply_tx(self, stream: VideoStream, res: dict, now: float) -> None:
        stream.tx_offset = res.get("offset", stream.tx_offset)
        stream.sender_state = res.get("state") or {}
        stream.sender_alive = bool(res.get("alive"))
        if res.get("ffmpeg_log"):
            stream.ffmpeg_log = res["ffmpeg_log"]
        for ev in res.get("lines", []):
            kind, seq = ev.get("ev"), ev.get("seq")
            if kind == "sent" and isinstance(seq, int):
                stream.sent[seq] = ev
                stream.last_sent = max(stream.last_sent or 0, ev.get("sent") or 0)
            elif kind == "dropped" and isinstance(seq, int):
                stream.dropped.add(seq)
                stream.playout.abandon(seq)
            elif kind == "send_failed":
                stream.send_failures += 1
        state = stream.sender_state
        status = state.get("status")
        if status == "stopped":
            stream.stop_requested = True     # also after re-adoption
        if stream.sender_alive or res.get("more"):
            return
        if status == "error" and not stream.error:
            stream.error = state.get("error") or "sender failed"
        if status in ("streaming", "stopping"):
            # Agent died without recording a final state (e.g. node restart).
            stream.error = stream.error or "sender agent exited unexpectedly"
        elif status not in ("finished", "stopped", "error"):
            return                      # not started yet
        stream.sender_final = True
        stream.sender_done_at = now
        # "produced" is saved periodically: after a kill it can lag behind
        # what was actually sent or received.
        known = [int(state.get("produced") or 0)]
        known += [max(stream.sent) + 1] if stream.sent else []
        known += [max(stream.playout.received) + 1] if stream.playout.received else []
        known += [max(e["seq"] for e in stream.pending) + 1] if stream.pending else []
        stream.playout.finish(max(known))

    def _apply_rx(self, stream: VideoStream, res: dict) -> None:
        stream.rx_offset = res.get("offset", stream.rx_offset)
        stream.receiver_state = res.get("state") or {}
        stream.receiver_alive = bool(res.get("alive"))
        for ev in res.get("lines", []):
            kind = ev.get("ev")
            if kind == "rx" and isinstance(ev.get("seq"), int):
                stream.pending.append(ev)
            elif kind == "dup":
                stream.playout.duplicates += 1
            elif kind == "corrupt":
                stream.corrupt += 1
            elif kind == "foreign":
                stream.foreign += 1
        status = stream.receiver_state.get("status")
        if stream.receiver_alive or res.get("more"):
            return
        if status == "error" and not stream.error:
            stream.error = stream.receiver_state.get("error") or "receiver failed"
        if status == "receiving":
            msg = "receiver agent exited unexpectedly"
            if msg not in stream.warnings:
                stream.warnings.append(msg)
        elif status not in ("stopped", "error"):
            return                      # not started yet
        stream.receiver_final = True
        # playout.close() waits until every received segment was fetched
        # (_sync): closing now would skip the ones still waiting.

    def _fetch_segments(self, stream: VideoStream, io) -> None:
        cache = self.cache_root / str(stream.id)
        cache.mkdir(parents=True, exist_ok=True)
        for _ in range(min(FETCH_PER_TICK, len(stream.pending))):
            ev = stream.pending[0]
            seq, length = ev["seq"], ev.get("len")
            target = cache / f"{seq}.ts"
            if not (target.exists() and target.stat().st_size == length):
                data = io.read_bytes(f"{io.stream_dir(stream.id)}/rx/seg_{seq:06d}.ts")
                if data is None or (length is not None and len(data) != length):
                    break          # retry next tick
                tmp = cache / f".{seq}.tmp"
                tmp.write_bytes(data)
                tmp.replace(target)
            with stream.lock:
                stream.pending.popleft()
                info = SegmentInfo(seq=seq, duration=float(ev.get("dur") or
                                                           stream.config.segment_seconds),
                                   received=float(ev.get("received") or self._clock()),
                                   sent=ev.get("sent"), size=int(length or 0))
                if stream.playout.add(info):
                    stream.bytes_received += info.size
                    stream.last_rx = max(stream.last_rx or 0, info.received)
                    if info.sent:
                        lat = info.received - float(info.sent)
                        stream.latencies_ms.append(max(0.0, lat * 1000))
                        if lat > stream.config.ttl_seconds:
                            stream.beyond_ttl += 1

    def _maybe_finish_receiver(self, stream: VideoStream, now: float) -> None:
        """After the sender is done, drain: stop the receiver once every sent
        bundle arrived, or once their lifetime (TTL) is over."""
        with stream.lock:
            if not stream.sender_final or stream.receiver_final or \
                    stream.receiver_stop_issued:
                return
            outstanding = set(stream.sent) - set(stream.playout.received) \
                - {e["seq"] for e in stream.pending}
            deadline = (stream.last_sent or stream.sender_done_at or now) + \
                stream.config.ttl_seconds + DRAIN_GRACE_SECONDS
            if outstanding and now < deadline and not stream.error:
                return
            stream.receiver_stop_issued = True
        try:
            io = self.provider.node_io(stream.config.dst)
            io.run(io.agent_argv("stop", "--dir", io.stream_dir(stream.id),
                                 "--role", "recv"), timeout=40)
        except Exception as e:
            with stream.lock:
                stream.warnings.append(f"stopping the receiver failed: {e}")

    def _update_status(self, stream: VideoStream, now: float) -> None:
        if stream.error:
            stream.status = "error"
        elif not stream.sender_final:
            if stream.stop_requested:
                stream.status = "stopping"
            elif not stream.sent and not stream.playout.received:
                stream.status = "starting"
            elif self._stalled(stream, now):
                stream.status = "stalled"
            else:
                stream.status = "streaming"
        elif not stream.receiver_final:
            stream.status = "draining"
        else:
            stream.status = "stopped" if stream.stop_requested else "finished"
        if stream.status not in ACTIVE and stream.finished_at is None:
            stream.finished_at = now

    def _stalled(self, stream: VideoStream, now: float) -> bool:
        """True when the oldest bundle still in flight has been travelling far
        longer than this path normally takes.

        The threshold adapts to the observed latency, so a link with a large
        configured netem delay is not reported as stalled all the time, while
        an outage on a fast link is flagged within a few seconds.
        """
        pending = {e["seq"] for e in stream.pending}
        outstanding = [ev.get("sent") or now for seq, ev in stream.sent.items()
                       if seq not in stream.playout.received and seq not in pending]
        if not outstanding:
            return False
        seg = float(stream.config.segment_seconds)
        recent = sorted(stream.latencies_ms[-10:])
        median_s = recent[len(recent) // 2] / 1000 if recent else 0.0
        threshold = max(2 * seg, 3.0, 2 * median_s + seg)
        return now - min(outstanding) > threshold

    # ── Adoption after a backend restart ─────────────────────────

    def reconcile(self) -> int:
        """Re-adopt streams whose agents/manifests live on the nodes."""
        found: dict[int, dict] = {}
        listed_all = True
        for node in self.provider.node_ids():
            try:
                io = self.provider.node_io(node)
                res = io.run(io.agent_argv("list", "--root", io.video_root))
                if res.returncode != 0:
                    listed_all = False
                    continue
                manifests = json.loads(res.stdout or "[]")
            except Exception:
                listed_all = False
                continue
            for m in manifests:
                sid, role = m.get("stream"), m.get("role")
                if isinstance(sid, int) and role in ("send", "recv"):
                    found.setdefault(sid, {})[role] = (node, m)
        adopted = 0
        with self._sync_lock, self._lock:
            for sid, sides in sorted(found.items()):
                if sid in self.streams:
                    continue
                manifest = (sides.get("send") or sides.get("recv"))[1]
                try:
                    cfg = StreamConfig.from_dict(manifest.get("config") or {})
                except TypeError:
                    continue
                stream = VideoStream(id=sid, config=cfg,
                                     token=manifest.get("token") or "",
                                     created=manifest.get("created") or self._clock(),
                                     path=manifest.get("path") or [cfg.src, cfg.dst],
                                     status="streaming", started=manifest.get("created"))
                stream.starting = False
                if "send" not in sides or "recv" not in sides:
                    stream.sender_final = "send" not in sides
                    stream.receiver_final = "recv" not in sides
                    stream.error = "peer node of this stream is gone"
                    if stream.receiver_final:
                        self._restore_from_cache(stream)
                self.streams[sid] = stream
                self._next_id = max(self._next_id, sid + 1)
                adopted += 1
            # Host caches of streams that no longer exist on any node are
            # unreachable through the API: reclaim the disk space. Keep the id
            # counter above them so a cached id is never silently reused.
            # Only when every node answered: a node that failed to list (or is
            # not running right now) may still own the stream.
            if self.cache_root.is_dir():
                for d in self.cache_root.iterdir():
                    if d.name.isdigit() and int(d.name) not in self.streams:
                        self._next_id = max(self._next_id, int(d.name) + 1)
                        if listed_all:
                            shutil.rmtree(d, ignore_errors=True)
            self._next_id = max(self._next_id, self._stored_next_id())
            self._store_next_id()
        return adopted

    def _restore_from_cache(self, stream: VideoStream) -> None:
        """The receiver's node is gone: rebuild the recording from the host
        cache so its segments stay playable."""
        cache = self.cache_root / str(stream.id)
        seqs = sorted(int(p.stem) for p in cache.glob("*.ts") if p.stem.isdigit()) \
            if cache.is_dir() else []
        for seq in seqs:
            f = cache / f"{seq}.ts"
            stream.playout.add(SegmentInfo(seq=seq, duration=float(stream.config.segment_seconds),
                                           received=f.stat().st_mtime, size=f.stat().st_size))
            stream.bytes_received += f.stat().st_size
        stream.playout.close()
        if seqs:
            stream.playout.finish(seqs[-1] + 1)
        stream.playout.tick(self._clock())

    # ── Media access ──────────────────────────────────────────────

    def live_playlist(self, stream_id: int) -> str | None:
        stream = self.get(stream_id)
        with stream.lock:
            return stream.playout.live_playlist()

    def replay_playlist(self, stream_id: int) -> str | None:
        stream = self.get(stream_id)
        with stream.lock:
            return stream.playout.replay_playlist()

    def segment_file(self, stream_id: int, seq: int) -> Path:
        stream = self.get(stream_id)
        with stream.lock:
            known = seq in stream.playout.received
        path = self.cache_root / str(stream_id) / f"{int(seq)}.ts"
        if not known or not path.exists():
            raise NotFoundError(f"Segment {seq} of stream {stream_id} not available")
        return path

    def recording_files(self, stream_id: int) -> list[Path]:
        stream = self.get(stream_id)
        with stream.lock:
            seqs = sorted(stream.playout.received)
        cache = self.cache_root / str(stream_id)
        return [cache / f"{s}.ts" for s in seqs if (cache / f"{s}.ts").exists()]

    # ── Serialization ─────────────────────────────────────────────

    def to_dict(self, stream: VideoStream) -> dict:
        now = self._clock()
        with stream.lock:
            cfg = stream.config
            p = stream.playout
            sent = len(stream.sent)
            received = len(p.received)
            in_flight = len(set(stream.sent) - set(p.received))
            elapsed = max(1e-6, (stream.finished_at or now) - (stream.started or stream.created))
            recent = stream.latencies_ms[-5:]
            lost = in_flight if stream.receiver_final else 0
            pending = {e["seq"] for e in stream.pending}
            outstanding_sent = [ev.get("sent") for seq, ev in stream.sent.items()
                                if seq not in p.received and seq not in pending
                                and ev.get("sent")]
            oldest_in_flight = (round(now - min(outstanding_sent), 1)
                                if outstanding_sent and not stream.receiver_final else None)
            return {
                "id": stream.id,
                "service": stream.service,
                "src": cfg.src,
                "dst": cfg.dst,
                "path": stream.path,
                "config": asdict(cfg),
                "playout_delay": cfg.playout_delay,
                "status": stream.status,
                "error": stream.error,
                "warnings": list(stream.warnings),
                "created": stream.created,
                "started": stream.started,
                "finished": stream.finished_at,
                "live_ready": bool(p.published),
                "stats": {
                    "produced": int(stream.sender_state.get("produced") or 0),
                    "sent": sent,
                    "received": received,
                    "in_flight": 0 if stream.receiver_final else in_flight,
                    "oldest_in_flight_s": oldest_in_flight,
                    "lost": lost,
                    "dropped_at_source": len(stream.dropped),
                    "send_failures": stream.send_failures,
                    "duplicates": p.duplicates,
                    "corrupt": stream.corrupt,
                    "foreign": stream.foreign,
                    "late": len(p.late),
                    "skipped_live": len(p.skipped - p.abandoned),
                    "published": len(p.published),
                    "beyond_ttl": stream.beyond_ttl,
                    "bytes_sent": int(stream.sender_state.get("bytes_sent") or 0),
                    "bytes_received": stream.bytes_received,
                    "delivery_ratio": round(received / sent, 4) if sent else None,
                    "throughput_kbps": round(stream.bytes_received * 8 / 1000 / elapsed, 1),
                    "latency_ms": latency_summary(stream.latencies_ms),
                    "recent_latency_ms": round(sum(recent) / len(recent)) if recent else None,
                    "last_rx_age": round(now - stream.last_rx, 1) if stream.last_rx else None,
                },
                "sender": {"status": stream.sender_state.get("status"),
                           "alive": stream.sender_alive},
                "receiver": {"status": stream.receiver_state.get("status"),
                             "alive": stream.receiver_alive},
                "ffmpeg_log": stream.ffmpeg_log if stream.status == "error" else None,
            }

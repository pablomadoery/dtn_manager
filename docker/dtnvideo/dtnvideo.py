#!/usr/bin/env python3
"""dtnvideo — segmented video streaming over the Bundle Protocol (ION-DTN).

This agent runs INSIDE an ION node. DTN-Manager copies it into each node
container (``/opt/dtnvideo/dtnvideo.py``) and drives it with ``docker exec``.
It is standard-library only and must stay compatible with Python 3.10 (the
Ubuntu 22.04 node image).

Why segments, not RTP
---------------------
A DTN path may be disrupted for seconds or hours, so a real-time packet
stream would simply break. Instead the sender encodes video into short,
independently decodable MPEG-TS segments (one keyframe per segment) and sends
each segment as ONE bundle. ION stores and forwards bundles across outages;
the receiver reassembles segments by sequence number, so late or reordered
bundles still land in the right place. The manager turns the received
segments into an HLS stream with a playout (jitter) buffer.

Bundle payload framing::

    b"DTNV1 " + <compact JSON header> + b"\\n" + <MPEG-TS segment bytes>

The header carries the stream id, sequence number, send/capture timestamps,
segment duration and payload length. The length lets the receiver tell a
complete file from one ``bprecvfile`` is still writing.

Subcommands
-----------
send    capture/encode with ffmpeg and send each finished segment
recv    run bprecvfile and reassemble received segments
stop    gracefully stop a running send/recv agent
poll    print state + new log lines (incremental, by byte offset) as JSON
list    print the manifests of every stream directory on this node
probe   report tool availability (ffmpeg, libx264, ION utilities, font)

ION facts this relies on (verified against ION 4.1.3 source):
* ``bpsendfile`` always exits 0, even on failure. Success is only visible as
  the ion.log memo ``bpsendfile sent '<path>'``, so each send is verified
  against the bytes ion.log gained during that call.
* ``bpsendfile`` sends the file BY REFERENCE: the file must outlive the
  bundle on this node, so bundle files are kept until their TTL has passed.
* ``bprecvfile`` writes ``testfileN`` into its cwd with O_CREAT but without
  O_TRUNC and restarts N at 1 per process, so the inbox must be emptied
  before (re)starting it. It stops cleanly on SIGINT.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

VERSION = "1"
MAGIC = b"DTNV1 "
MAX_HEADER = 4096
FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)
PATTERNS = ("testsrc2", "testsrc", "smptehdbars", "smptebars",
            "rgbtestsrc", "mandelbrot", "life")
_SAFE_PATH = re.compile(r"^[A-Za-z0-9_./-]+$")
_SEG_NAME = re.compile(r"^seg_(\d+)\.ts$")
_TESTFILE = re.compile(r"^testfile(\d+)$")

POLL_INTERVAL = 0.2
STATE_INTERVAL = 0.5
INCOMPLETE_STALE_SECONDS = 30.0
STOP_FLUSH_SECONDS = 10.0


# ── Small utilities ───────────────────────────────────────────────

def now() -> float:
    return time.time()


def write_json_atomic(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")))
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def append_jsonl(path: Path, record: dict) -> None:
    with open(path, "a") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")


def pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers kill(0); treat it as dead.
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(") ", 1)[1][:1] != "Z"
    except (OSError, IndexError):
        return True


def file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def read_from(path: Path, offset: int, limit: int = 1 << 20) -> bytes:
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            return fh.read(limit)
    except OSError:
        return b""


def tail_text(path: Path, max_bytes: int = 2000) -> str:
    size = file_size(path)
    return read_from(path, max(0, size - max_bytes), max_bytes).decode(
        "utf-8", "replace").strip()


# ── Bundle framing ────────────────────────────────────────────────

def encode_bundle(header: dict, payload: bytes) -> bytes:
    hdr = dict(header)
    hdr["len"] = len(payload)
    raw = json.dumps(hdr, separators=(",", ":")).encode()
    if len(MAGIC) + len(raw) + 1 > MAX_HEADER:
        raise ValueError("bundle header too large")
    return MAGIC + raw + b"\n" + payload


def parse_bundle_head(blob: bytes):
    """Parse the framing header from the first bytes of a bundle file.

    Returns ``(header, payload_offset)`` or ``None`` when the bytes are not a
    DTNV1 bundle (or the header is not fully present yet).
    """
    if not blob.startswith(MAGIC):
        return None
    nl = blob.find(b"\n", len(MAGIC), MAX_HEADER)
    if nl < 0:
        return None
    try:
        header = json.loads(blob[len(MAGIC):nl].decode())
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(header, dict) or not isinstance(header.get("seq"), int) \
            or not isinstance(header.get("len"), int):
        return None
    return header, nl + 1


def classify_bundle_file(path: Path):
    """Return ``("complete", header, payload_bytes)``, ``("partial", None,
    None)`` or ``("invalid", None, None)`` for a received file."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(MAX_HEADER)
            parsed = parse_bundle_head(head)
            if parsed is None:
                # Not enough bytes for a header yet, or garbage.
                if len(head) < MAX_HEADER and MAGIC.startswith(head[:len(MAGIC)]):
                    return "partial", None, None
                return "invalid", None, None
            header, off = parsed
            expected = off + header["len"]
            size = os.fstat(fh.fileno()).st_size
            if size < expected:
                return "partial", None, None
            if size > expected:
                return "invalid", None, None
            fh.seek(off)
            return "complete", header, fh.read(header["len"])
    except OSError:
        return "partial", None, None


# ── ffmpeg command ────────────────────────────────────────────────

def find_font():
    for cand in FONT_CANDIDATES:
        if os.path.exists(cand):
            return cand
    return None


def build_ffmpeg_cmd(cfg: dict, tx_dir: Path, overlay: Path | None,
                     font: str | None) -> list[str]:
    """Build the ffmpeg argv for the sender. Pure function (unit-tested)."""
    w, h = int(cfg["width"]), int(cfg["height"])
    fps = int(cfg["fps"])
    seg = float(cfg["segment"])
    kbps = int(cfg["bitrate"])
    source = cfg.get("source", "testsrc")
    audio = bool(cfg.get("audio"))
    duration = float(cfg.get("duration") or 0)

    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-y"]
    if source == "testsrc":
        pattern = cfg.get("pattern", "testsrc2")
        if pattern not in PATTERNS:
            raise ValueError(f"unknown test pattern {pattern!r}")
        cmd += ["-re", "-f", "lavfi", "-i", f"{pattern}=size={w}x{h}:rate={fps}"]
        if audio:
            cmd += ["-re", "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=48000"]
    elif source == "file":
        path = cfg.get("file") or ""
        if not _SAFE_PATH.match(path):
            raise ValueError("unsafe source file path")
        if cfg.get("loop", True):
            cmd += ["-stream_loop", "-1"]
        cmd += ["-re", "-i", path]
    else:
        raise ValueError(f"unknown source {source!r}")

    filters = []
    if source == "file":
        filters += [f"scale={w}:{h}:force_original_aspect_ratio=decrease",
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2", f"fps={fps}"]
    if overlay is not None and font and _SAFE_PATH.match(str(overlay)) \
            and _SAFE_PATH.match(font):
        size = max(12, h // 22)
        filters.append(
            f"drawtext=fontfile={font}:textfile={overlay}:fontcolor=white:"
            f"fontsize={size}:box=1:boxcolor=black@0.55:boxborderw=6:x=10:y=10")
    if filters:
        cmd += ["-vf", ",".join(filters)]

    cmd += ["-map", "0:v:0"]
    if audio:
        cmd += ["-map", "1:a:0"] if source == "testsrc" else ["-map", "0:a:0?"]

    gop = max(1, round(fps * seg))
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
            "-pix_fmt", "yuv420p",
            "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{2 * kbps}k",
            "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
            "-force_key_frames", f"expr:gte(t,n_forced*{seg:g})"]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", "64k", "-ac", "2"]
    else:
        cmd += ["-an"]
    if duration > 0:
        cmd += ["-t", f"{duration:g}"]
    cmd += ["-f", "segment", "-segment_time", f"{seg:g}",
            "-segment_format", "mpegts",
            "-segment_list", str(tx_dir / "segments.csv"),
            "-segment_list_type", "csv", "-reset_timestamps", "0",
            str(tx_dir / "seg_%06d.ts")]
    return cmd


def parse_segment_csv(text: str):
    """Parse complete lines of ffmpeg's segment CSV list.

    Lines look like ``seg_000003.ts,6.000000,8.000000``. Returns a list of
    ``(seq, filename, start, end)``; malformed lines are skipped.
    """
    out = []
    for line in text.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 3:
            continue
        m = _SEG_NAME.match(os.path.basename(parts[0]))
        if not m:
            continue
        try:
            out.append((int(m.group(1)), parts[0], float(parts[1]), float(parts[2])))
        except ValueError:
            continue
    return out


def sent_memo_found(log_bytes: bytes, path: str) -> bool:
    return f"bpsendfile sent '{path}'".encode() in log_bytes


def send_error_in(log_bytes: bytes) -> str | None:
    for line in log_bytes.decode("utf-8", "replace").splitlines():
        low = line.lower()
        if ("bpsendfile" in low or "zco" in low or "heap" in low) and \
                ("can't" in low or "cannot" in low or "invalid" in low
                 or "low on" in low):
            return line.strip()[:300]
    return None


# ── Agent base ────────────────────────────────────────────────────

class Agent:
    role = "agent"

    def __init__(self, args):
        self.args = args
        self.dir = Path(args.dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ion_log = Path(args.ion_log)
        self.state_path = self.dir / f"{self.role}.state.json"
        self.pid_path = self.dir / f"{self.role}.pid"
        self.stop_requested = False
        self.stop_at = None
        self.state = {
            "role": self.role, "version": VERSION, "stream": args.stream,
            "status": "starting", "started": now(), "updated": now(),
            "error": None, "pid": os.getpid(),
        }
        self._last_state_write = 0.0

    def install_signals(self):
        def _stop(signum, frame):
            if not self.stop_requested:
                self.stop_requested = True
                self.stop_at = now()
        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    def write_state(self, force: bool = False):
        t = now()
        if force or t - self._last_state_write >= STATE_INTERVAL:
            self.state["updated"] = t
            write_json_atomic(self.state_path, self.state)
            self._last_state_write = t

    def fail(self, message: str):
        self.state["status"] = "error"
        self.state["error"] = message[:1000]
        self.write_state(force=True)

    def start(self):
        try:
            os.setsid()
        except OSError:
            pass
        old_pid = None
        try:
            old_pid = int(self.pid_path.read_text().strip())
        except (OSError, ValueError):
            pass
        if old_pid and old_pid != os.getpid() and pid_alive(old_pid):
            print(f"{self.role} agent already running (pid {old_pid})",
                  file=sys.stderr)
            sys.exit(3)
        self.pid_path.write_text(str(os.getpid()))
        self.install_signals()
        manifest = self.dir / "manifest.json"
        if self.args.manifest:
            try:
                data = json.loads(self.args.manifest)
                data["role"] = self.role
                write_json_atomic(manifest, data)
            except ValueError:
                pass
        self.write_state(force=True)

    def run(self):
        self.start()
        try:
            self.main()
        except Exception as exc:  # never die silently
            self.fail(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self.cleanup()
            if self.state.get("status") not in ("error",):
                self.write_state(force=True)

    def cleanup(self):
        pass


# ── Sender ────────────────────────────────────────────────────────

class Sender(Agent):
    role = "send"

    def __init__(self, args):
        super().__init__(args)
        self.tx = self.dir / "tx"
        self.out = self.dir / "out"
        self.tx.mkdir(exist_ok=True)
        self.out.mkdir(exist_ok=True)
        self.tx_log = self.dir / "tx_log.jsonl"
        self.ffmpeg = None
        self.ff_interrupted = False
        self.queue: deque = deque()
        self.csv_pos = 0
        self.t0 = None  # wall clock of pts 0 (calibrated from first segment)
        self.cfg = {
            "width": args.width, "height": args.height, "fps": args.fps,
            "bitrate": args.bitrate, "segment": args.segment,
            "duration": args.duration, "source": args.source,
            "pattern": args.pattern, "file": args.file, "loop": args.loop,
            "audio": args.audio,
        }
        self.state.update({
            "src": args.src, "dst": args.dst, "service": args.service,
            "produced": 0, "sent": 0, "bytes_sent": 0, "send_failures": 0,
            "dropped": 0, "queued": 0, "last_seq_sent": None,
            "ffmpeg_running": False, "ffmpeg_exit": None,
        })
        self._last_prune = 0.0

    def own_eid(self):
        return f"ipn:{self.args.src}.{self.args.service}"

    def dest_eid(self):
        return f"ipn:{self.args.dst}.{self.args.service}"

    def write_overlay(self) -> Path:
        path = self.dir / "overlay.txt"
        label = re.sub(r"[^A-Za-z0-9 #>._-]", "", self.args.label or "")[:60]
        path.write_text(
            f"DTN video {label}\n"
            "frame %{n}  pts %{pts:hms}\n"
            "captured %{gmtime} UTC\n")
        return path

    def start_ffmpeg(self):
        font = find_font()
        overlay = self.write_overlay() if font else None
        cmd = build_ffmpeg_cmd(self.cfg, self.tx, overlay, font)
        (self.dir / "ffmpeg.cmd").write_text(json.dumps(cmd))
        log = open(self.dir / "ffmpeg.log", "ab")
        self.ffmpeg = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=log,
                                       cwd=str(self.dir))
        log.close()
        self.state["ffmpeg_running"] = True

    def read_new_segments(self):
        csv = self.tx / "segments.csv"
        data = read_from(csv, self.csv_pos)
        if not data:
            return []
        cut = data.rfind(b"\n")
        if cut < 0:
            return []
        chunk = data[:cut + 1]
        self.csv_pos += len(chunk)
        return parse_segment_csv(chunk.decode("utf-8", "replace"))

    def enqueue(self, entries):
        t = now()
        for seq, name, start, end in entries:
            if self.t0 is None:
                self.t0 = t - end
            path = self.tx / os.path.basename(name)
            self.queue.append({
                "seq": seq, "path": path, "start": start, "end": end,
                "produced": t, "attempts": 0, "next_try": 0.0,
            })
            self.state["produced"] += 1

    def send_segment(self, seg) -> tuple[bool, str | None]:
        try:
            payload = seg["path"].read_bytes()
        except OSError as exc:
            return False, f"segment unreadable: {exc}"
        attempt = seg["attempts"] + 1
        header = {
            "v": 1, "stream": self.args.stream, "seq": seg["seq"],
            "sent": now(), "cap": (self.t0 or now()) + seg["start"],
            "dur": round(seg["end"] - seg["start"], 3),
            "src": self.args.src, "dst": self.args.dst, "attempt": attempt,
        }
        if self.args.token:
            header["tok"] = self.args.token
        bundle = self.out / f"b{seg['seq']:06d}_{attempt}.dtnv"
        tmp = bundle.with_suffix(".tmp")
        tmp.write_bytes(encode_bundle(header, payload))
        os.replace(tmp, bundle)

        log_off = file_size(self.ion_log)
        ttl = max(1, int(self.args.ttl))
        try:
            proc = subprocess.run(
                ["bpsendfile", self.own_eid(), self.dest_eid(), str(bundle),
                 f"0.{int(self.args.priority)}", str(ttl)],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                cwd=str(self.dir))
        except subprocess.TimeoutExpired:
            return False, "bpsendfile timed out"
        except OSError as exc:
            return False, f"bpsendfile not runnable: {exc}"
        appended = read_from(self.ion_log, log_off, 1 << 20)
        if sent_memo_found(appended, str(bundle)):
            seg["sent"] = header["sent"]
            seg["bytes"] = len(payload)
            seg["bundle"] = bundle
            seg["cap"] = header["cap"]
            seg["dur"] = header["dur"]
            return True, None
        err = send_error_in(appended)
        if err is None:
            out = (proc.stdout + proc.stderr).decode("utf-8", "replace")
            err = out.strip().splitlines()[-1][:300] if out.strip() else \
                "bpsendfile did not confirm the send (see ion.log)"
        try:
            bundle.unlink()
        except OSError:
            pass
        return False, err

    def process_queue(self):
        t = now()
        ttl = float(self.args.ttl)
        while self.queue and self.queue[0]["next_try"] <= t:
            seg = self.queue[0]
            if t - seg["produced"] > ttl:
                self.queue.popleft()
                self.state["dropped"] += 1
                append_jsonl(self.tx_log, {"ev": "dropped", "seq": seg["seq"],
                                           "t": t, "reason": "ttl"})
                self._remove(seg["path"])
                continue
            ok, err = self.send_segment(seg)
            if ok:
                self.queue.popleft()
                self.state["sent"] += 1
                self.state["bytes_sent"] += seg["bytes"]
                self.state["last_seq_sent"] = seg["seq"]
                append_jsonl(self.tx_log, {
                    "ev": "sent", "seq": seg["seq"], "sent": seg["sent"],
                    "cap": seg["cap"], "dur": seg["dur"], "len": seg["bytes"],
                    "attempt": seg["attempts"] + 1})
                self._remove(seg["path"])
            else:
                seg["attempts"] += 1
                seg["next_try"] = t + min(2 ** seg["attempts"], 10)
                self.state["send_failures"] += 1
                self.state["last_error"] = err
                append_jsonl(self.tx_log, {"ev": "send_failed",
                                           "seq": seg["seq"], "t": t,
                                           "err": err})
                break  # keep FIFO order; retry later
        self.state["queued"] = len(self.queue)

    def prune(self):
        """Delete bundle files whose bundles can no longer exist (TTL)."""
        t = now()
        if t - self._last_prune < 10:
            return
        self._last_prune = t
        horizon = float(self.args.ttl) + 60
        for f in self.out.glob("b*.dtnv"):
            try:
                if t - f.stat().st_mtime > horizon:
                    f.unlink()
            except OSError:
                pass

    @staticmethod
    def _remove(path: Path):
        try:
            path.unlink()
        except OSError:
            pass

    def main(self):
        self.start_ffmpeg()
        self.state["status"] = "streaming"
        self.write_state(force=True)
        while True:
            ff_alive = self.ffmpeg.poll() is None
            if self.stop_requested and ff_alive and not self.ff_interrupted:
                # Let ffmpeg finalize the segment in progress.
                self.ffmpeg.send_signal(signal.SIGINT)
                self.ff_interrupted = True
                self.state["status"] = "stopping"
            self.enqueue(self.read_new_segments())
            self.process_queue()
            self.prune()

            if not ff_alive:
                self.state["ffmpeg_running"] = False
                self.state["ffmpeg_exit"] = self.ffmpeg.returncode
                self.enqueue(self.read_new_segments())
                if not self.queue:
                    break
                if self.stop_requested and now() - self.stop_at > STOP_FLUSH_SECONDS:
                    break
            elif self.stop_requested and now() - self.stop_at > STOP_FLUSH_SECONDS + 10:
                self.ffmpeg.kill()
            self.write_state()
            time.sleep(POLL_INTERVAL)

        # Anything still queued could not be handed to ION in time.
        for seg in self.queue:
            self.state["dropped"] += 1
            append_jsonl(self.tx_log, {"ev": "dropped", "seq": seg["seq"],
                                       "t": now(), "reason": "stopped"})
        self.queue.clear()
        self.state["queued"] = 0

        rc = self.ffmpeg.returncode
        if self.state["produced"] == 0 and not self.stop_requested:
            self.fail(f"ffmpeg produced no video (exit {rc}): "
                      f"{tail_text(self.dir / 'ffmpeg.log', 800)}")
            return
        self.state["status"] = "stopped" if self.stop_requested else "finished"
        self.state["finished"] = now()

    def cleanup(self):
        if self.ffmpeg is not None and self.ffmpeg.poll() is None:
            self.ffmpeg.kill()
            try:
                self.ffmpeg.wait(5)
            except subprocess.TimeoutExpired:
                pass


# ── Receiver ──────────────────────────────────────────────────────

class Receiver(Agent):
    role = "recv"

    def __init__(self, args):
        super().__init__(args)
        self.inbox = self.dir / "inbox"
        self.rx = self.dir / "rx"
        self.inbox.mkdir(exist_ok=True)
        self.rx.mkdir(exist_ok=True)
        self.rx_log = self.dir / "rx_log.jsonl"
        self.proc = None
        self.restarts = 0
        self.next_restart = 0.0
        self.partial_seen: dict[str, tuple[int, float]] = {}
        self.state.update({
            "node": args.node, "service": args.service, "received": 0,
            "bytes_received": 0, "duplicates": 0, "corrupt": 0,
            "restarts": 0, "bprecvfile_running": False, "last_rx": None,
            "foreign": 0,
        })
        # Counters are cumulative across agent restarts: seed them from the
        # segments already reassembled on disk.
        existing = [f for f in self.rx.glob("seg_*.ts") if _SEG_NAME.match(f.name)]
        self.state["received"] = len(existing)
        self.state["bytes_received"] = sum(file_size(f) for f in existing)

    def eid(self):
        return f"ipn:{self.args.node}.{self.args.service}"

    def known_seqs(self) -> set[int]:
        seqs = set()
        for f in self.rx.glob("seg_*.ts"):
            m = _SEG_NAME.match(f.name)
            if m:
                seqs.add(int(m.group(1)))
        return seqs

    def process_inbox(self, final: bool = False):
        files = []
        for f in self.inbox.iterdir():
            m = _TESTFILE.match(f.name)
            if m:
                files.append((int(m.group(1)), f))
        for _, f in sorted(files):
            kind, header, payload = classify_bundle_file(f)
            if kind == "partial" and not final:
                size = file_size(f)
                prev = self.partial_seen.get(f.name)
                if prev is None or prev[0] != size:
                    self.partial_seen[f.name] = (size, now())
                    continue
                if now() - prev[1] < INCOMPLETE_STALE_SECONDS:
                    continue
                kind = "invalid"
            self.partial_seen.pop(f.name, None)
            if kind != "complete":
                self.state["corrupt"] += 1
                append_jsonl(self.rx_log, {"ev": "corrupt", "file": f.name,
                                           "t": now()})
                f.unlink()
                continue
            if self.args.token and header.get("tok") != self.args.token:
                # A leftover bundle from an earlier stream on this endpoint.
                self.state["foreign"] += 1
                append_jsonl(self.rx_log, {"ev": "foreign", "seq": header["seq"],
                                           "t": now()})
                f.unlink()
                continue
            seq = header["seq"]
            target = self.rx / f"seg_{seq:06d}.ts"
            received = f.stat().st_mtime
            if target.exists():
                self.state["duplicates"] += 1
                append_jsonl(self.rx_log, {"ev": "dup", "seq": seq,
                                           "received": received})
            else:
                tmp = self.rx / f".seg_{seq:06d}.tmp"
                tmp.write_bytes(payload)
                os.replace(tmp, target)
                self.state["received"] += 1
                self.state["bytes_received"] += len(payload)
                self.state["last_rx"] = received
                append_jsonl(self.rx_log, {
                    "ev": "rx", "seq": seq, "sent": header.get("sent"),
                    "cap": header.get("cap"), "dur": header.get("dur"),
                    "len": len(payload), "received": received,
                    "attempt": header.get("attempt"), "src": header.get("src")})
            f.unlink()

    def clean_inbox(self):
        """Salvage complete files, then remove everything else so a fresh
        bprecvfile (which restarts at testfile1, without O_TRUNC) cannot
        overwrite into stale data."""
        self.process_inbox(final=True)
        for f in self.inbox.iterdir():
            try:
                if f.is_file():
                    f.unlink()
            except OSError:
                pass

    def start_bprecvfile(self, restart: bool = False) -> bool:
        """Start bprecvfile. A failed first start is fatal; a failed restart
        is only recorded (``restart_error``) and retried later, so pollers
        never see a transient ``error`` status on a receiver that lives on."""
        report = self.note_restart_error if restart else self.fail
        self.clean_inbox()
        log_off = file_size(self.ion_log)
        log = open(self.dir / "bprecvfile.log", "ab")
        self.proc = subprocess.Popen(["bprecvfile", self.eid()],
                                     stdin=subprocess.DEVNULL, stdout=log,
                                     stderr=log, cwd=str(self.inbox))
        log.close()
        deadline = now() + 5
        while now() < deadline:
            appended = read_from(self.ion_log, log_off, 1 << 20)
            if b"bprecvfile is running" in appended:
                break
            if b"Can't open own endpoint" in appended or \
                    b"Can't attach to BP" in appended:
                self.proc.wait(5)
                report(f"bprecvfile could not open {self.eid()}: "
                       f"{appended.decode('utf-8', 'replace')[-300:]}")
                return False
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        if self.proc.poll() is not None:
            report(f"bprecvfile exited immediately (rc {self.proc.returncode}): "
                   f"{tail_text(self.dir / 'bprecvfile.log', 400)}")
            return False
        self.state["bprecvfile_running"] = True
        self.state.pop("restart_error", None)
        return True

    def note_restart_error(self, message: str):
        self.state["restart_error"] = message[:1000]

    def stop_bprecvfile(self):
        if self.proc is None or self.proc.poll() is not None:
            return
        self.proc.send_signal(signal.SIGINT)
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(5)

    def main(self):
        if not self.start_bprecvfile():
            return
        self.state["status"] = "receiving"
        self.write_state(force=True)
        while not self.stop_requested:
            self.process_inbox()
            if self.proc.poll() is not None:
                self.state["bprecvfile_running"] = False
                if now() >= self.next_restart:
                    self.restarts += 1
                    self.state["restarts"] = self.restarts
                    self.next_restart = now() + min(2 ** self.restarts, 30)
                    self.start_bprecvfile(restart=True)  # failure: retried later
            self.write_state()
            time.sleep(POLL_INTERVAL)
        self.stop_bprecvfile()
        self.process_inbox(final=True)
        self.state["bprecvfile_running"] = False
        self.state["status"] = "stopped"

    def cleanup(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()


# ── Control subcommands ───────────────────────────────────────────

def cmd_stop(args) -> int:
    d = Path(args.dir)
    try:
        pid = int((d / f"{args.role}.pid").read_text().strip())
    except (OSError, ValueError):
        print(json.dumps({"stopped": True, "running": False}))
        return 0
    if not pid_alive(pid):
        print(json.dumps({"stopped": True, "running": False}))
        return 0
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = now() + float(args.timeout)
    while now() < deadline and pid_alive(pid):
        time.sleep(0.1)
    forced = False
    if pid_alive(pid):
        forced = True
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    print(json.dumps({"stopped": True, "running": False, "forced": forced}))
    return 0


def cmd_poll(args) -> int:
    d = Path(args.dir)
    role = args.role
    state = read_json(d / f"{role}.state.json", {})
    alive = False
    try:
        alive = pid_alive(int((d / f"{role}.pid").read_text().strip()))
    except (OSError, ValueError):
        pass
    log = d / ("tx_log.jsonl" if role == "send" else "rx_log.jsonl")
    data = read_from(log, args.offset, args.max_bytes)
    cut = data.rfind(b"\n")
    lines = []
    offset = args.offset
    if cut >= 0:
        chunk = data[:cut + 1]
        offset += len(chunk)
        for raw in chunk.splitlines():
            try:
                lines.append(json.loads(raw))
            except ValueError:
                pass
    result = {"role": role, "alive": alive, "state": state, "lines": lines,
              "offset": offset, "more": len(data) >= args.max_bytes}
    if args.manifest:
        result["manifest"] = read_json(d / "manifest.json")
    if state.get("status") == "error" and role == "send":
        result["ffmpeg_log"] = tail_text(d / "ffmpeg.log", 800)
    print(json.dumps(result, separators=(",", ":")))
    return 0


def cmd_list(args) -> int:
    root = Path(args.root)
    found = []
    if root.is_dir():
        for d in sorted(root.iterdir()):
            m = read_json(d / "manifest.json")
            if isinstance(m, dict):
                m["dir"] = str(d)
                found.append(m)
    print(json.dumps(found, separators=(",", ":")))
    return 0


def cmd_probe(args) -> int:
    tools = {t: shutil.which(t) for t in
             ("ffmpeg", "bpsendfile", "bprecvfile", "bpadmin")}
    x264 = False
    if tools["ffmpeg"]:
        try:
            enc = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                                 capture_output=True, timeout=20)
            x264 = b"libx264" in enc.stdout
        except (OSError, subprocess.TimeoutExpired):
            pass
    print(json.dumps({"version": VERSION, "python": sys.version.split()[0],
                      "tools": tools, "libx264": x264,
                      "font": find_font()}))
    return 0


def cmd_rm(args) -> int:
    root = Path(args.root).resolve()
    target = Path(args.dir).resolve()
    if root not in target.parents:
        print("refusing to remove a directory outside the video root",
              file=sys.stderr)
        return 2
    shutil.rmtree(target, ignore_errors=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dtnvideo")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--dir", required=True)
        sp.add_argument("--stream", type=int, required=True)
        sp.add_argument("--service", type=int, required=True)
        sp.add_argument("--ion-log", default="/ion-runtime/ion.log")
        sp.add_argument("--manifest", default=None,
                        help="JSON manifest to record for adoption")
        sp.add_argument("--token", default=None,
                        help="per-run token: the receiver discards bundles "
                             "carrying another token (stale bundles from an "
                             "earlier stream that used the same endpoint)")

    s = sub.add_parser("send")
    common(s)
    s.add_argument("--src", type=int, required=True)
    s.add_argument("--dst", type=int, required=True)
    s.add_argument("--width", type=int, default=640)
    s.add_argument("--height", type=int, default=360)
    s.add_argument("--fps", type=int, default=15)
    s.add_argument("--bitrate", type=int, default=400, help="video kbit/s")
    s.add_argument("--segment", type=float, default=2.0)
    s.add_argument("--duration", type=float, default=0)
    s.add_argument("--ttl", type=int, default=600)
    s.add_argument("--priority", type=int, choices=(0, 1, 2), default=1)
    s.add_argument("--source", choices=("testsrc", "file"), default="testsrc")
    s.add_argument("--pattern", choices=PATTERNS, default="testsrc2")
    s.add_argument("--file", default=None)
    s.add_argument("--loop", action="store_true")
    s.add_argument("--audio", action="store_true")
    s.add_argument("--label", default="")

    r = sub.add_parser("recv")
    common(r)
    r.add_argument("--node", type=int, required=True)

    st = sub.add_parser("stop")
    st.add_argument("--dir", required=True)
    st.add_argument("--role", choices=("send", "recv"), required=True)
    st.add_argument("--timeout", type=float, default=20)

    po = sub.add_parser("poll")
    po.add_argument("--dir", required=True)
    po.add_argument("--role", choices=("send", "recv"), required=True)
    po.add_argument("--offset", type=int, default=0)
    po.add_argument("--max-bytes", type=int, default=256 * 1024)
    po.add_argument("--manifest", action="store_true")

    li = sub.add_parser("list")
    li.add_argument("--root", default="/ion-runtime/video")

    sub.add_parser("probe")

    rm = sub.add_parser("rm")
    rm.add_argument("--root", default="/ion-runtime/video")
    rm.add_argument("--dir", required=True)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "send":
        Sender(args).run()
        return 0
    if args.cmd == "recv":
        Receiver(args).run()
        return 0
    return {"stop": cmd_stop, "poll": cmd_poll, "list": cmd_list,
            "probe": cmd_probe, "rm": cmd_rm}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())

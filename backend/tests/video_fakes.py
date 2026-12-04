"""Fake topology provider + NodeIO that drive VideoStreamService without Docker.

Each agent side (node, stream dir, role) is a scripted AgentSide: tests set its
state/alive flag and append event lines, as the real dtnvideo agent would.
"""
import json
import subprocess
import tempfile
from pathlib import Path

from backend.errors import NotFoundError
from backend.services.video.nodeio import NodeIO
from backend.services.video.service import VideoStreamService, StreamConfig

class Clock:
    def __init__(self, t=1000.0): self.t = t
    def __call__(self): return self.t

class AgentSide:
    """Scripted state of one agent (role) in one stream dir."""
    def __init__(self):
        self.alive = False; self.state = {}; self.log = b""; self.pid = None
    def emit(self, **ev):
        self.log += (json.dumps(ev) + "\n").encode()

class FakeIO(NodeIO):
    def __init__(self, node, prov):
        self.node = node; self.prov = prov
        self.agent_preinstalled = True
        self.files = {}           # path -> bytes
    def side(self, d, role):
        return self.prov.sides.setdefault((self.node, d, role), AgentSide())
    def run(self, argv, stdin=None, timeout=20):
        self.prov.calls.append((self.node, list(argv)))
        if self.prov.fail_nodes.get(self.node):
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        if argv[:2] != [self.python, self.agent_path]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        cmd, rest = argv[2], argv[3:]
        a = dict(zip(rest[::2], rest[1::2]))
        if cmd == "probe":
            out = {"tools": {"bpsendfile": 1, "bprecvfile": 1, "bpadmin": 1, "ffmpeg": 1}, "libx264": True}
        elif cmd == "poll":
            s = self.side(a["--dir"], a["--role"])
            off = int(a.get("--offset", 0)); mx = int(a.get("--max-bytes", 256*1024))
            data = s.log[off:off+mx]; cut = data.rfind(b"\n")
            lines = [json.loads(l) for l in data[:cut+1].splitlines()] if cut >= 0 else []
            out = {"alive": s.alive, "state": s.state, "lines": lines,
                   "offset": off + (cut + 1 if cut >= 0 else 0), "more": len(data) >= mx}
        elif cmd == "stop":
            s = self.side(a["--dir"], a["--role"])
            self.prov.on_stop(self.node, a["--dir"], a["--role"], s)
            out = {"stopped": True}
        elif cmd == "list":
            out = self.prov.manifests.get(self.node, [])
        else:
            out = {}
        return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")
    def spawn(self, argv):
        self.prov.calls.append((self.node, ["SPAWN"] + list(argv)))
        self.prov.on_spawn(self.node, argv, self)
    def read_bytes(self, path, timeout=60):
        if self.prov.fail_nodes.get(self.node): return None
        return self.files.get(path)
    def put_file(self, path, data, mode=0o644): self.files[path] = data
    def put_local_file(self, path, local_path, mode=0o644): self.files[path] = b"x"

class Provider:
    def __init__(self, nodes=(1, 2), links=((1, 2),)):
        self.nodes = set(nodes); self.links = set(links)
        self.sides = {}; self.calls = []; self.fail_nodes = {}; self.manifests = {}
        self.ios = {}
        self.spawn_hook = None
    def has_node(self, n): return n in self.nodes
    def node_ids(self): return sorted(self.nodes)
    def adjacency(self):
        adj = {n: set() for n in self.nodes}
        for a, b in self.links:
            adj.setdefault(a, set()).add(b); adj.setdefault(b, set()).add(a)
        return adj
    def ensure_routes(self): return []
    def node_io(self, n):
        if n not in self.nodes: raise NotFoundError(f"Node {n} does not exist")
        return self.ios.setdefault(n, FakeIO(n, self))
    def on_spawn(self, node, argv, io):
        if self.spawn_hook: self.spawn_hook(node, argv)
        cmd = argv[2]; a = dict(zip(argv[3::2], argv[4::2]))
        s = io.side(a["--dir"], cmd)
        s.alive = True
        s.state = {"status": "receiving" if cmd == "recv" else "streaming", "produced": 0}
    def on_stop(self, node, d, role, s):
        if s.alive:
            s.alive = False
            s.state = dict(s.state, status="stopped")

def make(tmp=None, **kw):
    tmp = tmp or tempfile.mkdtemp()
    agent = Path(__file__).resolve().parents[2] / "docker" / "dtnvideo" / "dtnvideo.py"
    prov = Provider(**kw); clock = Clock()
    svc = VideoStreamService(prov, tmp, agent_source=agent, clock=clock)
    return svc, prov, clock

def send_seg(prov, svc, stream, seq, t, deliver=True, recv_t=None, dur=2.0):
    """Sender reports seq sent at t; receiver (optionally) receives it."""
    io_s = prov.node_io(stream.config.src); io_d = prov.node_io(stream.config.dst)
    d_s = io_s.stream_dir(stream.id); d_d = io_d.stream_dir(stream.id)
    snd = io_s.side(d_s, "send")
    snd.state["produced"] = max(snd.state.get("produced", 0), seq + 1)
    snd.emit(ev="sent", seq=seq, sent=t, dur=dur, len=10)
    if deliver:
        rt = recv_t if recv_t is not None else t + 0.1
        io_d.files[f"{d_d}/rx/seg_{seq:06d}.ts"] = b"0123456789"
        io_d.side(d_d, "recv").emit(ev="rx", seq=seq, sent=t, dur=dur, len=10, received=rt)

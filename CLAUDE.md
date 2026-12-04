# DTN-Manager — project notes

Interactive web app to manage ION-DTN networks backed by Docker containers.
FastAPI backend (`backend/`) + vanilla-JS/Cytoscape frontend (`frontend/`).
Run: `./start.sh` (port 8080, binds 127.0.0.1). Stop: `./stop.sh` (preserves the
topology; `--teardown` wipes it). See `README.md` for features/API.

Resource naming (deterministic, all labeled `ionmgr.managed`):
containers `ionmgr_n{id}`, networks `ionmgr_link_{a}_{b}`.

## Status

- **Hardening (17 audit fixes): done** — see [`todo.md`](todo.md) / [`AUDIT.md`](AUDIT.md).
  Invariants: Docker is the source of truth (`DockerManager.reconcile()` adopts
  live resources at startup); all container commands go through the argv-only
  `DockerManager._exec` chokepoint (no `bash -c` with interpolation); state
  mutations hold `DockerManager._lock`; errors map centrally in `main.py`.
- **Video streaming between nodes: done** — `backend/services/video/`,
  `backend/api/streams.py`, in-node agent `docker/dtnvideo/dtnvideo.py`.
  Segmented H.264 (one segment = one bundle via `bpsendfile`/`bprecvfile`),
  manager-side playout buffer → HLS (live + replay), stream adoption on restart.
- **Video review fixes: done** — receiver close waits for fetched segments,
  stop retries / stop during create, transient agent errors not final, stale
  `produced`, node deletion with pending fetches, reconcile keeps caches unless
  every node listed, persistent id counter (`media/streams/.next_id`), upload
  cap on Content-Length. Tests: `TestServiceRobustness` (fakes in
  `backend/tests/video_fakes.py`).

## Verified ION facts (ION 4.1.3 / 4.2.0 source + real runs) — don't re-guess

- Image pins `ION_REF=ion-open-source-4.2.0`. ION 4.1.x rejects the ionconfig
  keyword `sdrWmKey`, and ionadmin then ignores the WHOLE file (node never
  starts) — `generate_ionconfig()` must only emit keywords valid on all versions.
- `bpsendfile` ALWAYS exits 0; success is only the ion.log memo
  `bpsendfile sent '<path>'`. It sends the file by reference: keep it until the
  bundle's TTL has passed. CoS token format is `<custody>.<priority>` (e.g. `0.1`).
- `bprecvfile` writes `testfileN` in its cwd with `O_CREAT` but NO `O_TRUNC`,
  restarting N at 1 per process; stop it with SIGINT.
- ion.log lives in the working dir ION was initialized in (`/ion-runtime`).
- `bpstats` output: blocks of `[x] src|fwd|xmt|rcv|dlv|rfw|exp from ...: ... (+) N bytes`,
  each block starting with `[x] src from` (there is no "Total bundles" line).
- ipnadmin `l exit` prints `From A through B, forward via ipn:G.0.`
- In ION 4.x `tcpclo` is a no-op ("outducts are drained by tcpcli threads"):
  `bpadmin x outduct` + `s outduct` does NOT resume a TCPCL session. Disrupt
  links at the network level (netem), as the manager does.
- Bundles already written to a TCP socket when a link goes dark sit in kernel
  buffers and are delivered later even past their TTL.

## Verify after changes

```bash
python3 -m py_compile backend/*.py backend/api/*.py backend/services/*.py backend/services/video/*.py docker/dtnvideo/dtnvideo.py
node --check frontend/js/app.js
python3 -m unittest backend.tests.test_hardening backend.tests.test_manager_integration backend.tests.test_video
```

Then on a Docker host: `./start.sh`; create N1–N2–N3 in a line; start a video
stream N1→N3 from the UI; disrupt link 1–2 for ~10 s (stream shows *stalled*,
then catches up with nothing lost); `kill -9` the server and `./start.sh` again —
nodes, links and the stream are re-adopted.

Use `python3 -m pip` (a bare `pip` may belong to another Python).

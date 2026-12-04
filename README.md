# DTN-Manager

Interactive web application for managing ION-DTN networks backed by Docker containers.

## Features

- **Create/delete nodes** — each node is a Docker container running ION-DTN
- **Create/delete links** — each link is a Docker bridge network with auto-configured ION outducts/plans
- **Send bundles** — inject traffic between any two nodes
- **Link disruption** — simulate failures with `tc netem` (100% loss, configurable)
- **Live stats** — bundle counts updated in real time via WebSocket (`src`, `fwd`, `xmt`, `rcv`, `dlv`, `exp`)
- **Log streaming** — view `bpsink` output per node
- **Interactive topology** — Cytoscape.js graph with click-to-inspect
- **Scenario export** — export current topology as standalone Docker Compose packages
- **Scenario import** — load saved scenarios from file or upload
- **Bundle arrival plot** — real-time matplotlib plot of bundle arrivals (`plot.sh`)
- **Video streaming over DTN** — stream video between any two nodes (multi-hop included), watch it live in the browser, see it stall and recover when links are disrupted, replay everything that arrived

## Quick Start

```bash
# Start everything (builds Docker image, installs deps, launches server)
./start.sh

# Stop the server (the running topology is preserved and re-adopted on restart)
./stop.sh

# Options
./start.sh -p 9090       # Custom port
./start.sh --rebuild     # Force Docker image rebuild
./start.sh --clean       # Wipe all managed containers/networks before starting
./stop.sh --teardown     # Stop AND remove all managed containers/networks
./stop.sh --force        # Force-kill the server process
BIND_HOST=0.0.0.0 ./start.sh   # Expose beyond localhost (no authentication!)
```

`start.sh` rebuilds the node image automatically when it predates the current
features (it checks the `ionmgr.image_version` label). Nodes created from an
older image keep running it; recreate them to use video streaming
(**Export → Clear All → Import** keeps your topology).

Then open **http://localhost:8080**

## Video Streaming

Stream video from one node to another across the DTN and watch it live.

1. Create nodes and link them (any path: `N1 — N2 — N3` works; exit routes for
   multi-hop paths are set automatically unless you untick that option).
2. In **Video Streaming** pick a source, a destination, a video (moving test
   pattern, colour bars, Mandelbrot, Game of Life, or **upload your own** file)
   and a quality, then **▶ Start Stream**.
3. The floating player opens next to the graph. The stream's path is
   highlighted, and every frame carries its capture time (UTC) so you can compare
   it with the "UTC now" clock under the player.
4. **Disrupt a link on the path** (right-click it). The stream turns *stalled*:
   bundles keep being produced and wait inside ION until the link returns, then
   arrive as a burst — playback catches up, nothing is lost. **Replay** plays
   everything received so far; **⤓** downloads it as an MPEG-TS file.

### How it works

```
source node                                         destination node
ffmpeg ─▶ 2 s H.264 segments ─▶ bpsendfile ──▶ DTN ──▶ bprecvfile ─▶ reassembly
          (one keyframe each)   1 segment = 1 bundle        (by sequence number)
                                                                    │
                       browser ◀── HLS (hls.js) ◀── manager: playout buffer
```

* A small agent (`docker/dtnvideo/dtnvideo.py`) runs inside each node. The
  sender encodes with ffmpeg and sends each finished segment as **one bundle**
  (`bpsendfile`, with your TTL and priority); the receiver (`bprecvfile`)
  reassembles segments by sequence number, so late or reordered bundles still
  land in the right place. Each bundle carries a per-stream token, so a bundle
  left in the network by an earlier stream can never leak into a new one.
* The manager copies received segments to `media/` and serves them as HLS.
  **Live** goes through a *playout buffer*: segments are published in order; if
  one is missing while later ones have arrived, it waits the **playout delay**
  (default 3 segments) before skipping it. **Replay** is everything that
  arrived, in order, including segments too late for live.
* After **Stop** (or the duration ends) the stream *drains*: the receiver keeps
  collecting bundles still in the network until all have arrived or their TTL
  has passed. Press **Finish** to stop waiting.
* Streams survive a manager restart: each node keeps a manifest and the manager
  re-adopts running streams on startup.

### Statistics

| Stat | Meaning |
|------|---------|
| Delivered | segments received / segments handed to ION by the sender |
| In flight | sent but not received yet (stored along the path); age of the oldest in brackets |
| Latency | bundle transfer time (send → receive); average of the last 5, plus avg / p95 / max |
| Late | arrived after live playback had skipped them (present in Replay) |
| Skipped | gaps live playback skipped after waiting the playout delay |
| Lost | never arrived (counted once the stream has drained) |

DTN notes: during a single-path outage bundles queue behind the same
connection and arrive **in order**, so live playback pauses and catches up
rather than skipping. TTL limits how long ION keeps bundles it still holds —
bundles already handed to a TCP connection when the link went down sit in the
kernel's buffers and can still arrive after their TTL (reported as such).

### Limits

Settings (environment variables): `IONMGR_MAX_STREAMS` (8 concurrent streams),
`IONMGR_MAX_STREAM_SECONDS` (3600; "duration 0 = until stopped" is capped to
this), `IONMGR_MAX_VIDEO_UPLOAD_BYTES` (200 MB), `IONMGR_MEDIA_DIR` (`./media`).
Uploads accept `.mp4 .m4v .mov .mkv .webm .avi .ts .mpg .mpeg`; they are scaled
to the chosen resolution and looped.

## Exported Scenarios

Export a scenario from the web UI to get a self-contained folder:

```
scenario_<timestamp>/
├── compose.yml              # Docker Compose orchestration
├── Dockerfile               # ION-DTN base image
├── ion-entrypoint.sh        # Container entrypoint (ION init)
├── configs/                 # Per-node ION configuration files
│   ├── n1/node.rc
│   ├── n2/node.rc
│   └── ...
├── start.sh                 # Deploy scenario (with auto-cleanup)
├── stop.sh                  # Tear down containers and networks
├── send.sh                  # Send bundles between nodes
├── recv.sh                  # Watch received bundles in terminal
├── plot.sh                  # Launch real-time bundle arrival plot
├── plot_bundles.py          # Matplotlib plotter
├── stream.sh                # Stream video between two nodes, save the recording
├── dtnvideo.py              # Video agent baked into the image
└── README.md                # Scenario-specific instructions
```

### Usage

```bash
cd ~/Downloads/scenario_<timestamp>

# Deploy (auto-cleans conflicting networks from previous runs)
./start.sh

# Send bundles: from N1 to N3, 1 per second (infinite)
./send.sh 1 3

# Watch bundles arriving on N3 (terminal)
./recv.sh 3

# Real-time plot of bundle arrivals on N3
./plot.sh 3

# All three can run simultaneously!
# recv.sh and plot.sh both read from bpsink.log

# Stream 60 s of video N1 -> N3 and save what arrives as recording_*.ts
./stream.sh 1 3 60

# Stop everything
./stop.sh
```

## Architecture

```
Browser (Cytoscape.js)  ←→  FastAPI (REST + WebSocket)  ←→  Docker Engine
       UI                        Backend                    ION Containers
```

### Bundle Monitoring Pipeline

```
start.sh
  └── docker exec: bpsink >> /ion-runtime/bpsink.log &

bpsink.log (inside container)
       │
       ├── recv.sh     →  docker exec tail -f  →  terminal output
       ├── plot.sh     →  docker exec tail -f  →  matplotlib plot
       └── manager     →  docker exec tail -n  →  WebSocket stats
```

## API Reference

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/nodes` | Create a node |
| GET | `/api/nodes` | List all nodes |
| DELETE | `/api/nodes/{id}` | Delete a node |
| POST | `/api/links` | Create a link |
| GET | `/api/links` | List all links |
| DELETE | `/api/links/{id}` | Delete a link |
| POST | `/api/links/{id}/disrupt` | Apply tc netem |
| POST | `/api/links/{id}/restore` | Remove tc netem |
| POST | `/api/exits/set` | Set shortest-path exit routes |
| POST | `/api/exits/clear` | Clear all exit routes |
| POST | `/api/traffic/send` | Send bundles |
| GET | `/api/topology` | Full topology |
| POST | `/api/cleanup` | Remove everything |
| GET | `/api/scenarios` | List saved scenarios |
| POST | `/api/scenarios/export` | Export current topology |
| POST | `/api/scenarios/import` | Import from upload |
| POST | `/api/scenarios/import/file` | Import from disk |
| DELETE | `/api/scenarios/{filename}` | Delete saved scenario |
| GET | `/api/streams` | List video streams with live statistics |
| POST | `/api/streams` | Start a stream (`src`, `dst`, `source`, `pattern`/`upload_id`, `resolution`, `fps`, `bitrate_kbps`, `segment_seconds`, `duration_seconds`, `ttl_seconds`, `priority`, `audio`, `playout_delay_seconds`, `auto_route`) |
| GET | `/api/streams/{id}` | One stream |
| POST | `/api/streams/{id}/stop` | Stop the sender (again while draining: stop waiting) |
| DELETE | `/api/streams/{id}` | Stop everything and delete the recording |
| GET | `/api/streams/{id}/live.m3u8` | Live HLS playlist (through the playout buffer) |
| GET | `/api/streams/{id}/replay.m3u8` | HLS playlist of everything received |
| GET | `/api/streams/{id}/segments/{seq}.ts` | One received segment |
| GET | `/api/streams/{id}/recording.ts` | Download the recording (MPEG-TS) |
| GET/POST | `/api/streams/uploads` | List / upload source videos |
| DELETE | `/api/streams/uploads/{id}` | Delete an uploaded video |
| WS | `/ws/topology` | Real-time updates |
| WS | `/ws/logs/{id}` | Stream node logs |

## ION Bundle Statistics

The dashboard displays per-node stats collected from ION's `bpstats` command:

| Stat | Meaning |
|------|---------|
| `src` | Bundles sourced (originated) at this node |
| `fwd` | Bundles forwarded (routing decisions made) |
| `xmt` | Bundles transmitted over the convergence layer |
| `rcv` | Bundles received from the convergence layer |
| `dlv` | Bundles delivered to a local endpoint |
| `exp` | Bundles expired (TTL exceeded) |

## Requirements

- Docker Engine
- Python 3.10+
- `matplotlib` (for plot scripts in exported scenarios)

"""Unit tests for DTN video streaming (no Docker, no ION, no ffmpeg needed).

    python3 -m unittest backend.tests.test_video
"""

import asyncio
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from backend.errors import CapacityError, NotFoundError, ValidationError
from backend.services.video.playout import LivePlayout, SegmentInfo, latency_summary
from backend.services.video.service import StreamConfig, shortest_path
from backend.services.video.uploads import UploadStore

AGENT_PATH = Path(__file__).resolve().parents[2] / "docker" / "dtnvideo" / "dtnvideo.py"
_spec = importlib.util.spec_from_file_location("dtnvideo", AGENT_PATH)
agent = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent)


def seg(seq, received, dur=2.0, sent=None):
    return SegmentInfo(seq=seq, duration=dur, received=received,
                       sent=sent if sent is not None else received - 0.01, size=100)


class TestPlayout(unittest.TestCase):
    def test_in_order_publishes_immediately(self):
        p = LivePlayout(playout_delay=4)
        for i in range(3):
            p.add(seg(i, 10 + i))
        self.assertEqual(p.tick(12), 3)
        self.assertEqual([x.seq for x in p.published], [0, 1, 2])
        self.assertFalse(any(x.discontinuity for x in p.published))

    def test_gap_waits_for_playout_delay_then_skips(self):
        p = LivePlayout(playout_delay=4)
        p.add(seg(0, 10))
        p.add(seg(2, 14))          # seq 1 missing, later one present
        p.tick(15)
        self.assertEqual([x.seq for x in p.published], [0])   # still waiting
        p.tick(18)                  # 4 s after seq 2 arrived
        self.assertEqual([x.seq for x in p.published], [0, 2])
        self.assertTrue(p.published[1].discontinuity)
        self.assertEqual(p.skipped, {1})

    def test_gap_filled_in_time_is_not_skipped(self):
        p = LivePlayout(playout_delay=4)
        p.add(seg(0, 10))
        p.add(seg(2, 14))
        p.tick(15)
        p.add(seg(1, 16))          # arrives within the delay
        p.tick(16)
        self.assertEqual([x.seq for x in p.published], [0, 1, 2])
        self.assertEqual(p.skipped, set())

    def test_late_arrival_counted_and_kept_for_replay(self):
        p = LivePlayout(playout_delay=2)
        p.add(seg(0, 10))
        p.add(seg(2, 12))
        p.tick(20)                  # seq 1 skipped
        self.assertTrue(p.add(seg(1, 25)))
        self.assertEqual(p.late, {1})
        replay = p.replay_playlist()
        self.assertEqual(replay.count("#EXTINF"), 3)
        self.assertNotIn("#EXT-X-DISCONTINUITY", replay)   # gap filled in

    def test_duplicates(self):
        p = LivePlayout(playout_delay=2)
        self.assertTrue(p.add(seg(0, 1)))
        self.assertFalse(p.add(seg(0, 2)))
        self.assertEqual(p.duplicates, 1)

    def test_source_drop_skipped_immediately(self):
        p = LivePlayout(playout_delay=100)
        p.add(seg(0, 10))
        p.abandon(1)
        p.add(seg(2, 14))
        p.tick(14)
        self.assertEqual([x.seq for x in p.published], [0, 2])

    def test_no_wait_without_later_data(self):
        p = LivePlayout(playout_delay=1)
        p.add(seg(0, 10))
        p.tick(1000)                # nothing beyond seq 1: keep waiting
        self.assertEqual(p.next_seq, 1)
        self.assertEqual(p.skipped, set())

    def test_close_without_total_terminates(self):
        p = LivePlayout(playout_delay=100)
        p.add(seg(0, 1))
        p.add(seg(3, 2))
        p.close()
        p.tick(3)                   # must not loop forever
        self.assertEqual([x.seq for x in p.published], [0, 3])
        self.assertTrue(p.complete)

    def test_finish_and_endlist(self):
        p = LivePlayout(playout_delay=1)
        p.add(seg(0, 1))
        p.add(seg(1, 2))
        p.finish(2)
        p.tick(3)
        self.assertTrue(p.live_playlist().rstrip().endswith("#EXT-X-ENDLIST"))

    def test_live_playlist_window_and_sequences(self):
        p = LivePlayout(playout_delay=0, window=3)
        p.add(seg(0, 1))
        p.add(seg(2, 2))            # gap at 1 -> discontinuity before 2
        for i in range(3, 7):
            p.add(seg(i, 3 + i))
        p.tick(100)
        text = p.live_playlist()
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:3", text)       # 6 published, window 3
        self.assertIn("#EXT-X-DISCONTINUITY-SEQUENCE:1", text)
        self.assertEqual(text.count("#EXTINF"), 3)
        self.assertIn("segments/6.ts", text)
        self.assertNotIn("segments/2.ts", text)

    def test_empty_playlists(self):
        p = LivePlayout(playout_delay=1)
        self.assertIsNone(p.live_playlist())
        self.assertIsNone(p.replay_playlist())

    def test_latency_summary(self):
        s = latency_summary([10, 20, 30, 40, 1000])
        self.assertEqual((s["min"], s["max"], s["p50"], s["last"]), (10, 1000, 30, 1000))
        self.assertEqual(latency_summary([]), {"count": 0})


class TestAgentFraming(unittest.TestCase):
    def test_roundtrip(self):
        blob = agent.encode_bundle({"seq": 7, "sent": 1.5, "stream": 3}, b"\x47" * 500)
        header, off = agent.parse_bundle_head(blob[:4096])
        self.assertEqual(header["seq"], 7)
        self.assertEqual(header["len"], 500)
        self.assertEqual(blob[off:], b"\x47" * 500)

    def test_classify_complete_partial_invalid(self):
        blob = agent.encode_bundle({"seq": 1}, b"x" * 1000)
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "testfile1"
            f.write_bytes(blob[:600])
            self.assertEqual(agent.classify_bundle_file(f)[0], "partial")
            f.write_bytes(blob)
            kind, header, payload = agent.classify_bundle_file(f)
            self.assertEqual((kind, header["seq"], payload), ("complete", 1, b"x" * 1000))
            f.write_bytes(blob + b"stale")        # O_CREAT without O_TRUNC leftovers
            self.assertEqual(agent.classify_bundle_file(f)[0], "invalid")
            f.write_bytes(b"not a bundle at all" * 300)
            self.assertEqual(agent.classify_bundle_file(f)[0], "invalid")

    def test_receiver_rejects_bundles_from_another_run(self):
        """A bundle left in the network by an earlier stream that used the
        same endpoint must not be spliced into the new stream."""
        import argparse
        with tempfile.TemporaryDirectory() as d:
            args = argparse.Namespace(dir=d, stream=1, service=1001, node=2,
                                      ion_log=f"{d}/ion.log", manifest=None,
                                      token="run-b")
            rx = agent.Receiver(args)
            (rx.inbox / "testfile1").write_bytes(
                agent.encode_bundle({"seq": 17, "tok": "run-a"}, b"stale"))
            (rx.inbox / "testfile2").write_bytes(
                agent.encode_bundle({"seq": 0, "tok": "run-b"}, b"fresh"))
            rx.process_inbox()
            self.assertEqual(sorted(p.name for p in rx.rx.iterdir()), ["seg_000000.ts"])
            self.assertEqual((rx.state["received"], rx.state["foreign"]), (1, 1))
            self.assertEqual(list(rx.inbox.iterdir()), [])

    def test_segment_csv(self):
        rows = agent.parse_segment_csv(
            "seg_000000.ts,0.000000,2.000000\nbad line\n/x/seg_000001.ts,2.0,4.0\n")
        self.assertEqual(rows, [(0, "seg_000000.ts", 0.0, 2.0),
                                (1, "/x/seg_000001.ts", 2.0, 4.0)])

    def test_send_confirmation_from_ion_log(self):
        log = b"[i] bpsendfile is sending '/v/b1.dtnv', size 9.\n" \
              b"[i] bpsendfile sent '/v/b1.dtnv', size 9.\n"
        self.assertTrue(agent.sent_memo_found(log, "/v/b1.dtnv"))
        self.assertFalse(agent.sent_memo_found(log, "/v/b2.dtnv"))
        err = b"at line 85 of bpsendfile.c, Low on heap space, can't send file.\n"
        self.assertIsNotNone(agent.send_error_in(err))


class TestFfmpegCommand(unittest.TestCase):
    CFG = dict(width=640, height=360, fps=15, bitrate=400, segment=2,
               duration=30, source="testsrc", pattern="testsrc2", audio=False)

    def test_testsrc(self):
        cmd = agent.build_ffmpeg_cmd(self.CFG, Path("/v/tx"), None, None)
        self.assertIn("testsrc2=size=640x360:rate=15", cmd)
        self.assertEqual(cmd[cmd.index("-g") + 1], "30")          # keyframe per segment
        self.assertEqual(cmd[cmd.index("-segment_time") + 1], "2")
        self.assertIn("-an", cmd)

    def test_rejects_unknown_pattern(self):
        with self.assertRaises(ValueError):
            agent.build_ffmpeg_cmd(dict(self.CFG, pattern="testsrc2,evil"),
                                   Path("/v/tx"), None, None)

    def test_rejects_unsafe_file_path(self):
        with self.assertRaises(ValueError):
            agent.build_ffmpeg_cmd(dict(self.CFG, source="file", file="/x/a b;c.mp4"),
                                   Path("/v/tx"), None, None)

    def test_overlay_only_with_safe_paths(self):
        safe = agent.build_ffmpeg_cmd(self.CFG, Path("/v/tx"), Path("/v/overlay.txt"),
                                      "/usr/share/fonts/f.ttf")
        self.assertTrue(any("drawtext=" in a for a in safe))
        unsafe = agent.build_ffmpeg_cmd(self.CFG, Path("/v/tx"), Path("/v/o:verlay.txt"),
                                        "/usr/share/fonts/f.ttf")
        self.assertFalse(any("drawtext=" in a for a in unsafe))


class TestStreamConfig(unittest.TestCase):
    def test_defaults_valid(self):
        StreamConfig(src=1, dst=2).validate()

    def test_rejections(self):
        bad = [dict(dst=1), dict(pattern="nope"), dict(resolution="99x99"),
               dict(fps=0), dict(bitrate_kbps=10), dict(segment_seconds=0.1),
               dict(ttl_seconds=1), dict(priority=5), dict(source="file"),
               dict(duration_seconds=10 ** 7)]
        for extra in bad:
            with self.subTest(extra=extra), self.assertRaises(ValidationError):
                StreamConfig(**{"src": 1, "dst": 2, **extra}).validate()

    def test_playout_delay_default(self):
        self.assertEqual(StreamConfig(src=1, dst=2, segment_seconds=2).playout_delay, 6.0)

    def test_from_dict_ignores_unknown(self):
        cfg = StreamConfig.from_dict({"src": 1, "dst": 3, "bogus": True})
        self.assertEqual((cfg.src, cfg.dst), (1, 3))


class TestShortestPath(unittest.TestCase):
    def test_paths(self):
        adj = {1: {2}, 2: {1, 3}, 3: {2}, 4: set()}
        self.assertEqual(shortest_path(adj, 1, 3), [1, 2, 3])
        self.assertEqual(shortest_path(adj, 1, 4), [])


class _FakeUpload:
    def __init__(self, name, data):
        self.filename = name
        self._data = data

    async def read(self, n):
        chunk, self._data = self._data[:n], self._data[n:]
        return chunk


class TestUploads(unittest.TestCase):
    def test_save_get_delete(self):
        with tempfile.TemporaryDirectory() as d:
            store = UploadStore(Path(d), max_bytes=1000)
            meta = asyncio.run(store.save(_FakeUpload("clip.MP4", b"v" * 10)))
            self.assertEqual(store.get(meta["id"])["filename"], "clip.MP4")
            self.assertTrue(store.path(meta["id"]).name.endswith(".mp4"))
            self.assertEqual(len(store.list()), 1)
            store.delete(meta["id"])
            with self.assertRaises(NotFoundError):
                store.get(meta["id"])

    def test_limits_and_safety(self):
        with tempfile.TemporaryDirectory() as d:
            store = UploadStore(Path(d), max_bytes=100)
            with self.assertRaises(CapacityError):
                asyncio.run(store.save(_FakeUpload("big.mp4", b"x" * 500)))
            self.assertEqual(list(Path(d).glob("*.mp4")), [])   # partial removed
            with self.assertRaises(ValidationError):
                asyncio.run(store.save(_FakeUpload("evil.sh", b"x")))
            for bad in ["../../etc/passwd", "a" * 32 + "/..", "ABC"]:
                with self.assertRaises(ValidationError):
                    store.get(bad)


if __name__ == "__main__":
    unittest.main()


# ── Service robustness (regressions found by an independent review) ─────────

from backend.errors import ConflictError  # noqa: E402
from backend.tests.video_fakes import make, send_seg  # noqa: E402


def _sender(prov, stream):
    io = prov.node_io(stream.config.src)
    return io.side(io.stream_dir(stream.id), "send")


def _receiver(prov, stream):
    io = prov.node_io(stream.config.dst)
    return io.side(io.stream_dir(stream.id), "recv")


class TestServiceRobustness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_backlog_fetched_after_receiver_stops_is_published(self):
        svc, prov, clock = make(self.tmp.name)
        s = svc.create(StreamConfig(src=1, dst=2))
        for i in range(50):                     # an outage: nothing delivered
            send_seg(prov, svc, s, i, clock.t, deliver=False)
            clock.t += 2
            svc.sync_all()
        snd = _sender(prov, s)
        snd.alive, snd.state["status"] = False, "finished"
        clock.t += 1
        svc.sync_all()
        d, rcv = prov.node_io(2).stream_dir(s.id), _receiver(prov, s)
        for i in range(50):                     # then all at once
            prov.node_io(2).files[f"{d}/rx/seg_{i:06d}.ts"] = b"0123456789"
            rcv.emit(ev="rx", seq=i, sent=1000 + 2 * i, dur=2.0, len=10, received=clock.t)
        for _ in range(4):
            clock.t += 1
            svc.sync_all()
        self.assertEqual(len(s.playout.published), 50)
        self.assertFalse(s.playout.skipped)
        self.assertEqual(s.status, "finished")

    def test_readopted_finished_stream_publishes_everything(self):
        svc, prov, clock = make(self.tmp.name)
        io1, io2 = prov.node_io(1), prov.node_io(2)
        sid = 7
        man = {"stream": sid, "token": "t", "created": 900, "path": [1, 2], "config": {"src": 1, "dst": 2}}
        prov.manifests = {1: [dict(man, role="send")], 2: [dict(man, role="recv")]}
        snd, rcv = io1.side(io1.stream_dir(sid), "send"), io2.side(io2.stream_dir(sid), "recv")
        for i in range(100):
            snd.emit(ev="sent", seq=i, sent=900 + 2 * i, dur=2.0, len=10)
            rcv.emit(ev="rx", seq=i, sent=900 + 2 * i, dur=2.0, len=10, received=900.1 + 2 * i)
            io2.files[f"{io2.stream_dir(sid)}/rx/seg_{i:06d}.ts"] = b"0123456789"
        snd.state, rcv.state = {"status": "finished", "produced": 100}, {"status": "stopped"}
        self.assertEqual(svc.reconcile(), 1)
        for _ in range(6):
            clock.t += 1
            svc.sync_all()
        self.assertEqual(len(svc.get(sid).playout.published), 100)

    def test_readopted_stopped_stream_reports_stopped(self):
        svc, prov, clock = make(self.tmp.name)
        io1 = prov.node_io(1)
        man = {"stream": 3, "token": "t", "created": 900, "path": [1, 2], "config": {"src": 1, "dst": 2}}
        prov.manifests = {1: [dict(man, role="send")], 2: [dict(man, role="recv")]}
        io1.side(io1.stream_dir(3), "send").state = {"status": "stopped", "produced": 0}
        _ = prov.node_io(2).side(prov.node_io(2).stream_dir(3), "recv")
        prov.node_io(2).side(prov.node_io(2).stream_dir(3), "recv").state = {"status": "stopped"}
        svc.reconcile()
        for _ in range(3):
            clock.t += 1
            svc.sync_all()
        self.assertEqual(svc.get(3).status, "stopped")

    def test_stop_during_create_reaches_the_sender(self):
        import threading
        svc, prov, clock = make(self.tmp.name)
        gate, in_spawn = threading.Event(), threading.Event()

        def hook(node, argv):
            if argv[2] == "send":
                in_spawn.set()
                gate.wait()
        prov.spawn_hook = hook
        t = threading.Thread(target=svc.create, args=(StreamConfig(src=1, dst=2),))
        t.start()
        self.assertTrue(in_spawn.wait(10))
        svc.stop(1)
        with self.assertRaises(ConflictError):
            svc.delete(1)
        gate.set()
        t.join(10)
        s = svc.get(1)
        self.assertFalse(_sender(prov, s).alive)
        for _ in range(3):
            clock.t += 1
            svc.sync_all()
        self.assertEqual(s.status, "stopped")

    def test_failed_stop_can_be_retried(self):
        svc, prov, clock = make(self.tmp.name)
        s = svc.create(StreamConfig(src=1, dst=2))
        prov.fail_nodes[1] = True
        svc.stop(s.id)
        self.assertTrue(_sender(prov, s).alive)
        self.assertTrue(any("Stop again" in w for w in s.warnings))
        prov.fail_nodes[1] = False
        svc.stop(s.id)
        self.assertFalse(_sender(prov, s).alive)

    def test_transient_receiver_error_is_not_final(self):
        svc, prov, clock = make(self.tmp.name)
        s = svc.create(StreamConfig(src=1, dst=2))
        rcv = _receiver(prov, s)
        rcv.state = {"status": "error", "error": "bprecvfile exited immediately"}
        clock.t += 1
        svc.sync_all()
        rcv.state = {"status": "receiving"}
        for _ in range(3):
            clock.t += 1
            svc.sync_all()
        self.assertIsNone(s.error)
        self.assertNotEqual(s.status, "error")
        rcv.alive, rcv.state = False, {"status": "error", "error": "gone"}
        clock.t += 1
        svc.sync_all()
        self.assertEqual(s.status, "error")

    def test_agent_does_not_report_error_for_a_failed_restart(self):
        rx = agent.Receiver.__new__(agent.Receiver) if hasattr(agent, "Receiver") else None
        if rx is None:
            self.skipTest("agent receiver class not found")
        rx.state = {"status": "receiving"}
        rx.note_restart_error("bprecvfile exited immediately")
        self.assertEqual(rx.state["status"], "receiving")
        self.assertIn("restart_error", rx.state)

    def test_destination_deleted_with_unfetched_segments(self):
        svc, prov, clock = make(self.tmp.name)
        s = svc.create(StreamConfig(src=1, dst=2))
        for i in range(30):
            send_seg(prov, svc, s, i, clock.t)
        clock.t += 1
        svc.sync_all()
        svc.on_node_deleted(2)
        prov.nodes.discard(2)
        for _ in range(5):
            clock.t += 1
            svc.sync_all()
        self.assertFalse(s.pending)
        self.assertEqual(s.status, "error")

    def test_source_deleted_keeps_segments_that_arrived(self):
        svc, prov, clock = make(self.tmp.name)
        s = svc.create(StreamConfig(src=1, dst=2))
        for i in range(30):
            send_seg(prov, svc, s, i, clock.t)
        clock.t += 1
        svc.sync_all()                       # 20 of 30 fetched
        svc.on_node_deleted(1)
        prov.nodes.discard(1)
        self.assertEqual(len(s.playout.received), 30)

    def test_stale_produced_count_does_not_hide_sent_segments(self):
        svc, prov, clock = make(self.tmp.name)
        s = svc.create(StreamConfig(src=1, dst=2))
        for i in range(5):
            send_seg(prov, svc, s, i, clock.t)
        snd = _sender(prov, s)
        snd.state.update(produced=3, status="streaming")
        snd.alive = False                     # kill -9 before the next state write
        for _ in range(3):
            clock.t += 1
            svc.sync_all()
        self.assertEqual([p.seq for p in s.playout.published], [0, 1, 2, 3, 4])

    def test_reconcile_keeps_caches_when_a_node_could_not_be_listed(self):
        svc, prov, clock = make(self.tmp.name)
        cache = svc.cache_root / "3"
        cache.mkdir(parents=True)
        (cache / "0.ts").write_bytes(b"recording")
        prov.fail_nodes = {1: True, 2: True}
        svc.reconcile()
        self.assertTrue(cache.exists())
        prov.fail_nodes = {}
        svc.reconcile()                       # every node answered: reclaim it
        self.assertFalse(cache.exists())

    def test_stream_ids_are_not_reused_after_delete_and_restart(self):
        svc, prov, clock = make(self.tmp.name)
        first = svc.create(StreamConfig(src=1, dst=2)).id
        svc.delete(first)
        svc2, prov2, _ = make(self.tmp.name)
        svc2.reconcile()
        self.assertNotEqual(svc2.create(StreamConfig(src=1, dst=2)).id, first)

    def test_adopted_stream_without_receiver_node_serves_cached_recording(self):
        svc, prov, clock = make(self.tmp.name)
        cache = svc.cache_root / "5"
        cache.mkdir(parents=True)
        for i in range(3):
            (cache / f"{i}.ts").write_bytes(b"x" * 10)
        man = {"stream": 5, "token": "t", "created": 900, "path": [1, 2], "config": {"src": 1, "dst": 2}}
        prov.manifests = {1: [dict(man, role="send")]}
        svc.reconcile()
        self.assertEqual(len(svc.recording_files(5)), 3)
        self.assertTrue(svc.segment_file(5, 2).exists())


class TestUploadRoute(unittest.TestCase):
    def test_size_cap_checked_before_the_body_is_read(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from backend.api.streams import router

        with tempfile.TemporaryDirectory() as tmp:
            app = FastAPI()
            app.include_router(router)

            class _Video:
                uploads = UploadStore(Path(tmp), max_bytes=1024)
            app.state.video = _Video()
            client = TestClient(app)
            ok = client.post("/api/streams/uploads", files={"file": ("a.mp4", b"x" * 100)})
            self.assertEqual(ok.status_code, 200, ok.text)
            big = client.post("/api/streams/uploads", files={"file": ("b.mp4", b"x" * (3 << 20))})
            self.assertEqual(big.status_code, 413)
            missing = client.post("/api/streams/uploads", files={"other": ("c.mp4", b"x")})
            self.assertEqual(missing.status_code, 422)

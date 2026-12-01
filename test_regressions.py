"""离线验证自动上传恢复、录像身份和成绩统计。运行 python test_regressions.py。"""
import hashlib
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
import autoup
import core
import mslaunch
import openms


def game(path, sec=10, recorded=1, style="fl"):
    return dict(path=str(path), file=Path(path).name, level="i", bv=40, time=sec,
                timems=int(sec * 1000), bvs=40 / sec, stnb=core.stnb_of(40, sec, "i"),
                t0=recorded, mtime=100, mtime_ns=recorded, size=4,
                nf=style == "nf", style=style, date="2026-12-01")


class AutoResume(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for name in ("A", "B", "C"):
            (self.folder / name).write_bytes(name.encode() * 4)
        self.games = [game(self.folder / name, recorded=mt)
                      for mt, name in enumerate(("A", "B", "C"), 2)]
        for target, kw in (("app.time.monotonic", {"return_value": 100}),
                           ("app.paths.config_path", {"return_value": str(self.folder / "config")}),
                           ("app.journal.receipts", {"return_value": {}})):
            context = patch(target, **kw)
            context.start()
            self.addCleanup(context.stop)

    def window(self):
        cfg = app.load_config()
        w = Mock(spec=app.App)
        w.games, w.ng_games = [], []
        w._auto_on, w._ng_scope = True, "all"
        w._scan_sig, w._auto_stop, w._auto_backoff = (0, 0, 0), "", 0
        w._up_running = w._scanning = False
        w._auto_watermark = cfg.get("auto_watermark", 0)
        w._ng_watermark = cfg.get("ng_watermark", 0)
        w._auto_pending = tuple(cfg.get("auto_pending", ()))
        w._ng_pending = tuple(cfg.get("ng_pending", ()))
        w._auto_tracker = autoup.Tracker(w._auto_watermark, 0, w._auto_pending)
        w._ng_tracker = autoup.Tracker(w._ng_watermark, 0, w._ng_pending)
        w._auto_save_watermark.side_effect = lambda: app.App._auto_save_watermark(w)
        w._auto_scopes.return_value = ("all",)
        w._auto_ready_reason.return_value = ""
        w.oms_user, w.oms = {"id": 7}, Mock()
        w._auto_handle_fatal.side_effect = lambda fatal, reason: app.App._auto_handle_fatal(w, fatal, reason)
        w.oms_videos, w.oms_idents, w.site_pb, w.site_top, w.site_ng = [], [], [], {}, {}
        w.upload_arb = w.oms_synced = True
        w._auto_job = None
        w.up_rows, w._last_failed, w._up_silent = [], set(), True
        w._auto_retry, w._auto_why, w._auto_brief = {}, {}, {}
        w._auto_session = w._up_ok = w._up_dup = w._up_fail = 0
        w.pb_up, w.lbl_up_prog = Mock(), Mock()
        return w

    def test_partial_batch_and_restart(self):
        w = self.window()
        app.App._auto_tick_once(w)           # 已扫描的空目录
        w.games, w.ng_games = self.games[:2], self.games[2:]
        app.App._auto_tick_once(w)           # 第一次看到这些文件
        w._start_upload.assert_not_called()
        app.App._auto_tick_once(w)
        paths = [g["path"] for g in self.games]
        self.assertEqual(w._start_upload.call_args.args[0], paths)
        # 进程在第一个响应之前退出也要保留整批，包括相同水位上的最后一局。
        snapshot = self.window()
        self.assertEqual(snapshot._auto_tracker.observe(w.games), paths[:2])
        self.assertEqual(snapshot._ng_tracker.observe(w.ng_games), paths[2:])
        # A 成功，B 登录失效，worker 提前结束，C 尚未发出。
        app.App._on_upload_result(w, paths[0], {"ok": True, "vid": 1}, 1, 3)
        app.App._on_upload_result(w, paths[1], {"ok": False, "fatal": "auth"}, 2, 3)
        app.App._on_upload_end(w, {"fatal": "auth"})
        restored = self.window()
        restored.games, restored.ng_games = w.games, w.ng_games
        app.App._auto_tick_once(restored)
        self.assertEqual(restored._start_upload.call_args.args[0], paths[1:])

    def test_retry_timer_without_another_scan(self):
        w = self.window()
        app.App._auto_tick_once(w)
        w.games = self.games[:1]
        app.App._auto_tick_once(w)
        app.App._auto_tick_once(w)
        path = w.games[0]["path"]
        with patch("app.time.monotonic", return_value=100):
            app.App._on_upload_result(w, path, {"ok": False, "transient": True}, 1, 1)
            app.App._arm_auto_tick(w)
            self.assertEqual(w.after.call_args.args, (20000, w._auto_beat))
        w._start_upload.reset_mock()
        with patch("app.time.monotonic", return_value=121):
            app.App._auto_tick_once(w)
        self.assertEqual(w._start_upload.call_args.args[0], [path])


class Results(unittest.TestCase):
    def test_same_metadata_different_bytes(self):
        with tempfile.TemporaryDirectory() as folder:
            a, b = Path(folder) / "a.evf", Path(folder) / "b.evf"
            a.write_bytes(b"aaaa")
            b.write_bytes(b"bbbb")
            v = {"id": 3, "timems": 10000, "bv": 40, "file_size": 4}
            receipt = {openms.file_hash(a): {"vid": 3, "metadata": (10000, 40, 4)}}
            index = openms.UploadIndex([v], receipt, True)
            self.assertEqual(index.lookup(game(a)), (v, None, True))
            self.assertEqual(index.lookup(game(b)), (None, None, True))
            self.assertEqual(openms.UploadIndex([], receipt, True).lookup(game(a)),
                             (None, None, False))
            cli = object.__new__(openms.Client)
            cli.request = Mock(return_value=(200, {}, a.read_bytes()))
            same = cli.upload(str(a), candidates=[v])
            self.assertTrue(same["collision"])
            cli.request.assert_called_once_with("/api/video/download/3")
            cli.request.side_effect = [(200, {}, a.read_bytes()),
                                       (200, {}, b'{"type":"success","data":{"id":4}}')]
            other = cli.upload(str(b), candidates=[v])
            self.assertEqual(other["vid"], 4)
            self.assertEqual(other["original_hash"], hashlib.sha256(b"bbbb").hexdigest()[:24])

    def test_http_errors_and_empty_boards(self):
        cli = object.__new__(openms.Client)
        cli.user = {"id": 42}
        cli.request = Mock(return_value=(502, {}, b"<html>"))
        with self.assertRaises(openms.OmsError):
            cli.whoami()
        self.assertEqual(cli.user, {"id": 42})
        with patch("openms.time.sleep"):
            for method in (lambda: cli.top_records(42), lambda: cli.ng_records(42),
                           cli.top_anchors, cli.pb_counts):
                for response in ((429, {}, b""), (503, {}, b'{"detail":"down"}'),
                                 (200, {}, b"<html>")):
                    cli.request.return_value = response
                    with self.assertRaises(openms.OmsError):
                        method()
                cli.request.return_value = (200, {}, b"{}")
                self.assertEqual(method(), {})

    def test_evf_uses_parsed_scores_on_cold_and_cached_scan(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "b_0_0.100_42_420.000_example.evf"
            path.touch()
            vid = dict(time=8., timems=8000, bv=40, level="i", completed=True, mode=0,
                       rce=0, solved=40, t0=1000, op=3)
            with (patch.object(core, "read_video", return_value=vid) as read,
                  patch.multiple(core._cache, _ram={}, _dirty={}, _loaded=True),
                  patch.object(core._cache, "_db", return_value=None)):
                for _ in range(2):
                    games, info = core.scan(folder)
                    row, = core.build_pb(games)
                    self.assertEqual((row["time"], row["timems"], row["bv"], row["level"]),
                                     (8., 8000, 40, "i"))
                    self.assertEqual(info["tampered"], [path.name])
                read.assert_called_once()

    def test_previous_pb_and_imported_lsf(self):
        rows = [game("A", 12, 1), game("B", 10, 2, "nf"), game("C", 9, 3)]
        w = SimpleNamespace(games=rows, site_pb=[], _pb_cat=app.App._pb_cat,
                            _row_when=app.App._row_when, _row_ms=app.App._row_ms)
        pb = {("all", "i", 40): rows[-1]}
        prev = app.App._prev_pb_of(w, rows, pb)
        self.assertEqual(prev["C"]["time"], 10)
        rows.extend(game(str(i), 13, i) for i in range(4, 8))
        anchors = app.SEASON_ANCHORS
        w._lsf_anchors_eff = lambda: anchors
        w._gain_cache = None
        gains = app.App._recent_gains(w, rows)
        self.assertEqual(len(gains), len(rows))
        natural = [dict(g, mtime=g["t0"]) for g in rows]
        self.assertEqual(gains, core.lsf_gains(natural, anchors, natural))
        self.assertGreater(gains["C"], 0)

    @unittest.skipUnless(os.name == "nt", "Win32")
    def test_running_replay_server(self):
        from multiprocessing.connection import Listener
        pipe = "\\\\.\\pipe\\ytb-replay-" + uuid.uuid4().hex
        w = SimpleNamespace(_play_path="", _play_at=0, _play_wait=0, _play_job=None,
                            _ms_name=lambda: "metasweeper", _ms_is_metasweeper=lambda: True,
                            _play_resume=Mock(), after=Mock(), set_status=Mock(),
                            PLAY_REPEAT_GUARD=3, PLAY_STARTUP_WAIT=8)
        with patch.object(mslaunch, "_REPLAY_PIPE", pipe), \
             patch.object(mslaunch, "find_running", return_value=(123, "")):
            self.assertFalse(app.App._play_gate(w, "test.evf"))
            with Listener(pipe, family="AF_PIPE"):
                self.assertTrue(app.App._play_gate(w, "test.evf"))


if __name__ == "__main__":
    unittest.main()

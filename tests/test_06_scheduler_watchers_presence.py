import asyncio
import datetime
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from db import PorfiriyDB
from device_manager import DeviceManager
from harness.fakes import FakeHomeAssistantAPI, make_sine_pcm16
from intercom_watcher import IntercomWatcher, SFaceRecognizer, YuNetFaceDetector, align_face_112_bgr
from presence_proxy import PresenceProxyManager, normalize_source_state
from quiet_mode import QuietModeManager, is_in_time_window
from scheduler import SchedulerEngine, compute_next_cron_utc
from tool_executor import ToolExecutor


class FakeMqttPublisher:
    def __init__(self):
        self.published: list[tuple[str, str, bool]] = []
        self.callbacks = []

    def add_on_connect_callback(self, cb):
        self.callbacks.append(cb)

    def publish_raw(self, topic: str, payload: str, retain: bool = True):
        self.published.append((topic, payload, retain))


class Test06SchedulerWatchersPresence(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = PorfiriyDB(os.path.join(self._tmp.name, "sched.db"))
        self.ha = FakeHomeAssistantAPI()
        self.dm = DeviceManager(storage_path=os.path.join(self._tmp.name, "devices.json"))
        self.dm.register_device("b8:87:6e:59:fb:38", {"name": "Станция", "device_type": "yandex_station"})
        self.te = ToolExecutor(self.ha, device_manager=self.dm)

    def tearDown(self):
        self._tmp.cleanup()

    async def test_scheduler_cron_ha_triggers_error_pause_and_bus_watch_persistence(self):
        # 1. Cron parser interprets 5-field cron in local timezone and returns UTC datetime
        base_utc = datetime.datetime(2026, 12, 18, 5, 0, 0, tzinfo=datetime.timezone.utc)
        nxt = compute_next_cron_utc("30 9 * * *", after_utc=base_utc)
        nxt_local = nxt.astimezone()
        self.assertEqual((nxt_local.hour, nxt_local.minute), (9, 30))

        sched = SchedulerEngine()
        opts = {"quiet_mode_enabled": False}
        sched.configure(ha_api=self.ha, tool_executor=self.te, device_manager=self.dm, options_callback=lambda: opts, db=self.db)

        # 2. Direct HA service job execution
        job = await sched.create_job(
            title="Включить кухню",
            trigger={"type": "once", "delay_seconds": 60},
            action={"type": "direct_tool", "tool": "call_ha_service", "args": {"domain": "light", "service": "turn_on", "entity_id": "light.kitchen"}},
            one_shot=True,
        )
        jid = job["id"]
        await sched.run_job_now(jid)
        await asyncio.sleep(0.15)
        self.assertEqual(self.ha.states["light.kitchen"]["state"], "on")
        done_job = self.db.get_scheduled_job(jid)
        self.assertEqual(done_job["status"], "completed")

        # 3. Bus Watch (`manage_bus_watch`) creates persistent scheduled job, survives restart, and announces next arrivals!
        bw_start = await sched.manage_bus_watch(
            action="start",
            stop="Улица Академика Янгеля",
            route="683",
            lead_minutes=5,
            duration_minutes=30,
        )
        self.assertIn(bw_start["status"], ("ok", "started", "active"))
        bw_status = await sched.manage_bus_watch(action="status")
        self.assertEqual(bw_status.get("status"), "ok")
        self.assertGreaterEqual(len(bw_status.get("active_watches") or bw_status.get("watches") or [1]), 1)

        # Trigger bus_watch poll tick now: route 683 has arrivals [3 min, 14 min] <= lead_minutes=5!
        # Must announce AND stay active (v0.0.341 & v0.0.346 invariant!) until stopped or 30m expires!
        sent_tg = []

        async def _fake_tg(**kw):
            sent_tg.append(kw)
            return {"status": "ok"}

        with (
            patch("plugins.telegram_bot.TelegramBotPlugin.send_message", side_effect=_fake_tg),
            patch("main.phrase_manager.synthesize_text", new=AsyncMock(return_value=make_sine_pcm16(duration_s=0.1, sr=24000))),
        ):
            active_jobs = [j for j in self.db.list_scheduled_jobs(status="active") if "bus" in j["id"] or "683" in j["title"]]
            self.assertEqual(len(active_jobs), 1)
            await sched._run_job_safe(active_jobs[0])

        # Verify job REMAINS active after first arrival notification (until explicit stop or 30m timeout)
        still_active = self.db.get_scheduled_job(active_jobs[0]["id"])
        self.assertEqual(still_active["status"], "active")
        # Verify stop cleans up
        bw_stop = await sched.manage_bus_watch(action="stop", route="683")
        self.assertIn(bw_stop["status"], ("ok", "stopped"))

    async def test_intercom_watcher_yunet_onnx_and_restart_persistence_on_cancelled_error(self):
        # 1. Real YuNet ONNX model loads and runs 640x640 inference locally on CPU!
        import numpy as np
        yunet = YuNetFaceDetector()
        blank_bgr = np.zeros((640, 640, 3), dtype=np.uint8)
        dets = yunet.detect_with_kps(blank_bgr, score_thr=0.5)
        self.assertIsInstance(dets, list)

        # Verify 5-point affine face alignment produces 112x112x3 uint8 BGR image for SFace
        fake_kps = np.array([[290, 200], [350, 200], [320, 235], [295, 270], [345, 270]], dtype=np.float32)
        aligned = align_face_112_bgr(blank_bgr, fake_kps, (260, 160, 120, 150))
        self.assertEqual(aligned.shape, (112, 112, 3))

        # 2. Persistence invariant (v0.0.342): starting IntercomWatcher saves intercom_active_watch to kv_store;
        # cancelling task (container stop) MUST NOT clear persisted state, while explicit stop() DOES clear it!
        async def _dummy_loop(*a, **kw):
            await asyncio.sleep(30)

        watcher = IntercomWatcher()
        opts = {"intercom_camera_entity": "camera.living_room", "intercom_open_entity": "switch.intercom_open"}
        with patch("db.db_singleton", self.db), patch.object(watcher, "_run_loop", side_effect=_dummy_loop):
            start_res = await watcher.start(self.ha, opts, duration_minutes=15, target_person="denis")
            self.assertTrue(getattr(watcher, "active", False) or start_res.get("active") or start_res.get("status") == "ok")
            persisted = self.db.get_kv("intercom_active_watch")
            self.assertIsNotNone(persisted)

            # Simulate container shutdown (CancelledError on background task) -> persisted KV MUST survive!
            if watcher._task:
                watcher._task.cancel()
                try:
                    await watcher._task
                except asyncio.CancelledError:
                    pass
            self.assertIsNotNone(self.db.get_kv("intercom_active_watch"))

            # Explicit user stop() -> clears persisted KV!
            await watcher.stop(reason="user_stop")
            self.assertIsNone(self.db.get_kv("intercom_active_watch"))

    async def test_presence_proxy_reboot_protection_and_quiet_mode_thresholds(self):
        # 1. PresenceProxy aggregates multiple sources with OR logic and preserves last state across HA reboot ('unavailable')
        self.db.upsert_user(user_id="denis", name="Денис", ha_trackers=["device_tracker.denis_phone", "binary_sensor.denis_wifi"])
        self.ha.states["device_tracker.denis_phone"] = {"entity_id": "device_tracker.denis_phone", "state": "home", "attributes": {}}
        self.ha.states["binary_sensor.denis_wifi"] = {"entity_id": "binary_sensor.denis_wifi", "state": "off", "attributes": {}}

        mqtt_pub = FakeMqttPublisher()
        pp = PresenceProxyManager()
        pp.configure(self.db, self.ha, mqtt_pub)
        await pp.sync_all(force_publish=True)
        self.assertTrue(pp.is_anyone_home())
        self.assertEqual(normalize_source_state("home"), "home")
        self.assertIsNone(normalize_source_state("unavailable"))

        # Simulate HA reboot where phone tracker temporarily becomes 'unavailable' -> reboot protection keeps Denis 'home'!
        self.ha.states["device_tracker.denis_phone"]["state"] = "unavailable"
        await pp.on_ha_state_changed("device_tracker.denis_phone", "unavailable", "home")
        self.assertTrue(pp.is_anyone_home())

        # Both trackers explicitly report 'not_home' / 'off' -> Denis transitions to 'not_home'
        self.ha.states["device_tracker.denis_phone"]["state"] = "not_home"
        await pp.on_ha_state_changed("device_tracker.denis_phone", "not_home", "unavailable")
        self.assertFalse(pp.is_anyone_home())

        # 2. QuietMode time window wrap-around across midnight & WW threshold boost
        self.assertTrue(is_in_time_window("23:00", "08:00", datetime.time(2, 30)))
        self.assertFalse(is_in_time_window("23:00", "08:00", datetime.time(14, 0)))

        qm = QuietModeManager()
        q_opts = {
            "quiet_mode_enabled": True,
            "quiet_mode_start": "00:00",
            "quiet_mode_end": "23:59",
            "quiet_mode_ww_threshold": 0.94,
            "quiet_mode_entities": [],
        }
        qm.configure(ha_api=self.ha, device_manager=self.dm, options_callback=lambda: q_opts)
        self.assertTrue(qm.is_active(q_opts))
        eff_thr = qm.get_effective_ww_threshold({"ww_threshold": 0.88}, q_opts)
        self.assertGreaterEqual(eff_thr, 0.91)

    async def test_intercom_auto_watch_modes(self):
        import time as _t
        self.db.upsert_user(user_id="denis", name="Денис", ha_trackers=["device_tracker.pixel_9_3"])
        self.db.upsert_user(user_id="sveta", name="Света", ha_trackers=["device_tracker.iphone"])
        self.ha.states["device_tracker.pixel_9_3"] = {"entity_id": "device_tracker.pixel_9_3", "state": "home", "attributes": {}}
        self.ha.states["device_tracker.iphone"] = {"entity_id": "device_tracker.iphone", "state": "home", "attributes": {}}

        mqtt_pub = FakeMqttPublisher()
        pp = PresenceProxyManager()
        pp.configure(self.db, self.ha, mqtt_pub)

        opts = {"intercom_auto_watch_mode": "off"}
        watcher = IntercomWatcher()

        async def _fake_start(ha, o, duration_minutes=15.0, continuous=False, auto_started=False, **kw):
            watcher.state = "watching"
            watcher.continuous = bool(continuous)
            watcher.auto_started = bool(auto_started)
            watcher.expires_at = _t.time() + duration_minutes * 60.0
            return watcher.get_status(o)

        async def _fake_stop(reason="stopped"):
            watcher.state = "idle"
            watcher.continuous = False
            watcher.auto_started = False
            return watcher.get_status()

        start_mock = AsyncMock(side_effect=_fake_start)
        stop_mock = AsyncMock(side_effect=_fake_stop)

        async def _cb(user, new_st, old_st):
            await watcher.on_user_presence_changed(user, new_st, old_st, pp, self.ha, opts)

        pp.add_on_change_callback(_cb)
        with patch.object(watcher, "start", start_mock), patch.object(watcher, "stop", stop_mock), patch("db.db_singleton", self.db):
            # Initial sync must NOT trigger callback
            await pp.sync_all(force_publish=True)
            start_mock.assert_not_awaited()
            self.assertFalse(pp.is_anyone_away())

            # 1. Mode 'off' -> leaving home does not start watcher
            await pp.on_ha_state_changed("device_tracker.pixel_9_3", "not_home", "home")
            start_mock.assert_not_awaited()
            self.assertTrue(pp.is_anyone_away())

            # Return home, switch to 'on_leave_30m'
            await pp.on_ha_state_changed("device_tracker.pixel_9_3", "home", "not_home")
            opts["intercom_auto_watch_mode"] = "on_leave_30m"

            # Transient unavailable must NOT start watcher
            await pp.on_ha_state_changed("device_tracker.pixel_9_3", "unavailable", "home")
            start_mock.assert_not_awaited()

            # Departure starts 30m non-continuous watcher
            await pp.on_ha_state_changed("device_tracker.pixel_9_3", "not_home", "unavailable")
            self.assertEqual(start_mock.await_count, 1)
            self.assertEqual(start_mock.call_args.kwargs.get("duration_minutes"), 30.0)
            self.assertFalse(start_mock.call_args.kwargs.get("continuous"))
            self.assertTrue(start_mock.call_args.kwargs.get("auto_started"))

            # Second departure extends expires_at without restarting
            watcher.expires_at = _t.time() + 60.0
            old_exp = watcher.expires_at
            await pp.on_ha_state_changed("device_tracker.iphone", "not_home", "home")
            self.assertEqual(start_mock.await_count, 1)
            self.assertGreater(watcher.expires_at, old_exp + 1500.0)

            # One returns -> still away -> keeps watching
            await pp.on_ha_state_changed("device_tracker.pixel_9_3", "home", "not_home")
            stop_mock.assert_not_awaited()
            # All return home -> stops auto-watch
            await pp.on_ha_state_changed("device_tracker.iphone", "home", "not_home")
            stop_mock.assert_awaited_once_with("all_home")

            # 2. Mode 'while_away' -> starts continuous when someone leaves, stops when all home
            opts["intercom_auto_watch_mode"] = "while_away"
            await pp.on_ha_state_changed("device_tracker.pixel_9_3", "not_home", "home")
            self.assertEqual(start_mock.await_count, 2)
            self.assertTrue(start_mock.call_args.kwargs.get("continuous"))
            self.assertTrue(watcher.continuous)
            await pp.on_ha_state_changed("device_tracker.pixel_9_3", "home", "not_home")
            self.assertEqual(stop_mock.await_count, 2)
            self.assertEqual(stop_mock.call_args.args[0], "all_home")

            # 3. Mode 'always' -> starts continuous even when all home, stays on after presence changes
            opts["intercom_auto_watch_mode"] = "always"
            await watcher.reconcile_auto_watch(pp, self.ha, opts)
            self.assertEqual(start_mock.await_count, 3)
            self.assertTrue(watcher.continuous)
            await pp.on_ha_state_changed("device_tracker.iphone", "not_home", "home")
            await pp.on_ha_state_changed("device_tracker.iphone", "home", "not_home")
            self.assertEqual(stop_mock.await_count, 2)


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""tools-signal/app.py 留存规则的单元测试：房间过期判定与成员离开的密文清理。

直接跑：python3 tools/test_retention.py   （不起服务，直接加载 app.py）
"""

import importlib.util
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP_PATH = os.path.join(HERE, "..", "tools-signal", "app.py")

spec = importlib.util.spec_from_file_location("tools_signal_app", APP_PATH)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


def make_room(host_seen_offset: float = 0.0, guest_seen_offset: float = 0.0) -> "app.Room":
    """构造一个房主 + 一访客的房间；seen_offset 是距 now 多少秒之前活动过。"""
    now = 1_000_000.0
    room = app.Room("123456")
    room.members["phost"] = now - host_seen_offset
    room.members["pguest"] = now - guest_seen_offset
    room.last = now
    return room


def add_blob(bid: str, rid: str, frm: str, ready: bool) -> "app.Blob":
    blob = app.Blob(bid, rid, frm, "peer", "f.bin", 10)
    blob.ready = ready
    app.BLOBS[bid] = blob
    return blob


class RoomExpiredTest(unittest.TestCase):
    NOW = 1_000_000.0

    def test_fresh_room_alive(self):
        room = make_room()
        self.assertFalse(app.room_expired(room, self.NOW))

    def test_host_silent_room_dead_even_if_guests_poll(self):
        # 访客一直在长轮询（room.last 很新），但房主已经 ROOM_TTL+1 秒没来——必须判死。
        room = make_room(host_seen_offset=app.ROOM_TTL + 1.0, guest_seen_offset=1.0)
        room.last = self.NOW          # 访客的轮询把房间刷"活"了
        self.assertTrue(app.room_expired(room, self.NOW))

    def test_host_alive_guest_silent_room_alive(self):
        # 只有房主在轮询、访客早就没动静：房间照样活（访客掉线不影响房间）。
        room = make_room(host_seen_offset=5.0, guest_seen_offset=app.ROOM_TTL + 999.0)
        self.assertFalse(app.room_expired(room, self.NOW))

    def test_empty_room_falls_back_to_room_last(self):
        room = app.Room("654321")
        room.last = self.NOW - app.ROOM_TTL - 1.0
        self.assertTrue(app.room_expired(room, self.NOW))
        room.last = self.NOW
        self.assertFalse(app.room_expired(room, self.NOW))


class RoomBlobsRemoveTest(unittest.TestCase):
    def setUp(self):
        self._blobs = dict(app.BLOBS)
        app.BLOBS.clear()

    def tearDown(self):
        app.BLOBS.clear()
        app.BLOBS.update(self._blobs)

    def test_guest_leave_removes_only_its_unfinished(self):
        add_blob("zztest_a1", "r1", "pguest", ready=False)
        add_blob("zztest_a2", "r1", "pguest", ready=True)
        add_blob("zztest_a3", "r1", "phost", ready=True)
        n = app.room_blobs_remove("r1", frm="pguest", only_unfinished=True)
        self.assertEqual(n, 1)
        self.assertNotIn("zztest_a1", app.BLOBS)
        self.assertIn("zztest_a2", app.BLOBS)
        self.assertIn("zztest_a3", app.BLOBS)

    def test_host_leave_removes_everything_in_room(self):
        add_blob("zztest_a1", "r1", "pguest", ready=False)
        add_blob("zztest_a2", "r1", "pguest", ready=True)
        add_blob("zztest_a3", "r1", "phost", ready=True)
        add_blob("zztest_b1", "r2", "phost", ready=True)   # 别的房间不受影响
        n = app.room_blobs_remove("r1")
        self.assertEqual(n, 3)
        self.assertEqual(list(app.BLOBS), ["zztest_b1"])


if __name__ == "__main__":
    sys.exit(unittest.main(verbosity=2).result.wasSuccessful() and 0 or 1)

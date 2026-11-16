#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实时移动检测（0.9.144）的守卫测试。

这是批次 25 落实架构 review 的核心新链路：FrameTap 发布帧消息 →
MotionWorker 消费、差分、合并窗口 → 台账（mv: 源）+ 实时快照。
钉死的行为：

  H1  FrameHub 发布/订阅：多订阅者各拿一份、满丢最旧、统计准确
  H2  发布绝不阻塞、共享同一帧对象（引用）
  T1  FrameTap 落盘成功才发布；没总线时行为与旧版一致
  D1  diff_cmd 滤镜链逐级对应离线链（scale/gray/drawbox/blend/lut/signalstats）
  TH1 滚动门槛含零值（不含零会把门槛抬到活动强度之上的老教训）
  W1  开窗即存快照，快照是"当时那一帧"（触发帧，不是收口帧）
  W2  收口写台账：mv: 源名、events_of 出纯移动事件（mv=1）、AI 段边界可吸收
  W3  merge_gap 内的短暂安静不收口（与 pick_windows 同口径）
  W4  短于 min_clip 的碎片不写
  W5  未闭合窗口按 FLUSH_SEC 幂等落账（时间线看得到"正在发生"）
  W6  跨天窗口切成每天一段，坐标各自归日
  W7  参数没了（缩时 off）不判定、丢差分基准
  L1  ledger.merge 并发写不丢源（_MERGE_LOCK）

差分 subprocess 不在此测（真机/CI 有 ffmpeg 才有意义，行为由 diff_cmd +
pixdiff.parse 的契约钉住）；pixdiff 的滤镜链另有 test_pixdiff.py 守卫。

跑：python test/test_motion_live.py
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app", "server"))

import condense      # noqa: E402
import frames        # noqa: E402
import ledger        # noqa: E402
import motion_worker as mw  # noqa: E402
import pixdiff       # noqa: E402

JPEG = b"\xff\xd8\xff\xd9"          # 一字节不少、一字节不多的"JPEG"


def _read(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


class FakeShots(object):
    """ShotStore 替身：只记录 offer 入参，绝不做真事。"""

    def __init__(self):
        self.offers = []
        self.ret = True

    def offer(self, cam, data, at=None, gap=True, dets=None):
        self.offers.append((cam, bytes(data), at, gap))
        return self.ret


def _params(**over):
    """一路的判定参数。窗口参数与 condense 默认一致，测试里显式写死。"""
    a = {"pixel_delta": 16, "blur": 0, "noise_mult": 2.0, "floor": 5e-4,
         "scene": "color", "pre_buf": 3.0, "post_buf": 3.0,
         "merge_gap": 5.0, "min_clip": 3.0}
    a.update(over.pop("a", {}))
    d = {"a": a, "rects": over.pop("rects", []), "dname": over.pop("dname", "cam")}
    d.update(over)
    return d


def _day_epoch(date, hh, mm=0, ss=0):
    return time.mktime(time.strptime("%s %02d:%02d:%02d" % (date, hh, mm, ss),
                                     "%Y-%m-%d %H:%M:%S"))


# ---------------------------------------------------------------- 帧总线

class TestFrameHub(unittest.TestCase):
    def test_pubsub_and_stats(self):
        """H1：两个订阅者各拿一份；recv/dropped/queued 统计准确。"""
        hub = frames.FrameHub(maxlen=4)
        a = hub.subscribe("a")
        b = hub.subscribe("b")
        for i in range(3):
            hub.publish(("c1", i, 1000.0 + i, JPEG))
        self.assertEqual(hub.published, 3)
        self.assertEqual(len(a["q"]), 3)
        self.assertEqual(len(b["q"]), 3)
        f = a["q"].popleft()
        self.assertEqual(f, ("c1", 0, 1000.0, JPEG))
        hub.recv(a, f)
        st = hub.stats()
        self.assertEqual(st["published"], 3)
        self.assertEqual(st["subs"]["a"], {"queued": 2, "dropped": 0, "recv": 1})
        self.assertEqual(st["subs"]["b"], {"queued": 3, "dropped": 0, "recv": 0})

    def test_drop_oldest(self):
        """H1：队列满丢最旧——帧差宁可少看帧，不能让队列吃穿内存。"""
        hub = frames.FrameHub(maxlen=2)
        s = hub.subscribe("a")
        for i in range(5):
            hub.publish(("c1", i, 0.0, JPEG))
        self.assertEqual(len(s["q"]), 2)
        self.assertEqual(s["q"][0][1], 3)       # 0/1/2 号帧被丢，最旧先走
        self.assertEqual(s["dropped"], 3)
        self.assertEqual(hub.stats()["published"], 5)

    def test_unsubscribe(self):
        hub = frames.FrameHub()
        hub.subscribe("a")
        hub.unsubscribe("a")
        hub.publish(("c1", 1, 0.0, JPEG))       # 不该因为没了订阅者而炸
        self.assertEqual(hub.stats()["subs"], {})

    def test_shared_object(self):
        """H2：广播的是同一帧的引用，不是每订阅者一份拷贝。"""
        hub = frames.FrameHub()
        a = hub.subscribe("a")
        b = hub.subscribe("b")
        data = b"\xff\xd8payload\xff\xd9"
        hub.publish(("c1", 1, 0.0, data))
        self.assertIs(a["q"][0][3], data)
        self.assertIs(b["q"][0][3], data)


# ---------------------------------------------------------------- 取帧层

class TestTapPublish(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mv-tap-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _tap(self, hub=None):
        return frames.FrameTap("ff", "c1", lambda: "tcp://x",
                               os.path.join(self.tmp, "snap", "c1.jpg"),
                               interval=5, hub=hub)

    def test_publish_after_write(self):
        """T1：落盘成功才发布，seq 与文件口径一致。"""
        hub = frames.FrameHub()
        tap = self._tap(hub)
        sub = hub.subscribe("motion")
        tap._on_frame(JPEG)
        self.assertEqual(tap.seq, 1)
        self.assertEqual(len(sub["q"]), 1)
        cid, seq, ts, data = sub["q"][0]
        self.assertEqual((cid, seq), ("c1", 1))
        self.assertEqual(data, JPEG)
        self.assertTrue(os.path.isfile(tap.out_path))

    def test_no_publish_on_write_fail(self):
        """写盘失败不发布：seq 没涨，帧消息也不该冒出来。"""
        hub = frames.FrameHub()
        tap = self._tap(hub)
        sub = hub.subscribe("motion")
        tap._write = lambda data: False         # 模拟磁盘满
        tap._on_frame(JPEG)
        self.assertEqual(len(sub["q"]), 0)

    def test_no_hub_same_as_old(self):
        """没总线时行为与 0.9.143 一致：文件照写，别的不多不少。"""
        tap = self._tap(None)
        tap._on_frame(JPEG)
        self.assertEqual(tap.seq, 1)
        self.assertTrue(os.path.isfile(tap.out_path))


# ---------------------------------------------------------------- 差分与门槛

class TestDiffCmd(unittest.TestCase):
    def test_chain_shape(self):
        """D1：逐级对应离线链。涂忽略区在 blend 之前（两帧都黑，差值恒 0）。"""
        c = mw.diff_cmd("ff", "p.jpg", "c.jpg",
                        {"pixel_delta": 24, "blur": 2},
                        [(20, 40, 60, 20)])
        s = " ".join(c)
        self.assertIn("-i p.jpg", s)
        self.assertIn("-i c.jpg", s)
        self.assertIn("scale=320:180", s)
        self.assertIn("format=gray", s)
        self.assertIn("drawbox=x=20:y=40:w=60:h=20:color=black:t=fill", s)
        self.assertIn("boxblur=2:1", s)
        self.assertIn("blend=all_mode=difference", s)
        self.assertIn("if(gt(val,24),255,0)", s)
        self.assertIn("signalstats", s)
        self.assertIn("metadata=print:key=lavfi.signalstats.YAVG", s)
        # 解析输出与离线共用一个实现
        pts = pixdiff.parse("frame:0 pts_time:0.0\n"
                            "lavfi.signalstats.YAVG=25.5\n")
        self.assertAlmostEqual(pts[0][1], 25.5 / 255.0, places=6)

    def test_param_clamp(self):
        c = " ".join(mw.diff_cmd("ff", "p", "c", {"pixel_delta": 999, "blur": 9}))
        self.assertIn("if(gt(val,80),255,0)", c)     # pixel_delta 夹到 1..80
        self.assertIn("boxblur=3:1", c)


class TestThreshold(unittest.TestCase):
    def test_zeros_must_count(self):
        """TH1：零值参与分位。全 0 的窗口门槛 = 地板，而不是"没有门槛"。"""
        vals = [0.0] * 20
        th = mw.threshold_of(vals, {"noise_mult": 2.0, "floor": 5e-4})
        self.assertEqual(th, max(condense.PIXEL_FLOOR, 5e-4))

    def test_motion_heavy_window(self):
        vals = [0.0] * 3 + [0.05] * 17           # 活动占多数
        th = mw.threshold_of(vals, {"noise_mult": 2.0})
        self.assertEqual(th, 0.05 * 2.0)          # 20 分位仍在活动里，倍率抬高

    def test_mono_extra_tolerance(self):
        v = [0.01] * 10
        th_c = mw.threshold_of(v, {"noise_mult": 2.0, "scene": "color"})
        th_m = mw.threshold_of(v, {"noise_mult": 2.0, "scene": "mono"})
        self.assertAlmostEqual(th_m, th_c * 1.25)


# ---------------------------------------------------------------- 状态机

class TestWorker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mv-worker-")
        self.now = [_day_epoch("2026-11-17", 10, 0, 0)]
        self.shots = FakeShots()
        self.hub = frames.FrameHub()
        self.w = mw.MotionWorker(
            "ff", self.hub, lambda: self.tmp, lambda cid: _params(),
            shots=self.shots, tmp_dir=self.tmp,
            log=lambda m: None, now_fn=lambda: self.now[0])
        self.script = []                          # _diff 的脚本化返回
        self.w._diff = lambda a, rects, prev, cur: (
            self.script.pop(0) if self.script else 0.0)

    def tearDown(self):
        self.w._stop.set()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _feed(self, ts=None):
        ts = self.now[0] if ts is None else ts
        self.w._handle(("cam", 1, ts, JPEG))
    # 脚本账目：每路的**第一帧只做基准**，不调用差分、不消耗脚本项。
    # N 次喂帧 = 1 次基准 + N-1 次差分，脚本长度按 N-1 给。

    def _ledger(self, date="2026-11-17", dname="cam"):
        return ledger.load(self.tmp, dname, date)

    def test_window_open_snapshot_then_close(self):
        """W1+W2：安静→动（开窗+快照是触发帧）→继续动→安静打穿 gap（收口落账）。"""
        t0 = self.now[0]
        self.script += [0.0, 0.0, 0.05, 0.05, 0.05, 0.0]
        for i in range(3):                        # 安静期：门槛站稳在地板
            self._feed(t0 + i * 5)
        # 第 4 帧：动了。快照必须拿到"当时那一帧"（本次 JPEG + 本次时刻）
        self._feed(t0 + 15)
        self.assertEqual(len(self.shots.offers), 1)
        cam, data, at, gap = self.shots.offers[0]
        self.assertEqual((cam, gap), ("cam", False))   # 补图池口径
        self.assertEqual(data, JPEG)
        self.assertAlmostEqual(at, t0 + 15, places=3)
        self.script += [0.05, 0.05, 0.0]          # 动两拍，然后安静打穿 gap
        self._feed(t0 + 20)
        self._feed(t0 + 25)
        self.assertIsNone(self._ledger())
        self._feed(t0 + 31)                       # 31-25=6 > merge_gap 5 → 收口
        d = self._ledger()
        self.assertIsNotNone(d)
        srcs = [k for k in d["sources"] if k.startswith("mv:")]
        self.assertEqual(len(srcs), 1)
        # 窗口 = 10:00:15-3(pre_buf) 到 10:00:25+3(post_buf)，起点 12 秒
        # → 源名 mv:10-00-12（t0 是 10:00:00，不是 10:10:00）
        self.assertEqual(srcs, ["mv:10-00-12"])
        w0 = d["sources"][srcs[0]]
        self.assertAlmostEqual(w0["start"], 10 * 3600 + 12, places=2)
        # events_of：纯移动事件（mv=1），密度 1.0
        ev = ledger.events_of(d)
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["mv"], 1)
        self.assertEqual(ev[0]["d"], 1.0)

    def test_merge_gap_holds_window(self):
        """W3：gap 内的短暂安静不算断——人走到一半站住 3 秒仍是同一事件。"""
        t0 = self.now[0]
        self.script += [0.0, 0.0, 0.05, 0.0]      # 静 - 静 - 动(开窗) - 收口
        for i in range(4):
            self._feed(t0 + i * 4)
        self.assertIsNotNone(self.w._cams["cam"].win)   # 窗口还开着
        self.assertIsNone(self._ledger())               # 没提前收口
        self.script.append(0.0)
        self._feed(t0 + 22)                       # 22-12=10 > gap → 这才收口
        self.assertIsNotNone(self._ledger())

    def test_min_clip_drops_blip(self):
        """W4：短于 min_clip 的碎片不写台账（一闪而过的树叶不算事件）。"""
        self.w.param_fn = lambda cid: _params(a={"pre_buf": 0, "post_buf": 0,
                                                 "min_clip": 10.0})
        t0 = self.now[0]
        self.script += [0.05, 0.0]                # 动一拍 - 安静收口
        self._feed(t0)
        self._feed(t0 + 1)                        # 开窗：s=1
        self._feed(t0 + 8)                        # 8-1=7 > gap → 收口
        self.assertIsNone(self._ledger())         # 窗长 1 < min_clip 10 → 不写
        self.assertIsNone(self.w._cams["cam"].win)

    def test_flush_open_window(self):
        """W5：长活动每 30 秒幂等落账，收口时同一源名整份替换（不重复）。"""
        t0 = self.now[0]
        self.script += [0.0, 0.0, 0.0]            # 基准 + 两拍安静
        for i in range(3):
            self._feed(t0 + i * 5)
        self.script += [0.05] * 4                 # 四拍持续活动（各 20 秒）
        for i in range(4):
            self._feed(t0 + 15 + i * 20)          # 活动持续到 t0+75
        self.w._tick(t0 + 80)                     # 心跳触发 flush
        d = self._ledger()
        self.assertIsNotNone(d)
        srcs = [k for k in d["sources"] if k.startswith("mv:")]
        self.assertEqual(len(srcs), 1)
        self.script.append(0.0)
        self._feed(t0 + 100)                      # 100-75=25 > gap → 收口
        d2 = self._ledger()
        srcs2 = [k for k in d2["sources"] if k.startswith("mv:")]
        self.assertEqual(len(srcs2), 1)           # 还是同一个源，没有第二条
        ev = ledger.events_of(d2)
        self.assertEqual(len(ev), 1)

    def test_midnight_split(self):
        """W6：跨天窗口切两段，各自落到自己那一天的台账。"""
        st = mw._Cam()
        st.params = _params()
        s = _day_epoch("2026-11-17", 23, 59, 58)
        e = s + 4.0                               # 跨过 0 点 2 秒
        self.w._write_span("cam", st, s, e)
        d1 = self._ledger("2026-11-17")
        d2 = self._ledger("2026-11-18")
        self.assertIsNotNone(d1)
        self.assertIsNotNone(d2)
        w1 = list(d1["sources"].values())[0]["windows"][0]
        w2 = list(d2["sources"].values())[0]["windows"][0]
        self.assertAlmostEqual(w1[1] - w1[0], 2.0, places=2)   # 23:59:58 → 0 点
        self.assertAlmostEqual(w2[1] - w2[0], 2.0, places=2)   # 0 点 → 00:00:02
        self.assertEqual(list(d2["sources"])[0], "mv:00-00-00")

    def test_params_off_resets_baseline(self):
        """W7：缩时 off 的路不判定；重新打开后第一帧先做基准再差分。"""
        t0 = self.now[0]
        self.w.param_fn = lambda cid: None
        self._feed(t0)
        self._feed(t0 + 5)
        self.assertEqual(self.w._cams["cam"].samples, 0)  # 一帧都没判定
        self.assertEqual(len(self.shots.offers), 0)
        self.w.param_fn = lambda cid: _params()
        self._feed(t0 + 10)                       # 基准帧，不产生样本
        self.assertEqual(self.w._cams["cam"].samples, 0)
        self.script.append(0.05)
        self._feed(t0 + 15)                       # 这才真的差了一对
        self.assertEqual(self.w._cams["cam"].samples, 1)

    def test_events_with_ai_edge_absorption(self):
        """W2 补充：mv: 源与 ai: 源同一份台账——AI 段边界吸收运动簇照旧成立。"""
        t0 = self.now[0]
        self.script += [0.05, 0.0]                # 动(开窗) - 安静收口
        self._feed(t0)
        self._feed(t0 + 5)
        self._feed(t0 + 12)
        d = self._ledger()
        # 手工补一条 AI 源：10:00:20 起 30 秒在场（person×1）——
        # 与运动簇（约 10:00:02-10:00:08）相距 12 秒 < MOTION_EDGE_SEC(60)，
        # AI 段应把运动簇吸收进来、把起点前推到运动开始
        d["sources"]["ai:10-00-00.mp4"] = {
            "start": 10 * 3600 + 20.0,
            "windows": [[10 * 3600 + 20.0, 10 * 3600 + 50.0, {"person": 1}]],
            "d": 1.0}
        with open(ledger.ledger_path(self.tmp, "cam", "2026-11-17"),
                  "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        ev = ledger.events_of(self._ledger())
        self.assertEqual(len(ev), 1)              # 运动簇被 AI 段收编
        self.assertEqual(ev[0]["mv"], 1)          # 边界来自运动
        self.assertEqual(ev[0]["cls"], {"person": 1})


class TestLedgerLock(unittest.TestCase):
    def test_concurrent_merge_no_lost_source(self):
        """L1：三个写方并发 merge，谁都不能把别人刚写的源冲掉。"""
        tmp = tempfile.mkdtemp(prefix="mv-lock-")
        try:
            def wr(name, n):
                for i in range(n):
                    ledger.merge(tmp, "cam", "2026-11-17", name,
                                 0.0, [[0.0, 10.0 + i]], density=1.0)
            ts = [threading.Thread(target=wr, args=(n, 40))
                  for n in ("s1", "s2", "s3")]
            [t.start() for t in ts]
            [t.join() for t in ts]
            d = ledger.load(tmp, "cam", "2026-11-17")
            self.assertEqual(set(d["sources"]),
                             {"s1", "s2", "s3"})   # 修复前这里大概率缺源
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)

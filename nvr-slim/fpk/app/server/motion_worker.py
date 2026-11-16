#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实时移动检测：消费取帧层的帧消息，相邻帧差分出运动窗口，直接写台账。

## 为什么要有这一层（批次 25 / 0.9.144，落实架构 review）

此前的移动检测是**离线**的：录像分片封口 → link 调 condense.analyze() →
pixdiff 用 FFmpeg 解码录像 → 差分 → 窗口写台账。它服务缩时判定没问题，但
作为「事件来源」天生慢半拍——纯移动事件的快照只能靠 motion_shot 事后回
录像里补图，用户不打开事件页补图就一直不会发生（review 的 P2 发现）。

review 的最终建议是：**把实时移动检测接入现有 FrameTap 的帧分发，让移动
检测、AI 和预览真正共享同一帧源**——不新增 RTSP 连接、不读取录像文件、
不动 recorder。这就是本模块：

    FrameTap（落盘成功即发布帧消息）
       ├── 预览（HTTP 读 snapshots/<id>.jpg，不变）
       ├── AI DetectWorker（读同一张 jpg，不变）
       └── MotionWorker（本模块：差分 → 忽略区 → 窗口合并 → 台账/快照）

## 与离线判读的分工（review P1 红线，改的时候一条都别松）

- **pixdiff.py / condense.py 一行不改职责**。它们仍然承担历史录像分析、
  缩时静默剔除。本模块不写进它们、也不让离线分析改吃实时帧。
- **共享的是纯算法口径，不是运行时状态**：像素差量纲（变化像素占比）、
  忽略区画法（320×180 drawbox 涂黑）、窗口参数（pre/post/merge_gap/min_clip）、
  门槛公式（20 分位 × 倍率 + 绝对地板），全部与 condense/pixdiff 同源同值。
  两边的窗口写进同一份台账后由 ledger.events_of 统一合并，重叠区间自然并成
  一个运动簇，不会因为"实时+离线都看见了"而双份计事件。
- **覆盖口径一致**：`condense_mode=off` 的路离线判读不跑，实时也不跑——
  每路的帧差语义要么都有、要么都没有，不给用户"缩时关了却冒出实时事件"
  的意外。参数（灵敏度/忽略区/画面类型）直接复用 link 里的 profile 与
  ignore_cells，改一处两边同时生效。

## 实现要点

- **差分用 FFmpeg blend**：fnOS 包里没有 numpy（pixdiff 文档说过的老理由），
  逐像素比较必须交给 ffmpeg。两张 JPEG → 320×180 灰度 → 涂忽略区 →
  blend=difference → lut 二值化 → signalstats.YAVG，与离线链逐级对应；
  YAVG/255 同样是"超过门槛的像素占比"。每帧一对解码（720p JPEG ×2），
  每 5 秒一次，成本可忽略。
- **差分不在取流线程**（review P2 红线）：MotionWorker 自己的线程里跑
  subprocess，取帧线程只做一次 publish（加锁 append）。
- **滚动门槛**：离线对一整段算 20 分位；实时没有"整段"，用最近
  TH_WINDOW_SEC 秒的**安静样本**（不含活动样本——持续活动会把基线抬到
  活动强度之上，门槛爬到 2×活动值就永远判不出运动了；也不含零值过滤的
  老坑：只取非零会把门槛抬得更高）。绝对地板 PIXEL_FLOOR 兜住冷启动。
- **窗口状态机**模仿 pick_windows 的增量形态：样本超门槛即开窗（起点前推
  pre_buf），低于门槛且安静超过 merge_gap 才收口（终点加 post_buf），短于
  min_clip 的碎片不写。长窗每 FLUSH_SEC 秒把当前形态幂等写一次台账，
  时间线上看得到"正在发生"，收口时用同一个源名整份替换收尾。
- **台账源名 `mv:HH-MM-SS`**：独立命名空间，不与离线分片名 / `ai:` 桶混淆。
  events_of 把非 `ai:` 源归入运动簇档（MOTION_GAP_SEC 合并、给 AI 段定边界），
  读端零改动；缩时触发闸把无 cls 的源按 trigger.motion 裁决，语义正确。
- **快照实时入库**（review P1）：开窗那一刻的触发帧直接 `ShotStore.offer(...,
  gap=False)` 进补图池——运动事件不再等用户打开事件页；motion_shot 的
  事后补图原样保留，做历史事件与缓存过期后的兜底。
- **只加不改、绝不阻塞、绝不抛**（motion_shot 同血脉的三条约束）：台账写
  失败只计数；快照 offer 失败不影响窗口；本模块任何异常都不许冒出线程。

生命周期由 nvr_slim 接管：取帧层在跑（统一取流启用）才启动；取帧层没起
（降级直连抓帧）就保持 None，行为与 0.9.143 完全一致。
"""
import os
import subprocess
import threading
import time
from collections import deque

import condense
import ledger
import pixdiff

W, H = pixdiff.W, pixdiff.H          # 320×180 判定画面，与离线同一套坐标

# 滚动门槛的样本窗口。10 分钟 ≈ 一路 120 个样本（5 秒一帧），分位数够稳；
# 再长则"夜里安静的院子"会把门槛压得太低，白天的树影抖动全成事件。
TH_WINDOW_SEC = 600.0
# 未闭合窗口的幂等落账周期：时间线上"正在发生"的可见延迟上界。
FLUSH_SEC = 30.0
# 单次差分 subprocess 的耐心。两张 JPEG 的 blend 是毫秒级；10 秒足够宽容，
# 超时按"这一对没法比"处理，断流恢复后自动续上。
DIFF_TIMEOUT = 10
# 状态缓存刷新周期：参数（灵敏度/忽略区/画面类型）改了最多这么久生效。
PARAM_TTL = 60.0


def _pct(values, p):
    """与 condense._pct 同式的小分位数（含零值，见 pixel_threshold 的教训）。"""
    if not values:
        return 0.0
    s = sorted(values)
    i = int(round((len(s) - 1) * p))
    return s[max(0, min(len(s) - 1, i))]


def threshold_of(curve_vals, a):
    """滚动门槛：与 condense.pixel_threshold 同式，量纲是变化像素占比。

    curve_vals 必须含零值——只取非零会犯"门槛比活动还高"的致命错
    （离线文档原话）。scene=mono 是红外机位，容噪再放宽一档。
    """
    base = _pct(curve_vals, 0.20)
    mult = max(1.2, float(a.get("noise_mult", 2.0)))
    if str(a.get("scene") or "") == "mono":
        mult *= 1.25
    floor = max(condense.PIXEL_FLOOR, float(a.get("floor") or condense.PIXEL_FLOOR))
    return max(base * mult, floor)


def diff_cmd(ffmpeg, prev_path, cur_path, a, rects=None):
    """一对 JPEG 的差分命令。滤镜逐级对应离线链（见 build_chain 的关键点）：

    scale → format=gray → drawbox（两帧都涂黑，差值恒 0，真忽略）→ boxblur
    （压噪声）→ blend=difference（这里是两图差分，离线是 tblend）→ lut
    （像素级门槛）→ signalstats → metadata=print。输出格式与 pixdiff.parse
    完全一致，直接复用它的解析。
    """
    pd = int(a.get("pixel_delta", 16))
    pd = max(1, min(80, pd))
    blur = int(a.get("blur", 0))
    blur = max(0, min(3, blur))
    pre = "scale=%d:%d,format=gray" % (W, H)
    for x, y, w, h in rects or []:
        pre += ",drawbox=x=%d:y=%d:w=%d:h=%d:color=black:t=fill" % (x, y, w, h)
    if blur > 0:
        pre += ",boxblur=%d:1" % blur
    fc = ("[0:v]%s[a];[1:v]%s[b];"
          "[a][b]blend=all_mode=difference,"
          "lut=y='if(gt(val,%d),255,0)',"
          "signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-"
          % (pre, pre, pd))
    return [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-an", "-sn", "-dn", "-i", prev_path, "-i", cur_path,
            "-filter_complex", fc, "-frames:v", "1", "-f", "null", "-"]


class _Cam:
    """一路的实时差分状态。只被 MotionWorker 线程碰，不加锁。"""

    def __init__(self):
        self.last_jpeg = None       # 上一帧（差分的减数）
        self.curve = deque()        # (ts, ratio) 滚动样本，门槛用
        self.th = 0.0               # 最近一次门槛（诊断可见）
        # 未闭合窗口：s=开窗 epoch，last_on=最后一次超门槛样本，trigger=
        # 开窗那一刻的 (jpeg, ts)——快照要的是"当时那一帧"，不是收口时的。
        self.win = None
        self.samples = 0
        self.errors = 0
        self.written = 0            # 本进程给这一路写过的窗口数
        self.shot_offered = 0
        self.last_diff_ms = 0.0
        self.last_ts = 0.0
        self.params = None          # (a, rects, dname)，按 PARAM_TTL 刷新
        self.params_at = 0.0
        self.last_flush = 0.0


class MotionWorker:
    """单线程消费者：一号线程从 hub 取帧、差分、记窗、落账、存快照。"""

    def __init__(self, ffmpeg, hub, record_root_fn, param_fn,
                 shots=None, tmp_dir=None, log=None, now_fn=time.time):
        self.ffmpeg = ffmpeg
        self.hub = hub
        self.sub = hub.subscribe("motion") if hub is not None else None
        self.record_root_fn = record_root_fn
        self.param_fn = param_fn
        self.shots = shots
        self.tmp_dir = tmp_dir or "."
        self.log = log or (lambda m: None)
        self.now_fn = now_fn                    # 测试注入时钟用
        self._cams = {}
        self._stop = threading.Event()
        self._th = None
        self.published = 0                      # 收到帧数（= hub 发给本订阅者的）

    # ------------------------------------------------------------ 生命周期
    def start(self):
        if self._th is not None and self._th.is_alive():
            return
        self._stop.clear()
        self._th = threading.Thread(target=self._loop, daemon=True,
                                    name="motion-live")
        self._th.start()

    def stop(self):
        """停机：先退出取帧循环，再把所有未闭合窗口收口落账（不许丢尾巴）。"""
        self._stop.set()
        if self._th is not None:
            try:
                self._th.join(5)
            except RuntimeError:
                pass
        for cid, st in list(self._cams.items()):
            if st.win is not None:
                try:
                    self._close(cid, st)
                except Exception as e:
                    self.log("实时移动收口异常（%s）：%r" % (cid, e))
                st.win = None

    def alive(self):
        return bool(self._th and self._th.is_alive())

    # ------------------------------------------------------------ 主循环
    def _loop(self):
        sub = self.sub
        while not self._stop.is_set():
            try:
                frame = sub["q"].popleft()
            except IndexError:
                self._tick(self.now_fn())
                try:
                    self._stop.wait(0.5)
                except Exception:
                    pass
                continue
            self.published += 1
            try:
                self.hub.recv(sub, frame)       # 「已消费」计数（诊断页用）
            except Exception:
                pass
            try:
                self._handle(frame)
            except Exception as e:
                # 帧处理异常只记数：实时移动是附属链路，一条坏帧不许掀桌
                self.log("实时移动处理异常：%r" % e)

    def _tick(self, now):
        """没帧可取时的心跳：未闭合窗口的幂等落账 + 失联路的收口清理。"""
        for cid, st in list(self._cams.items()):
            if st.win is not None:
                if now - max(st.last_flush, st.win["s"]) >= FLUSH_SEC:
                    try:
                        self._flush(cid, st)
                        st.last_flush = now
                    except Exception as e:
                        self.log("实时移动落账异常（%s）：%r" % (cid, e))
            elif st.last_ts and now - st.last_ts > 3600:
                # 一小时没帧且参数没了（路被删 / 缩时关）：清掉死状态
                if self._params(cid, st, now) is None:
                    self._cams.pop(cid, None)

    # ------------------------------------------------------------ 参数
    def _params(self, cid, st, now):
        """取一路的判定参数，缓存 PARAM_TTL——灵敏度改了最多一分钟生效。"""
        if st.params is not None and now - st.params_at < PARAM_TTL:
            return st.params
        try:
            p = self.param_fn(cid) if self.param_fn else None
        except Exception as e:
            self.log("实时移动参数异常（%s）：%r" % (cid, e))
            p = None
        st.params = p
        st.params_at = now
        return p

    # ------------------------------------------------------------ 帧处理
    def _handle(self, frame):
        cid, seq, ts, jpeg = frame
        now = ts
        st = self._cams.get(cid)
        if st is None:
            st = self._cams[cid] = _Cam()
        p = self._params(cid, st, now)
        if p is None:                       # 缩时关/参数没就绪：不判定
            st.last_jpeg = None             # 丢了差分基准，回来重新对齐
            st.last_ts = now
            return
        st.last_ts = now
        if st.last_jpeg is None:
            st.last_jpeg, _ = (jpeg, seq)   # 第一帧只做基准，无从差分
            return
        t0 = time.time()
        ratio = self._diff(p["a"], p["rects"], st.last_jpeg, jpeg)
        st.last_diff_ms = round((time.time() - t0) * 1000.0, 1)
        # 基准无条件前移：差分失败（ffmpeg 超时等）也不能拿两帧前的旧图
        # 跟现在比——跨断流的差分只会满屏"全变了"，全是假事件。
        st.last_jpeg = jpeg
        if ratio is None:
            st.errors += 1
            return
        st.samples += 1
        # 门槛基线只吃**安静样本**。为什么不能像离线那样把整段曲线（含活动
        # 样本）丢进分位：离线判读的段里安静占多数，20 分位自然落在噪声上；
        # 实时是滚动窗口，持续活动会把基线抬到活动强度之上——门槛爬到
        # 2×活动值，明明一直有人走却永远判不出（冷启动最糟：第一帧即盲）。
        # 现在：超门槛的样本不进基线，门槛只由安静期决定；冷启动基线为空
        # 时落到绝对地板，第一对差分就能开窗。树影这类"中等噪声"会因此
        # 开出长窗——那是 noise_mult / floor / 忽略区的调参问题，与离线同源，
        # 门槛实时可见（status().cams[].th），真机对得上号。
        cut = now - TH_WINDOW_SEC
        while st.curve and st.curve[0][0] < cut:
            st.curve.popleft()
        st.th = threshold_of([v for _, v in st.curve], p["a"])
        on = ratio > st.th
        self._step(cid, st, now, on, p, jpeg)
        if not on:
            st.curve.append((now, float(ratio)))

    def _step(self, cid, st, now, on, p, jpeg):
        """窗口状态机的增量一步（pick_windows 的实时形态，口径逐项对齐）。"""
        a = p["a"]
        if on:
            if st.win is None:
                pre = max(0.0, float(a.get("pre_buf", 3.0)))
                st.win = {"s": max(0.0, now - pre), "last_on": now,
                          "trigger": (jpeg, now)}
                st.last_flush = now
                self._offer_snapshot(cid, st)
            else:
                st.win["last_on"] = now
            return
        if st.win is None:
            return
        gap = max(0.0, float(a.get("merge_gap", 5.0)))
        if now - st.win["last_on"] > gap:
            self._close(cid, st)

    def _offer_snapshot(self, cid, st):
        """开窗那一刻的帧直接进补图池（gap=False：各事件各一张，不走限流）。"""
        st_shots = self.shots
        if st_shots is None or st.win is None:
            return
        jpeg, ts = st.win["trigger"]
        try:
            if st_shots.offer(cid, jpeg, at=ts, gap=False):
                st.shot_offered += 1
        except Exception as e:
            self.log("实时快照入队异常（%s）：%r" % (cid, e))

    def _close(self, cid, st):
        """收口：终点 = 最后一次超门槛 + post_buf，短碎片不写。"""
        a = (st.params or {}).get("a") or {}
        post = max(0.0, float(a.get("post_buf", 3.0)))
        min_clip = max(0.5, float(a.get("min_clip", 3.0)))
        win, st.win = st.win, None
        s = win["s"]
        e = win["last_on"] + post
        if e - s < min_clip:
            return
        self._write_span(cid, st, s, e)

    def _flush(self, cid, st):
        """未闭合窗口的幂等落账：同一源名整份替换，时间线看到"正在发生"。"""
        a = (st.params or {}).get("a") or {}
        post = max(0.0, float(a.get("post_buf", 3.0)))
        win = st.win
        s = win["s"]
        e = win["last_on"] + post
        if e <= s:
            return
        self._write_span(cid, st, s, e)

    # ------------------------------------------------------------ 落账
    def _write_span(self, cid, st, s, e):
        """[s, e]（epoch）写进台账。跨天切成每天一段，坐标各自归日。"""
        try:
            root = self.record_root_fn()
        except Exception:
            return
        dname = ((st.params or {}).get("dname") or cid)
        while e > s:
            lt = time.localtime(s)
            date = time.strftime("%Y-%m-%d", lt)
            midnight = time.mktime(time.strptime(date + " 00:00:00",
                                                 "%Y-%m-%d %H:%M:%S"))
            day_end = midnight + ledger.DAY_SEC
            seg_e = min(e, day_end)
            start = s - midnight
            dur = seg_e - s
            if dur > 0.01:
                src = "mv:%02d-%02d-%02d" % (int(start) // 3600,
                                             (int(start) % 3600) // 60,
                                             int(start) % 60)
                if ledger.merge(root, dname, date, src, round(start, 2),
                                [[0.0, round(dur, 2)]],
                                density=1.0, engine="motion-live"):
                    st.written += 1
            s = seg_e
            if s >= e:
                break
            s = day_end                # 跨到下一天零点继续

    # ------------------------------------------------------------ 差分
    def _diff(self, a, rects, prev, cur):
        """一对 JPEG 的变化像素占比。失败返回 None（不计入曲线）。"""
        if not self.ffmpeg:
            return None
        prev_p = os.path.join(self.tmp_dir, "_mv_prev.jpg")
        cur_p = os.path.join(self.tmp_dir, "_mv_cur.jpg")
        try:
            os.makedirs(self.tmp_dir, exist_ok=True)
            with open(prev_p, "wb") as f:
                f.write(prev)
            with open(cur_p, "wb") as f:
                f.write(cur)
        except OSError as e:
            self.log("实时移动暂存失败：%s" % e)
            return None
        try:
            r = subprocess.run(diff_cmd(self.ffmpeg, prev_p, cur_p, a, rects),
                               capture_output=True, timeout=DIFF_TIMEOUT,
                               stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as ex:
            self.log("实时移动差分失败：%r" % ex)
            return None
        out = (r.stdout or b"").decode("utf-8", "replace")
        pts = pixdiff.parse(out)
        if not pts:
            return None
        return pts[-1][1]

    # ------------------------------------------------------------ 诊断
    def status(self):
        """给 /api/status：每路样本数/门槛/窗口态 + 总线队列健康（P2 诊断）。

        诊断页要能回答三个问题：帧差在跑吗（samples 在涨）、
        帧消费跟得上吗（hub.dropped 是否在涨）、
        门槛是多少（th 与真机树影/夜噪对得上吗）。
        """
        hub_stats = None
        try:
            hub_stats = self.hub.stats() if self.hub is not None else None
        except Exception:
            hub_stats = None
        cams = {}
        for cid, st in self._cams.items():
            cams[cid] = {
                "samples": st.samples, "th": round(st.th, 6),
                "open": st.win is not None,
                "written": st.written, "shots": st.shot_offered,
                "errors": st.errors,
                "last_diff_ms": st.last_diff_ms,
                "age": (round(self.now_fn() - st.last_ts, 1)
                        if st.last_ts else None),
            }
        return {"running": self.alive(), "cams": cams, "hub": hub_stats}


if __name__ == "__main__":       # pragma: no cover
    pass

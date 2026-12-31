# -*- coding: utf-8 -*-
"""
自动化测试引擎
--------------------------------------------------
一个后台线程独占控制器 (Modbus TCP / RTU), 按站台参数执行:
  扭矩校准 / 老化测试 (另保留 Cmk / 线性度的兼容分支)
电批每次锁附后同时记录: 控制器扭矩 + 扭矩测试仪峰值。
断线保护: 每个样品立即写入 runs/run_*.jsonl, 控制器或仪表中断时等待恢复,
          恢复后从当前样品继续, 不丢已记录数据。
"""
import json
import os
import queue
import statistics
import threading
import time
from datetime import datetime

from atf6000 import (ATF6000Client, MockATF6000Client, Atf6000Error,
                     Atf6000CommError, UNIT_TO_NM, UNIT_NAMES,
                     REG_ALARM_RESET, REG_CLEAR_ALARM_RECORD)
import station_store

MAX_CONNECT_ATTEMPTS = 5
MODE_TEXT = {"calib": "扭矩校准", "aging": "老化测试",
             "linearity": "线性度测试", "cmk": "Cmk测试"}
CTRL_MODE_TEXT = {0: "IO端口", 1: "RS485通讯", 2: "按压启动",
                  3: "正反启动", 4: "下压启动", 5: "IO/下压启动",
                  6: "IO/按压启动"}

# ---- 扭矩校准 v2 (不做热机: 控制器自带温度补偿; σ 只记录不拦截) ----
CALIB_REPS_PER_POINT = 10      # 每个校准点采集颗数
CALIB_RETEST_REPS = 5          # 写补偿后每个校准点强制复测颗数
CALIB_R2_MIN = 0.995           # 拟合优度门限
CALIB_KP_RANGE = (0.5, 2.0)     # 斜率硬性区间(超出视为数据异常, 拒绝写补偿)
CALIB_KP_WARN = (0.85, 1.15)    # 常见范围, 超出只提示不拦截(补偿本来就允许修正 20%~30% 偏差)
CALIB_KB_MAX_PCT_FS = 2.0      # 截距上限(占满量程百分比)


class StopRun(Exception):
    pass


class CommLost(Exception):
    pass


class MeterLost(Exception):
    pass


class CalibrationDataMissing(Exception):
    """校准缺少仪表实测值: 只终止校准, 由主流程决定是否继续老化"""
    pass


def app_dir():
    import sys
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def cmk_calc(vals, target, tol_pct):
    n = len(vals)
    if n == 0:
        return None
    mean = sum(vals) / n
    s = statistics.stdev(vals) if n > 1 else 0.0
    usl = target * (1.0 + tol_pct / 100.0)
    lsl = target * (1.0 - tol_pct / 100.0)
    if s <= 1e-9:
        cmu = cml = 999.0 if lsl <= mean <= usl else -999.0
        cmk = cmu
    else:
        cmu = (usl - mean) / (3.0 * s)
        cml = (mean - lsl) / (3.0 * s)
        cmk = min(cmu, cml)
    return {"n": n, "mean": mean, "s": s, "usl": usl, "lsl": lsl,
            "cmu": cmu, "cml": cml, "cmk": cmk, "ok": cmk >= 1.67}


def linear_fit(points):
    """points: [(x, y)] -> slope/intercept/r2/max_dev_pct"""
    n = len(points)
    if n < 2:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in points)
    if sxx <= 1e-12:
        return None
    slope = sxy / sxx
    intercept = my - slope * mx
    syy = sum((y - my) ** 2 for y in ys)
    ssr = sum((slope * x + intercept - my) ** 2 for x in xs)
    r2 = (ssr / syy) if syy > 1e-12 else 1.0
    max_dev = 0.0
    for x, y in points:
        pred = slope * x + intercept
        if x > 1e-9:
            max_dev = max(max_dev, abs(y - pred) / x * 100.0)
    return {"n": n, "slope": slope, "intercept": intercept, "r2": r2,
            "max_dev_pct": max_dev}


def meter_step_nm(vals):
    """从本次实测值推断仪表显示步长(N.m): 取不同读数之间的最小非零差值。
    数据完全没有抖动时返回 None, 此时不做放宽(沿用校准容差)。"""
    uniq = sorted({round(float(v), 6) for v in vals
                   if v is not None and float(v) > 1e-9})
    steps = [b - a for a, b in zip(uniq, uniq[1:]) if b - a > 1e-6]
    return min(steps) if steps else None


class RunWriter(object):
    def __init__(self, run_id, meta):
        self.run_id = run_id
        self.folder = os.path.join(app_dir(), "runs")
        os.makedirs(self.folder, exist_ok=True)
        self.path = os.path.join(self.folder, f"run_{run_id}.jsonl")
        self._f = open(self.path, "a", encoding="utf-8")
        self.write({"type": "meta", "run_id": run_id, "meta": meta,
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})

    def write(self, obj):
        try:
            self._f.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self._f.flush()
        except Exception:
            pass

    def close(self):
        try:
            self._f.close()
        except Exception:
            pass


class TestEngine(threading.Thread):
    def __init__(self, out_q, hooks=None):
        super().__init__(daemon=True)
        self.out_q = out_q
        self.hooks = hooks or {}
        self.cmd_q = queue.Queue()
        self.meter_q = queue.Queue()

        self.client = None
        self.connected = False
        self.unit_name = "-"
        self._conn_cfg = None
        self._want_connect = False
        self._last_connect_try = 0.0
        self._connect_attempts = 0
        self._poll_fail = 0
        self._last_poll = 0.0

        self._run_cfg = None
        self._run_stop = False
        self._run_active = False       # 是否真的在执行(用于识别"卡住的旧配置")
        self._run_queued_at = 0.0
        self._stop = False
        self._paused = False          # 暂停标志: 安全点等待, 不打断进行中的拧紧
        self._writer = None
        self._rid = ""
        self._seq = 0
        self._prev_count = 0
        self._scale_warned = False    # 控制器/仪表读数相差约10倍的提示只发一次
        self._current_target = None
        self._current_limit_pct = None
        self._last_trace = []
        self._last_curve_points = 0
        self._last_curve_poll = 0.0
        self._curve_running = False
        self._curve_pause_until = 0.0
        self._last_sys_info = {}
        self._key_regs = {}          # 按键键值/门槛值寄存器 (sv/dv/st/dt)
        self._last_keys_t = 0.0
        self._last_target_check_t = 0.0
        self._last_target_val = None
        self._live_curve = {"torque": [], "angle": [], "speed": []}
        self._live_running = False
        # 曲线增量拉取状态 (从控制器曲线缓冲按索引取点, 覆盖率更高)
        self._curve_mode = "auto"     # auto 未判定 / buffer 按点数增量 / poll 逐点轮询
        self._curve_index = 0         # 已取到的下一个点索引
        self._curve_points = 0        # 控制器当前曲线总点数
        self._curve_stable = 0        # 点数连续未变化的次数
        self._curve_zero_reads = 0    # 点数恒为 0 的连续次数
        self._curve_read_fail = 0     # 点数读取连续失败次数
        self._curve_start_t = 0.0
        self._curve_last_poll = 0.0
        self._curve_baseline = -1     # 本颗首次读到的点数(判断控制器是否重置了缓冲)
        self._curve_poll_s = 0.05     # 增量拉取周期(秒)
        self._curve_cov_sum = 0.0
        self._curve_cov_n = 0
        self._mock = False
        self._timed_cfg = None
        self._timed_active = False
        self._cmk_cfg = None
        self._cmk_pending = None          # 运行中切换的新 Cmk 任务(停止后自动接续)
        self._cmk_active = False
        self._start_mode_orig = None      # 电批默认启动方式(进入Cmk手动测试时恢复)
        self._stat_total = 0              # 有效样本数(只含拿到仪表实测值的样品)
        self._stat_ok = 0
        self._stat_invalid = 0            # 无效样本数(仪表无读数 / 锁附超时)
        self._meter_prompt_t = 0.0        # 上次"仪表读数异常"确认时间(节流)
        self._meter_down = False          # 上一颗仪表未读到数据(缩短下次等待)
        # ---- 数据来源(仪表 / 控制器离线)与分段统计 ----
        self._src = "meter"               # 当前数据来源: meter=扭矩测试仪 / ctrl=控制器
        self._src_segments = []           # [{"source","from_seq","to_seq","reason"}]
        self._stat_by_src = {}            # {来源: {"samples","ok"}}
        self._meter_miss_n = 0            # 连续无仪表峰值的颗数
        self._meter_hit_n = 0             # 离线模式下连续读到仪表峰值的颗数
        self._meter_down_since = None     # 首次无仪表峰值的时间
        self._meter_online_since = None   # 离线模式下仪表恢复在线的时间
        self._meter_prompted = False      # 本次测试是否已提示过仪表异常(只提示一次)
        self._strict_meter = False        # 校准阶段: 没有仪表读数直接中止(禁止用控制器数据拟合)

    # ---------------- 对外接口 ----------------
    def send(self, cmd, *args):
        self.cmd_q.put((cmd, args))

    def feed_meter(self, row):
        if self.meter_q.qsize() > 200:
            try:
                self.meter_q.get_nowait()
            except queue.Empty:
                pass
        self.meter_q.put(row)

    def stop(self):
        self._stop = True
        self._run_stop = True

    def pause(self):
        """暂停自动化: 在下一个安全点停下等待, 不打断正在进行的拧紧/拧松"""
        self._paused = True
        self._emit("paused", {})

    def resume(self):
        self._paused = False
        self._emit("resumed", {})

    def is_running_test(self):
        return self._run_cfg is not None or self._timed_active

    # ---------------- 消息 ----------------
    def _emit(self, kind, payload=None):
        try:
            self.out_q.put((kind, payload) if payload is not None else (kind,))
        except Exception:
            pass

    def _log(self, text):
        self._emit("log", text)

    # ---------------- 线程主循环 ----------------
    def run(self):
        while not self._stop:
            try:
                self._drain_cmds()
            except Exception as e:
                self._log(f"命令处理异常: {e}")
            if self._want_connect and not self.connected:
                if self._connect_attempts >= MAX_CONNECT_ATTEMPTS:
                    self._want_connect = False
                    self._emit("ctrl_state", "连接失败(已停止重连)")
                    self._log("控制器多次连接失败, 已停止自动重连, 请检查后手动点连接")
                    if self._run_cfg is not None and not self._run_stop:
                        self._emit("run_error", {
                            "message": "控制器连接失败, 已停止重连", "run_id": self._rid})
                        self._run_cfg = None
                        self._run_stop = False
                else:
                    now = time.monotonic()
                    if now - self._last_connect_try > 2.0:
                        self._last_connect_try = now
                        self._try_connect()
                        if self._run_cfg is not None and not self.connected:
                            self._emit("progress", {"text":
                                "正在连接控制器…(%d/%d)" % (
                                    self._connect_attempts, MAX_CONNECT_ATTEMPTS)})
            if self._run_cfg is not None and not self.connected and self._run_stop:
                self._emit("run_stopped", {"run_id": self._rid, "stopped": True})
                self._log("测试已取消")
                self._run_cfg = None
                self._run_stop = False
            if self._timed_cfg is not None and not self.connected and self._run_stop:
                self._timed_cfg = None
                self._emit("timed_stopped", {})
                self._log("定时测试已取消")
                self._run_stop = False
            if self._cmk_cfg is not None and not self.connected and self._run_stop:
                self._cmk_cfg = None
                self._emit("cmk_stopped", {})
                self._log("Cmk 自动采集已取消")
                self._run_stop = False
            if self.connected:
                try:
                    if self._run_cfg is not None:
                        self._execute_run()
                    elif self._timed_cfg is not None:
                        self._execute_timed()
                    elif self._cmk_cfg is not None:
                        self._execute_cmk()
                    else:
                        self._idle_poll()
                except Exception as e:
                    # 兜底: 任何未预料的异常都不能让引擎线程退出(否则界面会一直"启动中")
                    self._log(f"测试执行异常: {e}")
                    self._emit("run_error", {"message": f"测试执行异常: {e}",
                                             "run_id": self._rid})
                    self._run_cfg = None
                    self._timed_cfg = None
                    self._cmk_cfg = None
            time.sleep(0.02)
        self._close_client()

    def _close_client(self):
        self.connected = False
        c = self.client
        self.client = None
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    def _drain_cmds(self):
        while True:
            try:
                cmd, args = self.cmd_q.get_nowait()
            except queue.Empty:
                return
            self._handle_cmd(cmd, args)

    def _handle_cmd(self, cmd, args):
        if cmd == "connect":
            self._conn_cfg = dict(args[0])
            self._want_connect = True
            self._mock = bool(self._conn_cfg.get("mock"))
            self._last_connect_try = 0.0
            self._connect_attempts = 0
            self._emit("ctrl_state", "连接中…")
            self._try_connect()
        elif cmd == "disconnect":
            self._want_connect = False
            self._run_stop = True
            self._close_client()
            self._emit("ctrl_state", "未连接")
            self._log("控制器已断开")
        elif cmd == "pause_run":
            self._paused = True
            self._emit("paused", {})
        elif cmd == "resume_run":
            self._paused = False
            self._emit("resumed", {})
        elif cmd == "start_run":
            if self._run_cfg is not None:
                # 上次启动若卡住(例如控制器当时没连上), 配置会一直挂着,
                # 导致之后每次开始都被"已有测试正在运行"挡回去。这里自动清理。
                stale = (not self._run_active and
                         time.monotonic() - self._run_queued_at > 3.0)
                if not stale:
                    self._log("已有测试正在运行")
                    self._emit("run_error", {"message": "已有测试正在运行",
                                             "run_id": self._rid})
                    return
                self._log("发现未真正运行的旧测试配置, 已自动清理并重新开始")
                self._run_cfg = None
                self._run_active = False
                self._run_stop = False
            if self._timed_cfg is not None or self._timed_active:
                self._log("定时测试正在运行, 请先停止")
                self._emit("run_error", {"message": "定时测试正在运行, 请先停止",
                                         "run_id": self._rid})
                return
            self._run_cfg = dict(args[0])
            self._run_stop = False
            self._run_queued_at = time.monotonic()
            self._paused = False
            self._mock = bool(self._run_cfg.get("mock"))
            self._conn_cfg = dict(self._run_cfg["conn"])
            self._want_connect = True
            self._connect_attempts = 0
            if not self.connected:
                self._try_connect()
            # 控制器连不上就不要"一直启动中": 立刻给出明确提示
            if not self.connected:
                msg = ("控制器未连接, 无法开始测试。\n"
                       "请先到「电批控制器」页连接控制器(检查网线/IP/串口), "
                       "再回来开始测试。")
                self._emit("run_error", {"message": msg, "run_id": ""})
                self._log("控制器未连接, 启动失败")
                self._run_cfg = None
                self._run_stop = False
        elif cmd == "timed_start":
            if self._run_cfg is not None:
                self._log("自动测试正在运行, 请先停止")
                self._emit("timed_error", {"message": "自动测试正在运行, 请先停止"})
                return
            if self._timed_cfg is not None or self._timed_active:
                self._log("定时测试已在运行")
                self._emit("timed_error", {"message": "定时测试已在运行"})
                return
            self._timed_cfg = dict(args[0])
            self._run_stop = False
            self._emit("timed_started", self._timed_cfg)
        elif cmd == "cmk_start":
            if self._run_cfg is not None or self._timed_cfg is not None or self._timed_active:
                self._log("已有测试正在运行, 无法开始 Cmk 自动采集")
                self._emit("cmk_error", {"message": "已有测试正在运行"})
                return
            cfg = dict(args[0])
            if self._cmk_cfg is not None or self._cmk_active:
                # 已有 Cmk 动作(如第 1 步自动校准)在跑: 先停, 结束后自动接着跑新的
                self._cmk_pending = cfg
                self._run_stop = True
                self._safe_stop_machine()
                self._log("Cmk 采集切换: 已请求停止当前动作, 之后自动开始新任务")
                return
            self._cmk_cfg = cfg
            self._run_stop = False
            self._emit("cmk_started", self._cmk_cfg)
        elif cmd == "cmk_stop":
            self._run_stop = True
            self._cmk_pending = None
            self._safe_stop_machine()
        elif cmd == "timed_stop":
            # 只登记停止请求, 不立即停机: 若电批正在拧紧, 要等本轮拧松动作完成
            self._run_stop = True
        elif cmd == "stop_run":
            self._run_stop = True
            self._emit("log", "用户请求停止测试…")
            self._safe_stop_machine()
        elif cmd == "manual_start":
            self._manual_start(args[0] if args else 0,
                               args[1] if len(args) > 1 else 0)
        elif cmd == "manual_stop":
            try:
                if self.connected:
                    self.client.stop()
                self._emit("log", "已发送停止指令")
            except Exception as e:
                self._log(f"停止失败: {e}")
        elif cmd == "clear_alarm":
            try:
                if self.connected:
                    self.client.clear_alarm()
                    self._emit("log", "已发送告警复位")
            except Exception as e:
                self._log(f"告警复位失败: {e}")
        elif cmd == "factory_reset":
            self._cmd_factory_reset()
        elif cmd == "set_start_mode":
            self._cmd_set_start_mode(args[0] if args else 1)
        elif cmd == "set_time":
            self._cmd_set_time()
        elif cmd == "read_program_params":
            self._cmd_read_program(args[0] if args else 0)
        elif cmd == "write_program_speed":
            self._cmd_write_program_speed(args[0], args[1])
        elif cmd == "read_system_info":
            self._cmd_read_system()
        elif cmd == "set_key_regs":
            self._key_regs = dict(args[0] or {})
            self._log("按键寄存器已就绪")
        elif cmd == "read_keys":
            self._read_keys(log_missing=True, force=True)
        elif cmd == "write_key_th":
            self._write_key_th(args[0], args[1])
        elif cmd == "write_compensation":
            self._cmd_write_compensation(args[0], args[1])
        elif cmd == "read_record":
            self._cmd_read_record()
        elif cmd == "read_curve":
            self._cmd_read_curve()
        elif cmd == "read_factor":
            try:
                kp, b = self.client.read_factor()
                self._emit("factor", {"kp": kp, "b": b})
            except Exception as e:
                self._log(f"读校准系数失败: {e}")
        elif cmd == "write_factor":
            try:
                self.client.set_factor(args[0], args[1])
                self._emit("log", f"已写入 Kp={args[0] / 10.0:.1f}% "
                                  f"Kb={args[1] / 1000.0:.3f}")
            except Exception as e:
                self._log(f"写校准系数失败: {e}")
        elif cmd == "restore_start_mode":
            self._restore_start_mode()
        elif cmd == "set_start_mode":
            self._cmd_set_start_mode(args[0])

    # ---------------- 连接 ----------------
    def _try_connect(self):
        cfg = self._conn_cfg or {}
        if self._mock:
            self._emit("ctrl_state", "已连接(模拟)")
            self.client = MockATF6000Client()
            self.client.connect()
            self.connected = True
            self._poll_fail = 0
            self._connect_attempts = 0
            self._emit("log", "控制器已连接 (模拟模式)")
            self._auto_read_params()
            return True
        try:
            if self.client is not None:
                self._close_client()
            if (cfg.get("protocol") or "TCP").upper() == "RTU":
                client, desc = self._connect_rtu(cfg)
            else:
                client = ATF6000Client(
                    protocol="TCP", host=cfg.get("ip", "192.168.1.123"),
                    port=int(cfg.get("port", 502)),
                    unit_id=int(cfg.get("slave", 1)),
                    timeout=float(cfg.get("timeout", 1.0)))
                client.connect()
                desc = f"{cfg.get('ip')}:{cfg.get('port')}"
            self.client = client
            self.connected = True
            try:
                client.stop()          # 防止重连后残留启动信号导致误动作
            except Exception:
                pass
            self.unit_name = client.unit_name
            self._poll_fail = 0
            self._connect_attempts = 0
            self._emit("ctrl_state", "已连接")
            self._emit("log", f"控制器已连接: {desc}  单位={client.unit_name}  站号={client.unit_id}")
            self._auto_read_params()
            return True
        except Exception as e:
            self.connected = False
            self.client = None
            self._connect_attempts += 1
            if self._connect_attempts == 1:
                self._emit("ctrl_state", "未连接")
            if self._connect_attempts in (1, MAX_CONNECT_ATTEMPTS):
                self._emit("log", f"控制器连接失败({self._connect_attempts}"
                                  f"/{MAX_CONNECT_ATTEMPTS}): {e}")
            return False

    def _connect_rtu(self, cfg):
        """485 连接: 只连接界面指定的 COM 口, 不做自动扫描"""
        com = str(cfg.get("com") or "").strip()
        if not com:
            raise Atf6000CommError("未指定控制器串口")
        baud = int(cfg.get("baud", 115200))
        parity = cfg.get("parity", "N")
        stop = int(cfg.get("stopbits", 1))
        client = ATF6000Client(
            protocol="RTU", com=com, baudrate=baud, parity=parity,
            stopbits=stop, unit_id=int(cfg.get("slave", 1)),
            timeout=float(cfg.get("timeout", 1.0)))
        try:
            client.connect()
        except Exception:
            try:
                client.close()
            except Exception:
                pass
            raise
        return client, f"{com} {baud}-8-{parity}-{stop}"

    def _idle_poll(self):
        now = time.monotonic()
        if now - self._last_poll < 0.2:
            return
        self._last_poll = now
        # 只有"状态读取"失败才算通讯中断; 曲线/键值等辅助功能异常
        # 不能误判为断线, 否则会触发 App 暂停'控制器OK记录'
        try:
            st = self.client.read_status()
        except Exception as e:
            self._poll_fail += 1
            if self._poll_fail >= 3:
                self._emit("ctrl_state", "通讯中断, 重连中…")
                self._log(f"控制器通讯中断: {e}")
                self._close_client()
                self._last_connect_try = 0.0
                self._connect_attempts = 0
            return
        self._poll_fail = 0
        self._emit("ctrl_status", st)
        # 控制器上切换了程序: 重新读取该程序的曲线纵坐标量程
        try:
            prog = int(st.get("program") or 0)
            if (prog != getattr(self, "_last_prog_read", None)
                    and time.monotonic() - getattr(self, "_last_prog_read_t", 0.0) > 1.0):
                self._cmd_read_program(prog)
        except Exception:
            pass
        # 空闲/锁附OK保持时轮询"当前程序的目标扭矩": 目标变小(大扭矩改小扭矩)时,
        # 通知 App 清零仪表, 清除反转残留力。
        # 注意: 不能只在 state==0 时读, 很多控制器锁附后会保持 state==2,
        # 那样几乎轮询不到目标变化。
        try:
            running = (int(st.get("state", -1)) == 1
                       or int(st.get("direction", 0) or 0) == 1)
            if (not running
                    and time.monotonic() - self._last_target_check_t > 1.0):
                self._last_target_check_t = time.monotonic()
                prog = int(st.get("program") or 0)
                t = float(self.client.read_program_target(prog))
                if (self._last_target_val is None
                        or abs(t - self._last_target_val) > 1e-6):
                    self._last_target_val = t
                    self._emit("program_target", {"program": prog, "target_nm": t})
        except Exception:
            pass
        try:
            self._live_curve_step(st)
        except Exception as e:
            self._log(f"实时曲线采样异常: {e}")
        try:
            self._read_keys()
        except Exception:
            pass

    def _live_curve_step(self, st, tail=False):
        """实时拧紧曲线: 拧紧过程中从控制器曲线缓冲按索引增量拉取
        扭矩/角度/转速; 拧松(反转)不采集并刷新曲线; 停止后保持最终曲线。
        tail=True 表示已判定拧紧完成后的收尾阶段: 继续把剩余点拉完,
        直到点数稳定(由 _run_sample 控制退出)。"""
        try:
            state = int(st.get("state", -1))
            direction = int(st.get("direction", 0) or 0)
        except Exception:
            return
        if direction == 1:
            # 拧松: 不采集拧松曲线。拧松一开始就清空曲线,
            # 让下一次拧紧从 0 重新画(否则快速自动测试会一轮接一轮越接越长)
            if self._live_running:
                self._reset_live_curve()
            return
        if state == 1 or tail:
            if not self._live_running:
                # 新一次拧紧开始
                self._live_curve = {"torque": [], "angle": [], "speed": []}
                self._live_running = True
                self._curve_reset_pull()
            if self._curve_pull(st, finished=tail) or self._curve_mode == "poll":
                self._emit("ctrl_curve_live", self._live_payload(running=True))
        elif self._live_running:
            # 停止拧紧: 显示到当前状态, 不再累加
            self._live_running = False
            self._emit("ctrl_curve_live", self._live_payload(running=False))

    def _reset_live_curve(self):
        """清空实时拧紧曲线: 通知界面清图, 并复位增量拉取状态。
        每次都从控制器曲线缓冲重新拉取, 保证每轮拧紧是一条独立的曲线。"""
        self._live_curve = {"torque": [], "angle": [], "speed": []}
        self._live_running = False
        self._curve_reset_pull()
        self._emit("ctrl_curve_live", {
            "values": [], "angle": [], "speed": [], "running": False,
            "target": self._current_target, "clear": True, "coverage": 0.0})

    def _curve_reset_pull(self):
        """开始新一颗螺丝的曲线拉取"""
        self._curve_mode = "auto"
        self._curve_index = 0
        self._curve_points = 0
        self._curve_stable = 0
        self._curve_zero_reads = 0
        self._curve_read_fail = 0
        self._curve_start_t = time.monotonic()
        self._curve_last_poll = 0.0
        self._curve_baseline = -1

    def _curve_pull(self, st, finished=False):
        """按索引增量拉取控制器曲线缓冲, 返回本次是否有新数据。
        点数寄存器不可用(恒为 0 / 读取失败)时自动回落到逐点轮询采样。"""
        pts_fn = getattr(self.client, "read_curve_points", None)
        seg_fn = getattr(self.client, "read_curve_segment", None)
        if not callable(pts_fn) or not callable(seg_fn):
            self._curve_mode = "poll"
        if self._curve_mode == "poll":
            self._live_append(st)
            return True
        now = time.monotonic()
        if (self._curve_last_poll
                and now - self._curve_last_poll < self._curve_poll_s):
            return False              # 未到拉取周期, 减少 Modbus 请求, 保证记录判定不被拖慢
        self._curve_last_poll = now
        try:
            points = int(pts_fn())
        except Exception:
            self._curve_read_fail += 1
            if self._curve_read_fail >= 3:
                self._curve_mode = "poll"
                self._log("曲线点数寄存器读取失败, 回落逐点采样")
            return False
        self._curve_read_fail = 0
        if points <= 0:
            self._curve_zero_reads += 1
            # 启动瞬间缓冲可能正在清空/写入, 给一段宽限再判定点数寄存器不可用
            if (self._curve_mode == "auto" and not finished
                    and now - self._curve_start_t > 0.8
                    and self._curve_zero_reads >= 4):
                self._curve_mode = "poll"
                self._log("控制器未提供曲线点数(寄存器 162=0), 回落逐点采样")
                self._live_append(st)
                return True
            return False
        self._curve_mode = "buffer"
        if self._curve_baseline < 0:
            self._curve_baseline = points
        if points < self._curve_index:
            # 点数回退: 控制器已开始写入新一颗的曲线, 之前的点作废
            self._live_curve = {"torque": [], "angle": [], "speed": []}
            self._curve_index = 0
        if points <= self._curve_index:
            self._curve_stable += 1   # 点数不再增长, 供收尾判断
            self._curve_points = points
            return False
        start = self._curve_index
        count = points - start
        try:
            tor = seg_fn(start, count, "torque")
            ang = seg_fn(start, count, "angle")
            spd = seg_fn(start, count, "speed")
        except Exception:
            return False              # 本次读取失败, 下个周期重试(索引不前进)
        n = min(len(tor), len(ang), len(spd))
        if n <= 0:
            return False
        curve = self._live_curve
        curve["torque"].extend(tor[:n])
        curve["angle"].extend(ang[:n])
        curve["speed"].extend(spd[:n])
        for k in ("torque", "angle", "speed"):
            if len(curve[k]) > 4000:
                del curve[k][:len(curve[k]) - 4000]
        self._curve_index = start + n
        self._curve_points = points
        self._curve_stable = 0
        return True

    def _curve_settled(self):
        """曲线是否已拉满且点数稳定(连续两次点数不再增长)"""
        if self._curve_mode != "buffer":
            return False
        return (self._curve_points > 0 and self._curve_index >= self._curve_points
                and self._curve_stable >= 2)

    def _curve_reload_full(self):
        """整条重读曲线缓冲。仅在本颗点数与开颗时完全相同(无法判断控制器是否
        重置了缓冲)时兜底使用, 避免把上一颗的旧曲线当成这一颗保存。"""
        if self._curve_mode != "buffer" or self._curve_points <= 0:
            return False
        try:
            tor = self.client.read_curve_segment(0, self._curve_points, "torque")
            ang = self.client.read_curve_segment(0, self._curve_points, "angle")
            spd = self.client.read_curve_segment(0, self._curve_points, "speed")
        except Exception:
            return False
        n = min(len(tor), len(ang), len(spd))
        if n <= 0:
            return False
        self._live_curve = {"torque": tor[:n], "angle": ang[:n], "speed": spd[:n]}
        self._curve_index = n
        return True

    def _live_append(self, st):
        """逐点轮询采样(点数寄存器不可用时的回落方案)"""
        self._live_curve["torque"].append(round(float(st.get("torque_nm") or 0), 4))
        self._live_curve["angle"].append(int(st.get("angle") or 0))
        self._live_curve["speed"].append(int(st.get("speed") or 0))
        for k in ("torque", "angle", "speed"):
            if len(self._live_curve[k]) > 4000:
                del self._live_curve[k][:len(self._live_curve[k]) - 4000]

    def _live_payload(self, running):
        c = self._live_curve
        n = len(c["torque"])
        total = max(self._curve_points, n)
        cov = (n / float(total)) if total else 0.0
        return {"values": list(c["torque"]), "angle": list(c["angle"]),
                "speed": list(c["speed"]), "running": running,
                "target": self._current_target, "points": total,
                "coverage": round(cov, 4), "source": self._curve_mode}

    def _mark_lost(self, err):
        self._emit("ctrl_state", "通讯中断, 重连中…")
        self._log(f"控制器通讯中断: {err}")
        self._close_client()
        self._want_connect = True
        self._connect_attempts = 0

    # ---------------- 测试执行 ----------------
    def _check_stop(self, graceful=False):
        # 运行中只处理停止/暂停/断开命令
        self._drain_cmds()
        # 暂停: 停在安全点(不会打断正在进行的拧紧), 直到继续或停止
        while self._paused and not self._stop and not self._run_stop:
            time.sleep(0.2)
            self._drain_cmds()
        if self._stop:
            raise StopRun()
        if self._run_stop and not graceful:
            raise StopRun()

    def _timed_drain(self):
        """定时测试专用: 只登记停止请求, 不在动作中途抛出,
        等本轮拧完+拧松完成后再停, 防止下一次拧紧过冲拧坏螺钉。"""
        while True:
            try:
                cmd, args = self.cmd_q.get_nowait()
            except queue.Empty:
                break
            if cmd in ("stop_run", "timed_stop"):
                self._run_stop = True
            elif cmd == "disconnect":
                self._want_connect = False
                raise StopRun()
        if self._stop:
            raise StopRun()

    def _curve_read(self):
        """曲线采样读取: 优先用控制器的轻量接口(只读扭矩/角度/转速/状态/方向)"""
        fn = getattr(self.client, "read_curve_status", None)
        if callable(fn):
            return fn()
        return self.client.read_status()

    def _reverse_screw(self, run, seconds):
        """反转拧松固定时长(站台参数「反转时间」, 默认2秒)。
        流程: 目标扭矩锁附OK -> 等待 hold_s 秒 -> 反转 seconds 秒 -> 停止,
        然后才进入下一颗螺丝。seconds<=0 表示不拧松。"""
        seconds = float(seconds or 0)
        if seconds <= 0:
            return
        # 反转拧松不是测试扭矩: 期间让仪表侧暂停定时记录, 拧松结束后清零,
        # 否则反转残力会被记成下一颗的峰值(表现为个别数据突然偏小)
        self._meter_mute(True)
        try:
            try:
                self._wait_stopped(2.0)
                self.client.start(program=int(run.get("program", 0) or 0), direction=1)
            except Exception as e:
                self._mark_lost(e)
                return
            self._emit("log", f"开始反转拧松 {seconds:g}s")
            t0 = time.monotonic()
            while time.monotonic() - t0 < seconds:
                # 停止请求也要把本次拧松走完, 避免螺丝留在拧紧状态
                self._check_stop(graceful=True)
                try:
                    self._curve_read()
                except Exception as e:
                    self._mark_lost(e)
                    break
                time.sleep(0.02)
            self._safe_stop_machine()
            self._wait_stopped(2.0)
            time.sleep(0.15)
            # 拧松也会产生控制器记录, 同步基线, 避免干扰下一轮完成判定
            try:
                cnt = self.client.read_record_count()
                if cnt is not None:
                    self._prev_count = cnt
            except Exception:
                pass
        finally:
            self._meter_mute(False)

    def _meter_mute(self, on):
        """反转拧松阶段暂停/恢复仪表记录(恢复时仪表侧会清零)"""
        fn = self.hooks.get("meter_mute")
        if not fn:
            return
        try:
            fn(bool(on))
        except Exception:
            pass

    def _wait_stopped(self, timeout=2.0):
        """等待控制器退出'运行中'状态, 避免停止后立刻启动被控制器忽略。
        大扭矩反转到正转切换时尤其需要, 否则会出现'只有第一次能拧紧'。"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                st = self.client.read_status()
                if int(st.get("state", -1)) != 1:
                    return True
            except Exception:
                pass
            time.sleep(0.08)
        return False

    def _execute_timed(self):
        """按设定正转/拧松时间循环, 支持按次数或按时间二选一, 不等锁附OK"""
        cfg = self._timed_cfg
        self._timed_cfg = None
        self._timed_active = True
        program = int(cfg.get("program", 0) or 0)
        fwd = max(0.1, float(cfg.get("forward_s", 3.0) or 3.0))
        rev = max(0.1, float(cfg.get("reverse_s", 2.0) or 2.0))
        duration = max(0.0, float(cfg.get("duration_s", 0) or 0))
        by_time = duration > 0
        cycles = max(1, int(cfg.get("cycles", 1) or 1))
        total = 0
        t0 = time.monotonic()
        try:
            while True:
                self._timed_drain()      # 只登记停止请求
                if self._run_stop:
                    break                # 停在两次循环之间(上一轮拧松已完成)
                if by_time:
                    if time.monotonic() - t0 >= duration:
                        break
                elif total >= cycles:
                    break
                total += 1
                # 每轮正转拧紧前清空曲线: 快速自动测试也只用控制器采样的本次曲线
                self._reset_live_curve()
                self._emit("timed_progress", {
                    "cycle": total, "cycles": 0 if by_time else cycles,
                    "elapsed": round(time.monotonic() - t0, 1),
                    "duration_s": round(duration, 1), "phase": "正转拧紧"})
                self.client.start(program=program, direction=0)
                self._timed_wait(fwd)
                self._safe_stop_machine()
                self._wait_stopped()
                self._timed_wait(0.20)
                self._emit("timed_progress", {
                    "cycle": total, "cycles": 0 if by_time else cycles,
                    "elapsed": round(time.monotonic() - t0, 1),
                    "duration_s": round(duration, 1), "phase": "反转拧松"})
                self.client.start(program=program, direction=1)
                self._timed_wait(rev)
                self._safe_stop_machine()
                self._wait_stopped()
                self._timed_wait(0.30)   # 反转停止后也留出换向间隔再进入下一轮正转
                self._emit("timed_progress", {
                    "cycle": total, "cycles": 0 if by_time else cycles,
                    "elapsed": round(time.monotonic() - t0, 1),
                    "duration_s": round(duration, 1), "phase": "本循环完成"})
                if total >= 100000:
                    break
            elapsed = time.monotonic() - t0
            if self._run_stop:
                self._safe_stop_machine()
                self._emit("timed_stopped", {"cycles": total})
                self._log(f"定时自动测试已停止: 已完成 {total} 个完整循环"
                          f"(等到拧松动作结束后才停, 未中断动作)")
            else:
                self._emit("timed_done", {"cycles": total, "by_time": by_time,
                                          "elapsed": round(elapsed, 1)})
                mode_text = (f"按时间 {duration:g}s" if by_time
                             else f"按次数 {cycles} 次")
                self._log(f"定时自动测试完成: {total} 次 "
                          f"({mode_text}, 正转 {fwd:g}s / 拧松 {rev:g}s)")
        except StopRun:
            self._safe_stop_machine()
            self._emit("timed_stopped", {})
            self._log("定时自动测试已停止")
        except Exception as e:
            self._safe_stop_machine()
            self._mark_lost(e)
            self._emit("timed_error", {"message": str(e)})
            self._log(f"定时自动测试异常: {e}")
        finally:
            self._timed_cfg = None
            self._timed_active = False
            self._run_stop = False

    def _timed_wait(self, seconds):
        end = time.monotonic() + float(seconds)
        last_status_t = 0.0
        while time.monotonic() < end:
            self._timed_drain()
            try:
                # 曲线采样用轻量接口(只读 33~54), 采样更密, 曲线更平滑;
                # 完整状态帧 0.5s 发一次即可(按键/状态显示用)
                self._live_curve_step(self._curve_read())
                now = time.monotonic()
                if now - last_status_t >= 0.5:
                    last_status_t = now
                    self._emit("ctrl_status", self.client.read_status())
                    self._read_keys()
            except Exception as e:
                self._mark_lost(e)
                raise
            time.sleep(0.02)

    def _cmk_read_status(self):
        """读取控制器状态: 偶发通讯错误重试 3 次, 避免整轮采集中断"""
        last = None
        for _ in range(3):
            try:
                return self.client.read_status()
            except (Atf6000CommError, Atf6000Error) as e:
                last = e
                time.sleep(0.08)
        raise last

    def _cmk_wait(self, seconds):
        """Cmk 采集的等待段(采样/拧松/间隔): 状态帧标记为不触发采集,
        避免控制器在等待期间又报一次锁附OK, 导致同一峰值被重复记录。"""
        end = time.monotonic() + float(seconds)
        while time.monotonic() < end:
            self._check_stop()
            st = dict(self._cmk_read_status())
            st["cmk_no_cap"] = True
            self._emit("ctrl_status", st)
            time.sleep(0.12)

    def _cmk_reverse_safe(self, program, seconds):
        """Cmk 自动动作停止时的收尾: 补做一次拧松, 保证最后一步是"拧松完成",
        避免批头/螺钉残留在拧紧状态, 造成下一次拧紧启动异常。"""
        try:
            self._safe_stop_machine()
            self._wait_stopped(2.0)
            self.client.start(program=int(program or 0), direction=1)
        except Exception as e:
            self._log(f"Cmk 停止收尾拧松未能启动: {e}")
            return
        self._emit("cmk_progress", {"done": 0, "total": 0, "phase": "停止收尾：拧松中…"})
        self._log("Cmk 停止收尾: 补做一次拧松动作, 确保最后一步是拧松完成")
        end = time.monotonic() + max(0.2, float(seconds or 1.0))
        while time.monotonic() < end and not self._stop:
            try:
                st = dict(self._cmk_read_status())
                st["cmk_no_cap"] = True
                self._emit("ctrl_status", st)
            except Exception:
                break
            time.sleep(0.1)
        self._safe_stop_machine()
        self._wait_stopped(2.0)
        time.sleep(0.15)

    def _execute_cmk(self):
        """Cmk 自动采集: 软件控制电批 拧紧 -> 等控制器锁附OK -> 拧松,
        仪表峰值由主程序在 OK 边沿采样, 本线程只负责动作与节奏。
        count=0 表示不限次数, 由主程序采满后发 cmk_stop 停止。"""
        cfg = self._cmk_cfg
        self._cmk_cfg = None
        self._cmk_active = True
        program = int(cfg.get("program", 0) or 0)
        count = max(0, int(cfg.get("count", 0) or 0))
        timeout = max(2.0, float(cfg.get("fasten_timeout_s", 12) or 12))
        rev = max(0.2, float(cfg.get("reverse_s", 1.0) or 1.0))
        gap = max(0.2, float(cfg.get("gap_s", 0.8) or 0.8))
        settle = max(0.2, float(cfg.get("settle_s", 0.6) or 0.6))
        done = 0
        fail = 0
        need_reverse = False    # 本次已开始拧紧且还没完成拧松 -> 停止时要补收尾
        try:
            if cfg.get("auto", True):
                self._ensure_rs485_mode()
            else:
                self._restore_start_mode()
            self.client.write_register(27, program)
            self._emit("cmk_progress", {"done": 0, "total": count, "phase": "准备"})
            while count <= 0 or done < count:
                self._check_stop()
                n = done + 1
                self._emit("cmk_progress", {"done": done, "total": count,
                                            "phase": f"第 {n} 颗：拧紧中…"})
                try:
                    # 通知主程序: 新的一颗开始, 清掉上一次的 OK 边沿状态
                    self._emit("cmk_fasten_start", {"n": n, "done": done})
                    self.client.start(program=program, direction=0)
                    need_reverse = True
                    st = None
                    ok = False
                    seen_running = False
                    armed = False
                    t0 = time.monotonic()
                    last_emit = 0.0
                    while time.monotonic() - t0 < timeout:
                        self._check_stop()
                        st = self._cmk_read_status()
                        now = time.monotonic()
                        state = int(st.get("state", -1))
                        alarm = int(st.get("alarm", 0) or 0)
                        if state == 1:
                            seen_running = True
                        if state != 2:
                            armed = True      # 已离开上一次锁附OK状态, 之后的OK才是新的一颗
                        if state == 2 and not armed and now - t0 < 0.5:
                            time.sleep(0.06)  # 上一次残留的OK, 先不发给主程序
                            continue
                        if now - last_emit >= 0.1:
                            last_emit = now
                            st_cap = dict(st)
                            # 拧紧阶段不在 OK 边沿取值: 由主程序在拧松结束后统一取峰值
                            st_cap["cmk_no_cap"] = True
                            self._emit("ctrl_status", st_cap)
                        if state == 2 and alarm == 0:
                            ok = True
                            break
                        if state in (3, 4):
                            break
                        if seen_running and state == 0:
                            break
                        time.sleep(0.06)
                    # OK 之后留出采样窗口, 让主程序取到仪表锁存的峰值并清零
                    self._cmk_wait(settle)
                    self._safe_stop_machine()
                    torque = st.get("torque_nm") if st else None
                    done += 1
                    fail = 0
                    self._emit("cmk_sample", {"done": done, "total": count,
                                              "ok": ok, "torque_nm": torque})
                    self._log(f"Cmk 自动采集第 {done} 颗: "
                              f"{'锁附OK' if ok else '未检测到锁附OK'}"
                              + (f" 控制器扭矩={torque:.4f} N.m" if torque else ""))
                    self._emit("cmk_progress", {"done": done, "total": count,
                                                "phase": f"第 {n} 颗：拧松中…"})
                    # 拧松阶段仪表数据不参与峰值累计(反转不是测试扭矩)
                    self._meter_mute(True)
                    self.client.start(program=program, direction=1)
                    end = time.monotonic() + rev
                    while time.monotonic() < end:
                        # 拧松要完整走完(停止请求也等这一动作结束), 否则螺钉留在拧紧状态
                        self._check_stop(graceful=True)
                        st2 = dict(self._cmk_read_status())
                        st2["cmk_no_cap"] = True
                        self._emit("ctrl_status", st2)
                        time.sleep(0.12)
                    self._safe_stop_machine()
                    # 拧松结束: 解除静默并冻结峰值, 让主程序读取并清零
                    self._meter_mute(False)
                    need_reverse = False
                    if ok:
                        self._emit("cmk_read_peak", {"n": done, "torque_nm": torque})
                    self._cmk_wait(gap)
                except StopRun:
                    raise
                except Atf6000CommError as e:
                    self._safe_stop_machine()
                    self._mark_lost(e)
                    raise
                except Exception as e:
                    fail += 1
                    self._safe_stop_machine()
                    self._log(f"Cmk 第 {n} 颗动作异常({fail}/3): {e}")
                    self._emit("cmk_progress", {"done": done, "total": count,
                                                "phase": f"第 {n} 颗异常, 重试中…"})
                    if fail >= 3:
                        raise
                    time.sleep(0.5)
            self._emit("cmk_done", {"total": done})
            self._log(f"Cmk 自动采集完成: {done} 颗")
        except StopRun:
            # 停止前收尾: 若本次已开始拧紧但还没拧松, 先补做一次拧松
            if need_reverse and not self._stop and self.connected:
                self._cmk_reverse_safe(program, rev)
            self._meter_mute(False)
            self._safe_stop_machine()
            self._emit("cmk_stopped", {"done": done})
            self._log(f"Cmk 自动采集已停止 (已完成 {done} 颗)")
        except Exception as e:
            if need_reverse and not self._stop and self.connected:
                try:
                    self._cmk_reverse_safe(program, rev)
                except Exception:
                    pass
            self._meter_mute(False)
            self._safe_stop_machine()
            self._emit("cmk_error", {"message": str(e), "done": done})
            self._log(f"Cmk 自动采集异常: {e}")
        finally:
            self._cmk_active = False
            self._cmk_cfg = None
            pending = self._cmk_pending
            self._cmk_pending = None
            if pending is not None:
                self._cmk_cfg = pending
            self._run_stop = False

    def _execute_run(self):
        run = self._run_cfg
        self._run_stop = False
        self._run_active = True
        self._run_queued_at = time.monotonic()
        self._seq = 0
        self._rid = datetime.now().strftime("%Y%m%d_%H%M%S")
        model = run.get("model") or {}
        station = run.get("station") or {}
        seq = run.get("sequence") or [run.get("mode") or "cmk"]
        run["sequence"] = seq
        mode_text = " → ".join(MODE_TEXT.get(m, m) for m in seq)
        run["mode_text"] = mode_text
        meta = {
            "mode": mode_text,
            "sequence": seq,
            "name": run.get("batch_name") or "",
            "batch_name": run.get("batch_name") or "",
            "station": station.get("name"),
            "station_id": station.get("id"),
            "model": model.get("name"),
            "program": run.get("program"),
            "use_current_program": bool(run.get("use_current_program")),
            "calib_targets": run.get("calib_targets"),
            "aging_targets": run.get("aging_targets"),
            "targets": run.get("targets"),
            "target_counts": run.get("target_counts"),
            "aging_loops": run.get("aging_loops", 1),
            "tolerance_pct": run.get("tolerance_pct"),
            "calib_reps": run.get("calib_reps"),
            "test_reps": run.get("test_reps"),
            "meter_unit": run.get("meter_unit"),
            "hold_s": run.get("hold_s"),
            "tighten_timeout_s": run.get("tighten_timeout_s"),
            "reverse_s": run.get("reverse_s"),
            "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        self._writer = RunWriter(self._rid, meta)
        self._emit("run_start", dict(meta, run_id=self._rid, file=self._writer.path))
        self._emit("progress", {"text": "正在准备控制器参数…"})
        self._log(f"自动化测试开始 [{run.get('mode_text')}] 站台={station.get('name')} "
                  f"型号={model.get('name')} 文件={self._writer.path}")
        result = {"run_id": self._rid, "mode": mode_text, "sequence": seq,
                  "samples": 0, "ok": 0, "ng": 0, "cmk": [], "linearity": None,
                  "file": self._writer.path}
        try:
            if "linearity" in seq:
                lin = run.get("linearity_targets") or run.get("targets") or []
                if not lin:
                    mod = run.get("model") or {}
                    lo = float(run.get("limit_lower") or mod.get("min_torque", 0.4))
                    hi = float(run.get("limit_upper") or mod.get("max_torque", 1.2))
                    if hi <= lo:
                        hi = lo + 1.0
                    rng = hi - lo
                    lin = [lo, lo + rng * 0.2, lo + rng * 0.5, lo + rng * 0.8, hi]
                run["linearity_targets"] = lin
            self._init_source_state(run)
            self._check_target_limits(run)
            self._prepare_controller(run)
            self._prev_count = self.client.read_record_count()
            self._stat_total = 0
            self._stat_ok = 0
            self._stat_invalid = 0
            self._curve_cov_sum = 0.0
            self._curve_cov_n = 0
            lin_pts = []
            for mode in seq:
                if self._run_stop:
                    break
                label = MODE_TEXT.get(mode, mode)
                if mode == "calib":
                    try:
                        self._do_calibration(run, result)
                    except CalibrationDataMissing as e:
                        if "aging" not in seq:
                            raise
                        # 无仪表峰值时不能拟合/写入补偿, 但控制器通讯正常,
                        # 校准单独结束, 后续老化改用控制器扭矩继续执行。
                        msg = (f"校准未完成: {e}；未写入补偿，"
                               "后续老化改用控制器扭矩")
                        self._emit("calib_failed", {"message": msg})
                        self._log(msg)
                        self._switch_source("ctrl", "校准无有效仪表峰值")
                elif mode == "aging":
                    targets = run.get("aging_targets") or run.get("targets") or []
                    counts = run.get("target_counts") or []
                    time_mode = run.get("aging_mode") == "time"
                    # 循环次数: 未勾选循环时按 1 轮执行; 勾选后整套老化参数循环 N 轮
                    loops = max(1, int(run.get("aging_loops", 1) or 1))
                    for lp in range(loops):
                        if self._run_stop:
                            break
                        round_txt = f" 第{lp + 1}/{loops}轮" if loops > 1 else ""
                        for idx, target in enumerate(targets):
                            if self._run_stop:
                                break
                            key = f"aging:l{lp}:t{idx}"
                            if time_mode:
                                secs = (float(counts[idx])
                                        if idx < len(counts) and counts[idx] > 0
                                        else 60.0)
                                self._emit_stage(
                                    key, "", f"{label}{round_txt} · 目标 "
                                             f"{target:.4g} N.m × {secs / 60.0:g} 分钟")
                                self._set_target(run, target)
                                self._prepare_target_meter(run, target)
                                vals = self._collect_time(
                                    run, target, secs, "老化", key)
                            else:
                                count = int(counts[idx]) if idx < len(counts) else 0
                                if count <= 0:
                                    count = max(1, int(run.get("aging_count", 100)))
                                self._emit_stage(
                                    key, "", f"{label}{round_txt} · 目标 "
                                             f"{target:.4g} N.m × {count}")
                                self._set_target(run, target)
                                self._prepare_target_meter(run, target)
                                vals = self._collect(run, target, count, "老化", key)
                            if self._run_stop:
                                break
                            # 按数据来源分段统计: 仪表段与控制器(离线)段绝不混算
                            by_src = {}
                            for v in vals:
                                if v.get("meter_nm") is not None:
                                    by_src.setdefault("meter", []).append(
                                        v["meter_nm"])
                                elif (v.get("source") == "ctrl"
                                      and v.get("use_nm") is not None):
                                    by_src.setdefault("ctrl", []).append(
                                        v["use_nm"])
                            for src, mvs in by_src.items():
                                self._emit("aging_result", {
                                    "target": target, "n": len(mvs),
                                    "source": src,
                                    "loop": lp + 1, "loops": loops,
                                    "mode": "time" if time_mode else "count",
                                    "mean": sum(mvs) / len(mvs),
                                    "max": max(mvs), "min": min(mvs)})
                elif mode == "linearity":
                    for idx, t in enumerate(run.get("linearity_targets") or []):
                        key = f"linearity:t{idx}"
                        self._emit_stage(key, "", f"{label} · 目标 {t:.4g} N.m")
                        self._set_target(run, t)
                        vals = self._collect(run, t, run.get("test_reps", 10), "线性度", key)
                        mv = [v["meter_nm"] for v in vals if v["meter_nm"] is not None]
                        mean = sum(mv) / len(mv) if mv else (
                            vals[0]["use_nm"] if vals else t)
                        lin_pts.append((t, mean))
                        self._emit("point", {"target": t, "mean": mean})
                    fit = linear_fit(lin_pts)
                    result["linearity"] = {"points": lin_pts, "fit": fit}
                    self._emit("linearity_result", result["linearity"])
                elif mode == "cmk":
                    targets = run.get("targets") or []
                    if not targets:
                        raise Atf6000Error("Cmk 测试未设置目标扭矩列表")
                    for idx, t in enumerate(targets):
                        key = f"cmk:t{idx}"
                        self._emit_stage(key, "", f"{label} · 目标 {t:.4g} N.m")
                        self._set_target(run, t)
                        cal = self._calibrate(run, t, key)
                        vals = self._collect(run, t, run.get("cmk_reps", 30), "Cmk", key)
                        mv = [v["meter_nm"] for v in vals if v["meter_nm"] is not None]
                        res = cmk_calc(mv, t, run.get("tolerance_pct", 5.0))
                        res = dict(res or {}, target=t, calib=cal)
                        result["cmk"].append(res)
                        self._emit("cmk_result", res)
                        if self._writer:
                            self._writer.write({"type": "cmk_result", "value": res})
            result.update(self._run_totals())
            if self._run_stop:
                result["stopped"] = True
                if self._writer:
                    self._writer.write({"type": "run_stopped", "value": result})
                self._emit("run_stopped", result)
                self._log(f"测试已停止 (已完成 {result['samples']} 个样品, "
                          f"OK={result['ok']} NG={result['ng']})")
            else:
                if self._writer:
                    self._writer.write({"type": "run_end", "value": result})
                self._emit("run_end", result)
                self._log(f"自动化测试完成: {result['samples']} 个样品, "
                          f"OK={result['ok']} NG={result['ng']}")
        except StopRun:
            self._safe_stop_machine()
            result.update(self._run_totals())
            result["stopped"] = True
            if self._writer:
                self._writer.write({"type": "run_stopped", "value": result})
            self._emit("run_stopped", result)
            self._log("测试已停止")
        except MeterLost as e:
            self._safe_stop_machine()
            result.update(self._run_totals())
            result["aborted"] = f"仪表通讯失败: {e}"
            if self._writer:
                self._writer.write({"type": "run_aborted", "value": result})
            self._emit("run_error", {"message": f"仪表通讯失败: {e}", "run_id": self._rid})
            self._log(f"测试中止: 仪表通讯失败 {e}")
        except (Atf6000CommError, Atf6000Error) as e:
            self._safe_stop_machine()
            result.update(self._run_totals())
            result["aborted"] = f"控制器通讯失败: {e}"
            if self._writer:
                self._writer.write({"type": "run_aborted", "value": result})
            self._emit("run_error", {"message": f"控制器通讯失败: {e}", "run_id": self._rid})
            self._log(f"测试中止: 控制器通讯失败 {e}")
        except Exception as e:
            self._safe_stop_machine()
            result.update(self._run_totals())
            result["aborted"] = str(e)
            if self._writer:
                self._writer.write({"type": "run_aborted", "value": result})
            self._emit("run_error", {"message": str(e), "run_id": self._rid})
            self._log(f"测试异常: {e}")
        finally:
            if self._writer:
                try:
                    self._writer.close()
                except Exception:
                    pass
            self._writer = None
            self._run_cfg = None
            self._run_active = False
            self._run_stop = False
            self._current_target = None
            self._strict_meter = False

    def _run_totals(self):
        """批次统计汇总: 正常结束 / 手动停止 / 异常中止都用同一口径。
        来源(仪表/控制器)分段汇总单独给出, 不混算。"""
        cov = (self._curve_cov_sum / self._curve_cov_n) if self._curve_cov_n else 0.0
        segs = [dict(s) for s in self._src_segments]
        if segs:
            segs[-1]["to_seq"] = max(segs[-1].get("from_seq", 1), self._seq)
        by_src = {k: dict(v) for k, v in (self._stat_by_src or {}).items()}
        offline_n = by_src.get("ctrl", {}).get("samples", 0)
        return {"samples": self._stat_total,
                "ok": self._stat_ok,
                "ng": self._stat_total - self._stat_ok,
                "invalid": self._stat_invalid,
                "curve_coverage": round(cov, 4),
                "by_source": by_src,
                "segments": segs,
                "offline_samples": offline_n,
                "ended": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

    def _init_source_state(self, run):
        """每次测试开始重置数据来源状态: 仪表在线=正常模式, 否则离线模式"""
        offline = bool(run.get("meter_offline"))
        self._src = "ctrl" if offline else "meter"
        self._src_segments = [{
            "source": self._src, "from_seq": 1,
            "reason": run.get("meter_offline_reason")
            or ("启动时仪表未连接(离线模式)" if offline else "仪表在线")}]
        self._stat_by_src = {"meter": {"samples": 0, "ok": 0},
                             "ctrl": {"samples": 0, "ok": 0}}
        self._meter_miss_n = 0
        self._meter_hit_n = 0
        self._meter_down_since = None
        self._meter_online_since = None
        self._meter_prompted = False
        self._strict_meter = False
        if offline:
            self._log("离线模式: 本次未使用扭矩测试仪, 只记录控制器扭矩, "
                      "判定用控制器自带的 OK/NG(±精度%), 不做校准也不写 Kp/Kb")
            self._emit("offline_mode", {"on": True})

    def _check_target_limits(self, run):
        """老化目标必须落在可用量程内(在线时受测试仪有效量程 80%FS 限制)"""
        model = run.get("model") or {}
        hi_model = float(model.get("max_torque") or 0) or None
        hi_eff = hi_model
        if not run.get("meter_offline"):
            fs = station_store.meter_full_scale_nm(
                (self._meter_info() or {}).get("model"))
            if fs:
                hi_eff = min(hi_model, 0.95 * fs) if hi_model else 0.95 * fs
        if not hi_eff:
            return
        for t in (run.get("aging_targets") or []):
            if float(t) > hi_eff + 1e-9:
                raise Exception(
                    f"老化目标 {float(t):g} N.m 超出可用量程"
                    f"(≤ {hi_eff:.4g} N.m), 无法测试")

    def _meter_info(self):
        fn = self.hooks.get("meter_info")
        if not fn:
            return None
        try:
            info = fn()
        except Exception:
            return None
        return info if isinstance(info, dict) else None

    def _meter_online_now(self):
        fn = self.hooks.get("meter_online")
        if not fn:
            return True
        try:
            return bool(fn())
        except Exception:
            return True

    def _switch_source(self, src, reason, target=None):
        """切换数据来源(仪表 <-> 控制器), 记录分段并提示一次"""
        if src == self._src:
            return
        old = self._src
        seq = self._seq + 1
        if self._src_segments:
            self._src_segments[-1]["to_seq"] = max(1, seq - 1)
        self._src = src
        self._src_segments.append({"source": src, "from_seq": seq,
                                   "reason": reason})
        self._meter_miss_n = 0
        self._meter_hit_n = 0
        self._meter_down_since = None
        self._meter_online_since = None
        text = ("仪表已恢复, 从下一颗起切回仪表实测数据"
                if src == "meter"
                else f"{reason or '仪表数据不可用'}, 从下一颗起改用控制器扭矩")
        self._log(text)
        self._emit("source_switch", {"from": old, "to": src, "seq": seq,
                                     "reason": reason, "text": text})
        if src == "meter" and self.hooks.get("prepare_meter"):
            try:
                self.hooks["prepare_meter"](target or 1.0,
                                            (self._run_cfg or {}).get("meter_unit"))
            except TypeError:
                try:
                    self.hooks["prepare_meter"](target or 1.0)
                except Exception:
                    pass
            except Exception:
                pass

    def _safe_stop_machine(self):
        try:
            if self.connected and self.client:
                self.client.stop()
        except Exception:
            pass

    def _prepare_controller(self, run):
        self.client.write_register(55, 0)      # 运行程序来源: RS485
        self.client.write_register(52, 1)      # 启动方式: RS485
        self.client.write_register(27, int(run.get("program", 0)))
        self._current_target = None
        try:
            self.client.clear_alarm()
        except Exception:
            pass
        hooks = self.hooks
        if self._src == "ctrl":
            return                         # 离线模式: 不操作仪表
        if hooks.get("prepare_meter"):
            targets = (run.get("targets") or run.get("linearity_targets") or [1.0])
            try:
                hooks["prepare_meter"](targets[0], run.get("meter_unit"))
            except TypeError:
                hooks["prepare_meter"](targets[0])
            except Exception as e:
                self._log(f"仪表准备失败: {e}")

    def _emit_stage(self, key, parent, text):
        self._emit("stage", {"key": key, "parent": parent, "text": text})

    def _prepare_target_meter(self, run, target):
        """每个目标开始前重设仪表触发值(目标25%)并清零, 避免小目标低于上一目标的触发值而无读数"""
        if self._src == "ctrl":
            return                         # 离线模式: 不操作仪表
        if not self.hooks.get("prepare_meter"):
            return
        try:
            self.hooks["prepare_meter"](target, run.get("meter_unit"))
        except TypeError:
            try:
                self.hooks["prepare_meter"](target)
            except Exception:
                pass
        except Exception:
            pass

    def _set_target(self, run, target, limit_pct=None, stage=None):
        """下发目标扭矩; 控制器上下限按方案里的设定:
          · 校准/复测阶段用「上下限±%」(calib_limit_pct, 默认 20%);
          · 老化等判定阶段用「精度%」(tolerance_pct)。
        这样控制器写入的上限/下限与方案参数一致, 不会把校准上下限写成判定精度。"""
        if limit_pct is None:
            if stage in ("校准", "复测"):
                limit_pct = float(run.get("calib_limit_pct") or 0) \
                    or float(run.get("tolerance_pct", 5.0) or 5.0)
            else:
                limit_pct = float(run.get("tolerance_pct", 5.0) or 5.0)
        if (self._current_target is not None
                and abs(self._current_target - target) < 1e-9
                and self._current_limit_pct is not None
                and abs(float(self._current_limit_pct) - float(limit_pct)) < 1e-9):
            return
        self.client.set_program_target(
            int(run.get("program", 0)), float(target),
            tol_pct=limit_pct,
            auto_limits=run.get("auto_limits", True),
            speed=run.get("speed"), angle=run.get("angle"))
        self._current_target = float(target)
        self._current_limit_pct = float(limit_pct)
        self._emit("log", f"已下发目标扭矩 {target:.4f} N.m "
                          f"(程序 {run.get('program')}, 上下限 ±{float(limit_pct):g}%)")
        # 读回校验: 控制器没接受写入(程序号无效/参数锁定)时立即提示,
        # 避免界面显示新目标、控制器却仍按旧目标拧紧
        try:
            prog = int(run.get("program", 0))
            back = self.client.read_program_params(prog)
            bt = float(back.get("target_nm") or 0.0)
            bu = float(back.get("upper_nm") or 0.0)
            bl = float(back.get("lower_nm") or 0.0)
            tol_nm = max(0.02, abs(float(target)) * 0.02)
            if bt and abs(bt - float(target)) > tol_nm:
                self._log(f"警告: 程序{prog} 目标读回 {bt:.3f} N.m, 与下发的 "
                          f"{float(target):.3f} N.m 不一致, 控制器没有接受这次写入"
                          f"(请检查程序号是否正确/参数是否被锁定)")
            elif run.get("auto_limits", True) and float(limit_pct) > 0:
                exp_u = float(target) * (1.0 + float(limit_pct) / 100.0)
                exp_l = float(target) * (1.0 - float(limit_pct) / 100.0)
                if (bu and abs(bu - exp_u) > tol_nm) or (bl and abs(bl - exp_l) > tol_nm):
                    self._log(f"警告: 程序{prog} 上下限读回 {bu:.3f}/{bl:.3f} N.m, "
                              f"与目标±{float(limit_pct):g}% 不一致")
        except Exception:
            pass

    def _read_compensation(self):
        """读控制器当前线性补偿; 读失败返回 None"""
        try:
            kp, b = self.client.read_factor()
            return int(kp), int(b)
        except Exception as e:
            self._log(f"读取控制器线性补偿失败: {e}")
            return None

    def _factor_unit(self):
        """摩擦补偿寄存器(674)跟随控制器的扭矩单位"""
        return UNIT_NAMES.get(int(getattr(self.client, "unit", 1) or 0), "")

    def _do_calibration(self, run, result):
        """扭矩校准 v2: 有效区间内 5 点(10/25/50/75/90%)× 每点 N 颗(单轮,
        采完即写) → 实测均值对设定值线性拟合 → 门限校验 → 写 Kp/Kb
        → 同 5 点各 5 颗强制复测验证, 超差保留新补偿并继续测试。"""
        label = MODE_TEXT["calib"]
        fi = self._meter_info()
        manual = (str(run.get("calib_mode") or "auto") == "manual")
        plan = station_store.calib_plan(
            run.get("model"), (fi or {}).get("model"),
            run.get("calib_targets") if manual else None)
        if plan.get("error"):
            self._emit("calib_failed", {"message": plan["error"]})
            raise Exception("扭矩校准无法进行: " + plan["error"])
        if self._src == "ctrl":
            msg = "离线模式(扭矩测试仪未连接)不能进行扭矩校准"
            self._emit("calib_failed", {"message": msg})
            raise Exception(msg)
        points = plan["points"]
        reps = max(1, int(run.get("calib_reps") or CALIB_REPS_PER_POINT))
        tol = 0.0          # 校准容差已取消: 只记录残差, 不再作为拦截条件
        self._log(("校准计划(手动点位): " if manual else "校准计划(自动按量程): ")
                  + f"仪表 {fi.get('model')} 满量程 {plan['fs']:g} N.m, "
                  f"区间 {plan['lo']:.4g} ~ {plan['hi']:.4g} N.m, 点位 "
                  + ", ".join(f"{p:g}" for p in points)
                  + f"; 每点 {reps} 颗(采完即拟合写入补偿)")
        for n in plan["notes"]:
            self._log("校准提示: " + n)
        self._emit("calib_plan", dict(plan, reps=reps, tol_pct=tol,
                                      meter=(fi or {}).get("model")))
        self._emit_stage("calib", "",
                         f"{label} · {len(points)} 点 × {reps} 颗")
        # 1) 单轮采点 (低→高): 采完立刻拟合、写补偿, 再用同点位复测验证
        collected = {p: [] for p in points}
        rows = []
        self._strict_meter = True
        try:
            for idx, target in enumerate(points):
                if self._run_stop:
                    raise StopRun()
                key = f"calib:p{idx}"
                self._emit_stage(
                    key, "", f"{label} {idx + 1}/{len(points)} · "
                             f"目标 {target:.4g} N.m × {reps}")
                self._set_target(run, target, stage="校准")
                self._prepare_target_meter(run, target)
                vals = self._collect(run, target, reps, "校准", key)
                if self._run_stop:
                    raise StopRun()
                mv = [v["meter_nm"] for v in vals
                      if v.get("meter_nm") is not None]
                mean = sum(mv) / len(mv) if mv else None
                dev = ((mean - target) / target * 100.0
                       if (mean is not None and target) else None)
                collected[target].extend(mv)
                row = {"target": target, "mean": mean, "n": len(mv),
                       "dev_pct": dev, "round": 1}
                rows.append(row)
                self._emit("calib_point", row)
                self._log(f"校准 设定 {target:.4f} N.m: 实测均值 "
                          f"{'-' if mean is None else f'{mean:.4f}'} "
                          f"({len(mv)}/{reps} 颗)")
            total_n = sum(len(v) for v in collected.values())
            self._log(f"校准采点完成, 共 {total_n} 颗; 立即拟合并写入控制器补偿(71/72)")
        finally:
            self._strict_meter = False
        # 2) 拟合与门限 (每点用该点全部实测值求均值)
        pts, summary = [], []
        for target in points:
            mv = collected[target]
            mean = sum(mv) / len(mv) if mv else None
            if mean is None:
                # 单点没采到仪表峰值(低扭矩点常见)不推翻整套校准, 跳过该点
                self._log(f"校准点 {target:g} N.m 没有仪表数据, 已跳过")
                self._emit("calib_point", {"target": target, "mean": None,
                                           "n": 0, "dev_pct": None})
                continue
            pts.append((mean, target))
            summary.append({"target": target, "mean": mean, "n": len(mv),
                            "dev_pct": (mean - target) / target * 100.0})
        if len(pts) < 3:
            msg = (f"校准失败: 只有 {len(pts)} 个校准点拿到仪表数据"
                   "(至少需要 3 个), 未写入补偿; 请检查仪表峰值触发/接线后重试")
            self._emit("calib_failed", {"message": msg})
            raise Exception(msg)
        if len(pts) < len(points):
            self._log(f"注意: {len(points) - len(pts)} 个校准点无仪表数据, "
                      f"本次用 {len(pts)} 个点拟合")
        fit = linear_fit(pts)
        if not fit:
            msg = "校准失败: 有效校准点不足, 不能拟合线性补偿"
            self._emit("calib_failed", {"message": msg})
            raise Exception(msg)
        kp, kb = fit["slope"], fit["intercept"]
        # 残差只记录/提示, 不再作为门限拦截写入(校准容差已取消)
        resid = []
        for idx, (mean, target) in enumerate(pts):
            pred = kp * mean + kb
            r = abs(pred - target) / target * 100.0
            resid.append(r)
            summary[idx]["resid_pct"] = r
        max_resid = max(resid)
        kb_pct_fs = (abs(kb) / plan["fs"] * 100.0) if plan["fs"] else 999.0
        self._log("线性补偿拟合(实测→设定): 设定 = "
                  f"{kp:.6f}×实测 {kb:+.6f} N.m  "
                  f"(R²={fit['r2']:.5f}, 最大残差 {max_resid:.3f}%)")
        self._log("拟合点: " + " | ".join(
            f"设定{r['target']:g}→实测{r['mean']:.4f}"
            f"(残差{r['resid_pct']:.2f}%, {r['n']}颗)"
            for r in summary))
        fails = []
        if fit["r2"] < CALIB_R2_MIN:
            fails.append(f"R²={fit['r2']:.5f} < {CALIB_R2_MIN}")
        if not (CALIB_KP_RANGE[0] <= kp <= CALIB_KP_RANGE[1]):
            fails.append(f"Kp={kp:.4f} 超出合理范围 {CALIB_KP_RANGE[0]}~{CALIB_KP_RANGE[1]}")
        elif not (CALIB_KP_WARN[0] <= kp <= CALIB_KP_WARN[1]):
            self._log(f"提示: Kp={kp:.4f} 偏离 1.0 较多, 属电批系统性偏差, "
                      f"仍会写入补偿; 若偏差持续变大, 建议换小量程测试仪")
        if kb_pct_fs > CALIB_KB_MAX_PCT_FS:
            fails.append(f"|Kb|={abs(kb):.4f} N.m 超过满量程的 {CALIB_KB_MAX_PCT_FS:g}%")
        result["calibration"] = {
            "points": pts, "rows": summary, "fit": fit, "kp": kp, "kb": kb,
            "plan": plan, "reps": reps, "tol_pct": tol,
            "max_resid_pct": max_resid, "meter": (fi or {}).get("model"),
            "retest": [], "written": False, "reverted": False}
        if fails:
            msg = "校准失败, 未写入补偿: " + "; ".join(fails)
            self._emit("calib_failed", {"message": msg, "reasons": fails,
                                        "rows": summary})
            raise Exception(msg + " —— 测试已停止")
        # 3) 写补偿前记录原值(读不到按 1.0 / 0 作为回退值)
        old = self._read_compensation()
        old_kp, old_b = old if old else (1000, 0)
        result["calibration"].update({"old_kp": old_kp, "old_b": old_b})
        self._log(f"控制器原补偿: Kp={old_kp / 10.0:.1f}%  "
                  f"Kb={old_b / 1000.0:.3f}{self._factor_unit()}"
                  + ("" if old else " (读取失败, 按 1.0/0 作回退值)"))
        if not run.get("write_comp", True):
            result["calibration"]["written"] = False
            self._emit("calibration_result", result["calibration"])
            self._log("已按用户设置跳过写入补偿与强制复测")
            return
        wrote = self._cmd_write_compensation(kp, kb)
        result["calibration"]["written"] = bool(wrote)
        if not wrote:
            # 拟合数据是对的但控制器没接受: 必须明确告知并停止, 不能假装已写入
            msg = ("校准拟合通过, 但补偿没有写入控制器(写入失败或读回不一致), "
                   "已停止测试, 请检查控制器连接后重试")
            self._emit("calib_failed", {"message": msg,
                                        "reasons": ["补偿写入未生效"]})
            self._emit("calibration_result", result["calibration"])
            raise Exception(msg)
        back = self._read_compensation()
        if back:
            result["calibration"]["written_raw"] = (int(back[0]), int(back[1]))
            self._log(f"补偿回读: 71 Kp={back[0]}(= {back[0] / 10.0:.1f}%)  "
                      f"72 Kb={back[1]}(= {back[1] / 1000.0:.3f}"
                      f"{self._factor_unit()})")
        # 写入后给控制器一点时间生效, 再做强制复测
        time.sleep(0.8)
        # 再核对一次: 有的控制器会在若干秒后把参数改回, 必须能看出来
        chk = self._read_compensation()
        exp = getattr(self, "_last_comp_raw", None)
        if chk and exp and (abs(chk[0] - exp[0]) > 1 or abs(chk[1] - exp[1]) > 1):
            self._log(f"警告: 控制器在写入后把补偿改回了 71={chk[0]} 72={chk[1]}, "
                      f"期望 71={exp[0]} 72={exp[1]}")
        # 4) 强制复测: 同 5 点各 5 颗, 逐点偏差不超过该点残差门限
        retest, retest_ok = [], True
        self._strict_meter = True
        try:
            # 只复测参与拟合的点(没有仪表数据的低扭矩点不复测)
            for idx, target in enumerate([p[1] for p in pts]):
                if self._run_stop:
                    raise StopRun()
                # 复测门限改用方案里的判定精度(±%), 校准容差已取消
                lim = float(run.get("tolerance_pct", 5.0) or 5.0)
                key = f"calib:rt{idx}"
                self._emit_stage(
                    key, "", f"{label} 强制复测 · 目标 {target:.4g} N.m "
                             f"× {CALIB_RETEST_REPS}")
                self._set_target(run, target, stage="复测")
                self._prepare_target_meter(run, target)
                vals = self._collect(run, target, CALIB_RETEST_REPS, "复测", key)
                mv = [v["meter_nm"] for v in vals
                      if v.get("meter_nm") is not None]
                mean = sum(mv) / len(mv) if mv else None
                dev = ((mean - target) / target * 100.0
                       if (mean is not None and target) else None)
                ok = (dev is not None and abs(dev) <= lim)
                row = {"target": target, "mean": mean, "n": len(mv),
                       "dev_pct": dev, "ok": ok, "limit_pct": lim}
                retest.append(row)
                retest_ok = retest_ok and ok
                self._emit("calib_retest", row)
                self._log(f"复测 设定 {target:.4f} N.m: 实测均值 "
                          f"{'-' if mean is None else f'{mean:.4f}'} "
                          f"偏差 {'-' if dev is None else f'{dev:+.2f}%'} "
                          f"(门限 ±{lim:.2f}%) -> {'通过' if ok else '超差'}")
        finally:
            self._strict_meter = False
        result["calibration"]["retest"] = retest
        result["calibration"]["retest_ok"] = bool(retest_ok)
        if not retest_ok:
            # 复测超差不回退补偿: 用户要求校准系数必须保留,
            # 否则会出现"校准完成却读不到系数"(被自动回退)的问题。
            bad = []
            for r in retest:
                if r["ok"]:
                    continue
                d = r.get("dev_pct")
                bad.append(f"{r['target']:g}N.m "
                           + ("-" if d is None else f"{d:+.2f}%"))
            msg = ("强制复测超差(" + "; ".join(bad) + "), 已保留新补偿(不回退), "
                   "继续测试; 请检查仪表峰值、夹具或工艺是否变化")
            self._log("警告: " + msg)
            self._emit("calib_retest_failed", {"message": msg, "retest": retest})
        self._emit("calibration_result", result["calibration"])
        if retest_ok:
            self._log(f"扭矩校准通过并已写入补偿: Kp={kp:.6f} Kb={kb:+.6f}, "
                      f"复测 {len(retest)} 点全部在判定精度 ±{float(run.get('tolerance_pct', 5.0) or 5.0):g}% 内")

    def _calibrate(self, run, target, parent):
        tol_abs = target * float(run.get("calib_tol_pct", 1.0)) / 100.0
        reps = max(1, int(run.get("calib_reps", 5)))
        cur = target
        last = None
        for it in range(1, max(1, int(run.get("calib_max_iter", 6))) + 1):
            vals = []
            for i in range(reps):
                s = self._run_sample(run, cur, "校准", parent)
                if s["meter_nm"] is not None:
                    vals.append(s["meter_nm"])
            if not vals:
                raise MeterLost("校准未收到仪表数据")
            mean = sum(vals) / len(vals)
            dev = (mean - target) / target * 100.0 if target else 0.0
            ok = abs(mean - target) <= tol_abs
            self._emit("calib_step", {"parent": parent, "iter": it, "target": cur,
                                      "mean": mean, "dev_pct": dev, "ok": ok,
                                      "reps": len(vals)})
            self._log(f"校准第{it}轮: 目标={cur:.4f} 实测均值={mean:.4f} "
                      f"偏差={dev:+.2f}% -> {'完成' if ok else '继续调整'}")
            last = {"iter": it, "target": cur, "mean": mean, "dev_pct": dev, "ok": ok}
            if ok:
                return last
            if mean <= 1e-9:
                break
            ratio = target / mean
            ratio = max(0.70, min(1.30, ratio))
            new_t = cur * ratio
            model = run.get("model") or {}
            lo = float(model.get("min_torque", 0.0) or 0.0)
            hi = float(model.get("max_torque", target * 3) or target * 3)
            new_t = max(lo, min(hi, new_t))
            if abs(new_t - cur) < 1e-5:
                break
            cur = new_t
            self._current_target = None
            self._set_target(run, cur)
        return last or {"ok": False}

    def _collect(self, run, target, count, stage, parent):
        vals = []
        count = max(1, int(count))
        for i in range(count):
            self._check_stop(graceful=True)
            if self._run_stop:
                break
            s = self._run_sample(run, target, stage, parent)
            vals.append(s)
            self._emit("progress", {"done": i + 1, "total": count,
                                    "text": f"{stage} 目标 {target:g} N.m "
                                            f"{i + 1}/{count}"})
        return vals

    def _collect_time(self, run, target, seconds, stage, parent):
        """按时间老化(用户确认): 在设定时长内重复完整的锁附→等待→反转循环。
        每个循环照常记录一颗样品; 时间到、收到停止或断线时结束。
        单次循环本身包含 10s 拧紧超时保护, 不会无限等待。"""
        vals = []
        seconds = max(0.1, float(seconds))
        end = time.monotonic() + seconds
        i = 0
        while not self._run_stop:
            self._check_stop(graceful=True)
            remain = end - time.monotonic()
            if remain <= 0:
                break
            i += 1
            vals.append(self._run_sample(run, target, stage, parent))
            remain = max(0.0, end - time.monotonic())
            left_txt = (f"{remain:.0f} 秒" if remain < 60
                        else f"{remain / 60.0:.1f} 分钟")
            self._emit("progress", {
                "done": int(seconds - remain), "total": max(1, int(seconds)),
                "text": f"{stage} 目标 {target:g} N.m 按时间运行, "
                        f"剩余 {left_txt} (已完成 {i} 颗)"})
        return vals

    def _summarize(self, vals):
        n = len(vals)
        ok = sum(1 for v in vals if v.get("judge") == "OK")
        return n, ok, n - ok

    # ---------------- 单次锁附 ----------------
    def _save_curve(self, run, seq, target):
        """把本颗螺丝的拧紧曲线写入单独 CSV: runs/curve_<run_id>.csv。
        曲线数据量大, 不塞进 JSONL; 样本记录里只保存文件引用与覆盖率。"""
        if not run.get("curve_save", True):
            return None
        curve = self._live_curve
        tor = curve["torque"]
        n = len(tor)
        if n <= 0:
            return None
        folder = os.path.join(app_dir(), "runs")
        path = os.path.join(folder, f"curve_{self._rid}.csv")
        new_file = not os.path.exists(path)
        ang = curve["angle"]
        spd = curve["speed"]
        try:
            with open(path, "a", encoding="utf-8", newline="") as f:
                if new_file:
                    f.write("run_id,seq,target_nm,index,torque_nm,angle,speed\n")
                for i in range(n):
                    a = ang[i] if i < len(ang) else ""
                    s = spd[i] if i < len(spd) else ""
                    f.write(f"{self._rid},{seq},{target:.4f},{i},"
                            f"{tor[i]:.4f},{a},{s}\n")
        except Exception as e:
            self._log(f"曲线保存失败: {e}")
            return None
        total = max(self._curve_points, n)
        return {"schema": 1, "file": os.path.basename(path), "points": n,
                "controller_points": total,
                "coverage": round(n / float(total), 4) if total else 0.0,
                "source": self._curve_mode}

    def _run_sample(self, run, target, stage, parent):
        self._check_stop()
        target = float(target)
        # 拧紧超时保护: 正转超过该时间仍未锁附完成 -> 判超时并停止
        timeout = float(run.get("tighten_timeout_s",
                                run.get("fasten_timeout_s", 10.0)) or 10.0)
        # 仪表必须在线 (离线模式下不等待仪表, 只用控制器数据)
        offline = (self._src == "ctrl")
        if not offline:
            online = True
            if self.hooks.get("meter_online"):
                try:
                    online = bool(self.hooks["meter_online"]())
                except Exception:
                    online = True
            if not online:
                # 上一颗就没读到仪表时只等 1 秒, 避免每颗都卡住影响老化节奏
                self._wait_meter(run, target,
                                 timeout=1.0 if self._meter_down else 6.0)
        # 清掉历史仪表读数, 避免串样
        try:
            while True:
                self.meter_q.get_nowait()
        except queue.Empty:
            pass
        old_count = self._prev_count
        # 启动前必须确认上一轮已经结束(锁附结束后控制器会锁存 state=2/3),
        # 否则新的启动沿会被控制器忽略 -> 表现为"只拧紧一次后面就不动了"
        try:
            self._wait_stopped(2.0)
            prev_state = int(self.client.read_status().get("state", -1))
        except Exception as e:
            self._mark_lost(e)
            self._recover(run, target)
            return self._run_sample(run, target, stage, parent)
        time.sleep(0.15)          # 停止到再启动之间的换向间隔
        # 启动
        self._reset_live_curve()  # 本颗螺丝的曲线从控制器采样重新开始
        try:
            self.client.start(program=int(run.get("program", 0)), direction=0)
        except Exception as e:
            self._mark_lost(e)
            self._recover(run, target)
        t0 = time.monotonic()
        last_start_t = t0
        retrigger = 0
        trace = []
        trace_ang = []
        trace_spd = []
        meter_row = None
        st = None
        seen_running = False
        completed = False
        completed_at = None
        last_cnt_t = 0.0
        last_keys_t = 0.0
        # 拧紧完成后继续补采的时长: 让曲线尾部(峰值回落/回弹)完整记录。
        # 曲线改为从控制器曲线缓冲增量拉取后, 先等"剩余点拉满且点数稳定",
        # tail_s 只作上限, 默认 0.3s; 再给 1.5s 硬上限防止点数一直增长卡住。
        try:
            tail_s = max(0.0, float(run.get("curve_tail_s", 0.3)))
        except Exception:
            tail_s = 0.3
        try:
            self._curve_poll_s = max(0.01, float(run.get("curve_poll_ms", 50)) / 1000.0)
        except Exception:
            self._curve_poll_s = 0.05
        # 采样周期: 尽可能快(默认 2ms), 采集点更密, 曲线更平滑
        sample_dt = max(0.0, float(run.get("sample_dt", 0.002) or 0.002))
        stop_notified = False
        while time.monotonic() - t0 < timeout:
            self._check_stop(graceful=True)
            if self._run_stop and not stop_notified:
                # 人工停止: 不中断本次拧紧, 等本次拧紧+拧松完成后再停
                self._emit("log", "收到停止请求: 完成本次拧紧+拧松后停止")
                stop_notified = True
            loop_t = time.monotonic()
            # 拧紧已完成 -> 收尾: 剩余点拉满且点数稳定后退出;
            # 逐点轮询模式按 tail_s 退出; tail_s+1.5 为硬上限
            if completed and completed_at is not None:
                if loop_t - completed_at >= tail_s + 1.5:
                    break
                if loop_t - completed_at >= tail_s and (
                        self._curve_settled() or self._curve_mode != "buffer"):
                    break
            try:
                # 曲线采样用轻量接口(只读 22 个寄存器), 采样率更高
                st = self._curve_read()
            except Exception as e:
                self._mark_lost(e)
                self._recover(run, target)
                return self._run_sample(run, target, stage, parent)
            self._live_curve_step(st, tail=completed)
            trace.append(round(float(st.get("torque_nm") or 0), 4))
            trace_ang.append(int(st.get("angle") or 0))
            trace_spd.append(int(st.get("speed") or 0))
            if not completed:
                try:
                    row = self.meter_q.get_nowait()
                    if row:
                        meter_row = row      # 始终保留最新峰值
                except queue.Empty:
                    pass
            if not completed:
                state = int(st.get("state", -1))
                if state == 1:
                    seen_running = True
                # 判定完成: 1) 控制器记录条数增加(最可靠, 不受状态锁存影响)
                if loop_t - last_cnt_t > 0.25:
                    last_cnt_t = loop_t
                    try:
                        cnt = self.client.read_record_count()
                    except Exception:
                        cnt = None
                    if cnt is not None and cnt != old_count:
                        completed = True
                        completed_at = time.monotonic()
                    # 仍未启动: 控制器可能忽略了这次启动沿, 重新下发一次
                    elif (not seen_running and retrigger < 3 and state in (0, 2, 3)
                          and time.monotonic() - last_start_t > 1.0):
                        retrigger += 1
                        last_start_t = time.monotonic()
                        self._emit("log", f"控制器未启动本次锁附, 重新下发启动信号"
                                          f"(第 {retrigger} 次)")
                        try:
                            self.client.start(program=int(run.get("program", 0)),
                                              direction=0)
                        except Exception as e:
                            self._mark_lost(e)
                            self._recover(run, target)
                # 2) 出现过运行中, 之后进入 OK/NG/告警 或回到就绪
                if not completed and seen_running and state in (2, 3, 4, 0):
                    completed = True
                    completed_at = time.monotonic()
                # 3) 状态相对启动前发生了变化(极快的锁附可能采不到运行中)
                if not completed and state in (2, 3, 4) and state != prev_state:
                    completed = True
                    completed_at = time.monotonic()
                # 门槛键值不需要每点都读, 每 0.3 秒读一次即可
                if loop_t - last_keys_t > 0.3:
                    last_keys_t = loop_t
                    self._read_keys()
            else:
                # 尾部补采阶段: 只采曲线; 仪表行必须保留(可能就是本颗最终峰值)
                try:
                    row = self.meter_q.get_nowait()
                    if row:
                        meter_row = row
                except queue.Empty:
                    pass
            cost = time.monotonic() - loop_t
            if sample_dt > cost:
                time.sleep(sample_dt - cost)
        # 收尾: 再拉一次曲线缓冲, 把停止瞬间写入缓冲的最后几个点补全
        try:
            if self._live_running:
                self._live_curve_step(st if st is not None else self._curve_read(),
                                      tail=True)
        except Exception:
            pass
        # 兜底: 本颗点数与开颗时完全相同(控制器可能没重置点数, 新曲线不可见),
        # 整条重读一次, 确保保存的是这一颗的曲线
        if (self._curve_mode == "buffer" and self._curve_points > 0
                and self._curve_points == self._curve_baseline):
            self._curve_reload_full()
        # 释放启动信号并等控制器退出运行态, 否则下一次启动会被忽略
        self._safe_stop_machine()
        self._wait_stopped(1.0)
        time.sleep(0.25)
        # 等控制器记录更新
        rec = None
        for _ in range(4):
            try:
                rec = self.client.read_record()
            except Exception as e:
                self._mark_lost(e)
                self._recover(run, target)
                return self._run_sample(run, target, stage, parent)
            if rec and rec.get("count") != old_count:
                break
            time.sleep(0.15)
        if rec:
            self._prev_count = rec.get("count", self._prev_count)
        # 读取本颗锁附完成时的电批温度(用于曲线温度折线)
        temp_c = None
        try:
            info = self.client.read_system_info()
            self._last_sys_info = info
            temp_c = info.get("temperature")
        except Exception:
            temp_c = (self._last_sys_info or {}).get("temperature")
        # 拧紧已结束: 先等 hold_s, 再反转拧松; 拧松做完之后才读仪表峰值并清零,
        # 这样读到的一定是拧紧锁存的峰值, 不会混入拧松(反转)的数据
        hold_s = max(0.0, float(run.get("hold_s", 0.5) or 0.0))
        if completed and hold_s > 0:
            self._emit("progress", {"text": f"锁附OK, 等待 {hold_s:g}s 后反转"})
            end = time.monotonic() + hold_s
            while time.monotonic() < end:
                self._check_stop(graceful=True)
                if self._run_stop:
                    break
                time.sleep(0.05)
        self._reverse_screw(run, run.get("reverse_s", 2.0))
        # 等仪表峰值: 先用仪表页面当前峰值(马上可取), 取不到再等记录行
        meter_nm = None
        if not offline:
            if meter_row is None and self.hooks.get("auto_meter"):
                try:
                    hook_nm = self.hooks["auto_meter"]()
                except Exception:
                    hook_nm = None
                if hook_nm is not None and float(hook_nm) > 0:
                    meter_row = {"ncm": float(hook_nm) * 100.0,
                                 "source": "peak_hook"}
            if meter_row is None:
                meter_row = self._wait_meter_row(
                    3.0 if self._strict_meter else 2.0)
            if meter_row is None and self.hooks.get("auto_meter"):
                # 峰值锁存可能比记录行晚一点, 再探一次仪表当前峰值
                try:
                    hook_nm = self.hooks["auto_meter"]()
                except Exception:
                    hook_nm = None
                if hook_nm is not None and float(hook_nm) > 0:
                    meter_row = {"ncm": float(hook_nm) * 100.0,
                                 "source": "peak_hook"}
            if meter_row is not None:
                ncm = meter_row.get("ncm")
                if ncm is not None:
                    meter_nm = float(ncm) / 100.0
            if meter_nm is None:
                online = self._meter_online_now()
                if not online:
                    # 老化阶段只短暂等一下, 不等满 6 秒, 保证测试节奏不被打断
                    self._wait_meter(run, target,
                                     6.0 if self._strict_meter else 2.0)
                    online = self._meter_online_now()
                if self._strict_meter:
                    # 校准阶段某颗没读到峰值: 不弹框、不中止整套校准,
                    # 只把这一颗记为无效(拟合时会跳过), 继续采下一颗。
                    reason = ("控制器已锁附完成，但仪表在线且无峰值扭矩"
                              "(可能电批未实际输出扭矩、触发值过高或峰值被提前清零)"
                              if online else "仪表通讯中断，本颗无实测值")
                    self._log(f"提示: {reason}; 本颗不计入校准")
                    self._meter_down = not online
                else:
                    # 老化阶段: 仪表没读数/断线只做提示, 不弹模态框、不中断测试;
                    # 仪表恢复连接后自动照常记录(不再需要人工确认)
                    reason = ("仪表无读数(峰值可能未锁存或已被清零)" if online
                              else "仪表连接中断")
                    self._emit("meter_issue", {"target": target, "reason": reason,
                                               "stage": stage})
                    self._meter_down = not online
                    if not self._meter_prompted:
                        self._meter_prompted = True
                        self._log(f"提示: {reason}; 老化测试继续运行, "
                                  f"仪表恢复连接后照常记录本颗之后的扭矩")
            else:
                self._meter_down = False      # 本颗读到仪表数据, 恢复正常等待时长
        ctrl_nm = None
        if rec and rec.get("count") != old_count:
            ctrl_nm = rec.get("torque_nm")
        if ctrl_nm is None and st is not None:
            ctrl_nm = st.get("torque_nm")
        result_text = "OK" if (rec and rec.get("result") == 1) else (
            "NG" if rec and rec.get("result") == 2 else "-")
        # 本颗的最终峰值已确定: 交给主程序记入表格并清零仪表(自动化期间仪表侧不自己记)
        if not offline and meter_nm is not None:
            fn = self.hooks.get("record_sample")
            if fn:
                try:
                    fn(meter_nm, ctrl_nm, result_text)
                except Exception:
                    pass
        # 控制器读数与仪表实测相差接近 10 倍时提示一次(单位/缩放不一致的典型症状)
        if (meter_nm and ctrl_nm and not self._scale_warned):
            try:
                ratio = float(ctrl_nm) / float(meter_nm)
                if 4.0 <= ratio <= 25.0 or 0.04 <= ratio <= 0.25:
                    self._scale_warned = True
                    self._log(f"注意: 控制器扭矩 {float(ctrl_nm):.3f} 与仪表实测 "
                              f"{float(meter_nm):.3f} N.m 相差约 {ratio:.0f} 倍, "
                              f"请核对控制器扭矩单位/缩放(当前单位 "
                              f"{getattr(self.client, 'unit_name', '?')})")
            except Exception:
                pass
        source = "ctrl" if offline else "meter"
        tol = float(run.get("tolerance_pct", 5.0))
        if offline:
            # 离线模式: 用控制器扭矩, 判定直接采用控制器自带的 OK/NG(±精度%)
            use_nm = ctrl_nm
            valid = bool(completed) and (ctrl_nm is not None)
            if use_nm is None:
                dev = None
                judge = "NG"
            else:
                dev = (use_nm - target) / target * 100.0 if target else 0.0
                if result_text == "OK":
                    judge = "OK"
                elif result_text == "NG":
                    judge = "NG"
                else:
                    judge = "OK" if abs(dev) <= tol else "NG"
        else:
            # 只认仪表实测值: 仪表没有读数时绝不回退控制器扭矩, 也不判合格
            use_nm = meter_nm
            valid = (meter_nm is not None) and bool(completed)
            if use_nm is None:
                dev = None
                judge = "NG"
            else:
                dev = (use_nm - target) / target * 100.0 if target else 0.0
                judge = "OK" if abs(dev) <= tol else "NG"
        note = ""
        reason = ""
        if offline:
            note = "离线模式·控制器扭矩"
        elif meter_nm is None:
            note = "仪表无数据"
            reason = "无仪表读数"
        if not completed:
            note = (note + " 锁附超时").strip()
            judge = "NG"
            valid = False
            reason = reason or "锁附超时"
            self._safe_stop_machine()
        # NG 类型(曲线红柱/悬停提示/导出一致使用)
        if not completed:
            ng_type = "锁附超时"
        elif source == "meter" and meter_nm is None:
            ng_type = "仪表无数据"
        elif judge != "OK":
            ng_type = "偏差超精度"
        else:
            ng_type = ""
        self._seq += 1
        if valid:
            self._stat_total += 1
            if judge == "OK":
                self._stat_ok += 1
            box = self._stat_by_src.setdefault(source, {"samples": 0, "ok": 0})
            box["samples"] = box.get("samples", 0) + 1
            if judge == "OK":
                box["ok"] = box.get("ok", 0) + 1
        else:
            self._stat_invalid += 1
        sample = {
            "run_id": self._rid,
            "seq": self._seq,
            "stage": stage,
            "source": source,
            "target_nm": round(target, 4),
            "ctrl_nm": round(ctrl_nm, 4) if ctrl_nm is not None else None,
            "meter_nm": round(meter_nm, 4) if meter_nm is not None else None,
            "use_nm": round(use_nm, 4) if use_nm is not None else None,
            "dev_pct": round(dev, 2) if dev is not None else None,
            "judge": judge,
            "ng_type": ng_type,
            "valid": valid,
            "invalid_reason": reason,
            "ctrl_result": result_text,
            "temp_c": (round(float(temp_c), 2)
                       if temp_c is not None else None),
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "note": note,
        }
        curve_ref = self._save_curve(run, self._seq, target)
        if curve_ref:
            sample["curve"] = curve_ref
            self._curve_cov_sum += curve_ref.get("coverage", 0.0)
            self._curve_cov_n += 1
        if self._writer:
            self._writer.write({"type": "sample", "value": sample})
        self._emit("sample", sample)
        # 仪表/控制器来源切换: 离线(离线持续3秒或连续2颗无峰值) / 恢复(在线3秒或连续2颗有值)
        if source == "ctrl":
            probe = 0.0
            if self.hooks.get("auto_meter"):
                try:
                    v = self.hooks["auto_meter"]()
                    probe = float(v) if v is not None else 0.0
                except Exception:
                    probe = 0.0
            online_now = self._meter_online_now()
            if online_now and (meter_nm is not None or probe > 0):
                self._meter_hit_n += 1
            else:
                self._meter_hit_n = 0
            if online_now:
                if self._meter_online_since is None:
                    self._meter_online_since = time.monotonic()
                if (self._meter_hit_n >= 2
                        or time.monotonic() - self._meter_online_since >= 3.0):
                    self._switch_source("meter", "仪表恢复在线", target)
            else:
                self._meter_online_since = None
        else:
            if meter_nm is not None:
                self._meter_miss_n = 0
                self._meter_down_since = None
            else:
                self._meter_miss_n += 1
                if self._meter_down_since is None:
                    self._meter_down_since = time.monotonic()
                if (self._meter_miss_n >= 2
                        or time.monotonic() - self._meter_down_since >= 3.0):
                    self._switch_source("ctrl", "仪表无峰值/连接中断", target)
        if trace:
            self._last_trace = trace
            self._emit("trace", {"values": trace, "angle": trace_ang,
                                 "speed": trace_spd, "target": target})
        return sample

    def _wait_meter_row(self, timeout):
        auto = self.hooks.get("auto_meter")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._check_stop(graceful=True)
            if self._run_stop:
                return None
            try:
                return self.meter_q.get(timeout=0.1)
            except queue.Empty:
                pass
            if auto:
                try:
                    v = auto()
                    if v is not None:
                        return {"ncm": v * 100.0, "value": v, "unit": "N.m"}
                except Exception:
                    pass
        return None

    def _wait_meter(self, run, target, timeout=6.0):
        """仪表离线: 最多等 timeout 秒; 超时后返回 False, 由调用方确认后继续老化,
        不再无限期卡住(避免老化中断)。"""
        self._emit("meter_missing", {"target": target})
        self._log(f"仪表通讯中断, 最多等待 {timeout:g} 秒…")
        deadline = time.monotonic() + max(1.0, timeout)
        while time.monotonic() < deadline:
            self._check_stop()
            online = True
            if self.hooks.get("meter_online"):
                try:
                    online = bool(self.hooks["meter_online"]())
                except Exception:
                    online = True
            if online:
                break
            time.sleep(0.5)
        else:
            self._log("仪表仍未恢复")
            return False
        if self.hooks.get("prepare_meter"):
            try:
                self.hooks["prepare_meter"](target, run.get("meter_unit"))
            except TypeError:
                self.hooks["prepare_meter"](target)
            except Exception:
                pass
        time.sleep(0.5)
        self._emit("log", "仪表已恢复, 继续测试")
        return True

    def _meter_confirm(self, run, target, reason, stage=""):
        """仪表读数异常但控制器正常: 弹框让用户确认, 默认继续(老化不中断)。
        整批测试只提示一次, 之后自动继续(不再每 30 秒弹框)。
        返回 False 表示用户选择停止测试。"""
        self._emit("meter_issue", {"target": target, "reason": reason,
                                   "stage": stage})
        self._meter_down = True
        if self._meter_prompted:
            self._log(f"{reason}: 本次测试已提示过, 继续测试")
            return True
        self._meter_prompted = True
        fn = self.hooks.get("meter_prompt")
        if not fn:
            self._log(f"{reason}: 继续测试")
            return True
        try:
            ok = bool(fn({"target": target, "reason": reason,
                          "stage": stage, "seq": self._seq + 1}))
        except Exception:
            ok = True
        if not ok:
            self._log("用户选择停止: 结束本次自动化测试")
        return ok

    def _recover(self, run, target):
        """控制器断线恢复: 等待重连, 重新下发参数, 再继续当前样品"""
        self._emit("log", "等待控制器恢复通讯…")
        while self._want_connect and not self._stop:
            self._check_stop()
            if self._connect_attempts >= MAX_CONNECT_ATTEMPTS:
                self._want_connect = False
                self._emit("ctrl_state", "连接失败(已停止重连)")
                raise Atf6000CommError("控制器多次重连失败, 已停止重连")
            if self._try_connect():
                try:
                    self._prepare_controller(run)
                    self._prev_count = self.client.read_record_count()
                    self._current_target = None
                    self._set_target(run, target)
                    self._emit("log", "控制器已恢复, 继续测试")
                    return
                except Exception as e:
                    self._log(f"恢复后初始化失败: {e}")
                    self._close_client()
            time.sleep(1.5)
        raise StopRun()

    # ---------------- 手动 ----------------
    def _manual_start(self, program, direction=0):
        if not self.connected:
            self._log("控制器未连接")
            return
        try:
            self.client.start(program=int(program), direction=int(direction))
            self._curve_pause_until = time.monotonic() + 2.0
            self._emit("log", f"手动启动: 程序 {program} "
                              f"{'反转' if int(direction) else '正转'}")
        except Exception as e:
            self._mark_lost(e)

    def _auto_read_params(self):
        """连接成功后自动读取电批系统参数与当前程序上下限"""
        try:
            self._ensure_rs485_mode()
        except Exception:
            pass
        try:
            self._cmd_read_system()
            info = getattr(self, "_last_sys_info", {}) or {}
            program = int(info.get("program") or 0)
            self._cmd_read_program(program)
        except Exception:
            pass

    def _ensure_rs485_mode(self):
        """连接后默认使用 RS485 通讯控制电批, 其它方式时自动切换"""
        try:
            mode = int(self.client.read_start_mode())
        except Exception as e:
            self._log(f"读取电批控制方式失败: {e}")
            return
        if self._start_mode_orig is None:
            self._start_mode_orig = mode
        if mode != 1:
            try:
                self.client.write_start_mode(1)
                self._log(f"电批控制方式为 {CTRL_MODE_TEXT.get(mode, mode)}, "
                          f"已自动切换为 RS485 通讯控制")
                mode = 1
            except Exception as e:
                self._log(f"自动切换 RS485 控制方式失败: {e}")
        self._emit("ctrl_mode", {"mode": mode,
                                 "text": CTRL_MODE_TEXT.get(mode, str(mode))})

    def _cmd_set_start_mode(self, mode):
        mode = int(mode)
        if not self.connected:
            self._log("控制器未连接, 无法设置电批控制方式")
            return
        try:
            self.client.write_start_mode(mode)
            self._log(f"电批控制方式已设置为: {CTRL_MODE_TEXT.get(mode, mode)}")
            self._emit("ctrl_mode", {"mode": mode,
                                     "text": CTRL_MODE_TEXT.get(mode, str(mode))})
        except Exception as e:
            self._log(f"设置电批控制方式失败: {e}")
            self._emit("ctrl_mode_error", {"message": str(e)})

    def _restore_start_mode(self):
        """恢复电批默认的启动方式(非 RS485), 供 Cmk 手动测试使用"""
        if not self.connected:
            return
        mode = self._start_mode_orig
        if mode is None:
            try:
                mode = int(self.client.read_start_mode())
            except Exception as e:
                self._log(f"读取电批默认启动方式失败: {e}")
                return
        try:
            self.client.write_start_mode(int(mode))
            self._emit("ctrl_mode", {"mode": int(mode),
                                     "text": CTRL_MODE_TEXT.get(int(mode), str(mode))})
            self._log(f"已把电批启动方式恢复为默认: "
                      f"{CTRL_MODE_TEXT.get(int(mode), mode)}")
        except Exception as e:
            self._log(f"恢复电批默认启动方式失败: {e}")

    def _cmd_set_time(self):
        if not self.connected:
            self._log("控制器未连接, 无法校准时间")
            return
        try:
            dt = self.client.set_time()
            text = dt.strftime("%Y-%m-%d %H:%M:%S")
            self._emit("time_synced", {"time": text})
            self._emit("log", f"控制器时间已校准为: {text}")
        except Exception as e:
            self._log(f"控制器时间校准失败: {e}")

    def _cmd_write_program_speed(self, program, speed):
        """只改控制器指定程序的转速并保存, 目标扭矩/上下限保持不变"""
        if not self.connected:
            self._log("控制器未连接, 无法写入程序转速")
            return
        try:
            self.client.set_program_speed(int(program), int(speed))
            params = self.client.read_program_params(int(program))
            self._emit("program_params", params)
            self._log(f"已写入程序{program} 转速 {speed} rpm")
        except Exception as e:
            self._log(f"写入程序转速失败: {e}")

    def _cmd_read_program(self, program):
        if not self.connected:
            return
        try:
            params = self.client.read_program_params(int(program))
            self._emit("program_params", params)
            self._log(
                f"电批参数 (程序{params.get('program')}): 上限 {params.get('upper_nm', 0):.4f} N.m  "
                f"下限 {params.get('lower_nm', 0):.4f} N.m  转速 {params.get('speed')}  "
                f"目标 {params.get('target_nm', 0):.4f} N.m")
        except Exception as e:
            self._log(f"读取电批参数失败: {e}")
            return
        # 读取过程1~4, 给曲线纵坐标提供固定量程(按程序中设定的最高扭矩/转速/角度)
        self._last_prog_read = int(program)
        self._last_prog_read_t = time.monotonic()
        try:
            steps = self.client.read_program_steps(int(program))
        except Exception as e:
            self._log(f"读取多段程序参数失败(曲线量程沿用自动缩放): {e}")
            return
        if not steps:
            return
        tor = max([max(s.get("upper_nm") or 0, s.get("target_nm") or 0)
                   for s in steps] or [0])
        ang = max([max(s.get("upper_angle") or 0, s.get("angle") or 0)
                   for s in steps] or [0])
        spd = max([s.get("speed") or 0 for s in steps] or [0])
        self._emit("program_ranges", {
            "program": int(program), "steps": steps,
            "torque": round(tor * 1.10, 3) if tor > 0 else None,
            "angle": int(round(ang * 1.10)) if ang > 0 else None,
            "speed": int(round(spd * 1.20)) if spd > 0 else None})

    # ---------------- 启动/方向按键键值与门槛 ----------------
    def _key_pairs(self):
        regs = self._key_regs or {}
        return [("start_value", regs.get("sv")), ("dir_value", regs.get("dv")),
                ("start_th", regs.get("st")), ("dir_th", regs.get("dt"))]

    @staticmethod
    def _read_pair(client, a, b):
        """读取相邻两个寄存器 (b == a+1 时一次块读, 减少通讯次数)"""
        if b is not None and a is not None and int(b) == int(a) + 1:
            r = client.read_registers(int(a), 2)
            return int(r[0]), int(r[1])
        va = int(client.read_registers(int(a), 1)[0]) if a is not None else None
        vb = int(client.read_registers(int(b), 1)[0]) if b is not None else None
        return va, vb

    def _read_keys(self, log_missing=False, force=False):
        if not self.connected:
            return
        now = time.monotonic()
        if not force and now - self._last_keys_t < 0.15:
            return                      # 自动测试中高频轮询时做节流
        self._last_keys_t = now
        regs = self._key_regs or {}
        if not regs:
            if log_missing:
                self._emit("ctrl_keys", {"error": "未配置按键寄存器地址"})
            return
        out = {}
        try:
            if regs.get("st") is not None:
                out["start_th"], out["dir_th"] = self._read_pair(
                    self.client, regs.get("st"), regs.get("dt"))
            if regs.get("sv") is not None:
                out["start_value"], out["dir_value"] = self._read_pair(
                    self.client, regs.get("sv"), regs.get("dv"))
        except Exception as e:
            out["error"] = str(e)
        self._emit("ctrl_keys", out)

    def _write_key_th(self, key, value):
        regs = self._key_regs or {}
        is_start = str(key).startswith("start")
        addr = regs.get("st") if is_start else regs.get("dt")
        if addr is None:
            self._log("写入门槛值失败: 门槛寄存器未就绪")
            return
        try:
            self.client.write_register(int(addr), int(value))
            self._log(f"已写入{'启动' if is_start else '方向'}门槛值 {value}")
            self._read_keys()
        except Exception as e:
            self._log(f"写入门槛值失败: {e}")

    def _cmd_read_system(self):
        if not self.connected:
            return
        try:
            info = self.client.read_system_info()
            self._last_sys_info = info
            self._emit("sys_info", info)
            self._log(f"电批状态: 电压 {info.get('voltage')} V  "
                      f"温度 {info.get('temperature')} ℃  单位 {info.get('unit_name')}")
        except Exception as e:
            self._log(f"读取系统参数失败: {e}")

    def _cmd_factory_reset(self):
        if not self.connected:
            self._emit("factory_done", {"ok": False, "error": "控制器未连接"})
            return
        ok = False
        err = ""
        try:
            # 控制器报警时直接恢复出厂很容易把它卡住:
            # 先停机, 再清报警(8228) 与报警记录(8227), 确认无报警后再恢复出厂。
            try:
                self.client.stop()
            except Exception as e:
                self._log(f"恢复出厂前停止电批: {e} (忽略)")
            alarm = 0
            try:
                st = self.client.read_status()
                alarm = int(st.get("alarm", 0) or 0)
            except Exception as e:
                self._log(f"恢复出厂前读取状态失败: {e}")
            if alarm:
                self._log(f"控制器有报警(代码 {alarm}), 先执行报警复位再恢复出厂")
                for reg, name in ((REG_ALARM_RESET, "报警复位"),
                                  (REG_CLEAR_ALARM_RECORD, "清除报警记录")):
                    try:
                        self.client.pulse_register(reg, 1)
                        self._log(f"恢复出厂前: {name} (寄存器 {reg})")
                    except Exception as e:
                        self._log(f"{name}失败(忽略): {e}")
                    time.sleep(0.3)
                time.sleep(0.5)

            steps = [("系统参数恢复出厂", 8224), ("系统参数全部保存", 8225),
                     ("程序参数恢复出厂", 8222), ("程序参数全部保存", 8223)]
            for i, (name, reg) in enumerate(steps):
                # 脉冲写: 置1后立即回0, 否则 HMI 上这4个按键会一直显示被按下
                self.client.pulse_register(reg, 1, hold=0.4)
                self._emit("factory_progress", {
                    "step": i + 1, "total": len(steps), "name": name})
                self._log(f"恢复出厂: {name} (寄存器 {reg})")
                time.sleep(0.4)
            ok = True
        except Exception as e:
            err = str(e)
            self._log(f"恢复出厂失败: {e}")
            # 写失败说明链路已不可用, 主动断开让界面回到可操作状态
            try:
                self._close_client()
                self._last_connect_try = 0.0
                self._connect_attempts = 0
            except Exception:
                pass
        finally:
            self._emit("factory_done", {"ok": ok, "error": err})
            if ok:
                self._log("一键恢复出厂完成: 系统参数恢复/保存 → 程序参数恢复/保存")

    def _cmd_write_compensation(self, slope, intercept):
        """写入线性补偿; 返回 True 表示已写入并读回一致。
        写到寄存器不等于控制器真的接受了, 所以写完必须读回核对,
        避免"界面提示已写入、控制器实际还是旧补偿"。"""
        if not self.connected:
            self._log("控制器未连接, 无法写入线性补偿")
            return False
        # 71 比例系数 K: 触摸屏显示 ##.#% → 原始值 = 斜率 × 1000
        kp = max(0, min(65535, int(round(float(slope) * 1000.0))))
        # 72 修正截距 b: 显示 ##.### (控制器当前单位, 0.001) → 先换算单位再 ×1000
        unit = int(getattr(self.client, "unit", 1) or 0)
        unit_nm = UNIT_TO_NM.get(unit, 1.0)
        b = max(-32768, min(32767,
                            int(round(float(intercept) / unit_nm * 1000.0))))
        unit_txt = UNIT_NAMES.get(unit, "")
        self._log(f"正在写入控制器补偿: 71 Kp={kp}(= {kp / 10.0:.1f}%) "
                  f"72 Kb={b}(= {b / 1000.0:.3f}{unit_txt})")
        last = ""
        for attempt in (1, 2):
            try:
                if attempt == 1 or not hasattr(self.client, "set_factor_edit"):
                    self.client.set_factor(kp, b)
                else:
                    # 第一种写法没生效: 换"编辑程序号"上下文再写一次
                    self.client.set_factor_edit(kp, b)
                back = self.client.read_factor()
                bk, bb = int(back[0]), int(back[1])
            except Exception as e:
                last = f"写入/回读异常: {e}"
                self._log(f"写入线性补偿失败(第{attempt}次): {e}")
                continue
            if abs(bk - kp) <= 1 and abs(bb - b) <= 1:
                self._emit("compensation_written", {"kp": kp, "b": b})
                self._last_comp_raw = (kp, b)
                self._log(
                    f"线性补偿已写入并读回确认: 71 Kp={bk}(= {bk / 10.0:.1f}%) "
                    f"72 Kb={bb}(= {bb / 1000.0:.3f}{unit_txt}) "
                    f"(斜率 {float(slope):.6f}, 截距 {float(intercept):+.6f})")
                self._log("提示: 控制器「线性补偿」页面不实时刷新, "
                          "请退出该页再重新进入查看 Kp/Kb 新值")
                return True
            last = (f"控制器回读 Kp={bk / 10.0:.1f}% "
                    f"Kb={bb / 1000.0:.3f}{unit_txt}, "
                    f"期望 Kp={kp / 10.0:.1f}% Kb={b / 1000.0:.3f}{unit_txt}")
            self._log(f"补偿写入未生效(第{attempt}次): {last}")
        self._log(f"警告: 补偿写入失败, {last}")
        return False

    def _cmd_read_record(self):
        try:
            rec = self.client.read_record()
            if rec:
                rec["torque_nm"] = round(rec["torque_nm"], 4)
            self._emit("ctrl_record", rec)
        except Exception as e:
            self._log(f"读取锁附记录失败: {e}")

    def _cmd_read_curve(self):
        try:
            vals, n = self.client.read_curve()
            self._emit("ctrl_curve", {"values": vals, "points": n})
            self._log(f"已读取控制器曲线 {n} 点")
        except Exception as e:
            self._log(f"读取曲线失败: {e}")

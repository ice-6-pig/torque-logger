# -*- coding: utf-8 -*-
"""
扭矩测试仪数据记录系统
--------------------------------------------------
适用: 智取 HP 系列数字扭矩表 (USB-TypeB 虚拟串口)
协议: 原始单字节指令 + 连续小端 UInt16 数据流 (非 Modbus), 19200/8/N/1
  - 数值流: 每 2 字节小端 UInt16 = raw; 零点 8192
      raw == 8192        -> 0
      raw >  8192        -> (raw - 8192) / 精度
      raw <  8192        -> (-raw) / 精度
  - 读设备信息握手: 0x21 -> 延时 -> 0x25,0x55 -> 等 0x56(ACK) -> 0x57 -> 等 14 字节信息帧(末字节 0x5A) -> 0x58,0x20
  - 清零/复位: 0x11 ; 峰值模式切换: 0x12

功能:
  1. 扭矩记录: 电批拧紧 -> 仪表出现峰值 -> 延时(默认0.5s) -> 自动记入 -> 清零仪表
  2. 单位自动识别 (N.m / kgf.cm / lbf.in), 软件可显示 N.m / kgf.cm
  3. 断连自动重连 + 软件复位(免拔插), 不丢已记录数据
  4. Cmk 单点测试: 先电批扭矩校准(分布中心接近目标) -> 开始采集(导入表格) ->
     自动按 N.cm 计算 Cmu/Cml/Cmk -> 导出 Cmk 分析报告 Excel
  5. 数据表格 / 统计 / Excel 导出 / 合格判定

单位换算 (Cmk 表单位 N.cm):
  1 N.m    = 100 N.cm
  1 kgf.cm = 9.80665 N.cm
  1 lbf.in = 11.2985 N.cm

运行: python torque_logger.py    或双击 run.bat
打包: build_exe.bat
"""
import os
import re
import sys
import csv
import json
import time
import queue
import struct
import statistics
import ctypes
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog, simpledialog
from datetime import datetime

import serial
from serial.tools import list_ports

import station_store
import auto_engine
import auto_tabs
import ui_theme as ui

# 高 DPI 适配 (Windows)
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass

APP_TITLE = "扭矩测试仪数据记录系统"


def _app_dir():
    """返回程序所在目录: 打包后(exe)取 exe 同级目录, 源码运行取脚本目录"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


CONFIG_FILE = os.path.join(_app_dir(), "torque_logger_config.json")

CMK_SAMPLE_COUNT = 50            # Cmk 必须连续采集的组数
CMK_TOL_OPTIONS = (5.0, 7.5, 10.0)   # Cmk 公差可选档位 (%)
CMK_TOL_PCT = 5.0                # 默认公差: 5%
CMK_TEMPLATE_NAME = "cmk_template.xlsx"   # 官方 Cmk 模板 (随 exe 打包)
METER_DATA_TIMEOUT = 5.0         # 串口未断但这么久收不到仪表数据 -> 判定仪表已断开(通讯中断)
# 只有"一个字节都收不到"持续这么久, 才主动关掉串口重开(USB 扩展口故障后旧句柄失效)。
# 阈值必须远大于数据超时: 仪表短时间不吐数据不代表串口坏了, 误重开会打断测试。
METER_REOPEN_AFTER = 20.0
METER_REOPEN_MAX = 60.0          # 反复重开仍连不上时的最长重试间隔(秒)
AUTO_TEST_INTERVAL = 0.3         # 自动测试期间的仪表记录间隔(秒), 配合峰值稳定判定取到最终峰值
# 记录方式: 定时记录 / 控制器拧紧OK后记录
RECORD_MODE_TEXT = ("定时记录", "控制器拧紧OK后记录")
CH340_VID = 0x1A86               # 智取仪表用的 CH340 USB 转串口芯片 VID

# 定时记录的峰值稳定判定: 峰值不再上升这么久才记入并清零,
# 否则会在拧紧上升段就记下中间值(偏小), 且清零时机随定时器相位漂移。
PEAK_STABLE_S = 0.3

# 控制器"锁附OK"触发记录的采样窗口 (解决提前记到上升值 / 延迟记到下一次)
CTRL_CAP_MIN_WAIT = 0.35   # OK 之后默认再等 350ms(可配置), 等仪表把峰值锁存稳定再读
CTRL_CAP_STABLE = 0.15     # 峰值连续 150ms 不再上升 -> 认定最终峰值, 立即记录
CTRL_CAP_MAX_WAIT = 1.4    # 最长等待, 超时用窗口内最大值兜底
CTRL_CAP_DEDUPE = 0.8      # 两次记录最小间隔(秒), 过滤状态抖动造成的重复触发


def _resource_path(name):
    """打包(exe)时从临时解包目录取资源, 源码运行时取脚本目录"""
    base = getattr(sys, "_MEIPASS", None) or _app_dir()
    return os.path.join(base, name)


# ============ 协议常量 (反编译 SmartWorkStation.LibTorqueMeter.dll 所得) ============
RAW_ZERO = 8192
ACK_BYTE = 0x56          # 仪表对 0x55 的应答
FRAME_TAIL = 0x5A        # 14 字节设备信息帧的末字节
FRAME_LEN = 14

CMD_RESET = 0x11         # 清零 / 复位
CMD_TOGGLE_PEAK = 0x12   # 切换峰值保持模式
# 切换仪表单位的三条指令 (反编译参考软件 unitCommands = {0x15, 0x16, 0x13}),
# 具体哪条对应哪个单位由仪表回读的设备信息确认, 软件会逐条试并校验。
METER_UNIT_COMMANDS = (0x15, 0x16, 0x13)
# 读设备信息握手序列
CMD_INFO_LEAD = 0x21     # 先导 (静默/准备)
CMD_INFO_A = 0x25
CMD_INFO_ACK = 0x55      # 发送后仪表回 0x56
CMD_INFO_FRAME = 0x57    # 发送后仪表回 14 字节信息帧
CMD_INFO_C = 0x58
CMD_INFO_TAIL = 0x20     # 结束 (恢复数据流)

# 型号枚举值 -> 名称
MODELS = {
    11: "HP-10", 21: "HP-20", 51: "HP-50", 101: "HP-100", 201: "HP-200",
    251: "HP-250", 501: "HP-500", 1001: "HP-1000", 2001: "HP-2000", 5001: "HP-5000",
}
# 设备单位枚举 (Unitorder) 见下方 UNITORDER
# 精度表: model_value -> {unitorder -> 精度}
PRECISION = {
    11:   {0: 100, 1: 100, 2: 1000},
    21:   {0: 10,  1: 10,  2: 100},
    51:   {0: 10,  1: 10,  2: 100},
    101:  {0: 10,  1: 10,  2: 100},
    201:  {0: 10,  1: 10,  2: 100},
    251:  {0: 1,   1: 1,   2: 10},
    501:  {0: 1,   1: 1,   2: 10},
    1001: {0: 1,   1: 100, 2: 10},
    2001: {0: 1,   1: 1,   2: 10},
    5001: {0: 1,   1: 1,   2: 10},
}

# 单位换算 (基准 N.m)
KGFCM_TO_NM = 0.0980665
LBFin_TO_NM = 0.1129848290445
NM_TO_KGFCM = 1.0 / KGFCM_TO_NM
NM_TO_LBFin = 1.0 / LBFin_TO_NM

ALL_UNITS = ("kgf.cm", "lbf.in", "N.m", "N.cm")
DISPLAY_UNITS = ("kgf.cm", "lbf.in", "N.m")  # 仪表可选的 3 档单位
# 单位枚举 (Unitorder) -> 名称; 顺序与仪表 3 档一致
UNITORDER = {0: "kgf.cm", 1: "lbf.in", 2: "N.m"}

# 仪表工作模式
MODE_PEAK = "peak"      # 峰值保持
MODE_TRACK = "track"    # 实时(瞬时)

DEFAULT_CONFIG = {
    "port": "",
    "baudrate": 19200,
    "poll_interval_ms": 100,    # 界面刷新间隔 (数据流被动接收, 此值仅控制界面刷新节流)
    "record_interval_s": 5.0,   # 每隔多少秒记录一次峰值 (单位: 秒)
    "record_mode": "interval",  # 记录方式: interval=定时记录 / ctrl_ok=控制器拧紧OK后记录
    "trigger_level": 0.5,       # 记录触发值: 峰值未超过该值时不记录、不清零
    "device_unit": "N.m",       # 仪表实际输出单位 (连接后自动识别覆盖)
    "display_unit": "N.m",      # 软件显示/记录单位 (与仪表单位保持一致)
    "meter_mode": MODE_PEAK,    # 仪表工作模式: 峰值保持 / 实时 (软件复位后默认峰值)
    "upper_limit": 0,           # 上限, 0 = 不判定
    "lower_limit": 0,           # 下限, 0 = 不判定
    "auto_clear": True,         # 记入后自动清零仪表
    "clear_on_connect": True,   # 连接成功后清零一次
    "capture_delay_s": CTRL_CAP_MIN_WAIT,   # 控制器OK后延迟多久再读峰值(秒)
    # Cmk 参数 (目标/规格值单位统一 N.cm; 公差可选 5 / 7.5 / 10 %, 抽样固定 50 组)
    "cmk_target": 100.0,
    "cmk_tol": 5.0,
    # Cmk 第二步自动采集: 程序号 / 拧松时间(s) / 拧紧超时(s)
    "cmk_program": 0,
    "cmk_reverse_s": 1.0,
    "cmk_timeout_s": 12.0,
    "cmk_calib_n": 10,          # 第 1 步校准取最近多少次的数据
    # 启动/方向按键键值与门槛值寄存器 (Modbus 0 基址; 威伦通 4x 地址为十六进制)
    #   启动键值 4x-50C -> 0x50C=1292 ; 方向键值 4x-50D -> 0x50D=1293
    #   启动门槛 4x-59  -> 0x59=89    ; 方向门槛 4x-5A  -> 0x5A=90
    "key_reg_sv": 1292, "key_reg_dv": 1293, "key_reg_st": 89, "key_reg_dt": 90,
}


def to_nm(value, from_unit):
    if value is None:
        return None
    if from_unit == "N.m":
        return float(value)
    if from_unit == "kgf.cm":
        return float(value) * KGFCM_TO_NM
    if from_unit == "lbf.in":
        return float(value) * LBFin_TO_NM
    if from_unit == "N.cm":
        return float(value) / 100.0
    return float(value)


def from_nm(value, to_unit):
    if value is None:
        return None
    if to_unit == "N.m":
        return float(value)
    if to_unit == "kgf.cm":
        return float(value) * NM_TO_KGFCM
    if to_unit == "lbf.in":
        return float(value) * NM_TO_LBFin
    if to_unit == "N.cm":
        return float(value) * 100.0
    return float(value)


def _history_dir():
    """历史记录按天存 CSV(exe 同目录/history/YYYY-MM-DD.csv), 供总览"查询历史"用"""
    base = os.path.dirname(os.path.abspath(sys.argv[0]))
    return os.path.join(base, "history")


def convert(value, from_unit, to_unit):
    if from_unit == to_unit or value is None:
        return value
    return from_nm(to_nm(value, from_unit), to_unit)


# ---------- 纯函数: 协议解析 ----------
def parse_info_frame(data):
    """解析 14 字节设备信息帧, 返回 dict; 长度/尾部不合法返回 None"""
    if data is None or len(data) != FRAME_LEN or data[-1] != FRAME_TAIL:
        return None
    model_raw = struct.unpack_from("<H", data, 0)[0]
    serial = struct.unpack_from("<H", data, 2)[0]
    date = struct.unpack_from("<H", data, 4)[0]
    version = struct.unpack_from("<H", data, 6)[0]
    unitorder = data[11]
    peek = 1 if data[12] else 0
    return {
        "model_raw": model_raw,
        "model": MODELS.get(model_raw, f"未知({model_raw})"),
        "serial": serial,
        "date": date,
        "version": version,
        "unitorder": unitorder,
        "unit": UNITORDER.get(unitorder, "N.m"),
        "peek": peek,  # 0=Track 实时, 1=Peak 峰值保持
    }


def convert_raw(raw, precision):
    """原始 UInt16 -> 物理量 (仪表当前单位)"""
    if raw == RAW_ZERO:
        return 0.0
    if raw > RAW_ZERO:
        return (raw - RAW_ZERO) / float(precision)
    return (-raw) / float(precision)


def get_precision(model_raw, unitorder):
    return PRECISION.get(model_raw, {}).get(unitorder, 100)


# ---------- Cmk 计算 ----------
def cmk_stats(vals, usl, lsl):
    """vals: N.cm 列表; usl/lsl: 规格上下限(N.cm)。返回 Cmk 统计 dict"""
    n = len(vals)
    if n == 0:
        return None
    mean = sum(vals) / n
    s = statistics.stdev(vals) if n > 1 else 0.0
    if s <= 1e-9:
        cmu = cml = cmk = (999.0 if lsl <= mean <= usl else -999.0)
    else:
        cmu = (usl - mean) / (3.0 * s)
        cml = (mean - lsl) / (3.0 * s)
        cmk = min(cmu, cml)
    return {"n": n, "mean": mean, "s": s, "cmu": cmu, "cml": cml,
            "cmk": cmk, "ok": cmk >= 1.67}


# ---------- 串口工作线程 ----------
class SerialWorker(threading.Thread):
    def __init__(self, msg_q):
        super().__init__(daemon=True)
        self.msg_q = msg_q
        self.cmd_q = queue.Queue()
        self._stop = False

        self.cfg = dict(DEFAULT_CONFIG)
        self.ser = None
        self.connected = False

        # 命令/应答同步 (对应参考软件的 _event0x55 / _event0x57 / _semaphore)
        self._ack_event = threading.Event()
        self._info_event = threading.Event()
        self._await_ack = False
        self._await_info = False
        self._info_buf = bytearray()     # 设备信息帧拼接缓冲
        self._val_carry = bytearray()    # 数值流奇数字节暂存 (避免错位)
        self._write_lock = threading.Lock()

        self._info = None
        self._precision = 100
        self._model_raw = None
        self._meter_unit = self.cfg.get("device_unit", "N.m")

        # 接收线程
        self._reader_thread = None
        self._reader_evt = None
        self._reader_error = None
        self._val_q = queue.Queue()      # 接收线程 -> 主循环(峰值判定)
        self._last_value = None
        self._last_data_t = 0.0
        self._last_gui_t = 0.0
        # 控制器"锁附OK"触发: 短采样窗口
        self._cap_active = False
        self._cap_started = 0.0
        self._cap_deadline = 0.0
        self._cap_max = None
        self._cap_rise_t = 0.0
        self._cap_ctrl = None
        self._cap_done_t = 0.0
        self._low_seen = True
        self._pk_rise_t = 0.0            # 峰值最近一次上升的时刻(稳定判定用)
        self._mode_warned = False        # 已提示过"仪表未进入峰值保持"
        self._after_clear = False        # 刚清零: 丢弃清零前的残留帧
        self._clear_t = 0.0              # 最近一次清零的时刻
        self.record_mute = False         # 反转拧松阶段: 暂停定时记录(反转残力不算扭矩)
        self.auto_driven = False         # 自动测试: 由引擎逐颗取值并记录, 仪表侧不再自己记/清
        self._peak_frozen = False        # 冻结峰值: 这一颗的峰值已定, 等主程序读完再清零
        self.cmk_mode = False            # Cmk 独占测试: 记录只送 Cmk 页面
        self._rx_bytes = 0
        self.link_lost = False           # 串口仍打开但仪表已断开(长时间收不到数据)
        self._auto_connect = False       # 是否允许自动重连(用户手动断开后置 False)
        self._last_open_log = 0.0
        self._open_err31 = False
        self._tried_ports = set()
        self._requested_port = ""
        self._close_thread = None

        # 峰值记录: 仪表本身就工作在峰值保持, 软件按固定间隔读取并记录当前峰值
        self._last_record_t = 0.0

        # 记录状态机 (仅用于界面显示: 当前峰值是否超过触发值)
        self.rec_enabled = True
        self.state = "IDLE"      # IDLE / ACTIVE
        self.peak_seen = 0.0

        # 仪表单位切换: 目标单位 -> 已验证过的指令 (避免每次都要逐条试)
        self._unit_cmd_map = {}

        self.last_reconnect_try = 0.0
        self._reopen_wait = 0.0          # 主动重开串口的额外退避(秒), 恢复数据后归零
        self._never_data = False         # 本次打开串口后一个字节都没收到(设备假死)
        self.reserved_ports = None       # 其它工位已占用的串口(回调返回集合)

    # ---- 对外命令 ----
    def send_cmd(self, cmd, *args):
        self.cmd_q.put((cmd, args))

    def stop(self):
        self._stop = True

    def update_config(self, cfg):
        self.cfg.update(cfg)
        if "device_unit" in cfg:
            self._meter_unit = cfg["device_unit"]

    def meter_online(self):
        """仪表是否真正在线: 串口已打开且仍在持续上报数据。
        仅 COM 口未断但仪表已断开时 link_lost=True, 此时按"未连接"对待。"""
        return bool(self.connected and not self.link_lost)

    # ---- 内部辅助 ----
    def _log(self, text):
        self.msg_q.put(("log", text))

    def _status(self, text):
        self.msg_q.put(("status", text))

    def _send(self, data):
        with self._write_lock:
            if self.ser and self.ser.is_open:
                self.ser.write(data)
                self.ser.flush()

    # ---- 端口 ----
    def _resolve_port(self):
        """重连前重新解析端口:
          - 配置端口仍在系统中 -> 直接用它;
          - 配置端口消失了(拔插后 COM 号变了) -> 自动找 CH340 芯片(VID 1A86)的端口,
            找不到再退而求其次用任意可用端口。
        返回 (device, changed)。"""
        wanted = self.cfg.get("port", "")
        try:
            ports = list(list_ports.comports())
        except Exception:
            return wanted, False
        present = {p.device for p in ports}
        if wanted and wanted in present:
            return wanted, False
        # 优先匹配 CH340 (智取仪表)
        for p in ports:
            if getattr(p, "vid", None) == CH340_VID:
                return p.device, True
        for p in ports:
            return p.device, True
        return wanted, False

    def _open_port(self):
        if self.ser and self.ser.is_open:
            return True
        # 等上一次后台关闭真正结束, 避免旧句柄未释放就重开(驱动卡死时 join 会超时返回)
        ct = self._close_thread
        if ct is not None and ct.is_alive():
            ct.join(timeout=0.5)
        port, changed = self._resolve_port()
        if changed:
            # 先只用于本次尝试, 确认仪表应答后再通知界面保存, 避免保存猜测端口
            self.cfg["port"] = port
        if not port:
            return False
        # 其它工位已在使用的串口不再打开(含自动切换到 CH340 端口的兜底路径)
        try:
            reserved = ({str(x).strip().upper() for x in self.reserved_ports()}
                        if self.reserved_ports else set())
        except Exception:
            reserved = set()
        if port.upper() in reserved:
            now = time.monotonic()
            if now - self._last_open_log > 5.0:
                self._last_open_log = now
                self._log(f"提示: {port} 已被其它工位使用, 本工位不会打开该串口。"
                          "请到设置页把本工位改到另一个 USB 串口。")
            return False
        try:
            self.ser = serial.Serial(
                port=port,
                baudrate=self.cfg["baudrate"],
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0.1,
                write_timeout=0.5,
            )
            # 与参考软件一致: 打开后不做 DTR/RTS 复位, 只清一次输入缓冲
            self.ser.reset_input_buffer()
            self.ser.reset_output_buffer()
            self._open_err31 = False
            return True
        except Exception as e:
            self.ser = None
            now = time.monotonic()
            if now - self._last_open_log > 5.0:
                self._last_open_log = now
                self._log(f"打开串口失败: {e}")
                msg = str(e)
                low = msg.lower()
                # pyserial 消息形如 "... None, 31)" -> 末尾数字即 winerror
                winerr = None
                m = re.search(r"None,\s*(\d+)\)", msg)
                if m:
                    winerr = int(m.group(1))
                if winerr == 5 or "拒绝访问" in msg or "access is denied" in low:
                    self._open_err31 = False
                    self._log("提示: 端口被其他程序占用(参考软件/另一实例?)。请关闭占用程序后重试。")
                elif winerr == 31 or "没有发挥作用" in msg or "not functioning" in low:
                    self._open_err31 = True
                    self._log("提示: USB 设备无响应(CH340 驱动掉线)。常见原因: 电批电机干扰 / "
                              "USB 省电挂起 / 线缆接触不良。拔插 USB 线即可恢复, 软件会自动重连。")
                else:
                    self._open_err31 = False
                    self._log("提示: 串口打开失败, 软件将自动重试。请检查端口与线缆。")
            return False

    def _stop_reader(self):
        evt = self._reader_evt
        if evt:
            evt.set()
        t = self._reader_thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=0.6)
        self._reader_evt = None
        self._reader_thread = None

    def _start_reader(self):
        self._stop_reader()
        ser = self.ser
        evt = threading.Event()
        self._reader_evt = evt
        self._reader_thread = threading.Thread(
            target=self._reader_loop, args=(evt, ser), daemon=True)
        self._reader_thread.start()

    def _close_port(self):
        self._stop_reader()
        ser = self.ser
        self.ser = None
        self.connected = False
        self.link_lost = False
        self._info = None
        self._info_buf.clear()
        self._val_carry = bytearray()
        if ser is not None:
            # 在后台关闭, 避免驱动卡死时阻塞工作线程; 记录线程以便重开前等待
            def _do_close(s=ser):
                try:
                    s.close()
                except Exception:
                    pass
            self._close_thread = threading.Thread(target=_do_close, daemon=True)
            self._close_thread.start()

    # ---- 读设备信息握手 (与参考 DLL 的 ReadDeviceInfo 逐指令一致) ----
    def read_device_info(self, timeout=2.0):
        """0x21 -> 100ms -> 0x25,0x55 -> 等 0x56 -> 0x57 -> 等 14 字节信息帧 -> 0x58,0x20

        参考软件在每个那一步之后都用一次完整握手把数据流重新对齐, 这是它不会
        出现"读几次峰值就断联"的关键。调用时接收线程必须在运行, 且不能在接收
        线程里调用 (否则握手会等自己)。
        """
        if self.ser is None or not self.ser.is_open:
            return False
        try:
            self._send(bytes([CMD_INFO_LEAD]))
            time.sleep(0.1)

            self._ack_event.clear()
            self._info_event.clear()
            self._await_ack = True
            self._await_info = False
            self._send(bytes([CMD_INFO_A, CMD_INFO_ACK]))
            if not self._ack_event.wait(timeout):
                self._log("读设备信息失败: 未收到应答(0x56)")
                return False
            self._await_ack = False

            self._await_info = True
            self._info_buf.clear()
            self._send(bytes([CMD_INFO_FRAME]))
            if not self._info_event.wait(timeout):
                self._log("读设备信息失败: 未收到设备信息帧")
                return False
            self._await_info = False

            self._send(bytes([CMD_INFO_C, CMD_INFO_TAIL]))
            return True
        except Exception as e:
            self._log(f"读设备信息异常: {e}")
            self._reader_error = e
            return False
        finally:
            self._await_ack = False
            self._await_info = False

    def _reset_meter(self, log=True):
        """与参考软件 Reset() 完全一致: 先发 0x11 清零, 再做一次设备信息握手。

        握手会把仪表的命令/数据流重新对齐; 参考软件每次测试前都这么做, 因此
        长期运行不会出现通讯假死。这里同样不做任何关串口/重开串口的动作。
        """
        if self.ser is None or not self.ser.is_open:
            return False
        try:
            self._send(bytes([CMD_RESET]))
        except Exception as e:
            self._log(f"清零指令发送失败: {e}")
            self._reader_error = e
            return False
        ok = self.read_device_info()
        if log:
            self._log("已清零仪表(0x11)并重新同步通讯" if ok
                      else "清零已发送, 但重新同步未收到应答")
        return ok

    def _apply_info(self, info):
        self._info = info
        self._model_raw = info["model_raw"]
        self._meter_unit = info["unit"]
        self._precision = get_precision(info["model_raw"], info["unitorder"])
        self.cfg["device_unit"] = info["unit"]
        self.msg_q.put(("info", info))

    def _send_clear(self):
        self._reset_meter()

    def _ensure_mode(self, want_peek):
        """确保仪表处于指定模式 (1=峰值保持, 0=实时)。
        0x12 是切换指令, 先按设备信息判断当前模式, 不符才发送一次并回读确认。"""
        if self._info is None:
            return False
        if int(self._info.get("peek", 0)) == int(want_peek):
            return True
        try:
            self._send(bytes([CMD_TOGGLE_PEAK]))
        except Exception as e:
            self._log(f"切换仪表模式失败: {e}")
            return False
        time.sleep(0.2)
        if not self.read_device_info():
            self._log("模式切换后未能重新读取设备信息, 请手动检查仪表")
            return False
        ok = int(self._info.get("peek", 0)) == int(want_peek)
        self._log(("仪表模式已切换为 " + ("峰值保持" if want_peek else "实时")) if ok
                  else "仪表模式切换未确认, 请手动检查仪表")
        return ok

    def _ensure_configured_mode(self):
        """按配置把仪表切到目标模式 (默认峰值保持)。"""
        want = 1 if self.cfg.get("meter_mode", MODE_PEAK) == MODE_PEAK else 0
        return self._ensure_mode(want)

    # ---- 仪表单位切换 (3 档: kgf.cm / lbf.in / N.m) ----
    def set_meter_unit(self, target):
        """把仪表单位切到 target。

        参考软件用 unitCommands = {0x15, 0x16, 0x13} 循环切档, 每次切完都重新
        读设备信息确认。这里逐条试并回读校验, 记住哪条指令对应哪个单位。
        """
        if target not in DISPLAY_UNITS:
            return False
        if self.ser is None or not self.ser.is_open:
            return False
        if self._info is not None and self._info.get("unit") == target:
            return True
        order = []
        known = self._unit_cmd_map.get(target)
        if known is not None:
            order.append(known)
        for c in METER_UNIT_COMMANDS:
            if c not in order:
                order.append(c)
        for c in order:
            try:
                self._send(bytes([c]))
            except Exception as e:
                self._log(f"切换仪表单位失败: {e}")
                self._reader_error = e
                return False
            if not self.read_device_info():
                continue
            if self._info is not None and self._info.get("unit") == target:
                self._unit_cmd_map[target] = c
                self._log(f"仪表单位已切换为 {target}")
                return True
        self._log(f"仪表单位切换失败 (目标 {target}), 请检查仪表")
        return False

    # ---- 接收数据分发 (接收线程调用, 与参考 DLL 的 SerialPortDataReceived 一致) ----
    def _on_chunk(self, data):
        """参考软件按"整块数据"分发, 这里保持同样规则:
             首字节 0x56(86)            -> 握手应答, 置 _ack_event
             14 字节且末字节 0x5A(90)   -> 设备信息帧, 置 _info_event
             其余                       -> 每 2 字节一个小端 UInt16 扭矩值
        """
        if not data:
            return
        if self._await_ack and data[0] == ACK_BYTE:
            self._await_ack = False
            self._ack_event.set()
            return
        if self._await_info:
            # 信息帧可能被拆成几次读到, 用独立缓冲拼满 14 字节
            self._info_buf.extend(data)
            if len(self._info_buf) < FRAME_LEN or self._info_buf[FRAME_LEN - 1] != FRAME_TAIL:
                return
            info = parse_info_frame(bytes(self._info_buf[:FRAME_LEN]))
            rest = bytes(self._info_buf[FRAME_LEN:])
            self._info_buf.clear()
            if info is not None:
                self._await_info = False
                self._val_carry = bytearray()      # 握手后重新对齐数值流
                self._apply_info(info)
                self._info_event.set()
            data = rest
            if not data:
                return
        buf = self._val_carry + bytearray(data)
        usable = len(buf) - (len(buf) % 2)
        self._val_carry = buf[usable:]
        now = time.monotonic()
        for i in range(0, usable, 2):
            raw = buf[i] | (buf[i + 1] << 8)
            val = convert_raw(raw, self._precision)
            self._last_value = val
            # 峰值判定交给主循环线程 (与参考软件在 ValueStream 订阅里处理等价),
            # 避免在接收线程里调用握手造成自己等自己
            try:
                if self._val_q.qsize() > 2000:
                    self._val_q.get_nowait()
                self._val_q.put(val)
            except Exception:
                pass
            # 界面刷新节流
            if now - self._last_gui_t >= (self.cfg.get("poll_interval_ms", 100) / 1000.0):
                self._last_gui_t = now
                self.msg_q.put(("reading", val, now))

    # ---- 定时记录 (仪表本身处于峰值保持, 读到的就是峰值) ----
    def _feed_value(self, val):
        """只更新界面用的实时值/峰值/状态, 记录由 _tick 按固定间隔执行。

        峰值按"本次清零以来出现过的最大值"累计: 仪表在峰值保持模式下本身就是
        峰值, 万一被切到实时模式, 这样算出来的也是峰值, 不会记到瞬时值。
        """
        if val is None:
            return
        disp = convert(val, self._meter_unit, self.cfg["display_unit"])
        if disp is None:
            return
        if self.record_mute or self._peak_frozen:
            return                      # 反转拧松阶段 / 本颗峰值已定: 不再累计
        trig = self.cfg["trigger_level"]
        self.state = "ACTIVE" if disp > trig else "IDLE"
        if self._after_clear:
            # 刚清零: 仪表可能还在吐清零前的残留帧, 这些值不参与峰值累计,
            # 否则会把上一颗的峰值又算成本颗(重复记录/偏大)。
            # 若仪表一直没有回到低值(拧松残留力), 1 秒后自动放行, 避免卡住不记录。
            if (disp <= trig * 0.3
                    or time.monotonic() - self._clear_t > 1.0):
                self._after_clear = False
                self._low_seen = True
            return
        if disp > float(self.peak_seen or 0.0) + 1e-9:
            self.peak_seen = disp
            self._pk_rise_t = time.monotonic()   # 峰值还在上升, 稳定判定重新计时
        if disp <= trig * 0.3:
            self._low_seen = True       # 仪表已回到低值, 允许下一次触发记录

    def _tick(self):
        """每 record_interval_s 秒执行一次:
             峰值 > 触发值 且 峰值已稳定 -> 记入这条峰值, 然后清零仪表;
             峰值 <= 触发值 或 还在上升 -> 本周期不记录, 也不清零。
        峰值稳定判定是为了不把拧紧上升段的中间值当成最终峰值, 同时让清零
        时刻固定落在峰值之后, 不会一会儿早一会儿晚。
        """
        cfg = self.cfg
        now = time.monotonic()
        self._capture_step(now)          # 控制器触发模式的采样窗口判定
        if self.link_lost:
            return                       # 仪表通讯中断: 不记录, 避免把旧值反复记入
        if not self.rec_enabled or self.record_mute or self.auto_driven:
            # 反转拧松阶段 / 自动化测试(由引擎逐颗取值)时, 仪表侧不自己记也不清零,
            # 否则慢速小扭矩拧紧会被反复触发清零(仪表不停响)
            return
        # 控制器触发模式: 只在控制器拧紧 OK 时按命令记录, 定时器不工作
        if cfg.get("record_mode", "interval") != "interval":
            return
        interval = max(0.2, float(cfg.get("record_interval_s", 5.0)))
        if now - self._last_record_t < interval:
            return
        # 记完已清零: 需先读到低值才允许记下一条, 防止把同一峰值重复记多条
        if cfg.get("auto_clear") and not self._low_seen:
            return
        disp = self.peak_seen           # 峰值(本次清零以来的最大值)
        if disp is None:
            return
        if disp <= cfg["trigger_level"]:
            return                      # 未超过触发值: 不记录, 也不清零
        if now - self._pk_rise_t < PEAK_STABLE_S:
            return                      # 峰值还在上升: 等稳定后再记, 不提前清零
        self._last_record_t = now
        self._do_record(disp)
        self._low_seen = False

    def _do_record(self, value, note=""):
        cfg = self.cfg
        judge = self._judge(value)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ncm = convert(value, cfg["display_unit"], "N.cm")
        row = {
            "time": ts,
            "value": round(value, 4),
            "unit": cfg["display_unit"],
            "judge": judge,
            "note": note,
            "ncm": round(ncm, 3) if ncm is not None else None,
            "no_feed": bool(getattr(self, "_no_echo", False)),
        }
        # Cmk 独占测试时, 记录只送到 Cmk 页面, 不进入扭矩记录表
        self.msg_q.put(("cmk_record" if self.cmk_mode else "record", row))
        if not self.cmk_mode:
            self._append_history(row)
        self._log(f"记入: {row['value']} {row['unit']}  ({row['ncm']} N.cm)  [{row['judge']}]"
                  + (f"  {note}" if note else ""))
        # 记入完立刻清零并重新握手, 准备下一个周期
        if cfg.get("auto_clear"):
            self._reset_meter(log=False)
            # 峰值已被这一颗用掉: 清零后重新累计, 否则下一颗会读到上一颗的峰值
            self.peak_seen = 0.0
            self._pk_rise_t = 0.0
            self._after_clear = True
            self._clear_t = time.monotonic()
            self._peak_frozen = False
        self._no_echo = False

    def _reset_peak_cycle(self, clear=True):
        """自动化/Cmk 每颗取值后强制复位: 清零仪表并让峰值从 0 重新累计。

        必须无条件执行(不受"记入后自动清零"开关影响), 否则下一颗会直接沿用
        上一颗的峰值, 表现为连续几颗数值完全一样且偏低。"""
        self.peak_seen = 0.0
        self._pk_rise_t = 0.0
        self._after_clear = True
        self._clear_t = time.monotonic()
        self._peak_frozen = False
        self.record_mute = False
        self._low_seen = True
        self._cap_active = False
        self._cap_max = None
        self._last_record_t = time.monotonic()
        if clear and self.connected:
            self._reset_meter(log=False)

    def record_from_controller(self, ctrl_torque=None):
        """控制器拧紧 OK 时触发: 开一个短采样窗口, 窗口内取"停止上升"后的最大值再记录。

        这样既不抢跑(OK 信号常比仪表锁存峰值早 50~100ms), 也不会延迟到下一次拧紧,
        记录值与仪表最终峰值一致; 触发值保护、去重、清零规则保持不变。
        """
        if not self.connected or self._last_value is None:
            return False
        now = time.monotonic()
        if self._cap_active:
            self._log("上一周期的峰值还在判定中, 忽略重复的锁附OK触发")
            return False
        if now - self._cap_done_t < CTRL_CAP_DEDUPE:
            return False
        if self.cfg.get("auto_clear") and not self._low_seen:
            # 仪表未回到低值(多为上一次拧松的反向力残留): 控制器本次锁附OK
            # 代表新的一颗, 仍要记录; 记录后会自动清零, 不能因此整轮失效
            self._log("仪表未回到低值(疑似拧松残留力), 仍按本次锁附OK记录")
        self._cap_active = True
        self._cap_started = now
        min_wait = self._cap_min_wait()
        # 采样窗口上限: 至少覆盖"延迟 + 稳定判定"再留 0.3s 余量
        self._cap_deadline = now + max(CTRL_CAP_MAX_WAIT,
                                       min_wait + CTRL_CAP_STABLE + 0.3)
        self._cap_max = convert(self._last_value, self._meter_unit,
                                self.cfg["display_unit"])
        self._cap_rise_t = now
        self._cap_ctrl = ctrl_torque
        return True

    def _cap_min_wait(self):
        """控制器OK后延迟多久再读峰值: 仪表峰值有时很快就回落/清零,
        留足延迟才能读到锁存后的最终峰值 (可在配置里调整)"""
        try:
            return max(0.05, float(self.cfg.get("capture_delay_s",
                                                CTRL_CAP_MIN_WAIT)))
        except Exception:
            return CTRL_CAP_MIN_WAIT

    def _capture_step(self, now):
        """采样窗口: 持续跟踪最大值, 峰值稳定 150ms 或超时后记入"""
        if not self._cap_active:
            return
        if not self.connected:
            self._cap_active = False
            self._log("采样窗口内仪表断线, 本次记录取消")
            return
        if self._last_value is not None:
            disp = convert(self._last_value, self._meter_unit, self.cfg["display_unit"])
            if disp is not None:
                eps = max(1e-9, abs(self._cap_max or 0.0) * 0.002)
                if self._cap_max is None or disp > self._cap_max + eps:
                    self._cap_max = disp
                    self._cap_rise_t = now
        fresh = (now - self._last_data_t) < 0.35
        stable = (now - self._cap_rise_t) >= CTRL_CAP_STABLE
        waited = now - self._cap_started
        if not ((waited >= self._cap_min_wait() and fresh and stable)
                or now >= self._cap_deadline):
            return
        self._cap_active = False
        self._cap_done_t = now
        disp, ctrl = self._cap_max, self._cap_ctrl
        self._cap_max = None
        self._cap_ctrl = None
        if disp is None or disp <= self.cfg["trigger_level"]:
            shown = "-" if disp is None else f"{disp:.4g}"
            self._log(f"控制器锁附OK, 但仪表峰值 {shown} 未超过触发值 "
                      f"{self.cfg['trigger_level']:g}, 本次不记录、不清零")
            return
        note = ""
        if ctrl:
            note = f"控制器扭矩 {float(ctrl):.3f} N.m"
        self._do_record(disp, note)
        self._low_seen = False

    def _append_history(self, row):
        """每条记录追加到当天 CSV, 供历史查询(程序重启后也能查)"""
        try:
            day = str(row.get("time") or "")[:10]
            if not day:
                return
            folder = _history_dir()
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, f"{day}.csv")
            new = not os.path.exists(path)
            with open(path, "a", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["工位", "时间", "值", "单位", "判定", "备注"])
                w.writerow([self.wb_name, row.get("time"), row.get("value"),
                            row.get("unit"), row.get("judge"), row.get("note", "")])
        except Exception:
            pass

    def _current_accuracy_pct(self):
        """当前方案所用电批型号的精度%(一对极7.5/二对极5)"""
        st = self.station or {}
        name = st.get("model")
        if not name:
            return None
        try:
            for m in (self.host.station_data.get("models") or []):
                if m.get("name") == name:
                    return station_store.model_accuracy_pct(m)
        except Exception:
            pass
        return None

    def _dynamic_limits(self):
        """控制器目标扭矩 ± 电批精度%, 换算到当前显示单位; 拿不到返回 None"""
        t = getattr(self, "_ctrl_target_nm", None)
        if not t or t <= 0:
            return None
        acc = self._current_accuracy_pct()
        if not acc:
            return None
        hi = convert(t * (1 + acc / 100.0), "N.m", self.cfg["display_unit"])
        lo = convert(t * (1 - acc / 100.0), "N.m", self.cfg["display_unit"])
        if hi is None or lo is None:
            return None
        return lo, hi

    def _judge(self, value):
        cfg = self.cfg
        hi, lo = cfg["upper_limit"], cfg["lower_limit"]
        # 优先按"控制器目标 ± 电批精度"判定; 没读到目标时回退到记录设置的上下限
        dyn = self._dynamic_limits()
        if dyn is not None:
            lo, hi = dyn
        if hi <= 0 and lo <= 0:
            return "—"
        if lo > 0 and value < lo:
            return "偏小(LO)"
        if hi > 0 and value > hi:
            return "偏大(HI)"
        return "合格(OK)"

    # ---- 读线程 ----
    def _reader_loop(self, evt, ser):
        """接收线程: 与参考软件 DataReceived 等价, 只管收数, 从不关串口"""
        while not evt.is_set():
            try:
                if ser is None or not ser.is_open:
                    time.sleep(0.05)
                    continue
                n = ser.in_waiting
                chunk = ser.read(n if n else 1)
                if chunk:
                    self._last_data_t = time.monotonic()
                    self._rx_bytes += len(chunk)
                    self._never_data = False
                    self._on_chunk(chunk)
            except Exception as e:
                if evt.is_set():
                    break
                self._reader_error = e
                self._log(f"读取中断: {e}")
                break

    def _watch_link(self):
        """串口未断但长时间收不到数据时的处理(每轮主循环调用)。

        · 超过 METER_DATA_TIMEOUT 无数据 -> 判定通讯中断(link_lost=True),
          界面按"未连接"提示, 数据恢复后自动回到已连接;
        · 持续无数据并超过退避间隔 -> 主动关闭旧串口再重开。USB 扩展口故障/拔插后
          旧的串口句柄会一直"已打开"却再也读不到数据, 不主动重开就永远连不上,
          只能手动点 [连接]。

        返回 True 表示已关闭串口, 本轮应回到主循环顶部按 _auto_connect 重新打开。
        """
        now = time.monotonic()
        if self._last_data_t and now - self._last_data_t > METER_DATA_TIMEOUT:
            silent = now - self._last_data_t
            # 连上后一个字节都没收到(设备假死): 用短间隔快速重开;
            # 正常工作中偶尔没数据: 必须等 20 秒, 避免误判断线打断测试
            base = 4.0 if self._never_data else METER_REOPEN_AFTER
            if not self.link_lost:
                self.link_lost = True
                self.state = "IDLE"
                self.peak_seen = 0.0
                self._status("通讯中断(未收到仪表数据)")
                self._log("扭矩测试仪通讯中断: COM 口仍在但已收不到任何数据, "
                          "判定为仪表已断开。请检查仪表电源/接线, 恢复后会自动回到已连接")
            elif silent >= base + self._reopen_wait:
                inc = 6.0 if self._never_data else 20.0
                cap = max(inc, METER_REOPEN_MAX - base)
                self._reopen_wait = min(self._reopen_wait + inc, cap)
                self._log(f"【自动重连】已 {silent:.0f} 秒收不到仪表数据, "
                          f"主动关闭并重新打开串口 (COM {self.cfg.get('port')})")
                self._teardown_and_reconnect(delay=0.2)
                return True
        elif self.link_lost:
            self.link_lost = False
            self._reopen_wait = 0.0
            self._never_data = False
            self.state = "IDLE"
            self.peak_seen = 0.0
            self._status("已连接")
            self._log("扭矩测试仪通讯恢复, 已重新连接")
        return False

    def _teardown_and_reconnect(self, delay=0.3):
        """关闭端口、复位记录状态机, 准备重连 (只有读异常才会走到这里)"""
        self._close_port()
        self.last_reconnect_try = 0.0
        self._reader_error = None
        self.state = "IDLE"
        self.peak_seen = 0.0
        self._status("已断开, 重连中…")
        time.sleep(delay)

    # ---- 主循环 ----
    def run(self):
        while not self._stop:
            try:
                while True:
                    cmd, args = self.cmd_q.get_nowait()
                    self._handle_cmd(cmd, args)
            except queue.Empty:
                pass

            if not self.connected:
                now = time.monotonic()
                interval = 3.0 if self._open_err31 else 1.0
                # 只有用户点过"连接"才自动重连; 手动"断开"后保持断开, 不再自己连回去
                if (self._auto_connect and self.cfg.get("port")
                        and now - self.last_reconnect_try > interval):
                    self.last_reconnect_try = now
                    self._status("连接中…")
                    self._connect_and_init()
                time.sleep(0.1)
                continue

            if self._reader_error is not None:
                self._log("通讯中断(读异常), 准备重连…")
                self._teardown_and_reconnect(delay=0.3)
                continue

            # 处理接收线程送来的扭矩值 (等价于参考软件订阅 ValueStream)
            drained = 0
            while drained < 500:
                try:
                    val = self._val_q.get_nowait()
                except queue.Empty:
                    break
                self._feed_value(val)
                drained += 1

            # 仪表已断开但串口没断(USB 线从仪表侧拔掉 / 仪表断电 / 仪表休眠):
            # 收不到数据就判定为通讯中断, 界面按"未连接"提示; 数据恢复后自动回到已连接。
            # 但 USB 扩展口故障后 Windows 上旧句柄会一直是"已打开"却再也读不到数据,
            # 表现为"一直显示自动重连却永远连不上, 必须手动点连接"。所以持续无数据
            # 超过 METER_DATA_TIMEOUT 后再按退避(1s→2s→…→12s)主动关掉重开一次。
            if self._watch_link():
                continue

            self._tick()
            time.sleep(0.02)

        self._close_port()

    def _connect_and_init(self):
        self._never_data = False
        if not self._open_port():
            if self._open_err31:
                self._status("仪表USB异常, 请拔插USB线")
            else:
                self._status("已断开, 重连中…")
            return
        port = self.cfg.get("port", "")
        if port:
            self._tried_ports.add(port)
        self._rx_bytes = 0
        self._reader_error = None
        self._last_data_t = time.monotonic()
        self.link_lost = False
        self.state = "IDLE"
        self.peak_seen = 0.0
        self._last_record_t = time.monotonic()
        self._start_reader()
        time.sleep(0.15)

        # 与参考软件 Connect() 一致: 打开串口后立即做一次 ReadDeviceInfo
        ok_info = self.read_device_info()
        if not ok_info:
            # 当前端口完全收不到数据: 不自动跳到其它 CH340 端口。
            # 现场通常还有别的 CH340 设备(如另一个控制器), 跳过去只会"连上了但永远没数据",
            # 表现就是要手动点连接才能回到仪表端口。端口选错请用 [扫描端口] 重新选。
            if self._rx_bytes == 0:
                self._log(f"端口 {port} 收不到任何数据: 请确认仪表接在该端口"
                          f"(可用 [扫描端口] 重新选择), 无数据时会自动重连")
            self._log("未识别到仪表型号, 0.6s 后重试识别…")
            time.sleep(0.6)
            ok_info = self.read_device_info()
        if ok_info:
            self._log(f"仪表信息: {self._info['model']}  单位={self._info['unit']}  "
                      f"精度=1/{self._precision}  模式={'峰值保持' if self._info['peek'] else '实时'}")
            # 连接/复位后按配置校正模式 (默认峰值保持)
            self._ensure_configured_mode()
            # 界面选过的仪表单位在连接后生效
            want_unit = self.cfg.get("display_unit")
            if want_unit in DISPLAY_UNITS and self._info.get("unit") != want_unit:
                self.set_meter_unit(want_unit)
        else:
            self._log("仪表型号识别失败, 将以默认参数接收数据 (状态: 已连接/未识别)")

        # 已收到仪表应答/数据流, 说明端口正确: 若与请求端口不同则通知界面同步保存
        if port and self._rx_bytes > 0 and port != self._requested_port:
            self._requested_port = port
            self.msg_q.put(("port_changed", port))
        self.connected = True
        if ok_info:
            self._never_data = False
            self._status("已连接")
        elif self._rx_bytes > 0:
            self._never_data = False
            self._status("已连接(未识别型号)")
        else:
            # 串口打开了, 但握手没有任何应答、一个字节都没收到:
            # 典型是 USB 扩展口/供电故障后仪表"假死", 旧句柄能打开却读不到数据。
            # 标记 never_data, 由主循环用较短的间隔自动关掉串口重开(不用等 20 秒)
            self._never_data = True
            self.link_lost = True
            self._status("已打开串口, 但仪表无任何数据(自动重连中…)")
        if self.cfg.get("clear_on_connect"):
            self._reset_meter()

    def _handle_cmd(self, cmd, args):
        if cmd == "connect":
            self.cfg.update(args[0])
            self._tried_ports = set()
            self._requested_port = str(self.cfg.get("port") or "")
            self._auto_connect = True      # 用户主动连接 -> 允许断线自动重连
            if self.connected:
                self._close_port()
            self.last_reconnect_try = 0.0
        elif cmd == "disconnect":
            # 用户主动断开: 停止自动重连, 断开后不会再自己连回去
            self._auto_connect = False
            self._close_port()
            self._status("未连接")
            self._log("已按用户操作断开扭矩测试仪, 自动重连已关闭")
        elif cmd == "reset":
            self._log("执行软件复位…")
            self._tried_ports = set()
            self.state = "IDLE"
            self.peak_seen = 0.0
            self._pk_rise_t = 0.0
            self._low_seen = True
            self._last_record_t = time.monotonic()
            # 与参考软件一致: 只发 0x11 + 重新握手, 不关闭、不重开串口
            if self.ser is not None and self.ser.is_open:
                if self._reset_meter():
                    self._ensure_configured_mode()
                    self._status("已连接")
                    self._log("软件复位完成 (清零 + 重新握手, 未重新打开串口)")
                else:
                    self._status("已连接")
                    self._log("复位握手未收到应答, 请检查仪表显示")
            else:
                self._auto_connect = True
                self.last_reconnect_try = 0.0
                self._status("连接中…")
        elif cmd == "manual_clear":
            if self.connected:
                self._send_clear()
            self.state = "IDLE"
            self.peak_seen = 0.0
            self._pk_rise_t = 0.0
            self._low_seen = True
            self._after_clear = True
            self._clear_t = time.monotonic()
            self._peak_frozen = False
            self._last_record_t = time.monotonic()
        elif cmd == "mute_record":
            # 反转拧松阶段静默: 反转数据不计入峰值;
            # 解除静默时冻结当前峰值并等主程序读取, 读取后由 record_value 清零
            self.record_mute = bool(args[0])
            self._cap_active = False
            self._cap_max = None
            if not self.record_mute:
                self._peak_frozen = True
        elif cmd == "set_auto_driven":
            # 自动化测试: 仪表侧停止定时记录/清零, 由引擎每颗读完峰值后调 record_value
            self.auto_driven = bool(args[0])
            self._cap_active = False
            self._cap_max = None
            self.peak_seen = 0.0
            self._pk_rise_t = 0.0
            self._low_seen = True
            self._after_clear = True
            self._clear_t = time.monotonic()
            self._peak_frozen = False
            self._last_record_t = time.monotonic()
        elif cmd == "record_value":
            # 引擎取到本颗最终峰值后调用: 记入表格/历史, 然后强制清零并重新累计
            try:
                nm = float(args[0])
            except (TypeError, ValueError, IndexError):
                return
            disp = convert(nm, "N.m", self.cfg["display_unit"])
            if disp is None:
                return
            if disp <= self.cfg["trigger_level"]:
                self._log(f"本颗峰值 {disp:.3f} {self.cfg['display_unit']} "
                          f"低于触发值, 未记入")
                self._reset_peak_cycle()
                return
            note = str(args[1]) if len(args) > 1 and args[1] is not None else ""
            self._no_echo = True          # 这一条不再回灌给引擎(否则下一颗会读到上一颗的值)
            self._do_record(disp, note)
            self._low_seen = True
            # _do_record 在"自动清零"开启时已清零过, 这里不再重复发清零(避免仪表响两声)
            self._reset_peak_cycle(clear=not self.cfg.get("auto_clear"))
        elif cmd == "set_mode":
            self.cfg["meter_mode"] = args[0]
            if self.connected:
                ok = self._ensure_configured_mode()
                if (args[0] == MODE_PEAK and not ok and self._info is not None
                        and not self._mode_warned):
                    self._mode_warned = True
                    self._log("警告: 仪表没有进入「峰值保持」模式, 当前读数可能是瞬时值; "
                              "请在仪表上手动切到峰值保持后重新开始测试 "
                              "(软件仍按最大值记录, 但建议修正模式)")
                elif ok:
                    self._mode_warned = False
        elif cmd == "set_unit":
            target = args[0]
            self.cfg["display_unit"] = target
            if self.connected:
                self.set_meter_unit(target)
        elif cmd == "record_on_ok":
            self.record_from_controller(args[0] if args else None)
        elif cmd == "record_peak_now":
            # Cmk: 拧松结束后直接取仪表锁存的峰值(不再开采样窗口), 记入后清零;
            # 这样读到的一定是拧紧峰值, 不会混入拧松(反转)时的数据
            val = self.peak_seen
            if val <= 0:
                val = convert(self._last_value or 0.0, self._meter_unit,
                              self.cfg["display_unit"]) or 0.0
            if val <= self.cfg["trigger_level"]:
                self._log(f"Cmk 本颗峰值 {val:.3f} {self.cfg['display_unit']} "
                          f"低于触发值, 未记入")
                self._reset_peak_cycle()
                return
            note = str(args[0]) if args and args[0] is not None else ""
            self._no_echo = True          # Cmk 记录不回灌给引擎
            self._do_record(val, note)
            self._low_seen = True
            self._reset_peak_cycle(clear=not self.cfg.get("auto_clear"))
        elif cmd == "new_screw":
            # 新的一颗开始拧紧: 解除静默/冻结, 峰值从 0 重新累计(仪表上一颗已清零)
            self._reset_peak_cycle(clear=False)
            self._after_clear = False
        elif cmd == "manual_record":
            val = self.peak_seen if self.peak_seen else (self._last_value or 0.0)
            disp = convert(val, self._meter_unit, self.cfg["display_unit"])
            self._do_record(disp if disp is not None else 0.0)
        elif cmd == "set_recording":
            self.rec_enabled = bool(args[0])
            if self.rec_enabled:
                # 重新开始时清掉上一轮遗留的采样/低值状态和旧峰值
                self._cap_active = False
                self._cap_max = None
                self._low_seen = True
                self.peak_seen = 0.0
                self._pk_rise_t = 0.0
                self._after_clear = True
                self._clear_t = time.monotonic()
                self._peak_frozen = False
                self.record_mute = False
                self._last_record_t = time.monotonic()
            self._log("自动记录: " + ("开" if self.rec_enabled else "关"))
        elif cmd == "set_cmk_mode":
            # Cmk 独占: 关掉常规记录, 仪表切峰值模式并清零, 之后只按控制器 OK 触发采样
            self.cmk_mode = bool(args[0])
            if self.cmk_mode:
                self.rec_enabled = False
                self._cap_active = False
                self._cap_max = None
                self._low_seen = True
                self.cfg["meter_mode"] = MODE_PEAK
                self._ensure_configured_mode()
                self._send_clear()
                self._log("Cmk 独占测试已生效: 扭矩记录暂停, 仪表切峰值模式并清零")
            else:
                self._log("Cmk 独占测试结束: 扭矩记录功能可恢复使用")
        elif cmd == "update_cfg":
            self.cfg.update(args[0])
            if "device_unit" in args[0]:
                self._meter_unit = args[0]["device_unit"]


# ---------- Cmk 报告导出 (直接使用官方模板, 仅填数据) ----------
CMK_DATA_COLS = ("D", "F", "H", "J", "L")   # 实测值 5 列


def _cmk_num(v):
    """数值转 Excel 文本: 去掉多余的 0"""
    txt = ("%.6f" % float(v)).rstrip("0").rstrip(".")
    return txt if txt not in ("", "-0") else "0"


def _xlsx_cell_re(ref):
    return re.compile(r'<c\s+r="%s"(?P<attrs>[^>]*?)(?:/>|>(?P<inner>.*?)</c>)'
                      % re.escape(ref), re.S)


def _xlsx_cell_attrs(attrs):
    """去掉单元格的类型标记(数值/公式不需要 t="s" 等), 保留样式"""
    return re.sub(r'\s+t="[^"]*"', "", attrs or "")


def _xlsx_set_value(xml, ref, value):
    """把某个单元格改成数值; value=None 表示清空该单元格(保留样式)"""
    m = _xlsx_cell_re(ref).search(xml)
    if not m:
        return xml
    attrs = _xlsx_cell_attrs(m.group("attrs"))
    if value is None:
        new = f'<c r="{ref}"{attrs}/>'
    else:
        new = f'<c r="{ref}"{attrs}><v>{_cmk_num(value)}</v></c>'
    return xml[:m.start()] + new + xml[m.end():]


def _xlsx_set_formula(xml, ref, formula, cached):
    """把某个单元格改成公式, 同时写入一份正确缓存值(不重算也显示正确)"""
    m = _xlsx_cell_re(ref).search(xml)
    if not m:
        return xml
    attrs = _xlsx_cell_attrs(m.group("attrs"))
    new = (f'<c r="{ref}"{attrs}><f>{formula}</f>'
           f'<v>{_cmk_num(cached)}</v></c>')
    return xml[:m.start()] + new + xml[m.end():]


def _xlsx_calc_on_load(xml):
    """让 Excel/WPS 打开时重算全部公式(模板缓存值已经过期)"""
    calc = '<calcPr calcId="191029" fullCalcOnLoad="1"/>'
    if re.search(r"<calcPr[^>]*/>", xml):
        return re.sub(r"<calcPr[^>]*/>", calc, xml, count=1)
    if re.search(r"<calcPr[^>]*>.*?</calcPr>", xml, re.S):
        return re.sub(r"<calcPr[^>]*>.*?</calcPr>", calc, xml, count=1)
    return xml.replace("</workbook>", calc + "</workbook>")


def _cmk_chart_auto_axis(xml):
    """把管制图数值轴(Y 轴)的固定上下限去掉, 改为自动缩放。

    模板把 Y 轴写死成 90~120(N.cm), 只适用 100N.cm 规格;
    测 50N.cm 等其它规格时数据全落在轴外, 图表看上去就是"空的"。
    去掉 <c:max>/<c:min> 后 Excel/WPS 会按实际数据自动定范围。
    """
    def fix(m):
        block = m.group(0)
        block = re.sub(r"<c:max [^>]*/>", "", block)
        block = re.sub(r"<c:min [^>]*/>", "", block)
        return block
    return re.sub(r"<c:valAx>.*?</c:valAx>", fix, xml, flags=re.S)


def export_cmk_report(path_out, target_ncm, samples, template_path=None, tol_pct=None):
    """把采集到的连续 N 组 N.cm 数据写入官方 Cmk 模板的实测值区域。

    只改 4 处, 其余(图表/图片/样式/公式/合并单元格)原样保留:
      E5 = 抽样数量 ; E6 = 规格值(N.cm)
      规格上限 N6 / 规格下限 X6 按所选公差写成公式: N6=E6*(1+tol), X6=E6*(1-tol)
      实测值区: D/F/H/J/L 列 (每格与右侧一格合并), 第 8 行起每行 5 个,
                从左往右、从上到下共 50 个 -> 第 8~17 行, 第 18~20 行清空

    实现方式: 直接用 zipfile 改写 xl/worksheets/sheet1.xml 的单元格 XML,
    不经 openpyxl, 避免保存时丢掉模板里的「管制图」与截图。
    """
    import zipfile
    if template_path is None:
        template_path = _resource_path(CMK_TEMPLATE_NAME)
    if tol_pct is None:
        tol_pct = CMK_TOL_PCT
    vals = [float(s["ncm"]) for s in samples][:CMK_SAMPLE_COUNT]
    target = round(float(target_ncm), 2)
    up = 1.0 + float(tol_pct) / 100.0
    low = 1.0 - float(tol_pct) / 100.0

    with zipfile.ZipFile(template_path, "r") as zin:
        sheets = sorted(n for n in zin.namelist()
                        if re.match(r"^xl/worksheets/sheet\d+\.xml$", n))
        if not sheets:
            raise IOError("Cmk 模板缺少工作表")
        sheet_name = sheets[0]
        sheet = zin.read(sheet_name).decode("utf-8")
        book = zin.read("xl/workbook.xml").decode("utf-8")

        sheet = _xlsx_set_value(sheet, "E5", len(vals))       # 抽样数量
        sheet = _xlsx_set_value(sheet, "E6", target)          # 规格值
        sheet = _xlsx_set_formula(sheet, "N6", "E6*" + _cmk_num(up),
                                  target * up)                # 规格上限
        sheet = _xlsx_set_formula(sheet, "X6", "E6*" + _cmk_num(low),
                                  target * low)               # 规格下限
        # 先清空实测值区(第 8~20 行), 公式格一律不碰
        for r in range(8, 21):
            for col in CMK_DATA_COLS:
                sheet = _xlsx_set_value(sheet, f"{col}{r}", None)
        # 从左往右、从上到下填写 50 组
        for i, v in enumerate(vals):
            r = 8 + i // len(CMK_DATA_COLS)
            col = CMK_DATA_COLS[i % len(CMK_DATA_COLS)]
            sheet = _xlsx_set_value(sheet, f"{col}{r}", round(v, 2))
        book = _xlsx_calc_on_load(book)
        # 管制图 Y 轴改为自动缩放(模板写死 90~120, 换规格后图会看不见)
        charts = {}
        for n in zin.namelist():
            if re.match(r"^xl/charts/chart\d+\.xml$", n):
                charts[n] = _cmk_chart_auto_axis(
                    zin.read(n).decode("utf-8")).encode("utf-8")

        tmp_out = path_out + ".tmp"
        with zipfile.ZipFile(tmp_out, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == sheet_name:
                    data = sheet.encode("utf-8")
                elif item.filename == "xl/workbook.xml":
                    data = book.encode("utf-8")
                elif item.filename in charts:
                    data = charts[item.filename]
                info = zipfile.ZipInfo(item.filename, date_time=item.date_time)
                info.compress_type = item.compress_type
                info.external_attr = item.external_attr
                zout.writestr(info, data)
    os.replace(tmp_out, path_out)


CMK_NOTICE_ITEMS = (
    "1. 测试不同扭矩规格时，应选用量程相匹配的扭力测试块与扭矩测试仪，"
    "以保证测试系统稳定、测量结果准确。",
    "2. 电批须保持垂直固定，批头应与测试块中心对中，"
    "避免因装夹歪斜导致实际输出扭矩产生偏差。",
    "3. 应确保电批的同轴度良好，防止拧紧过程中批头摆动幅度过大而引起扭矩损耗，"
    "从而影响测试结果的准确性。",
)


class CmkNoticeDialog(tk.Toplevel):
    """Cmk 测试前的注意事项: 必须勾选「我已阅读并确认」才允许开始"""

    def __init__(self, parent):
        super().__init__(parent)
        self.result = False
        self.title("Cmk 测试注意事项")
        self.transient(parent.winfo_toplevel())
        self.resizable(False, False)
        wrap = ttk.Frame(self, padding=14)
        wrap.pack(fill="both", expand=True)
        ttk.Label(wrap, text="开始 Cmk 测试前，请先研读以下注意事项：",
                  font=("Microsoft YaHei", 11, "bold")).pack(anchor="w")
        for item in CMK_NOTICE_ITEMS:
            ttk.Label(wrap, text=item, wraplength=560, justify="left",
                      font=("Microsoft YaHei", 10)).pack(anchor="w", pady=(8, 0))
        self.var_read = tk.BooleanVar(value=False)
        ttk.Checkbutton(wrap, text="我已阅读并确认以上注意事项",
                        variable=self.var_read,
                        command=self._sync).pack(anchor="w", pady=(14, 0))
        bar = ttk.Frame(wrap)
        bar.pack(fill="x", pady=(12, 0))
        self.btn_ok = ttk.Button(bar, text="开始 Cmk 测试", command=self._ok,
                                 state="disabled")
        self.btn_ok.pack(side="right", padx=4)
        ttk.Button(bar, text="取消", command=self._cancel).pack(side="right")
        self.bind("<Escape>", lambda e: self._cancel())
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.update_idletasks()
        try:
            top = parent.winfo_toplevel()
            x = top.winfo_rootx() + (top.winfo_width() - self.winfo_width()) // 2
            y = top.winfo_rooty() + (top.winfo_height() - self.winfo_height()) // 3
            self.geometry("+%d+%d" % (max(0, x), max(0, y)))
        except Exception:
            pass
        self.grab_set()

    def _sync(self):
        self.btn_ok.config(state="normal" if self.var_read.get() else "disabled")

    def _ok(self):
        if not self.var_read.get():
            return
        self.result = True
        self.destroy()

    def _cancel(self):
        self.result = False
        self.destroy()


def ask_cmk_notice(parent):
    """弹出 Cmk 注意事项并等待确认; 返回 True 表示已阅读并同意开始"""
    dlg = CmkNoticeDialog(parent)
    parent.wait_window(dlg)
    return dlg.result


# ---------- GUI ----------
class LiveCurve(ttk.Frame):
    """扭矩记录页的拧紧过程曲线。
    数据来源固定为**电批控制器**上报的扭矩曲线 (ctrl_curve_live), 不使用扭矩测试仪;
    显示整个拧紧"过程"而不只是最终结果。每记入一条记录时在曲线上打标记。"""

    COL_LINE = "#0a66c2"
    COL_MARK = "#d93025"
    MAX_POINTS = 1500

    def __init__(self, parent, height=190):
        super().__init__(parent)
        import matplotlib
        matplotlib.use("TkAgg")
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei",
                                                  "Arial Unicode MS"]
        matplotlib.rcParams["axes.unicode_minus"] = False

        self.fig = Figure(figsize=(6.0, 1.9), dpi=96, facecolor="#ffffff")
        self.ax = self.fig.add_subplot(111)
        self.fig.subplots_adjust(left=0.07, right=0.99, top=0.88, bottom=0.20)
        self.canvas = FigureCanvasTkAgg(self.fig, master=self)
        self.canvas.get_tk_widget().configure(height=height)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)

        self.vals = []          # 当前滚动窗口内的实时读数
        self.marks = []         # 记录点在 vals 中的下标
        self.segments = []      # 每一条记录的完整过程数据(自上一次标记起)
        self._seg_buf = []
        self._dirty = False
        self._job = None
        self.unit = "N·m"       # 控制器曲线固定为 N·m, 不随仪表显示单位变化
        self.coverage = None    # 曲线覆盖率(已取点数/控制器总点数), None 表示未知
        self._redraw()

    def set_series(self, vals, coverage=None, clear=False):
        """整条曲线替换为控制器本次上报的曲线(控制器曲线缓冲采样, 非仪表读数)。
        coverage = 本次曲线覆盖率(已取点数/控制器总点数); clear=True 表示新一颗开始。"""
        vals = list(vals or [])
        new_cycle = clear or not vals or len(vals) < len(self.vals)
        if new_cycle:
            # 新一轮拧紧(曲线清空/变短): 无条件清掉上一轮的标记, 避免标记残留
            self.marks = []
            self._seg_buf = []
        trimmed = vals[-self.MAX_POINTS:]
        shift = len(vals) - len(trimmed)
        if shift > 0 and self.marks:
            # 曲线超长截断: 标记下标同步平移, 保持在同一个采样点
            self.marks = [m - shift for m in self.marks if m - shift >= 0]
        self.vals = trimmed
        if coverage is not None:
            try:
                self.coverage = float(coverage)
            except Exception:
                pass
        self._dirty = True
        self._schedule()

    def set_unit(self, unit):
        self.unit = unit or ""
        self._dirty = True
        self._schedule()

    def mark(self):
        """记入一条记录: 在本颗曲线的峰值点打标记, 并保存这一颗螺丝的完整过程"""
        if self.vals:
            peak = max(range(len(self.vals)), key=lambda i: self.vals[i])
            self.marks.append(peak)
        self.segments.append(list(self.vals))
        if len(self.segments) > 200:
            del self.segments[0]
        self._dirty = True
        self._schedule()

    def clear(self):
        self.vals = []
        self.marks = []
        self.segments = []
        self._seg_buf = []
        self.coverage = None
        self._dirty = True
        self._schedule()

    def _schedule(self):
        # 8Hz 左右重绘, 避免高刷新率下界面卡顿
        if self._job is None:
            self._job = self.after(120, self._redraw)

    def _redraw(self):
        self._job = None
        if not self._dirty:
            return
        self._dirty = False
        ax = self.ax
        ax.clear()
        ax.set_facecolor("#ffffff")
        ax.grid(True, axis="y", linestyle="--", linewidth=0.6, alpha=0.5)
        ax.set_axisbelow(True)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        ax.tick_params(labelsize=7)
        title = "拧紧过程曲线 (电批控制器估算扭矩)"
        if self.coverage is not None and self.vals:
            title += f"  覆盖率 {self.coverage * 100:.0f}%"
        ax.set_title(title, fontsize=9, color="#333")
        ax.set_xlabel("采样点", fontsize=7)
        ax.set_ylabel("扭矩" + (f" ({self.unit})" if self.unit else ""), fontsize=7)
        if not self.vals:
            ax.text(0.5, 0.5, "等待电批控制器上报拧紧曲线", transform=ax.transAxes,
                    ha="center", va="center", fontsize=9, color="#999")
            self.canvas.draw_idle()
            return
        xs = list(range(len(self.vals)))
        ax.plot(xs, self.vals, color=self.COL_LINE, linewidth=1.2)
        mk = [m for m in self.marks if 0 <= m < len(self.vals)]
        if mk:
            ax.plot(mk, [self.vals[m] for m in mk], "o", color=self.COL_MARK,
                    markersize=4, zorder=5)
        ax.set_xlim(0, max(1, len(self.vals) - 1))
        lo = min(self.vals)
        hi = max(self.vals)
        span = (hi - lo) or max(hi, 1.0) or 1.0
        ax.set_ylim(min(0.0, lo), hi + span * 0.15)
        self.canvas.draw_idle()


class Workbench(ttk.Frame):
    """一个工位: 1 台扭矩测试仪(USB 虚拟串口) + 1 台电批控制器(TCP/RTU)。
    工位下可挂多个「工作站台」(不同电批测试参数), 运行时选一个使用。
    2.0 可同时存在最多 4 个工位, 各自独立线程与界面, 可同时并行测试。"""

    def __init__(self, parent, host, position):
        super().__init__(parent, style="Card.TFrame", padding=8)
        self.host = host
        self.position = dict(position or {})
        self.wb_name = self.position.get("name") or "工位"
        self.ctrl_lock_count = 0        # 控制器锁附计数(老化时仪表可能没接)
        self.station = host.station_for(self.position)
        self._ui_ready = False        # 界面参数回填完成前, 不触发自动保存

        self.cfg = self._load_config()
        self.records = []
        self._auto_prev_interval = None   # 自动测试期间临时缩短记录间隔, 结束后恢复
        self._lock_ok_prev = False        # 控制器锁附OK边沿检测
        self._ctrl_ok_paused = False      # 控制器触发记录模式下因断线暂停
        self._ctrl_target_nm = None       # 当前程序目标扭矩
        self._ctrl_prev_target_nm = None  # 上一次(切换前)的目标扭矩
        self._need_rev_clear = False      # 目标扭矩变小: 下次拧松后清零仪表
        self._ctrl_rev_active = False     # 控制器正在反转(拧松)
        self._ctrl_state_prev = -1        # 上一帧控制器状态
        self._cmk_locked = False          # Cmk 独占测试中: 扭矩记录被锁定
        self._cmk_saved_lock = None       # 进入 Cmk 前的记录设置(退出后恢复)
        self.msg_q = queue.Queue()
        self.worker = SerialWorker(self.msg_q)
        # 多个工位共用一台电脑: 已打开串口后其它工位不能再打开同一 COM 口
        self.worker.reserved_ports = lambda: self.host.other_meter_ports(
            self.position.get("id"))
        self.worker.update_config(self.cfg)
        self.worker.start()

        self.station_path = host.station_path
        self.station_data = host.station_data
        self.engine = auto_engine.TestEngine(self.msg_q, hooks={
            "prepare_meter": self._prepare_meter,
            "meter_online": self._meter_online,
            "meter_info": self._meter_info,
            "auto_meter": self._auto_meter_nm,
            "meter_prompt": self._meter_prompt,
            "meter_mute": self._meter_mute,
            "record_sample": self._record_sample,
        })

        self._build_ui()
        self.engine.start()
        self._poll_queue()
        self._refresh_ports()
        self._apply_cfg_to_ui()
        # 参数回填完成: 之后用户改动才会自动应用/保存
        self._ui_ready = True

        # 按站台配置自动连接: 仪表有串口就自动连, 控制器填了 IP/COM 就自动连,
        # 这样 4 个工作台开机即各自在线, 可同时开始测试
        if self.cfg.get("port"):
            self.after(500, lambda: self._on_connect(quiet=True))
        self.after(900, self._auto_connect_ctrl)

    def _auto_connect_ctrl(self):
        """按工位参数自动连接电批控制器(TCP 用 IP, RTU 用 COM)"""
        try:
            st = self.position or {}
            # 只有用户配置过的控制器才自动连接, 避免拿默认 IP 反复重试
            if not st.get("ctrl_configured"):
                return
            proto = "RTU" if st.get("protocol") == "RTU" else "TCP"
            if self.engine.connected:
                return
            if proto == "TCP" and not str(st.get("ip") or "").strip():
                return
            if proto == "RTU" and not str(st.get("com") or "").strip():
                return
            cfg = {
                "protocol": proto,
                "ip": str(st.get("ip") or "192.168.1.123"),
                "port": int(st.get("port") or 502),
                "slave": int(st.get("slave") or 1),
                "com": str(st.get("com") or ""),
                "baud": int(st.get("baud") or 115200),
                "parity": str(st.get("parity") or "N"),
                "stopbits": int(st.get("stopbits") or 1),
                "timeout": 1.2,
            }
            # 同一控制器只能被一个工位连接, 否则两个工位会互相抢通讯
            owner = self.host.ctrl_addr_owner(self.position.get("id"), cfg)
            if owner:
                self._append_log(f"控制器地址已被工位「{owner}」连接, 本工位不自动连接")
                return
            self.engine.send("connect", cfg)
        except Exception:
            pass

    def auto_match_station(self):
        """控制器识别到电批型号后, 自动匹配方案库中同型号的方案"""
        try:
            self.host._auto_match_station(self.position.get("id"))
        except Exception:
            pass

    def overview(self):
        """给主控台总览表用的一行状态汇总"""
        try:
            cstate = self.controller_tab.var_state.get() or "未连接"
        except Exception:
            cstate = "已连接" if self.engine.connected else "未连接"
        if self.worker.meter_online():
            mstate = "在线"
        elif getattr(self.worker, "link_lost", False):
            mstate = "通讯中断"
        else:
            mstate = "未连接"
        pos = self.position or {}
        prog = "TCP %s:%s" % (pos.get("ip") or "-", pos.get("port") or "-")
        if pos.get("protocol") == "RTU":
            prog = "RTU %s/%s" % (pos.get("com") or "-", pos.get("slave") or "-")
        return {"meter": self.cfg.get("port") or "—", "ctrl": prog,
                "station": self.station.get("name") or "—",
                "mstate": mstate, "cstate": cstate,
                "torque": self.var_rt.get() if hasattr(self, "var_rt") else "—",
                "rec": str(len(self.records))}

    # ---- 工位下的测试方案 ----
    def station_names(self):
        return self.host.station_names_of(self.position)

    def ctrl_model_names(self):
        """控制器读到的电批型号名(未连接/未匹配返回空列表)"""
        ct = getattr(self, "controller_tab", None)
        if ct is None:
            return []
        return [str(n) for n in (getattr(ct, "_last_model_names", None) or []) if n]

    def switch_station(self, sid):
        """切换本工位当前使用的工作站台(测试参数随之切换, 设备连接不变)"""
        st = self.host.station_by_id(sid)
        if not st:
            return
        self.position["active_station"] = sid
        self.station = dict(st)
        try:
            self.host.persist_position(self.position)
        except Exception:
            pass
        try:
            self.controller_tab._load_timed_from_station()
            self.controller_tab._load_conn_from_station()
        except Exception:
            pass
        if getattr(self, "auto_tab", None) is not None:
            try:
                self.auto_tab.refresh_stations()
            except Exception:
                pass
        try:
            self._append_log(f"已切换测试方案: {st.get('name')}")
        except Exception:
            pass

    def save_station(self):
        """设备参数变化: 保存到工位(控制器参数属于工位), 并同步到当前站台"""
        try:
            self.host.persist_position(self.position)
            # 兼容「站台参数」页: 工位设备参数同时写到当前站台, 便于统一查看
            self.station.update({
                "protocol": self.position.get("protocol"),
                "ip": self.position.get("ip"),
                "port": self.position.get("port"),
                "slave": self.position.get("slave"),
                "com": self.position.get("com"),
                "baud": self.position.get("baud"),
                "parity": self.position.get("parity"),
                "stopbits": self.position.get("stopbits"),
            })
            self.host.persist_station(self.station)
        except Exception:
            pass

    # ---- 配置 ----
    def _load_config(self):
        """本工位配置 = 全局默认配置 + 本工位的仪表串口/单位覆盖"""
        return self.host.make_cfg(self.position)

    def _save_config(self):
        """保存: 通用记录参数写全局配置, 仪表串口/单位写回本工位"""
        self.host.save_cfg(self.cfg, self.position)

    def _apply_cfg_to_ui(self):
        c = self.cfg
        self.var_port.set(c["port"])
        self.var_baud.set(str(c["baudrate"]))
        try:
            self.var_conn_addr.set(
                f"通讯地址: {c['port'] or '未配置'} / {int(c['baudrate'])} 8-N-1"
                "  (在设置页修改)")
        except Exception:
            pass
        self.var_dispunit.set(c["display_unit"])
        self.var_mode.set("峰值保持" if c.get("meter_mode", MODE_PEAK) == MODE_PEAK else "实时")
        self.var_interval.set(str(c.get("record_interval_s", 5.0)))
        self.var_capdelay.set(str(c.get("capture_delay_s", CTRL_CAP_MIN_WAIT)))
        self.var_recmode.set(RECORD_MODE_TEXT[1] if c.get("record_mode") == "ctrl_ok"
                             else RECORD_MODE_TEXT[0])
        self.var_poll.set(str(c["poll_interval_ms"]))
        self.var_trigger.set(str(c["trigger_level"]))
        self.var_upper.set(str(c["upper_limit"]))
        self.var_lower.set(str(c["lower_limit"]))
        self.var_autoclear.set(c["auto_clear"])
        self.var_clearconn.set(c["clear_on_connect"])
        self.var_cmk_target.set(str(c["cmk_target"]))
        self.var_cmk_tol.set(f"{float(c.get('cmk_tol', CMK_TOL_PCT)):g}%")
        self.var_cmk_prog.set(str(c.get("cmk_program", 0)))
        self.var_cmk_rev.set(f"{float(c.get('cmk_reverse_s', 1.0)):g}")
        self.var_cmk_timeout.set(f"{float(c.get('cmk_timeout_s', 12.0)):g}")
        self.var_cmk_calib_n.set(str(int(c.get("cmk_calib_n", 10))))
        self._cmk_update_spec()

    def _collect_cfg_from_ui(self, persist=True):
        def f(key, cast, default):
            try:
                return cast(self.vars[key].get())
            except Exception:
                return default
        new = {
            "port": self.var_port.get().strip(),
            "baudrate": f("baud", int, 19200),
            "display_unit": self.var_dispunit.get(),
            "record_interval_s": f("interval", float, 5.0),
            "record_mode": "ctrl_ok" if self.var_recmode.get() == RECORD_MODE_TEXT[1] else "interval",
            "poll_interval_ms": f("poll", int, 100),
            "trigger_level": f("trigger", float, 0.5),
            "upper_limit": f("upper", float, 0),
            "lower_limit": f("lower", float, 0),
            "auto_clear": bool(self.var_autoclear.get()),
            "clear_on_connect": bool(self.var_clearconn.get()),
            # 控制器OK后延迟多久读峰值: 峰值回落/清零太快时调大, 读数更稳
            "capture_delay_s": max(0.05, f("capdelay", float, CTRL_CAP_MIN_WAIT)),
            "meter_mode": MODE_PEAK if self.var_mode.get() == "峰值保持" else MODE_TRACK,
        }
        try:
            new["cmk_target"] = float(self.var_cmk_target.get())
        except Exception:
            pass
        try:
            new["cmk_tol"] = float(str(self.var_cmk_tol.get()).replace("%", "").strip())
        except Exception:
            pass
        self.cfg.update(new)
        if persist:
            self._save_config()
        self.worker.update_config(self.cfg)
        return new

    # ---- UI ----
    def _build_ui(self):
        style = ttk.Style(self)
        # 紧凑按钮样式: 用于参数区一排并排多个按钮的场合, 减小左右留白
        try:
            style.configure("Mini.TButton", padding=(3, 1),
                            font=("Microsoft YaHei", 8))
        except Exception:
            pass

        top = ttk.LabelFrame(self, text="连接设置")
        top.grid(row=0, column=0, sticky="ew", padx=8, pady=6)

        # 仪表串口/波特率统一在「设置 → 设备通讯地址」配置, 工位页只显示不可编辑
        self.var_port = tk.StringVar()
        self.var_baud = tk.StringVar(value="19200")
        self.var_conn_addr = tk.StringVar(value="通讯地址: 未配置 (到设置页配置)")
        ttk.Label(top, textvariable=self.var_conn_addr,
                  font=("Microsoft YaHei", 9)).grid(
            row=0, column=0, columnspan=2, padx=6, pady=4, sticky="w")
        ttk.Button(top, text="地址设置", style="Ghost.TButton",
                   command=self._goto_settings).grid(row=0, column=2, padx=2)

        self.btn_connect = ttk.Button(top, text="连接", command=self._on_connect)
        self.btn_connect.grid(row=0, column=5, padx=6)
        self.btn_disconnect = ttk.Button(top, text="断开", command=self._on_disconnect, state="disabled")
        self.btn_disconnect.grid(row=0, column=6, padx=2)
        self.btn_reset = ttk.Button(top, text="软件复位", command=self._on_reset)
        self.btn_reset.grid(row=0, column=7, padx=2)
        # 自动化测试入口统一放在工位信息条右上角, 这里不再重复

        self.var_status = tk.StringVar(value="未连接")
        ttk.Label(top, textvariable=self.var_status, foreground="#1a7f37",
                  font=("Microsoft YaHei", 10, "bold")).grid(row=0, column=8, padx=10)

        self.var_devinfo = tk.StringVar(value="仪表: 未识别")
        ttk.Label(top, textvariable=self.var_devinfo, foreground="#555",
                  font=("Microsoft YaHei", 9)).grid(
            row=1, column=6, columnspan=4, sticky="e", padx=6, pady=(0, 2))

        ttk.Label(top, text="串口参数: 数据位 8 / 校验 无(N) / 停止位 1  (默认 19200-8-N-1)",
                  foreground="#888", font=("Microsoft YaHei", 8)).grid(
            row=1, column=0, columnspan=10, sticky="w", padx=6, pady=(0, 2))

        # 记录设置
        setf = ttk.LabelFrame(self, text="记录设置 (修改后自动生效并保存)")
        setf.grid(row=1, column=0, sticky="ew", padx=8, pady=4)
        self.vars = {}

        def row(label, var, key, row_i, col, width=8, readonly=False):
            ttk.Label(setf, text=label).grid(row=row_i, column=col * 2, padx=4, pady=3, sticky="e")
            if readonly:
                w = ttk.Combobox(setf, textvariable=var, width=width, state="readonly", values=readonly)
            else:
                w = ttk.Entry(setf, textvariable=var, width=width)
            w.grid(row=row_i, column=col * 2 + 1, padx=2, pady=3, sticky="w")
            self.vars[key] = var
            return w

        self.var_dispunit = tk.StringVar()
        self.cb_unit = row("仪表单位:", self.var_dispunit, "dispunit", 0, 0, readonly=DISPLAY_UNITS)
        self.cb_unit.bind("<<ComboboxSelected>>", self._on_unit_selected)
        self.var_mode = tk.StringVar()
        row("仪表模式:", self.var_mode, "mode", 0, 3, width=10, readonly=("峰值保持", "实时"))

        self.var_interval = tk.StringVar()
        self.var_poll = tk.StringVar()
        self.var_trigger = tk.StringVar()
        self.var_upper = tk.StringVar()
        self.var_lower = tk.StringVar()
        self.var_capdelay = tk.StringVar()
        row("记录间隔(s):", self.var_interval, "interval", 0, 1)
        row("刷新间隔(ms):", self.var_poll, "poll", 0, 2)
        row("触发值:", self.var_trigger, "trigger", 1, 0)
        row("上限:", self.var_upper, "upper", 1, 1)
        row("下限:", self.var_lower, "lower", 1, 2)
        row("采集延迟(s):", self.var_capdelay, "capdelay", 2, 0)
        self.var_recmode = tk.StringVar()
        row("记录方式:", self.var_recmode, "recmode", 1, 3, width=20,
            readonly=RECORD_MODE_TEXT)

        self.var_autoclear = tk.BooleanVar(value=True)
        self.var_clearconn = tk.BooleanVar(value=True)
        ttk.Checkbutton(setf, text="记入后自动清零仪表", variable=self.var_autoclear).grid(
            row=0, column=8, padx=8, sticky="w")
        ttk.Checkbutton(setf, text="连接后自动清零", variable=self.var_clearconn).grid(
            row=1, column=8, padx=8, sticky="w")
        # 参数修改后自动生效(不再需要"应用设置"按钮):
        # 输入框回车/失焦、下拉选择、勾选框变化都会触发一次防抖保存
        for w in setf.winfo_children():
            if isinstance(w, ttk.Entry):
                w.bind("<Return>", lambda e: self._on_apply(silent=True))
                w.bind("<FocusOut>", lambda e: self._schedule_auto_apply())
            elif isinstance(w, ttk.Combobox):
                w.bind("<<ComboboxSelected>>", lambda e: self._schedule_auto_apply(),
                       add="+")
        self.var_autoclear.trace_add("write", lambda *a: self._schedule_auto_apply())
        self.var_clearconn.trace_add("write", lambda *a: self._schedule_auto_apply())

        # 主区域: 双页签 (整页用 grid 布局, 日志固定在底部, 切换页签不会被挤掉)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)      # 只有页签区域随窗口伸缩
        self.notebook = ttk.Notebook(self)
        self.notebook.grid(row=2, column=0, sticky="nsew", padx=8, pady=4)
        tab1 = ttk.Frame(self.notebook)
        tab2 = ttk.Frame(self.notebook)
        self.notebook.add(tab1, text="    扭矩记录    ")
        self.notebook.add(tab2, text="    Cmk 单点测试    ")
        self._build_record_tab(tab1)
        self._build_cmk_tab(tab2)
        self.auto_tab = None          # 自动化测试窗口打开后才有
        self.auto_win = None
        self.controller_tab, self.station_tab, _auto, self.results_tab = (
            auto_tabs.add_tabs(self, self.notebook))

        # 日志 (默认隐藏, 点按钮展开; 固定占底部, 不随页签高度变化)
        self.logbar = ttk.Frame(self)
        self.logbar.grid(row=3, column=0, sticky="ew", padx=8, pady=(0, 4))
        self.btn_log = ttk.Button(self.logbar, text="显示运行日志 ▼", width=16,
                                  command=self._toggle_log)
        self.btn_log.pack(side="left")
        self.logf = ttk.LabelFrame(self, text="运行日志")
        self.txt_log = tk.Text(self.logf, height=4, font=("Consolas", 9), state="disabled",
                               background="#fafafa")
        self.txt_log.pack(fill="both", expand=True, padx=4, pady=4)
        self._log_visible = False

    def _toggle_log(self):
        self._log_visible = not self._log_visible
        if self._log_visible:
            # 放在最底部一行; 展开后页签区域自动让出高度, 日志本身高度固定
            self.logf.grid(row=4, column=0, sticky="ew", padx=8, pady=(0, 8))
            self.btn_log.config(text="隐藏运行日志 ▲")
        else:
            self.logf.grid_remove()
            self.btn_log.config(text="显示运行日志 ▼")

    def _build_record_tab(self, parent):
        main = ttk.Frame(parent)
        main.pack(fill="both", expand=True, padx=6, pady=6)

        left = ttk.LabelFrame(main, text="实时监测")
        left.pack(side="left", fill="y", padx=(0, 6))

        self.var_rt = tk.StringVar(value="0.000")
        self.var_pk = tk.StringVar(value="0.000")
        self.var_unit = tk.StringVar(value="N.m")
        self.var_state = tk.StringVar(value="待机")

        ttk.Label(left, text="实时值", font=("Microsoft YaHei", 10)).pack(pady=(10, 0))
        ttk.Label(left, textvariable=self.var_rt, font=("Consolas", 28, "bold"),
                  foreground="#0a66c2", width=11, anchor="center").pack()
        ttk.Label(left, text="峰值", font=("Microsoft YaHei", 10)).pack(pady=(6, 0))
        ttk.Label(left, textvariable=self.var_pk, font=("Consolas", 28, "bold"),
                  foreground="#b45309", width=11, anchor="center").pack()
        ttk.Label(left, textvariable=self.var_unit, font=("Microsoft YaHei", 12),
                  width=11, anchor="center").pack(pady=2)
        ttk.Label(left, text="状态:", font=("Microsoft YaHei", 10)).pack(pady=(8, 0))
        ttk.Label(left, textvariable=self.var_state, font=("Microsoft YaHei", 11, "bold"),
                  foreground="#1a7f37", width=24, anchor="center").pack()

        btns = ttk.Frame(left)
        btns.pack(pady=10, fill="x", padx=8)
        self.btn_toggle = ttk.Button(btns, text="停止自动记录", command=self._toggle_recording)
        self.btn_toggle.pack(fill="x", pady=2)
        self.btn_manual_record = ttk.Button(btns, text="手动记入当前峰值",
                                            command=self._manual_record)
        self.btn_manual_record.pack(fill="x", pady=2)
        ttk.Button(btns, text="清零仪表", command=self._manual_clear).pack(fill="x", pady=2)

        stat = ttk.LabelFrame(left, text="统计")
        stat.pack(fill="x", padx=8, pady=4, ipadx=4)
        self.var_count = tk.StringVar(value="0")
        self.var_avg = tk.StringVar(value="-")
        self.var_max = tk.StringVar(value="-")
        self.var_min = tk.StringVar(value="-")
        self.var_std = tk.StringVar(value="-")
        for i, (k, v) in enumerate([("数量", self.var_count), ("平均", self.var_avg),
                                     ("最大", self.var_max), ("最小", self.var_min), ("偏差σ", self.var_std)]):
            ttk.Label(stat, text=k + ":").grid(row=i, column=0, sticky="e", padx=4, pady=1)
            ttk.Label(stat, textvariable=v, font=("Consolas", 10, "bold")).grid(
                row=i, column=1, sticky="w", padx=4, pady=1)

        right = ttk.Frame(main)
        right.pack(side="left", fill="both", expand=True)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)
        treewrap = ttk.Frame(right)
        treewrap.grid(row=0, column=0, sticky="nsew")
        cols = ("idx", "time", "value", "unit", "judge", "note")
        heads = ("序号", "时间", "扭矩值", "单位", "判定", "备注")
        widths = (50, 160, 100, 70, 90, 200)
        self.tree = ttk.Treeview(treewrap, columns=cols, show="headings", height=16)
        for c, h, w in zip(cols, heads, widths):
            self.tree.heading(c, text=h)
            self.tree.column(c, width=w, anchor="center")
        self.tree.tag_configure("OK", background="#e6f4ea")
        self.tree.tag_configure("HI", background="#fde7e7")
        self.tree.tag_configure("LO", background="#fde7e7")
        self.tree.tag_configure("NG", background="#fde7e7")
        sb = ttk.Scrollbar(treewrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        # 拧紧过程曲线: 放在记录表下方, 实时显示仪表读数的过程
        curvef = ttk.LabelFrame(right, text="拧紧过程曲线")
        curvef.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        self.rt_curve = LiveCurve(curvef, height=170)
        self.rt_curve.pack(fill="both", expand=True, padx=2, pady=2)

        bottom = ttk.Frame(parent)
        bottom.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Button(bottom, text="导出 Excel", command=self._export_excel).pack(side="left", padx=2)
        ttk.Button(bottom, text="清空列表", command=self._clear_table).pack(side="left", padx=2)
        ttk.Button(bottom, text="删除选中", command=self._delete_selected).pack(side="left", padx=2)
        self.lbl_recinfo = ttk.Label(bottom, text="共 0 条", foreground="#555")
        self.lbl_recinfo.pack(side="right", padx=6)

    def _build_cmk_tab(self, parent):
        # Cmk 状态
        self.cmk_phase = "calib"     # calib / collect / done
        self.cmk_calib_vals = []
        self.cmk_samples = []
        self.cmk_meta = None
        self.cmk_result = None
        self._cmk_last_sample_t = 0.0
        self._cmk_collect_guard = 0.0
        self._cmk_wait_low = False    # 上次采样时间(采集阶段防止重复入表)
        self._cmk_last_cal_t = 0.0       # 上次校准采样时间(防止同一峰值重复)
        self._cmk_collect_guard = 0.0    # 采集起点保护: 该时刻之前到达的残留峰值不记入
        self._cmk_wait_low = False       # 采集起点保护: 控制器须先离开"锁附OK"再采新的一颗
        self._cmk_cal_running = False    # 第 1 步自动校准运行中
        self.cmk_calib_n = int(self.cfg.get("cmk_calib_n", 10))

        pf = ttk.LabelFrame(parent, text="Cmk 参数（目标/规格值按 Cmk 表单位 N.cm，修改后自动生效）")
        pf.pack(fill="x", padx=6, pady=6)
        self.var_cmk_target = tk.StringVar()
        ttk.Label(pf, text="目标扭矩(N.cm):").grid(row=0, column=0, padx=4, pady=4, sticky="e")
        ttk.Entry(pf, textvariable=self.var_cmk_target, width=9).grid(
            row=0, column=1, padx=2, pady=4, sticky="w")
        ttk.Label(pf, text="公差:").grid(row=0, column=3, padx=(12, 4), pady=4, sticky="e")
        self.var_cmk_tol = tk.StringVar(value=f"{CMK_TOL_PCT:g}%")
        ttk.Combobox(pf, textvariable=self.var_cmk_tol, width=7, state="readonly",
                     values=[f"{t:g}%" for t in CMK_TOL_OPTIONS]).grid(
            row=0, column=4, padx=2, pady=4, sticky="w")
        ttk.Label(pf, text="校准取数(次):").grid(row=0, column=5, padx=(12, 4), pady=4, sticky="e")
        self.var_cmk_calib_n = tk.StringVar(value="10")
        ttk.Spinbox(pf, textvariable=self.var_cmk_calib_n, width=6,
                    from_=3, to=30, increment=1).grid(
            row=0, column=6, padx=2, pady=4, sticky="w")
        # 自动拧紧参数 (第 1 步自动校准 与 第 2 步自动采集共用)
        ttk.Label(pf, text="程序号:").grid(row=0, column=7, padx=(16, 2), pady=4, sticky="e")
        self.var_cmk_prog = tk.StringVar(value="0")
        ttk.Entry(pf, textvariable=self.var_cmk_prog, width=5).grid(
            row=0, column=8, padx=2, pady=4, sticky="w")
        ttk.Label(pf, text="拧松时间(s):").grid(row=0, column=9, padx=(12, 2), pady=4, sticky="e")
        self.var_cmk_rev = tk.StringVar(value="1.0")
        ttk.Entry(pf, textvariable=self.var_cmk_rev, width=6).grid(
            row=0, column=10, padx=2, pady=4, sticky="w")
        ttk.Label(pf, text="拧紧超时(s):").grid(row=0, column=11, padx=(12, 2), pady=4, sticky="e")
        self.var_cmk_timeout = tk.StringVar(value="12")
        ttk.Entry(pf, textvariable=self.var_cmk_timeout, width=6).grid(
            row=0, column=12, padx=2, pady=4, sticky="w")
        self.var_cmk_spec = tk.StringVar(value="规格上限: -    规格下限: -")
        ttk.Label(pf, textvariable=self.var_cmk_spec, foreground="#0a66c2",
                  font=("Microsoft YaHei", 9, "bold")).grid(
            row=1, column=0, columnspan=10, sticky="w", padx=6, pady=2)
        self.var_cmk_target.trace_add("write", lambda *a: self._cmk_update_spec())
        self.var_cmk_tol.trace_add("write", lambda *a: self._cmk_on_tol_change())
        # 参数改动即自动生效(已取消"应用参数"按钮):
        # 输入框回车/失焦、校准取数框变化都会防抖后自动应用并保存
        for _w in pf.winfo_children():
            if isinstance(_w, (ttk.Entry, ttk.Spinbox)):
                _w.bind("<Return>", lambda e: self._cmk_auto_apply())
                _w.bind("<FocusOut>", lambda e: self._cmk_schedule_apply())
        self.var_cmk_calib_n.trace_add("write", lambda *a: self._cmk_schedule_apply())

        # 独立测试开关: 进入后扭矩记录功能锁定, 确认退出后才恢复
        lockbar = ttk.LabelFrame(
            parent, text="Cmk 独立测试（进入后「扭矩记录」功能被锁定，确认退出后才恢复可用）")
        lockbar.pack(fill="x", padx=8, pady=(0, 4))
        self.var_cmk_lock = tk.StringVar(value="未进入 Cmk 测试 · 扭矩记录功能可用")
        ttk.Label(lockbar, textvariable=self.var_cmk_lock, foreground="#b45309",
                  font=("Microsoft YaHei", 10, "bold")).pack(side="left", padx=6, pady=3)
        self.btn_cmk_exit = ttk.Button(lockbar, text="退出 Cmk 测试", command=self._cmk_exit,
                                       state="disabled")
        self.btn_cmk_exit.pack(side="right", padx=4, pady=3)
        self.btn_cmk_enter = ttk.Button(
            lockbar, text="开始 Cmk 测试（进入第 1 步）", command=self._cmk_enter)
        self.btn_cmk_enter.pack(side="right", padx=4, pady=3)

        # 步骤条: ①②③ 当前步骤高亮, 一次只显示一个步骤页
        stepbar = ttk.Frame(parent)
        stepbar.pack(fill="x", padx=8, pady=(2, 0))
        self.var_cmk_chip1 = tk.StringVar(value="① 电批扭矩校准")
        self.var_cmk_chip2 = tk.StringVar(value="② 采集数据")
        self.var_cmk_chip3 = tk.StringVar(value="③ 结果与导出")
        self.lbl_chip1 = ttk.Label(stepbar, textvariable=self.var_cmk_chip1,
                                   font=("Microsoft YaHei", 11, "bold"))
        self.lbl_chip1.pack(side="left")
        ttk.Label(stepbar, text=" → ", foreground="#999",
                  font=("Microsoft YaHei", 11)).pack(side="left")
        self.lbl_chip2 = ttk.Label(stepbar, textvariable=self.var_cmk_chip2,
                                   font=("Microsoft YaHei", 11))
        self.lbl_chip2.pack(side="left")
        ttk.Label(stepbar, text=" → ", foreground="#999",
                  font=("Microsoft YaHei", 11)).pack(side="left")
        self.lbl_chip3 = ttk.Label(stepbar, textvariable=self.var_cmk_chip3,
                                   font=("Microsoft YaHei", 11))
        self.lbl_chip3.pack(side="left")
        self.var_cmk_step = tk.StringVar(value="")
        ttk.Label(stepbar, textvariable=self.var_cmk_step, foreground="#666",
                  font=("Microsoft YaHei", 10)).pack(side="left", padx=12)

        self.cmk_body = ttk.Frame(parent)
        self.cmk_body.pack(fill="both", expand=True, padx=8, pady=4)
        self.cmk_step1 = ttk.Frame(self.cmk_body)
        self.cmk_step2 = ttk.Frame(self.cmk_body)
        self.cmk_step3 = ttk.Frame(self.cmk_body)

        # ---------------- 第一步: 校准 ----------------
        cf = ttk.LabelFrame(
            self.cmk_step1,
            text="第一步：电批扭矩校准（反复拧紧，观察均值接近目标后进入下一步）")
        cf.pack(fill="both", expand=True)
        cf.columnconfigure(0, weight=0)
        cf.columnconfigure(1, weight=1)
        # 左侧: 大号实时值与校准统计
        left = ttk.Frame(cf)
        left.grid(row=0, column=0, sticky="nw", padx=(12, 20), pady=10)
        ttk.Label(left, text="实时扭矩", foreground="#666",
                  font=("Microsoft YaHei", 10)).grid(row=0, column=0, sticky="w")
        self.var_cmk_live = tk.StringVar(value="-")
        ttk.Label(left, textvariable=self.var_cmk_live, font=("Consolas", 26, "bold"),
                  foreground="#0a66c2").grid(row=1, column=0, sticky="w")
        ttk.Label(left, text="N.cm", foreground="#666",
                  font=("Microsoft YaHei", 9)).grid(row=1, column=1, sticky="sw", padx=4)
        self.var_cmk_calcount = tk.StringVar(value="0")
        self.var_cmk_calmean = tk.StringVar(value="-")
        self.var_cmk_caldev = tk.StringVar(value="-")
        info = ttk.Frame(left)
        info.grid(row=2, column=0, columnspan=2, sticky="w", pady=(10, 0))
        for r, (k, v, fg) in enumerate((("校准次数", self.var_cmk_calcount, "#333"),
                                        ("校准均值", self.var_cmk_calmean, "#b45309"),
                                        ("与目标偏差", self.var_cmk_caldev, "#333"))):
            ttk.Label(info, text=k + ":", font=("Microsoft YaHei", 10)).grid(
                row=r, column=0, sticky="e", pady=2)
            ttk.Label(info, textvariable=v, font=("Consolas", 12, "bold"),
                      foreground=fg).grid(row=r, column=1, sticky="w", padx=8)
        # 右侧: 测试方式、操作按钮与提示
        right = ttk.Frame(cf)
        right.grid(row=0, column=1, sticky="new", padx=(0, 12), pady=10)
        mf = ttk.Frame(right)
        mf.grid(row=0, column=0, sticky="w")
        ttk.Label(mf, text="测试方式:", font=("Microsoft YaHei", 10)).pack(side="left")
        self.var_cmk_test_mode = tk.StringVar(value="manual")
        self.rb_cmk_manual = ttk.Radiobutton(
            mf, text="手动拧紧（按压启动）", value="manual",
            variable=self.var_cmk_test_mode, command=self._cmk_test_mode_changed)
        self.rb_cmk_manual.pack(side="left", padx=(8, 0))
        ttk.Radiobutton(mf, text="自动拧紧（软件控制电批）", value="auto",
                        variable=self.var_cmk_test_mode,
                        command=self._cmk_test_mode_changed).pack(side="left", padx=(16, 0))
        af = ttk.Frame(right)
        af.grid(row=1, column=0, sticky="w", pady=(10, 0))
        self.btn_cmk_cal_auto = ttk.Button(af, text="开始自动校准", state="disabled",
                                           command=self._cmk_cal_auto_start)
        self.btn_cmk_cal_auto.pack(side="left")
        self.btn_cmk_cal_stop = ttk.Button(af, text="停止自动校准", state="disabled",
                                           command=self._cmk_auto_stop)
        self.btn_cmk_cal_stop.pack(side="left", padx=6)
        ttk.Button(af, text="重置校准", command=self._cmk_reset_calib).pack(
            side="left", padx=6)
        self.var_cmk_cal_auto = tk.StringVar(value="自动校准: 待机")
        ttk.Label(right, textvariable=self.var_cmk_cal_auto, foreground="#b45309",
                  font=("Microsoft YaHei", 10)).grid(row=2, column=0, sticky="w",
                                                     pady=(8, 0))
        self.var_cmk_hint = tk.StringVar(
            value="请先点上方「开始 Cmk 测试」，然后拧紧几次，观察均值接近目标…")
        ttk.Label(right, textvariable=self.var_cmk_hint, foreground="#b45309",
                  wraplength=640, justify="left",
                  font=("Microsoft YaHei", 10)).grid(row=3, column=0, sticky="w",
                                                     pady=(10, 0))
        self.btn_cmk_start = ttk.Button(
            cf, text="① 校准完成 → 进入第 2 步数据采集",
            command=self._cmk_goto_collect, state="disabled")
        self.btn_cmk_start.grid(row=1, column=0, columnspan=2, sticky="ew",
                                padx=12, pady=(6, 10))
        ttk.Label(self.cmk_step1,
                  text="说明：第 1 步只做扭矩校准，不写入任何表格；每次拧紧由控制器 OK 信号触发采集"
                       "（仪表先切峰值模式并清零，采到峰值后自动清零）。手动方式按电批编号自动选择"
                       "启动方式（AF 系列=正反启动，其它=按压启动）；自动方式由软件控制电批拧紧+拧松。",
                  foreground="#666", wraplength=1000, justify="left",
                  font=("Microsoft YaHei", 9)).pack(anchor="w", padx=12, pady=(4, 8))

        # ---------------- 第二步: 采集 ----------------
        df = ttk.LabelFrame(
            self.cmk_step2,
            text="第二步：采集数据（软件控制电批自动拧紧+拧松，仪表采峰值，单位 N.cm）")
        df.pack(fill="both", expand=True)
        bar0 = ttk.Frame(df)
        bar0.pack(fill="x", padx=6, pady=4)
        self.var_cmk_progress = tk.StringVar(value="已采集 0")
        ttk.Label(bar0, textvariable=self.var_cmk_progress, foreground="#0a66c2",
                  font=("Microsoft YaHei", 10, "bold")).pack(side="left")
        self.var_cmk_wait = tk.StringVar(value="控制器锁附OK后自动采峰值并清零")
        ttk.Label(bar0, textvariable=self.var_cmk_wait, foreground="#b45309").pack(
            side="left", padx=10)
        self.btn_cmk_back = ttk.Button(bar0, text="← 返回第 1 步校准",
                                       command=self._cmk_back_to_calib)
        self.btn_cmk_back.pack(side="right")

        auto = ttk.Frame(df)
        auto.pack(fill="x", padx=6, pady=(0, 2))
        self.btn_cmk_auto = ttk.Button(
            auto, text="② 开始自动采集（软件控制电批，采满 50 组自动停）",
            command=self._cmk_auto_start, state="disabled")
        self.btn_cmk_auto.pack(side="left", padx=(6, 2))
        self.btn_cmk_auto_stop = ttk.Button(auto, text="停止", command=self._cmk_auto_stop,
                                            state="disabled")
        self.btn_cmk_auto_stop.pack(side="left", padx=2)
        self.var_cmk_auto = tk.StringVar(value="自动采集: 待机")
        ttk.Label(df, textvariable=self.var_cmk_auto, foreground="#b45309").pack(
            anchor="w", padx=8, pady=(0, 2))

        treef = ttk.Frame(df)
        treef.pack(fill="both", expand=True, padx=4, pady=2)
        cols = ("idx", "time", "raw", "unit", "ncm")
        heads = ("序号", "采样时间", "原始读数", "原始单位", "换算值(N.cm)")
        widths = (50, 170, 100, 90, 120)
        self.tree_cmk = ttk.Treeview(treef, columns=cols, show="headings", height=13)
        for c, h, w in zip(cols, heads, widths):
            self.tree_cmk.heading(c, text=h)
            self.tree_cmk.column(c, width=w, anchor="center")
        sb = ttk.Scrollbar(treef, orient="vertical", command=self.tree_cmk.yview)
        self.tree_cmk.configure(yscrollcommand=sb.set)
        self.tree_cmk.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        ttk.Label(df, text="提示：采满 50 组自动进入第 3 步；中途可点「停止」或返回第 1 步重校。",
                  foreground="#666", font=("Microsoft YaHei", 9)).pack(
            anchor="w", padx=8, pady=(0, 6))

        # ---------------- 第三步: 结果与导出 ----------------
        rf = ttk.LabelFrame(self.cmk_step3, text="Cmk 计算结果（单位 N.cm，采样 50 组）")
        rf.pack(fill="x", padx=2, pady=(0, 8))
        self.var_cmk_mean = tk.StringVar(value="-")
        self.var_cmk_s = tk.StringVar(value="-")
        self.var_cmk_cmu = tk.StringVar(value="-")
        self.var_cmk_cml = tk.StringVar(value="-")
        self.var_cmk_cmk = tk.StringVar(value="-")
        self.var_cmk_judge = tk.StringVar(value="-")
        rows = [("均值", self.var_cmk_mean), ("标准偏差 S", self.var_cmk_s),
                ("Cmu", self.var_cmk_cmu), ("Cml", self.var_cmk_cml),
                ("Cmk", self.var_cmk_cmk)]
        for i, (k, v) in enumerate(rows):
            ttk.Label(rf, text=k + ":", font=("Microsoft YaHei", 10)).grid(
                row=0, column=i * 2, sticky="e", padx=(14, 4), pady=10)
            ttk.Label(rf, textvariable=v, font=("Consolas", 14, "bold")).grid(
                row=0, column=i * 2 + 1, sticky="w", padx=(0, 16), pady=10)
        ttk.Label(rf, text="判定:", font=("Microsoft YaHei", 10)).grid(
            row=1, column=0, sticky="e", padx=(14, 4), pady=(0, 10))
        ttk.Label(rf, textvariable=self.var_cmk_judge, font=("Microsoft YaHei", 13, "bold"),
                  foreground="#1a7f37").grid(row=1, column=1, columnspan=9,
                                             sticky="w", pady=(0, 10))
        bar3 = ttk.Frame(self.cmk_step3)
        bar3.pack(fill="x", padx=2, pady=(0, 6))
        self.btn_cmk_export = ttk.Button(bar3, text="导出 Cmk 测试表(.xlsx)",
                                         command=self._cmk_export, state="disabled")
        self.btn_cmk_export.pack(side="left", padx=2)
        ttk.Button(bar3, text="← 返回第 2 步查看数据",
                   command=lambda: self._cmk_show_step(2)).pack(side="left", padx=2)
        ttk.Button(bar3, text="清空重来", command=self._cmk_clear_all).pack(
            side="left", padx=2)

        self._cmk_show_step(1)
        self._cmk_update_manual_label()

    # ---- 端口 ----
    def _refresh_ports(self):
        """只刷新串口列表; 不再自动挑选第一个端口。
        每个工位固定使用设置里配置的 COM, 端口不在时状态显示未连接, 需手动改。"""
        ports = [p.device for p in list_ports.comports()]
        cb = getattr(self, "cb_port", None)
        if cb is not None:
            try:
                cb["values"] = ports
            except Exception:
                pass
        return ports

    def _goto_settings(self):
        """跳到设置页并定位到本工位的通讯地址配置"""
        try:
            self.host.show_settings_for(self.position.get("id"))
        except Exception:
            pass

    # ---- 队列轮询 ----
    def _poll_queue(self):
        """后台消息泵: 单条消息异常不能杀掉整个泵, 且无论成败都必须续订下一次。
        否则一旦某条消息(如曲线重绘)报错, 之后所有状态/记录/停止事件都收不到。"""
        try:
            for _ in range(500):
                try:
                    msg = self.msg_q.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_msg(msg)
                except Exception as e:
                    try:
                        self._append_log(f"界面消息处理异常({msg[0] if msg else '?'}): {e}")
                    except Exception:
                        pass
        finally:
            self.after(50, self._poll_queue)

    def _handle_msg(self, msg):
        kind = msg[0]
        if kind in ("cmk_started", "cmk_progress", "cmk_sample", "cmk_done",
                    "cmk_stopped", "cmk_error"):
            self._cmk_on_engine(kind, msg[1] if len(msg) > 1 else {})
            return
        if kind == "cmk_fasten_start":
            # 新的一颗开始拧紧: 清掉上一次的 OK 边沿, 保证本颗只采一次;
            # 同时让仪表侧峰值从 0 重新累计(解除上一次的静默/冻结)
            if self._cmk_locked:
                self._lock_ok_prev = False
                self.worker.send_cmd("new_screw")
            return
        if kind == "cmk_read_peak":
            # 拧松结束: 此时仪表峰值保持里锁存的就是拧紧峰值, 取它并清零,
            # 然后才开始下一颗(顺序与老化测试一致)
            d = msg[1] if len(msg) > 1 and isinstance(msg[1], dict) else {}
            if self._cmk_locked and self.worker.meter_online():
                tq = d.get("torque_nm")
                note = f"控制器 {float(tq):.3f} N.m" if tq else ""
                self.worker.send_cmd("record_peak_now", note)
            return
        if kind == "ctrl_status":
            if hasattr(self, "controller_tab"):
                self.controller_tab.on_status(msg[1])
            self._ctrl_ok_watch(msg[1])
            self._ctrl_clear_on_reverse(msg[1])
            return
        if kind == "ctrl_state":
            if hasattr(self, "controller_tab"):
                self.controller_tab.on_state(msg[1])
            s = str(msg[1])
            if ("未连接" in s) or ("中断" in s) or ("失败" in s):
                self._ctrl_ok_on_disconnect("电批控制器")
            return
        if kind == "ctrl_record":
            if hasattr(self, "controller_tab"):
                self.controller_tab.on_record(msg[1])
            return
        if kind == "program_ranges":
            if hasattr(self, "controller_tab"):
                self.controller_tab.on_program_ranges(msg[1])
            if getattr(self, "auto_tab", None) is not None:
                self.auto_tab.on_program_ranges(msg[1])
            return
        if kind == "ctrl_curve":
            if hasattr(self, "controller_tab"):
                self.controller_tab.on_curve(msg[1])
            return
        if kind == "ctrl_curve_live":
            if hasattr(self, "controller_tab"):
                self.controller_tab.on_curve_live(msg[1])
            if getattr(self, "auto_tab", None) is not None:
                self.auto_tab.on_ctrl_curve_live(msg[1])
            # 扭矩记录页的过程曲线同样只用电批控制器的曲线数据
            if hasattr(self, "rt_curve") and msg[1]:
                self.rt_curve.set_series(msg[1].get("values"),
                                         coverage=msg[1].get("coverage"),
                                         clear=bool(msg[1].get("clear")))
            return
        if kind == "ctrl_port":
            if hasattr(self, "controller_tab"):
                self.controller_tab.on_ctrl_port(msg[1])
            return
        if kind in ("ctrl_mode", "ctrl_mode_error"):
            if hasattr(self, "controller_tab"):
                if kind == "ctrl_mode":
                    self.controller_tab.on_ctrl_mode(msg[1])
                else:
                    self.controller_tab.on_ctrl_mode_error(msg[1])
            return
        if kind in ("factory_progress", "factory_done"):
            if hasattr(self, "controller_tab"):
                if kind == "factory_progress":
                    self.controller_tab.on_factory_progress(msg[1])
                else:
                    self.controller_tab.on_factory_done(msg[1])
            return
        if kind == "ctrl_keys":
            # 按键键值只是界面提示, 刷新失败不能影响自动化主流程
            try:
                if hasattr(self, "controller_tab"):
                    self.controller_tab.on_keys(msg[1])
                if getattr(self, "auto_tab", None) is not None:
                    self.auto_tab.on_keys(msg[1])
            except Exception:
                pass
            return
        if kind == "factor":
            if hasattr(self, "controller_tab"):
                self.controller_tab.on_factor(msg[1])
            return
        if kind == "time_synced":
            if hasattr(self, "controller_tab"):
                self.controller_tab.on_time_synced(msg[1])
            return
        if kind in ("timed_started", "timed_progress", "timed_done",
                    "timed_stopped", "timed_error"):
            if hasattr(self, "controller_tab"):
                data = msg[1] if len(msg) > 1 else None
                if kind == "timed_started":
                    self.controller_tab.on_timed_started(data)
                elif kind == "timed_progress":
                    self.controller_tab.on_timed_progress(data)
                elif kind == "timed_done":
                    self.controller_tab.on_timed_done(data)
                elif kind == "timed_stopped":
                    self.controller_tab.on_timed_stopped(data)
                else:
                    self.controller_tab.on_timed_error(data)
            if kind in ("timed_done", "timed_stopped", "timed_error"):
                self._restore_record_interval()
            return
        if kind == "program_target":
            self._set_ctrl_target((msg[1] or {}).get("target_nm"))
            return
        if kind in ("run_start", "stage", "calib_step", "calib_point",
                    "calibration_result", "aging_result", "sample", "trace",
                    "progress", "cmk_result", "linearity_result", "run_end",
                    "run_stopped", "run_error", "meter_missing",
                    "program_params", "sys_info", "compensation_written"):
            if kind == "program_params" and msg[1]:
                self._set_ctrl_target(msg[1].get("target_nm"))
            if getattr(self, "auto_tab", None) is not None:
                self.auto_tab.on_engine(msg)
            if kind == "sys_info" and hasattr(self, "controller_tab"):
                self.controller_tab.on_sys_info(msg[1])
            if kind in ("run_end", "run_stopped", "run_error"):
                self._restore_record_interval()
                if getattr(self, "results_tab", None) is not None:
                    self.results_tab.refresh()
            return
        if kind == "reading":
            _, val, _t = msg
            disp = convert(val, self.worker._meter_unit, self.cfg["display_unit"])
            self.var_rt.set(f"{disp:.3f}" if disp is not None else "—")
            pk = self.worker.peak_seen if self.worker.state != "IDLE" else 0.0
            self.var_pk.set(f"{pk:.3f}")
            self.var_unit.set(self.cfg["display_unit"])
            if hasattr(self, "controller_tab"):
                pk_disp = convert(pk, self.worker._meter_unit,
                                  self.cfg["display_unit"])
                self.controller_tab.on_meter(disp, self.cfg["display_unit"], pk_disp)
            ncm = convert(val, self.worker._meter_unit, "N.cm")
            if ncm is not None:
                self.var_cmk_live.set(f"{ncm:.1f}")
        elif kind == "info":
            info = msg[1]
            self.var_devinfo.set(f"仪表: {info['model']}  单位: {info['unit']}  "
                                 f"{'峰值保持' if info['peek'] else '实时'}")
            self.cfg["device_unit"] = info["unit"]
            # 显示/记录单位始终跟仪表实际单位一致 (仪表只有 kgf.cm / lbf.in / N.m 三档)
            if self.cfg.get("display_unit") != info["unit"]:
                self.cfg["display_unit"] = info["unit"]
                self.var_dispunit.set(info["unit"])
                self.var_unit.set(info["unit"])
                self.worker.update_config({"display_unit": info["unit"]})
                self._save_config()
        elif kind == "status":
            self.var_status.set(msg[1])
            s = msg[1]
            if s == "已连接":
                self.btn_connect.config(state="disabled")
                self.btn_disconnect.config(state="normal")
                self._resume_after_reconnect()
            elif s.startswith("通讯中断"):
                # 仪表已断开但 COM 口没断: 允许重新连接, 也允许主动断开
                self.btn_connect.config(state="normal")
                self.btn_disconnect.config(state="normal")
                self._ctrl_ok_on_disconnect("扭矩测试仪")
            elif s in ("未连接", "已断开, 重连中…", "连接中…", "仪表USB异常, 请拔插USB线"):
                self.btn_connect.config(state="normal")
                self.btn_disconnect.config(state="disabled")
                if s in ("已断开, 重连中…", "仪表USB异常, 请拔插USB线"):
                    self._ctrl_ok_on_disconnect("扭矩测试仪")
        elif kind == "record":
            self._add_record(msg[1])
            # 自动化/Cmk 自己取到的记录不回灌给引擎, 否则下一颗会读到上一颗的值
            if not (isinstance(msg[1], dict) and msg[1].get("no_feed")):
                self.engine.feed_meter(msg[1])
        elif kind == "cmk_record":
            self._cmk_on_sample(msg[1])
        elif kind == "log":
            self._append_log(msg[1])
        elif kind == "port_changed":
            port = msg[1]
            self.cfg["port"] = port
            self.var_port.set(port)
            self._refresh_ports()
            self._save_config()
            self._append_log(f"端口已自动切换并同步保存为 {port}")
        st = self.worker.state
        if not self.worker.connected:
            self.var_state.set("未连接")
        elif self.worker.link_lost:
            # COM 口未断但仪表已断开(收不到数据): 按未连接提示
            self.var_state.set("通讯中断 (仪表已断开, 等待恢复)")
        elif self._cmk_locked:
            if getattr(self, "cmk_phase", "calib") == "done":
                self.var_state.set(
                    "Cmk 已完成 50 组 · 记录已停止（清空重来或退出 Cmk 后恢复）")
            else:
                self.var_state.set("Cmk 测试中（扭矩记录已锁定）")
        elif not self.worker.rec_enabled:
            self.var_state.set("已停止记录")
        elif st == "IDLE":
            self.var_state.set("待机 (未超过触发值)")
        elif st == "ACTIVE":
            self.var_state.set("已超触发值 (等待定时记录)")

    # ---- 记录表 ----
    def _add_record(self, row):
        self.records.append(row)
        idx = len(self.records)
        if hasattr(self, "rt_curve"):
            # 在过程曲线上标记这一条记录, 并保存本颗螺丝的过程数据
            self.rt_curve.mark()
        tag = "OK" if row["judge"] == "合格(OK)" else (
            "HI" if "HI" in row["judge"] else "LO" if "LO" in row["judge"] else "")
        self.tree.insert("", "end", iid=str(idx),
                         values=(idx, row["time"], row["value"], row["unit"], row["judge"], row["note"]),
                         tags=(tag,) if tag else ())
        self.tree.see(str(idx))
        self.lbl_recinfo.config(text=f"共 {len(self.records)} 条")
        self._update_stats()

    def _update_stats(self):
        vals = [r["value"] for r in self.records]
        n = len(vals)
        self.var_count.set(str(n))
        if n == 0:
            self.var_avg.set("-"); self.var_max.set("-"); self.var_min.set("-"); self.var_std.set("-")
            return
        avg = sum(vals) / n
        self.var_avg.set(f"{avg:.3f}")
        self.var_max.set(f"{max(vals):.3f}")
        self.var_min.set(f"{min(vals):.3f}")
        self.var_std.set(f"{statistics.pstdev(vals):.3f}" if n > 1 else "0.000")

    # ---- 按钮 ----
    def _schedule_auto_apply(self):
        """记录设置改动后自动应用(防抖 500ms, 避免边输入边保存)。
        界面初始化/回填参数时不触发保存, 否则每个工作台一创建就会把默认值写回站台库。"""
        if not getattr(self, "_ui_ready", False):
            return
        if getattr(self, "_apply_job", None):
            try:
                self.after_cancel(self._apply_job)
            except Exception:
                pass
        self._apply_job = self.after(500, lambda: self._on_apply(silent=True))

    def _on_apply(self, silent=False):
        if not getattr(self, "_ui_ready", False):
            return
        if self._cmk_locked:
            if not silent:
                messagebox.showwarning(
                    "Cmk 测试中",
                    "Cmk 测试进行中, 扭矩记录相关设置暂不可修改。\n"
                    "请先在「Cmk 单点测试」页退出 Cmk 测试后再应用设置。")
            return
        new = self._collect_cfg_from_ui()
        self._cmk_update_spec()
        # 已连接时立即把模式/单位指令下发给仪表
        if self.worker.connected:
            self.worker.send_cmd("set_mode", new["meter_mode"])
            if new["display_unit"] != self.worker._meter_unit:
                self.worker.send_cmd("set_unit", new["display_unit"])
        if new.get("record_mode") != "ctrl_ok":
            self._ctrl_ok_paused = False
            self._lock_ok_prev = False
        self._append_log(f"设置已应用: 记录方式={new.get('record_mode')} "
                         f"记录间隔={new['record_interval_s']}s "
                         f"采集延迟={new['capture_delay_s']}s "
                         f"触发值={new['trigger_level']} 单位={new['display_unit']} "
                         f"模式={'峰值保持' if new['meter_mode'] == MODE_PEAK else '实时'}")

    def _on_unit_selected(self, _evt=None):
        """仪表单位下拉被手动选择: 立即把切换指令发给仪表"""
        u = self.var_dispunit.get()
        if not u:
            return
        self.cfg["display_unit"] = u
        self.worker.update_config({"display_unit": u})
        self._save_config()
        if self.worker.connected:
            self.worker.send_cmd("set_unit", u)
            self._append_log(f"请求仪表切换单位: {u}")
        else:
            self._append_log(f"仪表未连接, 单位将在连接后切换为 {u}")

    def _on_connect(self, quiet=False):
        self._collect_cfg_from_ui()
        if not self.cfg["port"]:
            if not quiet:
                messagebox.showwarning(
                    "提示", "请先在「设置」页配置本工位的扭矩仪串口")
            return
        port = str(self.cfg["port"]).strip()
        owner = self.host.meter_port_owner(self.position.get("id"), port)
        if owner:
            if quiet:
                self._append_log(
                    f"{port} 已被工位「{owner}」使用, 本工位未连接仪表")
            else:
                messagebox.showwarning(
                    "串口已被占用",
                    f"{port} 正在被工位「{owner}」使用。\n\n"
                    "每个工位的扭矩仪要接不同的 USB 串口：\n"
                    "请到「设置」页把本工位的扭矩仪串口改成另一个 COM 口。",
                    parent=self)
            return
        self._append_log(f"正在连接 {self.cfg['port']} @ {self.cfg['baudrate']} 8-N-1 …")
        self.worker.send_cmd("connect", dict(self.cfg))

    def _on_disconnect(self):
        self.worker.send_cmd("disconnect")
        self._append_log("已断开连接")

    def _on_reset(self):
        self._append_log("用户触发软件复位…")
        self.worker.send_cmd("reset")

    def _manual_clear(self):
        self.worker.send_cmd("manual_clear")

    def _manual_record(self):
        if self._cmk_locked:
            return
        self.worker.send_cmd("manual_record")

    def _toggle_recording(self):
        if self._cmk_locked:
            self._append_log("Cmk 测试中, 扭矩记录已锁定, 请先退出 Cmk 测试")
            return
        self.worker.rec_enabled = not self.worker.rec_enabled
        self.worker.send_cmd("set_recording", self.worker.rec_enabled)
        self.btn_toggle.config(text="停止自动记录" if self.worker.rec_enabled else "开始自动记录")
        if self.worker.rec_enabled:
            self._ctrl_ok_paused = False

    def auto_start_recording(self):
        """自动化测试开始时自动开启扭矩记录; 返回 True 表示由本方法开启"""
        if getattr(self.worker, "rec_enabled", False):
            return False
        if getattr(self, "_cmk_locked", False):
            self._append_log("Cmk 测试中, 无法自动开启扭矩记录")
            return False
        self.worker.rec_enabled = True
        self.worker.send_cmd("set_recording", True)
        try:
            self.btn_toggle.config(text="停止自动记录")
        except Exception:
            pass
        self._ctrl_ok_paused = False
        self._append_log("自动化测试开始: 已自动开启扭矩记录")
        return True

    def auto_stop_recording(self):
        """自动化测试结束: 若记录是本次自动开启的, 则恢复为停止状态"""
        if not getattr(self.worker, "rec_enabled", False):
            return
        self.worker.rec_enabled = False
        self.worker.send_cmd("set_recording", False)
        self.worker.send_cmd("set_auto_driven", False)
        try:
            self.btn_toggle.config(text="开始自动记录")
        except Exception:
            pass
        self._append_log("自动化测试结束: 已停止扭矩记录")

    # ---- 控制器触发记录模式 ----
    def _set_ctrl_target(self, target):
        """记录当前程序的目标扭矩; 新目标比上一次小时, 标记"下次拧松后清零"。
        以目标扭矩数值为准(同一程序号内改目标也能识别), 不看程序号是否变化。"""
        try:
            t = float(target)
        except (TypeError, ValueError):
            return
        cur = getattr(self, "_ctrl_target_nm", None)
        if cur is None:
            self._ctrl_target_nm = t
            return
        if abs(t - cur) <= 1e-6:
            return
        self._ctrl_prev_target_nm = cur
        self._ctrl_target_nm = t
        self._need_rev_clear = (t < cur - 1e-6)
        if self._need_rev_clear:
            self._append_log(
                f"目标扭矩变更: {cur:.4f} → {t:.4f} N·m, 已标记下一次拧松后清零仪表")
        else:
            self._append_log(
                f"目标扭矩变更: {cur:.4f} → {t:.4f} N·m, 目标未减小, 不清零")

    def _ctrl_clear_on_reverse(self, st):
        """仅在"目标扭矩变小"标记有效时清零: 优先在拧松(反转)结束时清零,
        若方向位未报出反转, 则兜底在下一次拧紧开始时清零。"""
        try:
            state = int(st.get("state", -1))
            direction = int(st.get("direction", 0) or 0)
        except Exception:
            return
        rev = (state == 1 and direction == 1)
        prev_rev = getattr(self, "_ctrl_rev_active", False)
        self._ctrl_rev_active = rev
        prev_state = getattr(self, "_ctrl_state_prev", -1)
        self._ctrl_state_prev = state
        if not getattr(self, "_need_rev_clear", False):
            return
        if (self._cmk_locked or not self.worker.meter_online()
                or self.cfg.get("record_mode") != "ctrl_ok"):
            return
        if getattr(self.worker, "_cap_active", False):
            return                      # 上一次OK采样窗口未结束, 等下一次事件
        now = time.monotonic()
        # 目标变小后, 仪表处于空闲(未拧紧/未反转)时立即清零最稳妥,
        # 既不会打断动作, 也能保证下一颗小扭矩之前残留力已清除
        idle_clear = (state != 1 and not rev
                      and now - getattr(self, "_last_ok_edge_t", 0.0) > 1.0)
        finished_reverse = prev_rev and not rev
        next_fasten = (state == 1 and prev_state != 1)
        if not (idle_clear or finished_reverse or next_fasten):
            return
        self.worker.send_cmd("manual_clear")
        self._need_rev_clear = False
        self._append_log("目标扭矩已减小, 已软件清零仪表(清除反转残留力)")

    def _ctrl_ok_watch(self, st):
        """控制器触发记录: 锁附 OK 的上升沿 -> 读取仪表峰值并清零"""
        try:
            state = int(st.get("state", -1))
            alarm = int(st.get("alarm", 0) or 0)
        except Exception:
            return
        ok_now = (state == 2 and alarm == 0)
        prev = self._lock_ok_prev
        self._lock_ok_prev = ok_now
        if st.get("cmk_no_cap") or st.get("cmk_reverse"):
            # Cmk 自动采集的等待/拧松阶段: 控制器可能也报"OK", 不能当成拧紧结果;
            # 但仍要保留边沿状态, 否则拧松结束后的同一个 OK 会被当成新的一次拧紧
            return
        # 采集起点保护: 控制器仍停留在"锁附OK"说明是上一颗的残留, 先等它离开
        if self._cmk_wait_low:
            if ok_now:
                return
            self._cmk_wait_low = False
        if not ok_now or prev:
            return
        # Cmk 已采满 50 组: 彻底停止任何控制器 OK 触发的采样/记录,
        # 直到用户点「清空重来」(回到校准) 或「退出 Cmk 测试」
        if self._cmk_locked and self.cmk_phase == "done":
            return
        # 常规「控制器拧紧OK后记录」: 与电批启动方式(RS485 / 按压/扳机)无关,
        # 只要控制器报锁附OK上升沿就采仪表峰值, 两种启动方式都能记录
        if not self._cmk_locked:
            if self.cfg.get("record_mode") != "ctrl_ok" or self._ctrl_ok_paused:
                return
        if not self.worker.meter_online():
            return
        now = time.monotonic()
        if now - getattr(self, "_last_ok_edge_t", 0.0) < 0.8:
            return                       # 状态抖动: 0.8s 内的重复上升沿忽略
        self._last_ok_edge_t = now
        self.worker.send_cmd("record_on_ok", st.get("torque_nm"))

    def _ctrl_ok_on_disconnect(self, which):
        """控制器触发记录模式下: 控制器或仪表断线 -> 停止记录并弹窗提示确认"""
        if self.cfg.get("record_mode") != "ctrl_ok" or self._ctrl_ok_paused:
            return
        if not self.worker.rec_enabled:
            return
        self._ctrl_ok_paused = True
        self.worker.rec_enabled = False
        self.worker.send_cmd("set_recording", False)
        self.btn_toggle.config(text="开始自动记录")
        self.var_state.set(f"已停止记录（{which}断开）")
        self._append_log(f"[控制器触发记录] {which}连接中断, 已停止记录, 请检查后重新开始")
        try:
            messagebox.showwarning(
                "连接中断，已停止记录",
                f"{which}连接已中断。\n\n"
                f"当前记录方式为「控制器拧紧OK后记录」，需要控制器与扭矩测试仪同时在线。\n"
                f"已自动停止记录，请检查线缆/连接，确认无误后点「开始自动记录」继续。")
        except Exception:
            pass

    def _resume_after_reconnect(self):
        """断线恢复后自动恢复因断线暂停的扭矩记录与自动清零(不用再手动点开始记录)"""
        if not self._ctrl_ok_paused:
            return
        if self.cfg.get("record_mode") != "ctrl_ok":
            self._ctrl_ok_paused = False
            return
        try:
            online = bool(self.worker.connected and self.worker.meter_online())
        except Exception:
            online = False
        if not online:
            return
        self._ctrl_ok_paused = False
        self.worker.rec_enabled = True
        self.worker.send_cmd("set_recording", True)
        try:
            self.btn_toggle.config(text="停止自动记录")
        except Exception:
            pass
        try:
            # 重新下发触发值/记入后自动清零/峰值保持等设置(断线期间仪表可能被复位)
            self._schedule_auto_apply()
        except Exception:
            pass
        self.var_state.set("已连接")
        self._append_log("连接已恢复: 已自动恢复扭矩记录与自动清零, 继续测试即可")

    def _clear_table(self):
        if not self.records:
            return
        if messagebox.askyesno("确认", "确定清空全部记录?"):
            for i in self.tree.get_children():
                self.tree.delete(i)
            self.records.clear()
            self.lbl_recinfo.config(text="共 0 条")
            self._update_stats()
            self._append_log("已清空记录列表")

    def _delete_selected(self):
        sel = self.tree.selection()
        if not sel:
            return
        for iid in sel:
            self.tree.delete(iid)
        new = []
        for iid in self.tree.get_children():
            idx = int(iid)
            if idx - 1 < len(self.records):
                new.append(self.records[idx - 1])
        self.records = new
        self._reindex_table()
        self._update_stats()

    def _reindex_table(self):
        for n, iid in enumerate(self.tree.get_children(), start=1):
            vals = list(self.tree.item(iid, "values"))
            vals[0] = n
            self.tree.item(iid, values=vals)
        self.lbl_recinfo.config(text=f"共 {len(self.records)} 条")

    # ---- 主表 Excel 导出 ----
    def _export_excel(self):
        if not self.records:
            messagebox.showinfo("提示", "没有可导出的数据")
            return
        default = f"扭矩记录_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        path = filedialog.asksaveasfilename(
            defaultextension=".xlsx", initialfile=default,
            filetypes=[("Excel 文件", "*.xlsx")])
        if not path:
            return
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
            from openpyxl.utils import get_column_letter
            wb = Workbook()
            ws = wb.active
            ws.title = "扭矩记录"
            headers = ["序号", "时间", "扭矩值", "单位", "判定", "备注", "N.cm"]
            ws.append(headers)
            for c in range(1, len(headers) + 1):
                cell = ws.cell(row=1, column=c)
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="2B6CB0")
                cell.alignment = Alignment(horizontal="center", vertical="center")
            for i, r in enumerate(self.records, start=1):
                ws.append([i, r["time"], r["value"], r["unit"], r["judge"], r["note"], r.get("ncm")])
            widths = [6, 20, 12, 10, 12, 24, 12]
            for i, w in enumerate(widths, start=1):
                ws.column_dimensions[get_column_letter(i)].width = w
            s2 = wb.create_sheet("统计")
            s2.append(["项目", "数值", "单位"])
            vals = [r["value"] for r in self.records]
            rows = [
                ("数量", len(vals), ""),
                ("平均", round(sum(vals) / len(vals), 4) if vals else 0, self.cfg["display_unit"]),
                ("最大", round(max(vals), 4) if vals else 0, self.cfg["display_unit"]),
                ("最小", round(min(vals), 4) if vals else 0, self.cfg["display_unit"]),
                ("偏差σ", round(statistics.pstdev(vals), 4) if len(vals) > 1 else 0, self.cfg["display_unit"]),
                ("上限", self.cfg["upper_limit"], self.cfg["display_unit"]),
                ("下限", self.cfg["lower_limit"], self.cfg["display_unit"]),
            ]
            for row in rows:
                s2.append(row)
            for c in range(1, 4):
                s2.cell(row=1, column=c).font = Font(bold=True)
            s2.column_dimensions["A"].width = 10
            s2.column_dimensions["B"].width = 14
            s2.column_dimensions["C"].width = 10
            wb.save(path)
            self._append_log(f"已导出 Excel: {path}")
            messagebox.showinfo("完成", f"已导出:\n{path}")
        except Exception as e:
            messagebox.showerror("导出失败", str(e))
            self._append_log(f"导出失败: {e}")

    # ---- Cmk 逻辑 ----
    def _cmk_read_params(self, silent=False):
        try:
            target = float(self.var_cmk_target.get())
        except Exception:
            if not silent:
                messagebox.showerror("参数错误", "请填写有效的目标扭矩(N.cm)")
            return None
        if target <= 0:
            if not silent:
                messagebox.showerror("参数错误", "目标扭矩需大于 0")
            return None
        try:
            tol = float(str(self.var_cmk_tol.get()).replace("%", "").strip())
        except Exception:
            tol = CMK_TOL_PCT
        if tol not in CMK_TOL_OPTIONS:
            tol = CMK_TOL_PCT
        return {"target": target, "tol": tol, "n": CMK_SAMPLE_COUNT,
                "usl": target * (1 + tol / 100.0),
                "lsl": target * (1 - tol / 100.0)}

    def _cmk_update_spec(self):
        p = self._cmk_read_params(silent=True)
        if p:
            self.var_cmk_spec.set(
                f"规格上限: {p['usl']:.2f}    规格下限: {p['lsl']:.2f}    "
                f"抽样数量: 固定 {CMK_SAMPLE_COUNT} 组（须连续）    "
                f"(单位 N.cm, 公差 ±{p['tol']:g}%)")
        else:
            self.var_cmk_spec.set("规格上限: -    规格下限: -")

    def _cmk_schedule_apply(self):
        """Cmk 参数改动后自动应用(防抖 500ms); 初始化回填时不触发"""
        if not getattr(self, "_ui_ready", False):
            return
        if getattr(self, "_cmk_apply_job", None):
            try:
                self.after_cancel(self._cmk_apply_job)
            except Exception:
                pass
        self._cmk_apply_job = self.after(500, self._cmk_auto_apply)

    def _cmk_auto_apply(self):
        """无需点按钮: 刷新规格上下限并保存参数"""
        self._cmk_apply_job = None
        if not getattr(self, "_ui_ready", False):
            return
        try:
            n = int(float(self.var_cmk_calib_n.get()))
            self.cmk_calib_n = max(3, min(30, n))
            self.cfg["cmk_calib_n"] = self.cmk_calib_n
        except Exception:
            pass
        self._cmk_update_spec()
        self._save_config()

    def _cmk_on_tol_change(self):
        """公差下拉变化: 刷新规格上下限显示并保存"""
        if not getattr(self, "_ui_ready", False):
            return
        try:
            self.cfg["cmk_tol"] = float(str(self.var_cmk_tol.get()).replace("%", "").strip())
        except Exception:
            return
        self._cmk_update_spec()
        self._save_config()

    def _cmk_reset_calib(self):
        self.cmk_calib_vals.clear()
        self._cmk_last_cal_t = 0.0
        self.var_cmk_calcount.set(f"0 / {max(3, int(self.cmk_calib_n or 10))}")
        self.var_cmk_calmean.set("-")
        self.var_cmk_caldev.set("-")
        self.var_cmk_hint.set(
            f"请人工拧紧几次进行校准（取最近 {max(3, int(self.cmk_calib_n or 10))} 次数据），"
            f"观察均值接近目标…")
        self._append_log("Cmk: 已重置校准样本")

    # ---- Cmk 独立测试: 进入 / 退出 ----
    def _cmk_enter(self):
        """确认进入 Cmk 测试: 锁定扭矩记录, 仪表切峰值模式并清零"""
        if self._cmk_locked:
            return
        p = self._cmk_read_params()
        if not p:
            return
        if not self.worker.meter_online():
            messagebox.showwarning("仪表未连接", "请先在「扭矩记录」页连接扭矩测试仪。")
            return
        if not self.engine.connected:
            messagebox.showwarning(
                "控制器未连接",
                "Cmk 测试需要电批控制器提供「锁附OK」信号。\n"
                "请先到「控制器」页连接电批控制器，再开始 Cmk 测试。")
            return
        if not ask_cmk_notice(self):
            return
        if not messagebox.askyesno(
                "开始 Cmk 测试",
                f"进入 Cmk 测试后：\n"
                f"  · 「扭矩记录」功能被锁定，不能自动/手动记录；\n"
                f"  · 仪表切到峰值保持模式并清零；\n"
                f"  · 只有确认退出 Cmk 测试后才恢复记录功能。\n\n"
                f"目标 {p['target']:.1f} N.cm（公差 ±{p['tol']:g}%）。确定进入吗？"):
            return
        self._cmk_locked = True
        try:
            n = int(float(self.var_cmk_calib_n.get()))
        except Exception:
            n = 10
        self.cmk_calib_n = max(3, min(30, n))
        self.cfg["cmk_calib_n"] = self.cmk_calib_n
        self._save_config()
        self._cmk_saved_lock = {
            "rec_enabled": bool(self.worker.rec_enabled),
            "auto_clear": bool(self.cfg.get("auto_clear", True)),
            "trigger_level": float(self.cfg.get("trigger_level", 0.5)),
            "meter_mode": self.cfg.get("meter_mode", MODE_PEAK),
        }
        # 触发值按目标 20% 设置, 保证每次锁附都能采到
        trig = convert(p["target"], "N.cm", self.cfg["display_unit"])
        trig = max(0.01, abs(trig or 0.01) * 0.2)
        self.cfg["trigger_level"] = trig
        self.cfg["auto_clear"] = True
        self.cfg["meter_mode"] = MODE_PEAK
        self.worker.update_config({
            "trigger_level": trig, "auto_clear": True, "meter_mode": MODE_PEAK})
        self.worker.send_cmd("set_cmk_mode", True)
        self.var_state.set("Cmk 测试中（扭矩记录已锁定）")
        self.cmk_phase = "calib"
        self.cmk_samples.clear()
        self._cmk_last_sample_t = 0.0
        self._cmk_collect_guard = 0.0
        self._cmk_wait_low = False
        for i in self.tree_cmk.get_children():
            self.tree_cmk.delete(i)
        self.cmk_result = None
        self.var_cmk_progress.set("已采集 0")
        self._cmk_clear_result()
        self.btn_cmk_export.config(state="disabled")
        self._cmk_reset_calib()
        self._cmk_update_lock_ui()
        self._cmk_show_step(1)
        # 默认手动测试: 按电批编号自动选择启动方式(AF 系列=正反启动, 其它=按压启动)
        self.var_cmk_test_mode.set("manual")
        self._cmk_update_manual_label()
        try:
            mode = self.cmk_manual_mode()
            if mode is None:
                self.engine.send("restore_start_mode")
            else:
                self.engine.send("set_start_mode", mode)
        except Exception:
            pass
        self._append_log(
            f"Cmk 测试已进入第 1 步: 目标 {p['target']:.1f} N.cm, "
            f"仪表峰值模式并清零, 扭矩记录已锁定")

    def _cmk_exit(self):
        """确认退出 Cmk 测试: 恢复扭矩记录功能"""
        if not self._cmk_locked:
            return
        if not messagebox.askyesno(
                "退出 Cmk 测试",
                "确定退出 Cmk 测试吗？\n\n退出后「扭矩记录」功能恢复可用。\n"
                "本页已采集的数据会保留（需满 50 组才能导出）。"):
            return
        try:
            self.engine.send("cmk_stop")
        except Exception:
            pass
        self._cmk_locked = False
        self._cmk_cal_running = False
        try:
            self.engine.send("restore_start_mode")
        except Exception:
            pass
        self.worker.send_cmd("set_cmk_mode", False)
        saved = self._cmk_saved_lock or {}
        self._cmk_saved_lock = None
        if saved:
            keep = {
                "auto_clear": saved.get("auto_clear", True),
                "trigger_level": saved.get("trigger_level", 0.5),
                "meter_mode": saved.get("meter_mode", MODE_PEAK),
            }
            self.cfg.update(keep)
            self.worker.update_config(keep)
            try:
                self.var_trigger.set(str(keep["trigger_level"]))
                self.var_mode.set(
                    "峰值保持" if keep["meter_mode"] == MODE_PEAK else "实时")
            except Exception:
                pass
        if saved.get("rec_enabled", True):
            self.worker.rec_enabled = True
            self.worker.send_cmd("set_recording", True)
            try:
                self.btn_toggle.config(text="停止自动记录")
            except Exception:
                pass
        else:
            try:
                self.btn_toggle.config(text="开始自动记录")
            except Exception:
                pass
        self._ctrl_ok_paused = False
        self._lock_ok_prev = False
        self.cmk_phase = "calib"
        self._cmk_update_lock_ui()
        self._cmk_show_step(1)
        self.var_state.set("已停止记录" if not self.worker.rec_enabled
                           else "待机 (未超过触发值)")
        self._append_log("Cmk 测试已退出: 扭矩记录功能已恢复")

    def _cmk_update_lock_ui(self):
        locked = self._cmk_locked
        auto_step1 = self.var_cmk_test_mode.get() == "auto"
        try:
            self.btn_cmk_enter.config(state="disabled" if locked else "normal")
            self.btn_cmk_exit.config(state="normal" if locked else "disabled")
            self.btn_cmk_start.config(state="normal" if locked else "disabled")
            self.btn_cmk_auto.config(
                state="normal" if (locked and self.cmk_phase == "collect") else "disabled")
            self.btn_cmk_cal_auto.config(
                state="normal" if (locked and self.cmk_phase == "calib"
                                   and auto_step1 and not self._cmk_cal_running)
                else "disabled")
            self.btn_cmk_cal_stop.config(
                state="normal" if self._cmk_cal_running else "disabled")
            self.btn_manual_record.config(state="disabled" if locked else "normal")
            self.btn_toggle.config(state="disabled" if locked else "normal")
        except Exception:
            pass
        self.var_cmk_lock.set(
            "Cmk 测试进行中 · 扭矩记录功能已锁定（确认退出 Cmk 后恢复）" if locked
            else "未进入 Cmk 测试 · 扭矩记录功能可用")

    def _cmk_test_mode_changed(self):
        """切换第 1 步测试方式: 手动=按电批编号选启动方式, 自动=RS485 软件控制"""
        self._cmk_update_manual_label()
        if self._cmk_locked:
            try:
                if self.var_cmk_test_mode.get() == "auto":
                    self.engine.send("set_start_mode", 1)
                    self._append_log("Cmk 第 1 步自动拧紧: 电批启动方式切到 RS485通讯")
                else:
                    mode = self.cmk_manual_mode()
                    if mode is None:
                        self.engine.send("restore_start_mode")
                    else:
                        self.engine.send("set_start_mode", mode)
                    self.var_cmk_cal_auto.set("自动校准: 待机")
                    self._append_log(
                        f"Cmk 第 1 步手动拧紧: 电批启动方式切到「"
                        f"{self.cmk_manual_mode_name()}」")
            except Exception:
                pass
        self._cmk_update_lock_ui()

    # ---- Cmk 采样 (控制器 OK -> 读仪表峰值 -> 清零, 由仪表线程完成) ----
    def _cmk_on_sample(self, row):
        if not self._cmk_locked:
            return
        row = row or {}
        ncm = row.get("ncm")
        if ncm is None:
            return
        if self.cmk_phase == "calib":
            now = time.monotonic()
            if self._cmk_last_cal_t and now - self._cmk_last_cal_t < 1.0:
                self._append_log(f"Cmk 校准: 忽略重复采样 {ncm:.1f} N.cm"
                                 f"（距上次不足 1s）")
                return
            self._cmk_last_cal_t = now
            vals = self.cmk_calib_vals
            vals.append(ncm)
            n = max(3, int(self.cmk_calib_n or 10))
            while len(vals) > n:
                vals.pop(0)
            mean = sum(vals) / len(vals)
            self.var_cmk_calcount.set(f"{len(vals)} / {n}")
            self.var_cmk_calmean.set(f"{mean:.1f}")
            p = self._cmk_read_params(silent=True)
            if p:
                dev = (mean - p["target"]) / p["target"] * 100.0
                self.var_cmk_caldev.set(f"{dev:+.1f}%")
                self.var_cmk_hint.set(
                    f"当前均值 {mean:.1f} N.cm（目标 {p['target']:.1f}，"
                    f"偏差 {dev:+.1f}%）。调电批使偏差接近 0，"
                    f"满意后点「① 校准完成 → 进入第 2 步」。")
            self._append_log(f"Cmk 校准: {ncm:.1f} N.cm (校准均值 {mean:.1f})")
        elif self.cmk_phase == "collect":
            self._cmk_add_sample(ncm, row.get("value"), row.get("unit"))

    def _cmk_add_sample(self, ncm, raw=None, unit=None):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        now = time.monotonic()
        if self._cmk_collect_guard and now < self._cmk_collect_guard:
            self._append_log(f"Cmk: 忽略采集起点前的残留峰值 {ncm:.1f} N.cm"
                             f"（进入采集后尚未开始拧紧）")
            return
        self._cmk_collect_guard = 0.0
        if self._cmk_last_sample_t and now - self._cmk_last_sample_t < 1.0:
            self._append_log(f"Cmk: 忽略重复采样 {ncm:.1f} N.cm"
                             f"（距上次采样不足 1s, 仪表清零后回显的同一峰值）")
            return
        self._cmk_last_sample_t = now
        sample = {"time": ts, "raw": raw, "unit": unit, "ncm": ncm}
        self.cmk_samples.append(sample)
        idx = len(self.cmk_samples)
        self.tree_cmk.insert("", "end", iid=str(idx),
                             values=(idx, ts, f"{raw}" if raw is not None else "-",
                                     unit or "-", f"{ncm:.1f}"))
        self.tree_cmk.see(str(idx))
        total = self.cmk_meta["n"]
        self.var_cmk_progress.set(f"已采集 {idx} / {total}")
        if idx >= total:
            self._cmk_finish()

    def _cmk_show_step(self, step):
        """切换 Cmk 步骤页: 1=校准, 2=采集, 3=结果与导出"""
        for f in (self.cmk_step1, self.cmk_step2, self.cmk_step3):
            f.pack_forget()
        tips = {1: "① 电批扭矩校准，均值接近目标后进入下一步",
                2: "② 采集数据，满 50 组后进入结果页",
                3: "③ 结果与导出，可导出表格或清空重来"}
        for i, lbl in enumerate((self.lbl_chip1, self.lbl_chip2, self.lbl_chip3), 1):
            try:
                lbl.configure(
                    foreground="#0a66c2" if i == step else "#999",
                    font=("Microsoft YaHei", 11, "bold" if i == step else "normal"))
            except Exception:
                pass
        self.var_cmk_step.set(f"（第 {step}/3 步 · {tips[step]}）")
        {1: self.cmk_step1, 2: self.cmk_step2, 3: self.cmk_step3}[step].pack(
            fill="both", expand=True)
        self._cmk_update_lock_ui()

    def _cmk_goto_collect(self):
        """第 1 步完成: 手动确认后进入第 2 步采集"""
        if not self._cmk_locked:
            messagebox.showwarning("尚未进入 Cmk 测试",
                                   "请先点「开始 Cmk 测试（确认进入第 1 步）」。")
            return
        p = self._cmk_read_params()
        if not p:
            return
        if self.cmk_calib_vals:
            mean = sum(self.cmk_calib_vals) / len(self.cmk_calib_vals)
            dev = (mean - p["target"]) / p["target"] * 100.0
            msg = (f"当前校准均值 {mean:.1f} N.cm，目标 {p['target']:.1f} N.cm，"
                   f"偏差 {dev:+.1f}%。\n\n"
                   f"确认电批已校准好，进入第 2 步采集 {CMK_SAMPLE_COUNT} 组连续数据吗？")
        else:
            msg = (f"还没有校准样本。\n\n"
                   f"确定直接进入第 2 步采集 {CMK_SAMPLE_COUNT} 组连续数据吗？")
        if not messagebox.askyesno("确认进入数据采集", msg):
            return
        self.cmk_meta = dict(p)
        self.cmk_meta["date"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        try:
            self.engine.send("cmk_stop")
        except Exception:
            pass
        self._cmk_cal_running = False
        self._cmk_auto_ui_idle()
        self.cmk_samples.clear()
        for i in self.tree_cmk.get_children():
            self.tree_cmk.delete(i)
        self.cmk_phase = "collect"
        self.cmk_result = None
        self.btn_cmk_export.config(state="disabled")
        self.var_cmk_progress.set(f"已采集 0 / {CMK_SAMPLE_COUNT}")
        self.var_cmk_auto.set("自动采集: 待机（点「② 开始自动采集」由软件控制电批）")
        self._cmk_last_sample_t = 0.0
        # 起点保护: 人工校准完成、还没开始拧紧时, 仪表/控制器里残留的上一颗峰值
        # 不能再当成第 1 组数据导入采集表
        self._cmk_collect_guard = time.monotonic() + 1.5
        self._cmk_wait_low = True
        self._lock_ok_prev = False
        self._cmk_clear_result()
        self._cmk_show_step(2)
        self._append_log(f"Cmk 进入第 2 步：目标 {p['target']:.1f} N.cm，"
                         f"需连续 {CMK_SAMPLE_COUNT} 组")

    # ---- 自动拧紧参数 (第 1 步自动校准 / 第 2 步自动采集 共用) ----
    def _cmk_auto_params(self):
        try:
            program = int(float(self.var_cmk_prog.get()))
        except Exception:
            program = 0
        try:
            rev = max(0.2, float(self.var_cmk_rev.get()))
        except Exception:
            rev = 1.0
        try:
            timeout = max(2.0, float(self.var_cmk_timeout.get()))
        except Exception:
            timeout = 12.0
        self.cfg["cmk_program"] = program
        self.cfg["cmk_reverse_s"] = rev
        self.cfg["cmk_timeout_s"] = timeout
        self._save_config()
        return {"program": program, "count": 0, "fasten_timeout_s": timeout,
                "reverse_s": rev, "gap_s": 0.8, "settle_s": 0.6, "auto": True}

    # ---- 第 1 步: 自动校准 (软件控制电批) ----
    def _cmk_cal_auto_start(self):
        if not (self._cmk_locked and self.cmk_phase == "calib"):
            return
        if self.var_cmk_test_mode.get() != "auto":
            messagebox.showinfo("提示", "请先把「测试方式」切到「自动拧紧（软件控制电批）」。")
            return
        if not self.engine.connected:
            messagebox.showwarning("控制器未连接", "请先到「控制器」页连接电批控制器。")
            return
        if not self.worker.meter_online():
            messagebox.showwarning("仪表未连接", "请先连接扭矩测试仪。")
            return
        params = self._cmk_auto_params()
        self._cmk_cal_running = True
        self.btn_cmk_cal_auto.config(state="disabled")
        self.btn_cmk_cal_stop.config(state="normal")
        self.var_cmk_cal_auto.set("自动校准: 启动中…")
        self.engine.send("cmk_start", params)
        self._append_log(f"Cmk 自动校准启动: 程序{params['program']}, "
                         f"拧松 {params['reverse_s']:g}s, 拧紧超时 "
                         f"{params['fasten_timeout_s']:g}s")

    # ---- 第 2 步: 软件控制电批自动拧紧+拧松 ----
    def _cmk_auto_start(self):
        if not self._cmk_locked or self.cmk_phase != "collect":
            return
        if not self.engine.connected:
            messagebox.showwarning("控制器未连接", "请先到「控制器」页连接电批控制器。")
            return
        if not self.worker.meter_online():
            messagebox.showwarning("仪表未连接", "请先连接扭矩测试仪。")
            return
        params = self._cmk_auto_params()
        remaining = max(1, CMK_SAMPLE_COUNT - len(self.cmk_samples))
        self._cmk_cal_running = False
        self.var_cmk_cal_auto.set("自动校准: 待机")
        self.btn_cmk_auto.config(state="disabled")
        self.btn_cmk_auto_stop.config(state="normal")
        self.var_cmk_auto.set(f"自动采集: 启动中…（还需 {remaining} 颗, 采满自动停止）")
        self.engine.send("cmk_start", params)
        self._append_log(f"Cmk 自动采集启动: 程序{params['program']}, 还需 {remaining} 颗, "
                         f"拧松 {params['reverse_s']:g}s, "
                         f"拧紧超时 {params['fasten_timeout_s']:g}s")

    def _cmk_auto_stop(self):
        try:
            self.engine.send("cmk_stop")
        except Exception:
            pass
        self._cmk_cal_running = False
        self.var_cmk_auto.set("自动采集: 正在停止…")
        self.var_cmk_cal_auto.set("自动校准: 正在停止…")
        self._append_log("Cmk: 用户请求停止自动动作")

    def _cmk_auto_ui_idle(self):
        self._cmk_cal_running = False
        try:
            if (self._cmk_locked and self.cmk_phase == "collect"
                    and len(self.cmk_samples) < CMK_SAMPLE_COUNT):
                self.btn_cmk_auto.config(state="normal")
            else:
                self.btn_cmk_auto.config(state="disabled")
            self.btn_cmk_auto_stop.config(state="disabled")
            self.btn_cmk_cal_stop.config(state="disabled")
            self._cmk_update_lock_ui()
        except Exception:
            pass

    def _cmk_on_engine(self, kind, data):
        data = data or {}
        calib = self.cmk_phase == "calib"
        label = "自动校准" if calib else "自动采集"
        done = data.get("done", 0)
        total = data.get("total", 0)
        if kind == "cmk_started":
            text = f"{label}: 已启动" + (f"（{total} 颗）" if total else "（采满自动停止）")
            self._cmk_set_engine_status(text, calib)
        elif kind == "cmk_progress":
            phase = data.get("phase", "")
            if total:
                text = f"{label} {done}/{total} · {phase}"
            else:
                text = f"{label} · {phase}"
            self._cmk_set_engine_status(text, calib)
        elif kind == "cmk_sample":
            if not data.get("ok"):
                self._cmk_set_engine_status(
                    f"{label} {done} 颗 · 本颗未检测到锁附OK", calib)
        elif kind == "cmk_done":
            self._cmk_set_engine_status(f"{label}完成：{total} 颗", calib)
            self._cmk_auto_ui_idle()
        elif kind == "cmk_stopped":
            self._cmk_set_engine_status(f"{label}已停止（完成 {done} 颗）", calib)
            self._cmk_auto_ui_idle()
        elif kind == "cmk_error":
            self._cmk_set_engine_status(f"{label}异常：{data.get('message', '')}", calib)
            self._cmk_auto_ui_idle()

    def _cmk_set_engine_status(self, text, calib):
        if calib:
            self.var_cmk_cal_auto.set(text)
        else:
            self.var_cmk_auto.set(text)

    def _cmk_back_to_calib(self):
        """从第 2 步返回第 1 步校准"""
        if self.cmk_phase == "collect" and self.cmk_samples:
            if not messagebox.askyesno("返回校准", "当前已采集的数据会被清空，确定返回第 1 步吗？"):
                return
        self.cmk_phase = "calib"
        self.cmk_samples.clear()
        self._cmk_last_sample_t = 0.0
        self._cmk_collect_guard = 0.0
        self._cmk_wait_low = False
        for i in self.tree_cmk.get_children():
            self.tree_cmk.delete(i)
        self.cmk_result = None
        self.var_cmk_progress.set("已采集 0")
        self.btn_cmk_export.config(state="disabled")
        self._cmk_clear_result()
        try:
            self.engine.send("cmk_stop")
        except Exception:
            pass
        self._cmk_auto_ui_idle()
        self._cmk_show_step(1)
        self._append_log("Cmk: 已返回第 1 步校准")

    def _cmk_finish(self):
        vals = [s["ncm"] for s in self.cmk_samples]
        if len(vals) < CMK_SAMPLE_COUNT:
            return
        try:
            self.engine.send("cmk_stop")
        except Exception:
            pass
        self._cmk_auto_ui_idle()
        self.cmk_phase = "done"
        res = cmk_stats(vals, self.cmk_meta["usl"], self.cmk_meta["lsl"])
        self.cmk_result = res
        self._cmk_show_result(res)
        self._cmk_show_step(3)
        self.btn_cmk_export.config(state="normal")
        verdict = "合格" if res["ok"] else "不合格"
        self._append_log(f"Cmk 计算完成: 均值={res['mean']:.2f} S={res['s']:.3f} "
                         f"Cmu={res['cmu']:.3f} Cml={res['cml']:.3f} Cmk={res['cmk']:.3f} -> {verdict}")
        try:
            self.bell()
        except Exception:
            pass
        messagebox.showinfo(
            "Cmk 采集完成",
            f"已采集 {res['n']} 条数据\n\n"
            f"均值 = {res['mean']:.2f} N.cm\n"
            f"标准偏差 S = {res['s']:.3f}\n"
            f"Cmu = {res['cmu']:.3f}\nCml = {res['cml']:.3f}\n"
            f"Cmk = {res['cmk']:.3f}\n\n"
            f"判定：{'符合验收标准 (Cmk ≥ 1.67)' if res['ok'] else '不符合验收标准 (Cmk < 1.67)'}")

    def _cmk_show_result(self, r):
        self.var_cmk_mean.set(f"{r['mean']:.2f}")
        self.var_cmk_s.set(f"{r['s']:.3f}")
        self.var_cmk_cmu.set(f"{r['cmu']:.3f}")
        self.var_cmk_cml.set(f"{r['cml']:.3f}")
        self.var_cmk_cmk.set(f"{r['cmk']:.3f}")
        self.var_cmk_judge.set("合格 (Cmk≥1.67)" if r["ok"] else "不合格 (Cmk<1.67)")

    def _cmk_clear_result(self):
        for v in (self.var_cmk_mean, self.var_cmk_s, self.var_cmk_cmu,
                  self.var_cmk_cml, self.var_cmk_cmk):
            v.set("-")
        self.var_cmk_judge.set("-")

    def _cmk_clear_all(self):
        self.cmk_phase = "calib"
        self.cmk_calib_vals.clear()
        self.cmk_samples.clear()
        self._cmk_last_sample_t = 0.0
        self._cmk_collect_guard = 0.0
        self._cmk_wait_low = False
        self._cmk_collect_guard = 0.0
        self._cmk_wait_low = False
        self.cmk_meta = None
        self.cmk_result = None
        for i in self.tree_cmk.get_children():
            self.tree_cmk.delete(i)
        self.var_cmk_progress.set("已采集 0")
        self._cmk_reset_calib()
        self._cmk_clear_result()
        self.btn_cmk_export.config(state="disabled")
        try:
            self.engine.send("cmk_stop")
        except Exception:
            pass
        self._cmk_auto_ui_idle()
        self._cmk_show_step(1)
        self._append_log("Cmk: 已清空，回到第 1 步校准")

    def _cmk_export(self):
        if len(self.cmk_samples) < CMK_SAMPLE_COUNT:
            messagebox.showinfo(
                "提示",
                f"必须采集满 {CMK_SAMPLE_COUNT} 组连续数据才能导出 Cmk 测试表。\n"
                f"当前 {len(self.cmk_samples)} 组。")
            return
        p = dict(self.cmk_meta or self._cmk_read_params() or {})
        if not p:
            return
        # 公差以导出时界面所选为准 (5% / 7.5% / 10%)
        cur = self._cmk_read_params(silent=True)
        if cur:
            p["tol"] = cur["tol"]
            p["usl"] = cur["usl"]
            p["lsl"] = cur["lsl"]
        tol = float(p.get("tol") or CMK_TOL_PCT)
        default = (f"Cmk测试表_{p['target']:g}Ncm_±{tol:g}pct_"
                   f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx")
        path = filedialog.asksaveasfilename(defaultextension=".xlsx", initialfile=default,
                                            filetypes=[("Excel 文件", "*.xlsx")])
        if not path:
            return
        try:
            export_cmk_report(path, p["target"], self.cmk_samples, tol_pct=tol)
            self._append_log(f"已导出 Cmk 测试表(官方模板, 公差 ±{tol:g}%): {path}")
            messagebox.showinfo("完成", f"Cmk 测试表已导出 (公差 ±{tol:g}%):\n{path}")
        except Exception as e:
            messagebox.showerror("导出失败", str(e))
            self._append_log(f"Cmk 导出失败: {e}")

    # ---- 自动测试联动 ----
    def _prepare_meter(self, target_nm, meter_unit=None):
        """按目标扭矩自动设置仪表触发值(目标25%), 并清零/切峰值保持, 保证每次锁附都能记到峰值。

        meter_unit: 站台参数里的仪表单位 (N.m / kgf.cm / lbf.in), 测试期间切换,
        结束后在 _restore_record_interval 里恢复成原来的显示单位。
        """
        try:
            if (meter_unit in DISPLAY_UNITS
                    and meter_unit != self.cfg.get("display_unit")):
                if getattr(self, "_auto_prev_unit", None) is None:
                    self._auto_prev_unit = self.cfg.get("display_unit")
                self.cfg["display_unit"] = meter_unit
                self.worker.update_config({"display_unit": meter_unit})
                self.worker.send_cmd("set_unit", meter_unit)
                self.msg_q.put(("log", f"自动化测试: 仪表单位切换为 {meter_unit}"))
            trig = convert(float(target_nm) * 0.25, "N.m", self.cfg["display_unit"])
            trig = max(0.01, abs(trig or 0.01))
            if self._auto_prev_interval is None:
                self._auto_prev_interval = float(self.cfg.get("record_interval_s", 5.0))
                self._auto_prev_recmode = self.cfg.get("record_mode", "interval")
            self.cfg["trigger_level"] = trig
            self.cfg["record_interval_s"] = AUTO_TEST_INTERVAL
            self.cfg["record_mode"] = "interval"   # 自动测试用仪表定时记录, 避免重复记录
            self.cfg["auto_clear"] = True
            self.cfg["meter_mode"] = MODE_PEAK
            self.worker.update_config({
                "trigger_level": trig, "record_interval_s": AUTO_TEST_INTERVAL,
                "record_mode": "interval",
                "auto_clear": True, "meter_mode": MODE_PEAK})
            if self.worker.connected:
                # 自动化测试: 由引擎每颗读完峰值后主动记录, 仪表侧不再自己定时记录/清零
                self.worker.send_cmd("set_auto_driven", True)
                self.worker.send_cmd("set_mode", MODE_PEAK)
                self.worker.send_cmd("manual_clear")
            self.msg_q.put(("log", f"自动化测试: 仪表触发值设为 {trig:.4g} "
                                   f"{self.cfg['display_unit']}, 记录间隔临时设为 "
                                   f"{AUTO_TEST_INTERVAL}s"))
        except Exception as e:
            self.msg_q.put(("log", f"仪表准备失败: {e}"))

    def _record_sample(self, nm, ctrl_nm=None, result_text=""):
        """自动化测试取到本颗最终峰值后调用: 让仪表线程记入表格/历史并清零仪表。
        仪表侧在自动化期间不再自己定时记录, 避免慢速小扭矩拧紧被反复触发清零。"""
        try:
            note = ""
            if ctrl_nm is not None:
                note = f"控制器 {float(ctrl_nm):.3f} N.m"
                if result_text and result_text not in ("-", ""):
                    note += f" {result_text}"
            self.worker.send_cmd("record_value", float(nm), note)
        except Exception:
            pass

    def _meter_mute(self, on):
        """自动化测试期间, 反转拧松阶段暂停仪表记录并清零:
        反转残力不是测试扭矩, 不这样处理会被当成下一颗的峰值(个别数据突然偏小)。"""
        try:
            self.worker.send_cmd("mute_record", bool(on))
        except Exception:
            pass

    def _auto_meter_nm(self):
        """给自动化引擎用: 立即返回仪表当前峰值(N.m), 让曲线在锁附OK时就显示"""
        try:
            w = self.worker
            if not getattr(w, "connected", False):
                return None
            val = float(getattr(w, "peak_seen", 0) or 0)
            if val <= 0:
                return None
            return convert(val, self.cfg.get("display_unit", "N.m"), "N.m")
        except Exception:
            return None

    def _meter_prompt(self, info):
        """仪表读数异常但控制器正常时的确认框(由引擎线程调用)。
        确认框在主线程弹出, 默认继续, 保证老化测试不中断。"""
        done = threading.Event()
        answer = {"go": True}

        def ask():
            try:
                lines = ["扭矩测试仪未读到有效数据, 但控制器数据正常。",
                         f"原因: {(info or {}).get('reason') or '未知'}"]
                tgt = (info or {}).get("target")
                if tgt:
                    lines.append(f"目标扭矩: {float(tgt):g} N.m")
                stage = str((info or {}).get("stage") or "")
                if stage in ("校准", "复测"):
                    lines += ["", "校准缺少有效仪表实测值，不会写入补偿；",
                              "后续老化将改用控制器扭矩。", "是否继续老化测试？"]
                else:
                    lines += ["", "本次样品将记为「仪表无数据」, 老化测试继续。",
                              "是否继续测试？"]
                answer["go"] = bool(messagebox.askyesno(
                    "扭矩测试仪读数异常", "\n".join(lines), parent=self))
            finally:
                done.set()

        try:
            self.after(0, ask)
        except Exception:
            return True
        # 最多等 30 秒; 无人应答时默认继续, 保证老化不中断
        done.wait(30)
        return answer["go"]

    def _restore_record_interval(self):
        """自动测试结束: 把记录间隔恢复成用户设置的值"""
        prev = self._auto_prev_interval
        if prev is None:
            return
        self._auto_prev_interval = None
        prev_mode = getattr(self, "_auto_prev_recmode", "interval")
        self.cfg["record_interval_s"] = prev
        self.cfg["record_mode"] = prev_mode
        self.worker.update_config({"record_interval_s": prev, "record_mode": prev_mode})
        # 自动化测试结束: 仪表侧恢复自己定时记录/清零
        self.worker.send_cmd("set_auto_driven", False)
        try:
            self.var_interval.set(str(prev))
            self.var_recmode.set(RECORD_MODE_TEXT[1] if prev_mode == "ctrl_ok"
                                 else RECORD_MODE_TEXT[0])
        except Exception:
            pass
        self._append_log(f"自动化测试结束, 记录间隔恢复为 {prev:g}s, 记录方式恢复为 {prev_mode}")
        # 恢复测试前的仪表显示单位
        prev_unit = getattr(self, "_auto_prev_unit", None)
        if prev_unit and prev_unit != self.cfg.get("display_unit"):
            self.cfg["display_unit"] = prev_unit
            self.worker.update_config({"display_unit": prev_unit})
            self.worker.send_cmd("set_unit", prev_unit)
            self._append_log(f"仪表单位恢复为 {prev_unit}")
        self._auto_prev_unit = None


    def _meter_online(self):
        # 只有"串口打开且仍在收数据"才算仪表在线; 仪表断开(COM 口未断)按未连接处理
        return self.worker.meter_online()

    def _meter_info(self):
        """扭矩测试仪设备信息(型号/单位), 未识别或未连接返回 None。
        自动化测试据此换算满量程, 决定校准有效区间。"""
        info = getattr(self.worker, "_info", None)
        if not isinstance(info, dict):
            return None
        return {"model": info.get("model"),
                "model_raw": info.get("model_raw"),
                "unit": info.get("unit"),
                "unitorder": info.get("unitorder")}

    def on_stations_changed(self, data):
        self.station_data = data
        # 工位/站台可能被全局编辑过: 按 id 重新绑定, 名称/参数保持最新
        pid = self.position.get("id")
        for p in (data or {}).get("positions", []):
            if pid and p.get("id") == pid:
                self.position = dict(p)
                self.wb_name = self.position.get("name") or self.wb_name
                break
        self.station = self.host.station_for(self.position)
        if getattr(self, "auto_tab", None) is not None:
            self.auto_tab.refresh_stations()
        if hasattr(self, "controller_tab"):
            self.controller_tab.refresh_stations()
            try:
                self.controller_tab._load_timed_from_station()
                self.controller_tab._load_conn_from_station()
            except Exception:
                pass
        if getattr(self, "results_tab", None) is not None:
            self.results_tab.refresh()

    def next_default_sn(self, model):
        """管理员跳过SN时生成的16位批次号: 日期8位 + 型号编码3位 + 当日序号5位"""
        day = datetime.now().strftime("%Y%m%d")
        code = 0
        if model:
            try:
                v = station_store.code_num(model.get("code"))
                code = 0 if v == float("inf") else int(v) % 1000
            except Exception:
                code = 0
        path = os.path.join(os.path.dirname(os.path.abspath(self.station_path)),
                            "sn_seq.json")
        seq = 1
        try:
            with open(path, "r", encoding="utf-8") as f:
                obj = json.load(f)
            if str(obj.get("date")) == day:
                seq = int(obj.get("seq", 0)) + 1
        except Exception:
            seq = 1
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"date": day, "seq": seq}, f)
        except Exception:
            pass
        return f"{day}{code:03d}{seq % 100000:05d}"

    def cmk_manual_mode(self):
        """手动拧紧时的电批启动方式: 编号 3 开头(AF 系列)=正反启动(3),
        其它系列=按压启动(2); 控制器型号编号未知时返回 None(保持原设置)"""
        code = getattr(getattr(self, "controller_tab", None), "_last_model_code", None)
        if code is None:
            return None
        return 3 if str(code).strip().upper().startswith("3") else 2

    def cmk_manual_mode_name(self):
        return {3: "正反启动", 2: "按压启动"}.get(self.cmk_manual_mode(), "按压启动")

    def _cmk_update_manual_label(self):
        """按电批编号自动更新「手动拧紧」后面的启动方式名称"""
        try:
            self.rb_cmk_manual.config(
                text=f"手动拧紧（{self.cmk_manual_mode_name()}）")
        except Exception:
            pass

    def _ask_run_sn(self, station):
        """进入自动化测试前录入电批SN码; 返回SN, 取消返回None。
        留空确认=管理员密码通过后自动生成16位批次号。"""
        model = station_store.find_model(self.station_data, station.get("model"))
        sn = simpledialog.askstring(
            "电批SN码",
            "请扫描或手动输入电批SN码（16 位）:\n"
            "（留空并确定=管理员确认后自动生成批次号）",
            parent=self)
        if sn is None:
            return None
        sn = sn.strip()
        if sn:
            if len(sn) != 16:
                messagebox.showwarning(
                    "SN码格式",
                    f"电批SN码应为 16 位, 当前 {len(sn)} 位。\n"
                    "请重新扫码或手动输入完整的 SN 码。", parent=self)
                return None
            return sn
        if not auto_tabs.ask_admin(self, "未输入电批SN码, 使用自动生成的16位批次号"):
            return None
        sn = self.next_default_sn(model)
        self._append_log(f"未输入电批SN码, 已生成批次号: {sn}")
        return sn

    def open_auto_test(self, station=None):
        """本工作台的自动化测试窗口: 站台固定为本站台, 窗口复用。
        首次进入(或窗口已关闭)时先录入电批SN码; 已打开时不再要求SN。"""
        station = dict(station or self.station or {})
        win = getattr(self, "auto_win", None)
        opening = win is None or not win.winfo_exists() or not win.winfo_viewable()
        # 测试进行中再次打开(从监测页回来停止/暂停)不再要求录入SN
        running = False
        try:
            running = win is not None and win.winfo_exists() and win.running()
        except Exception:
            running = False
        if opening and not running:
            sn = self._ask_run_sn(station)
            if sn is None:
                return
        if win is None or not win.winfo_exists():
            self.auto_win = auto_tabs.AutoTestWindow(self, station)
            self.auto_tab = self.auto_win.tab
        else:
            self.auto_tab = win.tab
            # 测试进行中也要能重新打开窗口(暂停/停止), 此时不切换站台
            if not running and not win.use_station(station):
                return
        if opening and not running:
            self.auto_tab.var_batch.set(sn)
        self.auto_tab.refresh_stations()
        self.auto_win.show()

    # ---- 日志 ----
    def _append_log(self, text):
        ts = datetime.now().strftime("%H:%M:%S")
        self.txt_log.config(state="normal")
        self.txt_log.insert("end", f"[{ts}] {text}\n")
        self.txt_log.see("end")
        self.txt_log.config(state="disabled")

    def shutdown(self):
        """关闭本工作台: 停止两套线程并销毁界面(主控台退出时统一调用)"""
        try:
            # 只读取当前界面值同步给串口线程, 不再写站台库(避免临时工作台被持久化)
            self._collect_cfg_from_ui(persist=False)
        except Exception:
            pass
        try:
            self.engine.send("stop_run")
            self.engine.stop()
        except Exception:
            pass
        try:
            self.worker.stop()
        except Exception:
            pass
        try:
            if getattr(self, "auto_win", None) is not None:
                self.auto_win.destroy()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


class MonitorTile(tk.Frame):
    """监测墙上的一个工位画面: 工位名 / 方案 / 实时扭矩 / 设备状态 / 自动化进度 / 扭矩走势"""

    def __init__(self, parent, pid, name, on_open=None, on_full=None,
                 on_pick=None):
        super().__init__(parent, bg=ui.CARD, highlightbackground=ui.BORDER,
                         highlightthickness=1)
        self.pid = pid
        self._on_open = on_open
        self._on_pick = on_pick
        self._selected = False
        head = tk.Frame(self, bg=ui.CARD)
        head.pack(fill="x", padx=10, pady=(7, 0))
        self.lbl_dot = tk.Label(head, text="●", bg=ui.CARD, fg="#C3C8D2",
                                font=("Microsoft YaHei UI", 9))
        self.lbl_dot.pack(side="left")
        self.lbl_name = tk.Label(head, text=name, bg=ui.CARD, fg=ui.TEXT,
                                 font=("Microsoft YaHei UI", 11, "bold"))
        self.lbl_name.pack(side="left", padx=(4, 0))
        btn_full = tk.Button(head, text="全屏", command=on_full, relief="flat",
                             bd=0, bg=ui.CARD, fg=ui.ACCENT, cursor="hand2",
                             activebackground=ui.ACCENT_SOFT,
                             font=("Microsoft YaHei UI", 9))
        btn_full.pack(side="right")
        self.lbl_station = tk.Label(head, text="", bg=ui.CARD, fg=ui.MUTED,
                                    font=ui.FONT_S)
        self.lbl_station.pack(side="right", padx=(0, 10))
        row = tk.Frame(self, bg=ui.CARD)
        row.pack(fill="x", padx=10, pady=(2, 0))
        self.lbl_val = tk.Label(row, text="—", bg=ui.CARD, fg=ui.TEXT,
                                font=("Consolas", 24, "bold"), anchor="w")
        self.lbl_val.pack(side="left")
        self.lbl_unit = tk.Label(row, text="N·m", bg=ui.CARD, fg=ui.MUTED,
                                 font=ui.FONT_S)
        self.lbl_unit.pack(side="left", padx=(6, 0), pady=(10, 0))
        self.lbl_judge = tk.Label(row, text="", bg=ui.CARD, fg=ui.OK,
                                  font=("Microsoft YaHei UI", 10, "bold"))
        self.lbl_judge.pack(side="right", pady=(10, 0))
        # 实时扭矩走势(最近 60 个采样点), 像监控画面一样持续刷新
        self.spark = tk.Canvas(self, bg="#F8FAFD", height=52,
                               highlightthickness=0, bd=0)
        self.spark.pack(fill="both", expand=True, padx=10, pady=(3, 2))
        self.lbl_dev = tk.Label(self, text="", bg=ui.CARD, fg=ui.MUTED,
                                font=ui.FONT_S, anchor="w", justify="left")
        self.lbl_dev.pack(fill="x", padx=10)
        self.lbl_run = tk.Label(self, text="", bg=ui.CARD, fg=ui.MUTED,
                                font=ui.FONT_S, anchor="w", justify="left")
        self.lbl_run.pack(fill="x", padx=10, pady=(0, 6))
        # 单击 = 选中该画面(高亮), 双击 = 进入该工位
        for w in (self, head, self.lbl_dot, self.lbl_name, self.lbl_station,
                  self.lbl_val, self.lbl_unit, self.lbl_judge, self.spark,
                  self.lbl_dev, self.lbl_run):
            w.bind("<Button-1>", self._pick)
            w.bind("<Double-Button-1>", self._open)

    def _pick(self, _evt=None):
        if callable(self._on_pick):
            self._on_pick(self.pid)

    def set_selected(self, on):
        self._selected = bool(on)
        try:
            self.configure(highlightbackground=ui.ACCENT if on else ui.BORDER,
                           highlightthickness=2 if on else 1)
        except Exception:
            pass

    def _open(self, _evt=None):
        if callable(self._on_open):
            self._on_open(self.pid)

    def update_state(self, name, ov, running, progress, judge, hist):
        self.lbl_name.configure(text=name)
        self.lbl_station.configure(text=ov.get("station") or "—")
        mstate = ov.get("mstate") or "未连接"
        color = (ui.OK if mstate == "在线"
                 else (ui.WARN if mstate == "通讯中断" else "#C3C8D2"))
        self.lbl_dot.configure(fg=color)
        self.lbl_val.configure(text=str(ov.get("torque") or "—"),
                               fg=ui.ACCENT if running else ui.TEXT)
        self.lbl_judge.configure(
            text=judge or "",
            fg=ui.DANGER if "NG" in (judge or "") else ui.OK)
        self.lbl_dev.configure(
            text="仪表 %s · %s    控制器 %s · %s    记录 %s" % (
                ov.get("meter") or "—", mstate,
                ov.get("ctrl") or "—", ov.get("cstate") or "未连接",
                ov.get("rec") or 0))
        if running:
            self.lbl_run.configure(text="▶ " + (progress or "自动化测试中"),
                                   fg=ui.ACCENT)
        else:
            self.lbl_run.configure(text=progress or "就绪", fg=ui.MUTED)
        self._draw_spark(hist)

    def _draw_spark(self, hist):
        c = self.spark
        try:
            w, h = c.winfo_width(), c.winfo_height()
        except Exception:
            return
        c.delete("all")
        if w <= 6 or h <= 6:
            return
        if len(hist) < 2:
            c.create_line(10, h // 2, w - 10, h // 2, fill="#DCE1EA")
            c.create_text(w // 2, h // 2, text="暂无扭矩数据", fill="#B9C0CC",
                          font=("Microsoft YaHei UI", 8))
            return
        lo, hi = min(hist), max(hist)
        if hi - lo < 1e-6:
            lo, hi = lo - 0.01, hi + 0.01
        pad = 5
        n = len(hist)
        pts = []
        for i, v in enumerate(hist):
            pts.append(pad + (w - 2 * pad) * (i / float(max(1, n - 1))))
            pts.append(h - pad - (h - 2 * pad) * ((v - lo) / (hi - lo)))
        c.create_line(*pts, fill=ui.ACCENT, width=1.6)
        c.create_text(w - 5, 3, text=f"{hi:.3f}", anchor="ne", fill="#9AA1AC",
                      font=("Microsoft YaHei UI", 7))
        c.create_text(w - 5, h - 3, text=f"{lo:.3f}", anchor="se", fill="#9AA1AC",
                      font=("Microsoft YaHei UI", 7))


class MonitorDetail(tk.Frame):
    """单画面: 只看一个工位的测试曲线与过程信息(阶段 / 已测颗数 / 进度)。
    这是「开始测试后自动跳转」的目标画面, 不再显示大量与测试无关的数据。"""

    def __init__(self, parent, pid, name, on_back=None, on_full=None,
                 on_open=None, app=None):
        super().__init__(parent, bg=ui.CARD, highlightbackground=ui.BORDER,
                         highlightthickness=1)
        self.pid = pid
        self._on_open = on_open
        self._on_back = on_back
        self.app = app
        head = tk.Frame(self, bg=ui.CARD)
        head.pack(fill="x", padx=10, pady=(6, 0))
        self.lbl_dot = tk.Label(head, text="●", bg=ui.CARD, fg="#C3C8D2",
                                font=("Microsoft YaHei UI", 9))
        self.lbl_dot.pack(side="left")
        self.lbl_name = tk.Label(head, text=name, bg=ui.CARD, fg=ui.TEXT,
                                 font=("Microsoft YaHei UI", 14, "bold"))
        self.lbl_name.pack(side="left", padx=(4, 0))
        self.lbl_station = tk.Label(head, text="", bg=ui.CARD, fg=ui.MUTED,
                                    font=ui.FONT_S)
        self.lbl_station.pack(side="left", padx=(12, 0))
        # 测试操作按钮: 开始测试后主窗口就在这一页, 暂停/停止/退出都在这里
        self.btn_exit = tk.Button(head, text="退出测试", relief="flat", bd=0,
                                  bg=ui.CARD, fg="#c62828", cursor="hand2",
                                  activebackground="#ffebee",
                                  font=("Microsoft YaHei UI", 9),
                                  command=self._act_exit)
        self.btn_exit.pack(side="right", padx=(10, 0))
        self.btn_stop = tk.Button(head, text="停止测试", relief="flat", bd=0,
                                  bg=ui.CARD, fg="#c62828", cursor="hand2",
                                  activebackground="#ffebee",
                                  font=("Microsoft YaHei UI", 9),
                                  command=self._act_stop)
        self.btn_stop.pack(side="right", padx=(10, 0))
        self.btn_pause = tk.Button(head, text="暂停测试", relief="flat", bd=0,
                                   bg=ui.CARD, fg="#0a66c2", cursor="hand2",
                                   activebackground=ui.ACCENT_SOFT,
                                   font=("Microsoft YaHei UI", 9),
                                   command=self._act_pause)
        self.btn_pause.pack(side="right", padx=(10, 0))
        tk.Button(head, text="进入工位", relief="flat", bd=0, bg=ui.CARD,
                  fg=ui.ACCENT, cursor="hand2", activebackground=ui.ACCENT_SOFT,
                  font=("Microsoft YaHei UI", 9),
                  command=lambda: (on_open and on_open(pid))).pack(
            side="right", padx=(10, 0))
        # 测试过程信息: 阶段 · 进度 · 已测颗数
        self.var_proc = tk.StringVar(value="等待开始测试…")
        tk.Label(self, textvariable=self.var_proc, bg=ui.CARD, fg=ui.WARN,
                 anchor="w", justify="left",
                 font=("Microsoft YaHei UI", 12, "bold")).pack(
            fill="x", padx=10, pady=(4, 0))
        # 统计信息: 目标/均值/最大/最小/OK/NG
        self.var_stats = tk.StringVar(value="")
        tk.Label(self, textvariable=self.var_stats, bg=ui.CARD, fg=ui.MUTED,
                 anchor="w", font=("Microsoft YaHei UI", 9)).pack(
            fill="x", padx=10)
        # 数据选择(勾选显示 扭矩/实测值/温度, 可任意单个或组合) + 曲线显示范围
        bar1 = tk.Frame(self, bg=ui.CARD)
        bar1.pack(fill="x", padx=10, pady=(4, 0))
        tk.Label(bar1, text="显示数据:", bg=ui.CARD, fg=ui.TEXT,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_show_ctrl = tk.BooleanVar(value=True)
        self.var_show_meter = tk.BooleanVar(value=True)
        self.var_show_temp = tk.BooleanVar(value=True)
        for _txt, _var in (("扭矩", self.var_show_ctrl),
                           ("实测值", self.var_show_meter),
                           ("温度", self.var_show_temp)):
            ttk.Checkbutton(bar1, text=_txt, variable=_var,
                            command=self._apply_series).pack(side="left",
                                                             padx=(8, 0))
        tk.Label(bar1, text="    一屏(颗):", bg=ui.CARD, fg=ui.TEXT,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_view_w = tk.StringVar(value="50")
        ttk.Entry(bar1, textvariable=self.var_view_w, width=5).pack(
            side="left", padx=(2, 6))
        tk.Label(bar1, text="起始:", bg=ui.CARD, fg=ui.TEXT,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_view_s = tk.StringVar(value="0")
        ttk.Entry(bar1, textvariable=self.var_view_s, width=5).pack(
            side="left", padx=(2, 6))
        tk.Label(bar1, text="结束:", bg=ui.CARD, fg=ui.TEXT,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_view_e = tk.StringVar(value="0")
        ttk.Entry(bar1, textvariable=self.var_view_e, width=5).pack(
            side="left", padx=(2, 6))
        ttk.Button(bar1, text="应用", width=5,
                   command=self._apply_view).pack(side="left", padx=(2, 4))
        ttk.Button(bar1, text="显示全部", width=8,
                   command=self._show_all).pack(side="left", padx=(0, 4))
        ttk.Button(bar1, text="默认跟随", width=8,
                   command=self._reset_view).pack(side="left")
        self.chart = auto_tabs.CompareChart(self, height=320)
        self.chart.pack(fill="both", expand=True, padx=6, pady=(2, 6))
        self._sig = None
        self._apply_series()

    # ---- 测试操作 ----
    def _at(self):
        try:
            wb = (self.app.workbenches or {}).get(self.pid)
        except Exception:
            wb = None
        return getattr(wb, "auto_tab", None)

    def _act_pause(self):
        at = self._at()
        if at is None:
            # 还没打开过自动化页: 打开它(首次会要求录 SN), 在那里的「开始测试」启动
            try:
                self.app.workbenches[self.pid].open_auto_test()
            except Exception:
                pass
            return
        try:
            running = str(at.btn_start["state"]) == "disabled"
        except Exception:
            running = False
        if running:
            at._pause_toggle()      # 暂停(等本次拧紧拧松结束) / 继续
        else:
            at._start()             # 没在跑: 按钮就是「重新测试」

    def _act_stop(self):
        at = self._at()
        if at is not None:
            try:
                at._stop()
            except Exception:
                pass

    def _act_exit(self):
        """退出测试: 停止当前测试并回到分屏监测"""
        self._act_stop()
        if callable(self._on_back):
            try:
                self._on_back()
            except Exception:
                pass

    # ---- 曲线显示范围 / 数据选择 ----
    def _apply_series(self):
        try:
            self.chart.set_visible_series(meter=self.var_show_meter.get(),
                                          ctrl=self.var_show_ctrl.get(),
                                          temp=self.var_show_temp.get())
        except Exception:
            pass

    def _apply_view(self):
        def _i(var, default):
            try:
                return int(float(var.get().strip()))
            except Exception:
                return default
        w = _i(self.var_view_w, 50)
        if w <= 0:
            w = 50
            self.var_view_w.set("50")
        self.chart.set_view(w, max(0, _i(self.var_view_s, 0)),
                            max(0, _i(self.var_view_e, 0)))

    def _show_all(self):
        n = 0
        try:
            n = len([s for s in self.chart.samples if s.get("valid", True)])
        except Exception:
            pass
        self.var_view_w.set(str(max(1, n)))
        self.var_view_s.set("0")
        self.var_view_e.set("0")
        self._apply_view()

    def _reset_view(self):
        self.var_view_w.set("50")
        self.var_view_s.set("0")
        self.var_view_e.set("0")
        self._apply_view()

    def update_state(self, wb, ov, running):
        self.lbl_name.configure(text=wb.wb_name)
        self.lbl_station.configure(text=ov.get("station") or "—")
        mstate = ov.get("mstate") or "未连接"
        color = (ui.OK if mstate == "在线"
                 else (ui.WARN if mstate == "通讯中断" else "#C3C8D2"))
        self.lbl_dot.configure(fg=color)
        at = getattr(wb, "auto_tab", None)
        samples, title, mode_txt, prog = [], "", "", ""
        if at is not None:
            try:
                samples = list(getattr(at, "samples", []) or [])
                title = getattr(at, "_chart_title", "") or ""
                mode_txt = getattr(at, "_mode_text", "") or ""
                prog = at.var_progress.get()
            except Exception:
                pass
        parts = [x for x in (mode_txt, prog) if x]
        if samples:
            parts.append(f"已测 {len(samples)} 颗")
        if running:
            self.var_proc.set("▶ " + " · ".join(parts or ["自动化测试中"]))
        else:
            self.var_proc.set(" · ".join(parts) or "就绪")
        sig = (len(samples), title)
        if sig != self._sig:
            self._sig = sig
            self.chart.set_samples(
                samples, title=title or f"{wb.wb_name} · 等待开始测试")
        # 统计信息
        try:
            vals = [s.get("meter_nm") if s.get("meter_nm") is not None
                    else s.get("use_nm") for s in samples]
            vals = [float(v) for v in vals if v is not None]
            if vals:
                ok = sum(1 for s in samples if s.get("judge") == "OK")
                ng = len(samples) - ok
                tgt = None
                for s in reversed(samples):
                    if s.get("target_nm"):
                        tgt = float(s.get("target_nm"))
                        break
                self.var_stats.set(
                    "目标 %s N·m · 均值 %.3f · 最大 %.3f · 最小 %.3f · OK %d / NG %d"
                    % ("-" if tgt is None else f"{tgt:g}", sum(vals) / len(vals),
                       max(vals), min(vals), ok, ng))
            else:
                self.var_stats.set("")
        except Exception:
            self.var_stats.set("")
        # 按钮: 运行中=暂停测试, 暂停或已停止=重新测试(与自动化窗口的「开始测试」区分)
        try:
            paused = bool(running) and at is not None and at.paused()
            self.btn_pause.configure(
                text="暂停测试" if (running and not paused) else "重新测试",
                state="normal")
            self.btn_stop.configure(state="normal")
        except Exception:
            pass


class MonitorWall(tk.Frame):
    """监测墙: 多工位像监控视频一样同屏显示, 支持 1 / 4 / 6 / 9 分屏与全屏。
    每个画面显示该工位的实时扭矩、设备状态、自动化进度和扭矩走势, 双击进入工位。"""

    LAYOUTS = ((1, "单画面", 1, 1), (4, "4 分屏", 2, 2),
               (6, "6 分屏", 3, 2), (9, "9 分屏", 3, 3))

    def __init__(self, parent, app):
        super().__init__(parent, bg=ui.BG)
        self.app = app
        self.mode = 4
        self.focus_pid = None
        self._hist = {}
        self._sig = None
        self._fullscreen = False
        self._job = None
        self._build()
        self.rebuild(force=True)
        self._tick()

    # ---- 界面 ----
    def _build(self):
        bar = tk.Frame(self, bg=ui.BG)
        bar.pack(fill="x", pady=(0, 8))
        tk.Label(bar, text="监测画面", bg=ui.BG, fg=ui.TEXT,
                 font=ui.FONT_SEC).pack(side="left")
        self.var_hint = tk.StringVar(value="")
        tk.Label(bar, textvariable=self.var_hint, bg=ui.BG, fg=ui.MUTED,
                 font=ui.FONT_S).pack(side="left", padx=10)
        self.btn_fs = ttk.Button(bar, text="全屏显示", style="Ghost.TButton",
                                 command=self.toggle_fullscreen)
        self.btn_fs.pack(side="right")
        self._btns = {}
        for n, text, _c, _r in reversed(self.LAYOUTS):
            b = ttk.Button(bar, text=text, style="Ghost.TButton", width=9,
                           command=lambda m=n: self.set_mode(m))
            b.pack(side="right", padx=(0, 6))
            self._btns[n] = b
        self.body = tk.Frame(self, bg=ui.BG)
        self.body.pack(fill="both", expand=True)
        self.tiles = {}
        self.detail = None
        # 单画面时用它选择看哪个工位(多工位也能一键切换)
        self.lbl_pick = ttk.Label(bar, text="查看工位:")
        self.var_pick = tk.StringVar(value="")
        self.cb_pick = ttk.Combobox(bar, textvariable=self.var_pick, width=14,
                                    state="readonly")
        self.cb_pick.bind("<<ComboboxSelected>>",
                          lambda e: self._pick_from_combo())
        self._paint_mode_buttons()

    def _paint_mode_buttons(self):
        for n, b in self._btns.items():
            try:
                b.configure(style=("Accent.TButton" if n == self.mode
                                   else "Ghost.TButton"))
            except Exception:
                pass

    # ---- 分屏 ----
    def set_mode(self, mode):
        self.mode = int(mode)
        if self.mode != 1:
            self.focus_pid = None
        self._paint_mode_buttons()
        self.rebuild(force=True)
        self._refresh()

    def rebuild(self, force=False):
        """按工位数量与当前分屏方式重建画面; 工位/布局没变时不做无用重建"""
        sts = list(self.app.workbenches.items())
        if not sts:
            self.mode, self.focus_pid = 1, None
        elif self._sig is None and len(sts) > 1:
            self.mode = 4          # 多工位首次进入默认 4 分屏
        sig = (tuple(pid for pid, _ in sts), self.mode, self.focus_pid)
        if sig == self._sig and not force:
            return
        self._sig = sig
        cols, rows = {n: (c, r) for n, _t, c, r in self.LAYOUTS}.get(
            self.mode, (2, 2))
        # 每次重建都换一个全新的画面容器: 彻底清掉上一套分屏的列/行权重,
        # 否则从 9 分屏切回单画面时画面只会占左上角一小块
        try:
            self.body.destroy()
        except Exception:
            pass
        self.body = tk.Frame(self, bg=ui.BG)
        self.body.pack(fill="both", expand=True)
        self.tiles = {}
        for c in range(cols):
            self.body.columnconfigure(c, weight=1, uniform="mon")
        for r in range(rows):
            self.body.rowconfigure(r, weight=1, uniform="mon")
        self.detail = None
        if self.mode == 1:
            # 单画面: 只看选中(或第一个)工位 —— 显示曲线 + 测试过程信息
            cur = None
            for pid, wb in sts:
                if pid == self.focus_pid:
                    cur = (pid, wb)
                    break
            if cur is None and sts:
                cur = sts[0]
            if cur:
                pid, wb = cur
                self.focus_pid = pid
                self.detail = MonitorDetail(
                    self.body, pid, wb.wb_name,
                    on_full=lambda p=pid: self.focus_full(p),
                    on_open=self._open_station,
                    app=self.app,
                    on_back=lambda: self.set_mode(4))
                self.detail.grid(row=0, column=0, sticky="nsew")
            else:
                empty = tk.Frame(self.body, bg="#F4F6FA",
                                 highlightbackground=ui.BORDER,
                                 highlightthickness=1)
                tk.Label(empty, text="还没有工位", bg="#F4F6FA", fg="#C3C8D2",
                         font=("Microsoft YaHei UI", 10)).pack(expand=True)
                empty.grid(row=0, column=0, sticky="nsew")
        else:
            shown = sts[:self.mode]
            for i in range(self.mode):
                r, c = divmod(i, cols)
                if i < len(shown):
                    pid, wb = shown[i]
                    tile = MonitorTile(
                        self.body, pid, wb.wb_name,
                        on_open=self._open_station,
                        on_full=lambda p=pid: self.focus_full(p),
                        on_pick=self._on_pick)
                    tile.set_selected(pid == self.focus_pid)
                    try:
                        tile.spark.configure(height=self._spark_height())
                    except Exception:
                        pass
                    self.tiles[pid] = tile
                else:
                    tile = tk.Frame(self.body, bg="#F4F6FA",
                                    highlightbackground=ui.BORDER,
                                    highlightthickness=1)
                    tk.Label(tile, text="空闲画面", bg="#F4F6FA", fg="#C3C8D2",
                             font=("Microsoft YaHei UI", 10)).pack(expand=True)
                tile.grid(row=r, column=c, sticky="nsew",
                          padx=(0 if c == 0 else 6, 0),
                          pady=(0 if r == 0 else 6, 0))
        self._sync_picker(sts)
        self.var_hint.set(f"共 {len(sts)} 个工位 · 当前 {self.mode} 画面"
                          + (" · 单击选中 / 双击进入工位"
                             if sts and self.mode != 1 else "")
                          + (" · 暂停/停止/退出请点画面上方按钮"
                             if sts and self.mode == 1 else ""))
        self._paint_mode_buttons()
        # 布局刚建好时画布还没有实际尺寸, 稍后再画一次走势, 避免出现空白区
        try:
            self.after(150, self._refresh)
        except Exception:
            pass

    def _open_station(self, pid):
        """双击画面: 进入该工位页面"""
        self.set_fullscreen(False)
        self.app._on_nav(pid)

    def focus_full(self, pid):
        """画面右上角「全屏」: 只看这一个工位, 并进入全屏显示"""
        self.focus_station(pid)
        self.set_fullscreen(True)

    def focus_station(self, pid):
        """单画面只看指定工位(开始测试后自动跳到这里)"""
        if not pid:
            return
        self.focus_pid = pid
        self.mode = 1
        self._paint_mode_buttons()
        self.rebuild(force=True)
        self._refresh()

    def _on_pick(self, pid):
        """单击分屏画面: 选中该工位(高亮), 再点顶栏「单画面」即可只看它"""
        self.focus_pid = pid
        self._paint_selection()
        self._sync_picker(list(self.app.workbenches.items()))

    def _paint_selection(self):
        for pid, tile in self.tiles.items():
            try:
                tile.set_selected(pid == self.focus_pid)
            except Exception:
                pass

    def _sync_picker(self, sts):
        """单画面时的工位下拉: 列出所有工位并显示当前查看的那个"""
        names = [wb.wb_name for _pid, wb in sts]
        try:
            self.cb_pick.configure(values=names)
        except Exception:
            return
        cur = None
        for pid, wb in sts:
            if pid == self.focus_pid:
                cur = wb.wb_name
        if cur is None and sts:
            cur = sts[0][1].wb_name
        try:
            self.var_pick.set(cur or "")
        except Exception:
            pass
        try:
            if self.mode == 1:
                self.lbl_pick.pack(side="right", padx=(0, 4))
                self.cb_pick.pack(side="right", padx=(0, 8))
            else:
                self.lbl_pick.pack_forget()
                self.cb_pick.pack_forget()
        except Exception:
            pass

    def _pick_from_combo(self):
        name = self.var_pick.get()
        for pid, wb in self.app.workbenches.items():
            if wb.wb_name == name:
                self.focus_station(pid)
                return

    # ---- 全屏 ----
    def toggle_fullscreen(self):
        self.set_fullscreen(not self._fullscreen)

    def set_fullscreen(self, on):
        self._fullscreen = bool(on)
        try:
            self.winfo_toplevel().attributes("-fullscreen", self._fullscreen)
        except Exception:
            self._fullscreen = False
        try:
            self.btn_fs.configure(
                text="退出全屏" if self._fullscreen else "全屏显示")
        except Exception:
            pass
        try:
            top = self.winfo_toplevel()
            if self._fullscreen:
                top.bind("<Escape>", lambda e: self.set_fullscreen(False))
            else:
                top.unbind("<Escape>")
        except Exception:
            pass

    # ---- 刷新 ----
    def on_show(self):
        self.rebuild()
        self._refresh()

    def on_hide(self):
        if self._fullscreen:
            self.set_fullscreen(False)

    def _tick(self):
        self._job = None
        try:
            if self.winfo_exists() and self.winfo_ismapped():
                self._refresh()
        except Exception:
            pass
        try:
            self._job = self.after(800, self._tick)
        except Exception:
            self._job = None

    def _spark_points(self):
        """分屏时每个画面保留多少个采样点: 4分屏20条, 6/9分屏10条"""
        if self.mode == 4:
            return 20
        if self.mode >= 6:
            return 10
        return 40

    def _spark_height(self):
        """分屏越密, 走势区越矮"""
        if self.mode == 4:
            return 44
        if self.mode == 6:
            return 32
        if self.mode >= 9:
            return 26
        return 52

    @staticmethod
    def _run_state(wb):
        """返回 (是否正在跑自动化测试, 进度文字)"""
        at = getattr(wb, "auto_tab", None)
        if at is None:
            return False, ""
        try:
            return (str(at.btn_start["state"]) == "disabled",
                    at.var_progress.get())
        except Exception:
            return False, ""

    def _refresh(self):
        today = datetime.now().strftime("%Y-%m-%d")
        # 单画面: 只刷新该工位的曲线 + 过程信息
        if self.detail is not None:
            wb = self.app.workbenches.get(self.detail.pid)
            if wb is not None:
                try:
                    ov = wb.overview()
                except Exception:
                    ov = {}
                running, _progress = self._run_state(wb)
                try:
                    self.detail.update_state(wb, ov, running)
                except Exception:
                    pass
            return
        for pid, tile in list(self.tiles.items()):
            wb = self.app.workbenches.get(pid)
            if wb is None:
                continue
            try:
                ov = wb.overview()
            except Exception:
                continue
            running, progress = self._run_state(wb)
            judge = ""
            recs = getattr(wb, "records", []) or []
            if recs:
                last = recs[-1]
                if str(last.get("time") or "")[:10] == today:
                    j = str(last.get("judge") or "")
                    if j:
                        judge = "最近 " + j
            hist = self._hist.setdefault(pid, [])
            try:
                v = float(str(ov.get("torque") or "").strip())
            except Exception:
                v = None
            if v is not None:
                hist.append(v)
                keep = self._spark_points()
                del hist[:-keep]
            tile.update_state(wb.wb_name, ov, running, progress, judge, hist)


class MainWindow(tk.Tk):
    """2.0 主控台: 左侧工作台列表 + 右侧当前工作台的完整界面。
    每个工作台 = 一台扭矩测试仪 + 一台电批控制器, 各自独立线程与界面,
    最多同时 4 台并行测试, 互不影响。"""

    MAX_WORKBENCH = 4

    def __init__(self):
        super().__init__()
        self.title(APP_TITLE + "  V2.0  ·  多工作台")
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(1680, sw - 60), min(1020, sh - 96)
        self.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2), max(0, (sh - h) // 2)))
        self.minsize(1180, 760)
        self.global_cfg = self._load_global_cfg()
        self.station_path = os.path.join(_app_dir(), "stations.json")
        self.station_data = station_store.load(self.station_path)
        self.workbenches = {}          # 工位 id -> Workbench
        self._wb_pages = {}            # 工位 id -> 页面容器(信息条 + 工作台)
        self._wb_bands = {}            # 工位 id -> (站台变量, 下拉, 摘要变量)
        self._current = None
        self._global_win = None
        self._build_shell()
        self._load_workbenches()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(700, self._tick)

    # ---- 全局配置 / 站台库 ----
    def _load_global_cfg(self):
        cfg = dict(DEFAULT_CONFIG)
        try:
            if os.path.exists(CONFIG_FILE):
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                for k in DEFAULT_CONFIG:
                    if k in loaded:
                        cfg[k] = loaded[k]
        except Exception:
            pass
        return cfg

    def make_cfg(self, position):
        """工位配置 = 全局默认配置 + 本工位的仪表串口/波特率。
        仪表串口只认工位配置(不继承全局), 避免多个工位抢同一个串口。"""
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(self.global_cfg)
        p = position or {}
        cfg["port"] = str(p.get("meter_port") or "")
        cfg["baudrate"] = int(p.get("meter_baud") or cfg.get("baudrate") or 19200)
        return cfg

    def save_cfg(self, cfg, position):
        """通用记录参数写回全局配置; 仪表串口/波特率写回本工位并保存"""
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        self.global_cfg = dict(cfg)
        if position is not None:
            position["meter_port"] = str(cfg.get("port") or "")
            try:
                position["meter_baud"] = int(cfg.get("baudrate") or 19200)
            except Exception:
                position["meter_baud"] = 19200
            self.persist_position(position)

    # ---- 工位 / 站台 ----
    def station_by_id(self, sid):
        for s in self.station_data.get("stations", []):
            if s.get("id") == sid:
                return dict(s)
        return {}

    def station_for(self, position):
        """工位当前使用的工作站台: active_station 优先, 否则取该工位第一个"""
        p = position or {}
        st = self.station_by_id(p.get("active_station"))
        if st:
            return st
        for s in self.station_data.get("stations", []):
            if s.get("position_id") == p.get("id"):
                return dict(s)
        return {}

    def station_names_of(self, position):
        p = position or {}
        return [s.get("name") or s.get("id")
                for s in self.station_data.get("stations", [])
                if s.get("position_id") == p.get("id")]

    def stations_matching(self, model_names=None):
        """方案库里与给定电批型号匹配的方案(所有工位共用同一份方案库)。
        model_names 为空(控制器未连接/未识别型号)时返回空列表。"""
        names = {str(n) for n in (model_names or []) if n}
        if not names:
            return []
        return [dict(s) for s in self.station_data.get("stations", [])
                if str(s.get("model") or "") in names]

    def station_names_for(self, position, model_names=None):
        """按电批型号过滤方案库里可用的方案名称(不限于本工位名下)"""
        return [s.get("name") or s.get("id")
                for s in self.stations_matching(model_names)]

    def _auto_match_station(self, pid):
        """控制器识别到电批型号后, 自动把方案库里同型号的方案设为该工位当前方案。
        只在该工位还没有方案(或原方案已被删除)时自动选, 不覆盖用户已经选好的方案,
        否则会出现"方案里设的目标"和"实际自动测试用的目标"不一致。"""
        wb = self.workbenches.get(pid)
        if wb is None:
            return
        models = wb.ctrl_model_names()
        if not models:
            return
        cur = wb.station or {}
        if cur.get("id") and self.station_by_id(cur.get("id")):
            # 方案本身已存在: 用最新参数刷新工位手里的副本(方案被改过也能立刻生效)
            self.refresh_station_consumers(cur.get("id"))
            self._sync_band(pid)
            return
        hits = self.stations_matching(models)
        if hits:
            wb.switch_station(hits[0].get("id"))
            self._append_log(
                f"{wb.wb_name} 已自动匹配方案: {hits[0].get('name')}")
        self._sync_band(pid)

    def stations_of(self, position):
        p = position or {}
        return [dict(s) for s in self.station_data.get("stations", [])
                if s.get("position_id") == p.get("id")]

    def refresh_station_consumers(self, sid):
        """方案库保存后: 让正在使用该方案的工位立刻加载最新参数。

        工位里保存的是方案的一个副本, 不同步会出现"方案已改, 但必须重新
        点一次方案才生效"的现象。"""
        st = self.station_by_id(sid)
        if not st:
            return
        for pid, wb in self.workbenches.items():
            if (wb.station or {}).get("id") != sid:
                continue
            if wb.station == dict(st):
                continue          # 方案没变化: 不做任何事(避免反复刷新)
            wb.station = dict(st)
            try:
                wb.controller_tab._load_timed_from_station()
            except Exception:
                pass
            if getattr(wb, "auto_tab", None) is not None:
                try:
                    # 只刷新界面数据, 不再向控制器发读取命令:
                    # 否则"读参数 -> 回报 -> 再刷新"会形成死循环, 把测试启动卡死
                    wb.auto_tab.refresh_stations(read_params=False)
                except Exception:
                    pass

    # ---- 通讯地址占用检查(防止两个工位抢同一个串口/控制器) ----
    def meter_port_owner(self, pid, port):
        """其它工位已完成配置并正在使用的扭矩仪串口, 没有冲突返回 None"""
        want = str(port or "").strip().upper()
        if not want:
            return None
        for wid, wb in self.workbenches.items():
            if wid == pid:
                continue
            try:
                cfg_port = str((wb.cfg or {}).get("port") or "").strip().upper()
                opened = getattr(wb.worker, "ser", None) is not None
                active = bool(opened or getattr(wb.worker, "connected", False))
            except Exception:
                continue
            if cfg_port == want and active:
                return wb.wb_name
        return None

    def other_meter_ports(self, pid):
        """其它工位正在占用的扭矩仪串口集合(给串口线程做兜底保护)"""
        ports = set()
        for wid, wb in self.workbenches.items():
            if wid == pid:
                continue
            try:
                cfg_port = str((wb.cfg or {}).get("port") or "").strip().upper()
                opened = getattr(wb.worker, "ser", None) is not None
                active = bool(opened or getattr(wb.worker, "connected", False))
            except Exception:
                continue
            if cfg_port and active:
                ports.add(cfg_port)
        return ports

    @staticmethod
    def _ctrl_addr_key(cfg):
        cfg = cfg or {}
        if str(cfg.get("protocol") or "").upper() == "RTU":
            com = str(cfg.get("com") or "").strip().upper()
            return f"RTU:{com}" if com else ""
        ip = str(cfg.get("ip") or "").strip()
        if not ip:
            return ""
        return f"TCP:{ip}:{int(cfg.get('port') or 502)}"

    def ctrl_addr_owner(self, pid, cfg):
        """其它工位已连接的同一控制器地址, 没有冲突返回 None"""
        key = self._ctrl_addr_key(cfg)
        if not key:
            return None
        for wid, wb in self.workbenches.items():
            if wid == pid:
                continue
            if not getattr(wb.engine, "connected", False):
                continue
            other = getattr(wb.engine, "_conn_cfg", None)
            if isinstance(other, dict) and self._ctrl_addr_key(other) == key:
                return wb.wb_name
        return None

    def position_by_id(self, pid):
        for p in self.station_data.get("positions") or []:
            if p.get("id") == pid:
                return p
        return None

    def activate_station(self, pid, sid):
        """把某工位的当前方案切到指定方案(方案库编辑保存后同步用)"""
        pos = self.position_by_id(pid)
        if not pos:
            return
        pos["active_station"] = sid
        self.persist_position(pos)
        wb = self.workbenches.get(pid)
        if wb is not None:
            wb.position = pos
            wb.switch_station(sid)
            self._sync_band(pid)
        self._rebuild_nav()

    def persist_position(self, position):
        """把一个工位写回 stations.json, 并广播给所有工位视图"""
        pid = position.get("id")
        pos = self.station_data.setdefault("positions", [])
        for i, p in enumerate(pos):
            if p.get("id") == pid:
                pos[i] = dict(position)
                break
        else:
            pos.append(dict(position))
        self._save_stations()

    def persist_station(self, station):
        """把一个站台写回 stations.json, 并广播给所有工作台"""
        sid = station.get("id")
        sts = self.station_data.setdefault("stations", [])
        for i, s in enumerate(sts):
            if s.get("id") == sid:
                sts[i] = dict(station)
                break
        else:
            sts.append(dict(station))
        self._save_stations()

    def _save_stations(self):
        try:
            station_store.save(self.station_path, self.station_data)
        except Exception as e:
            self._append_log(f"保存站台库失败: {e}")
        self._broadcast_stations()

    def _broadcast_stations(self):
        self.station_data = station_store.normalize(self.station_data)
        for wb in list(self.workbenches.values()):
            try:
                wb.on_stations_changed(self.station_data)
            except Exception:
                pass
        # 站台改名后同步左侧导航与总览表
        for wid, wb in self.workbenches.items():
            try:
                self.ov_tree.item(wid, text=wb.wb_name)
                self._sync_band(wid)
            except Exception:
                pass
        try:
            self._rebuild_nav()
        except Exception:
            pass

    def on_stations_changed(self, data):
        self.station_data = data
        self._broadcast_stations()

    # ---- 界面骨架 ----
    def _build_shell(self):
        ui.apply_theme(self)
        self._active_key = "overview"
        self.page_stations = None
        self.page_results = None
        self.page_monitor = None

        self.nav = ui.NavBar(self, self._on_nav)
        self.nav.pack(side="left", fill="y")

        self.right = tk.Frame(self, bg=ui.BG)
        self.right.pack(side="left", fill="both", expand=True)

        # ---- 顶栏: 返回 + 路径 + 状态 ----
        top = tk.Frame(self.right, bg=ui.BG)
        top.pack(fill="x", padx=20, pady=(12, 4))
        self.btn_back = ttk.Button(top, text="← 返回总览", style="Ghost.TButton",
                                   command=lambda: self._on_nav("overview"))
        self.btn_back.pack(side="left")
        self.var_crumb = tk.StringVar(value="总览")
        self.lbl_crumb = tk.Label(top, textvariable=self.var_crumb, bg=ui.BG,
                                  fg=ui.MUTED, font=ui.FONT_S)
        self.lbl_crumb.pack(side="left", padx=10)

        self.btn_auto = None
        ui.pill(top, "本地设备直连", fg=ui.ACCENT, bg=ui.ACCENT_SOFT).pack(
            side="right", padx=(8, 10))

        # ---- 页面容器 ----
        self.content = tk.Frame(self.right, bg=ui.BG)
        self.content.pack(fill="both", expand=True, padx=20, pady=(2, 12))

        self.page_overview = tk.Frame(self.content, bg=ui.BG)
        self.page_wb = tk.Frame(self.content, bg=ui.BG)
        self.page_settings = None
        self.page_wb.rowconfigure(0, weight=1)
        self.page_wb.columnconfigure(0, weight=1)
        self.var_tip = tk.StringVar(value="")
        self._build_overview(self.page_overview)

        # 全局日志(总览页底部, 可折叠)
        self.logf = tk.Frame(self.page_overview, bg=ui.BG)
        self.txt_log = tk.Text(self.logf, height=3, font=("Consolas", 9),
                               state="disabled", bg=ui.CARD, fg="#4B5563",
                               relief="flat", highlightbackground=ui.BORDER,
                               highlightthickness=1, padx=8, pady=6)
        self.txt_log.pack(fill="both", expand=True)
        self._log_visible = False

        self._rebuild_nav()
        self._show_page("overview")

    # ---- 总览页 ----
    def _build_overview(self, page):
        # 品牌横幅
        banner = ui.Card(page, padding=18)
        banner.pack(fill="x")
        # 右侧在线工位卡先 pack, 避免左侧文字把它挤窄导致数字显示不全
        holder = tk.Frame(banner.body, bg=ui.ACCENT_SOFT, width=210, height=136)
        holder.pack(side="right", padx=(18, 0))
        holder.pack_propagate(False)
        tk.Label(holder, text="在线状态", bg=ui.ACCENT_SOFT, fg=ui.ACCENT,
                 font=("Microsoft YaHei UI", 9)).pack(anchor="w", padx=16, pady=(14, 4))
        self.var_online_meter = tk.StringVar(value="仪表 0/0")
        self.lbl_online_meter = tk.Label(
            holder, textvariable=self.var_online_meter, bg=ui.ACCENT_SOFT,
            fg=ui.MUTED, font=("Microsoft YaHei UI", 12, "bold"))
        self.lbl_online_meter.pack(anchor="w", padx=16)
        self.var_online_ctrl = tk.StringVar(value="控制器 0/0")
        self.lbl_online_ctrl = tk.Label(
            holder, textvariable=self.var_online_ctrl, bg=ui.ACCENT_SOFT,
            fg=ui.MUTED, font=("Microsoft YaHei UI", 12, "bold"))
        self.lbl_online_ctrl.pack(anchor="w", padx=16, pady=(4, 0))

        left = tk.Frame(banner.body, bg=ui.CARD)
        left.pack(side="left", fill="both", expand=True)
        tk.Label(left, text="工业扭矩测试 · TORQUE INSPECTION", bg=ui.CARD,
                 fg=ui.MUTED, font=("Microsoft YaHei UI", 8)).pack(anchor="w")
        tk.Label(left, text="多工位扭矩测试", bg=ui.CARD, fg=ui.TEXT,
                 font=ui.FONT_TITLE).pack(anchor="w", pady=(2, 4))
        tk.Label(left, text="每个工位独立连接扭矩测试仪与电批控制器，可同时并行测试，"
                            "数据与曲线互不影响。",
                 bg=ui.CARD, fg=ui.MUTED, font=ui.FONT_S).pack(anchor="w")
        btns = tk.Frame(left, bg=ui.CARD)
        btns.pack(anchor="w", pady=(12, 0))
        ttk.Button(btns, text="连接全部", style="Ghost.TButton",
                   command=self._connect_all).pack(side="left")
        ttk.Button(btns, text="断开全部", style="Ghost.TButton",
                   command=self._disconnect_all).pack(side="left", padx=6)
        ttk.Button(btns, text="查询历史", style="Ghost.TButton",
                   command=self._history_dialog).pack(side="left")

        # 统计卡
        stats = tk.Frame(page, bg=ui.BG)
        stats.pack(fill="x", pady=(12, 0))
        self.card_meter = ui.StatCard(stats, "仪表在线")
        self.card_ctrl = ui.StatCard(stats, "控制器在线")
        self.card_ok = ui.StatCard(stats, "今日合格", color=ui.OK)
        self.card_ng = ui.StatCard(stats, "今日不合格", color=ui.DANGER)
        self.card_rec = ui.StatCard(stats, "今日记录")
        self.card_lock = ui.StatCard(stats, "控制器锁附", color=ui.ACCENT)
        for c in (self.card_meter, self.card_ctrl, self.card_ok,
                  self.card_ng, self.card_rec, self.card_lock):
            c.pack(side="left", fill="x", expand=True, padx=(0, 10))

        # 工作台状态表
        wrap = ui.Card(page, padding=12)
        wrap.pack(fill="both", expand=True, pady=(12, 0))
        head = ui.card_title(wrap.body, "工位状态", "点一行进入该工位")
        head.pack(fill="x", pady=(0, 8))
        ttk.Button(head, text="移除", style="Ghost.TButton", width=5,
                   command=self._remove_workbench).pack(side="right")
        cols = ("station", "meter", "ctrl", "mstate", "cstate", "torque", "rec")
        self.ov_tree = ttk.Treeview(wrap.body, columns=cols, show="tree headings",
                                    height=5, selectmode="browse")
        self.ov_tree.heading("#0", text="工位")
        self.ov_tree.column("#0", width=132, anchor="w")
        for key, text, width, anchor in (
                ("station", "当前测试方案", 130, "w"),
                ("meter", "仪表串口", 84, "center"),
                ("ctrl", "控制器", 175, "w"),
                ("mstate", "仪表状态", 82, "center"),
                ("cstate", "控制器状态", 100, "center"),
                ("torque", "实时扭矩", 86, "e"),
                ("rec", "记录", 48, "center")):
            self.ov_tree.heading(key, text=text)
            self.ov_tree.column(key, width=width, anchor=anchor)
        self.ov_tree.tag_configure("ok", foreground=ui.OK)
        self.ov_tree.tag_configure("ng", foreground=ui.DANGER)
        self.ov_tree.pack(fill="both", expand=True)
        self.ov_tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree = self.ov_tree       # 兼容旧引用

        # 最近记录
        rec_card = ui.Card(page, padding=12)
        rec_card.pack(fill="x", pady=(12, 0))
        head2 = ui.card_title(rec_card.body, "最近记录", "全部工位汇总")
        head2.pack(fill="x", pady=(0, 6))
        rcols = ("time", "wb", "value", "unit", "judge")
        self.rec_tree = ttk.Treeview(rec_card.body, columns=rcols,
                                     show="headings", height=4)
        for key, text, width, anchor in (
                ("time", "时间", 150, "w"), ("wb", "工位", 130, "w"),
                ("value", "数值", 90, "e"), ("unit", "单位", 70, "center"),
                ("judge", "判定", 90, "center")):
            self.rec_tree.heading(key, text=text)
            self.rec_tree.column(key, width=width, anchor=anchor)
        self.rec_tree.tag_configure("ok", foreground=ui.OK)
        self.rec_tree.tag_configure("ng", foreground=ui.DANGER)
        self.rec_tree.pack(fill="x")

        # 日志切换
        bar = tk.Frame(page, bg=ui.BG)
        bar.pack(fill="x", pady=(10, 0))
        ttk.Button(bar, text="显示运行日志 ▼", style="Ghost.TButton",
                   command=self._toggle_log).pack(side="left")
        tk.Label(bar, textvariable=self.var_tip, bg=ui.BG, fg=ui.MUTED,
                 font=ui.FONT_S).pack(side="left", padx=12)

    def _toggle_log(self):
        self._log_visible = not self._log_visible
        if self._log_visible:
            self.logf.pack(fill="x", pady=(8, 0))
        else:
            self.logf.pack_forget()

    def _append_log(self, text):
        try:
            ts = datetime.now().strftime("%H:%M:%S")
            self.txt_log.config(state="normal")
            self.txt_log.insert("end", f"[{ts}] {text}\n")
            self.txt_log.see("end")
            self.txt_log.config(state="disabled")
        except Exception:
            pass

    # ---- 页面/导航 ----
    def _rebuild_nav(self):
        groups = [("总控", [
            ("overview", "▦", "总览", None),
            ("monitor", "◫", "监测", None),
            ("stations", "▤", "方案与型号", None),
            ("results", "▥", "测试结果", None),
        ])]
        if self.workbenches:
            items = []
            for wid, wb in self.workbenches.items():
                online = wb.worker.meter_online()
                items.append((wid, "●", wb.wb_name, ui.OK if online else "#C3C8D2"))
            groups.append(("工位", items))
        self.nav.set_groups(groups)
        if self._active_key:
            self.nav.set_active(self._active_key)
        # 工位增删后同步监测墙的分屏画面
        if self.page_monitor is not None:
            try:
                self.page_monitor.rebuild()
            except Exception:
                pass

    def _on_nav(self, key):
        # 底部「设置」是固定项, 不在分组列表里, 需单独同步选中态
        self.nav.set_active(key)
        if "::" in str(key):
            pid, sid = str(key).split("::", 1)
            wb = self.workbenches.get(pid)
            if wb is None:
                return
            wb.switch_station(sid)
            self._active_key = pid
            self.nav.set_active(pid)
            self._current = pid
            self._show_page(pid)
            return
        self._active_key = key
        self.nav.set_active(key)
        self._current = key if key in self.workbenches else None
        if key in self.workbenches:
            self.workbenches[key].tkraise()
        self._show_page(key)

    def _show_page(self, key):
        for p in (self.page_overview, self.page_wb,
                  self.page_stations, self.page_results, self.page_settings,
                  self.page_monitor):
            if p is not None:
                p.pack_forget()
        for pg in self._wb_pages.values():
            try:
                pg.pack_forget()
            except Exception:
                pass
        if key != "monitor" and self.page_monitor is not None:
            # 离开监测页时退出全屏, 避免其它页面被放大到全屏
            try:
                self.page_monitor.on_hide()
            except Exception:
                pass
        if key == "stations":
            self._ensure_stations_page()
            self.page_stations.pack(fill="both", expand=True)
            self.var_crumb.set("方案与型号")
        elif key == "monitor":
            self._ensure_monitor_page()
            self.page_monitor.pack(fill="both", expand=True)
            self.page_monitor.on_show()
            self.var_crumb.set("监测")
        elif key == "results":
            self._ensure_results_page()
            self.page_results.pack(fill="both", expand=True)
            self.var_crumb.set("测试结果")
        elif key == "settings":
            self._ensure_settings_page()
            self.page_settings.pack(fill="both", expand=True)
            self._refresh_settings()
            self.var_crumb.set("设置 · 工位管理")
        elif key in self.workbenches:
            pg = self._wb_pages.get(key)
            if pg is not None:
                pg.pack(fill="both", expand=True)
            self.var_crumb.set("工位 › " + self.workbenches[key].wb_name)
        else:
            self.page_overview.pack(fill="both", expand=True)
            self.var_crumb.set("总览")
        # 非总览页显示「← 返回总览」
        try:
            if key == "overview":
                self.btn_back.pack_forget()
            else:
                self.btn_back.pack(side="left", before=self.lbl_crumb)
        except Exception:
            pass

    def _ensure_stations_page(self):
        if self.page_stations is not None:
            return
        pg = tk.Frame(self.content, bg=ui.BG)
        nb = ttk.Notebook(pg)
        nb.pack(fill="both", expand=True)
        # StationTab 会向传入的 Notebook 添加「工作台管理 / 电批型号库」两页
        self._station_tab = auto_tabs.StationTab(pg, self, notebook=nb)
        self.page_stations = pg

    def _ensure_results_page(self):
        if self.page_results is not None:
            return
        pg = tk.Frame(self.content, bg=ui.BG)
        self._results_tab = auto_tabs.ResultsTab(pg, self)
        self._results_tab.pack(fill="both", expand=True)
        self.page_results = pg

    def _ensure_monitor_page(self):
        """监测页: 多工位监控墙(1/4/6/9 分屏 + 全屏)"""
        if self.page_monitor is not None:
            return
        self.page_monitor = MonitorWall(self.content, self)

    def show_monitor_station(self, pid):
        """切到「监测」页并单画面显示指定工位(开始自动化测试后自动调用)"""
        try:
            self._ensure_monitor_page()
            self.page_monitor.focus_station(pid)
        except Exception:
            pass
        self._on_nav("monitor")

    def _goto_current(self):
        key = self._current or next(iter(self.workbenches), None)
        if key:
            self._on_nav(key)
        else:
            messagebox.showinfo("提示", "还没有工位，请先点「＋ 新建工位」", parent=self)

    # ---- 工位管理 ----
    def _load_workbenches(self):
        poss = [p for p in (self.station_data.get("positions") or [])
                if p.get("workspace")]
        for p in poss[:self.MAX_WORKBENCH]:
            self._create_workbench(p, select=False)
        # 启动停留在总览(看板), 由用户点工位进入详情
        self._active_key = "overview"
        self.nav.set_active("overview")
        self._show_page("overview")

    def _create_workbench(self, position, select=True):
        pid = position.get("id")
        if not pid:
            pid = "P%d" % (len(self.workbenches) + 1)
            position["id"] = pid
        if pid in self.workbenches:
            return self.workbenches[pid]
        if len(self.workbenches) >= self.MAX_WORKBENCH:
            messagebox.showwarning(
                "工位已满",
                "最多同时 %d 个工位。请先移除不用的工位。" % self.MAX_WORKBENCH,
                parent=self)
            return None

        page = tk.Frame(self.content, bg=ui.BG)
        # 工位信息条: 第一行 工位名/编辑/开始停止, 第二行 测试方案切换/新建/管理 + 参数摘要
        band = tk.Frame(page, bg=ui.CARD, highlightbackground=ui.BORDER,
                        highlightthickness=1)
        band.pack(fill="x", pady=(0, 8))
        inner = tk.Frame(band, bg=ui.CARD)
        inner.pack(fill="x", padx=14, pady=9)

        row1 = tk.Frame(inner, bg=ui.CARD)
        row1.pack(fill="x")
        tk.Label(row1, text=position.get("name") or "工位", bg=ui.CARD,
                 fg=ui.TEXT, font=ui.FONT_SEC).pack(side="left")
        # 不再提供「编辑工位」: 方案由识别到的电批型号在方案库里自动匹配
        # 右上角只保留「自动化测试」入口(开始/停止在各工位的电批控制器页操作)
        ttk.Button(row1, text="自动化测试", style="Accent.TButton", width=11,
                   command=lambda p=pid: self._open_auto_of(p)
                   ).pack(side="right", padx=6)
        var_sum = tk.StringVar(value="")
        tk.Label(row1, textvariable=var_sum, bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).pack(side="right", padx=(10, 10))

        row2 = tk.Frame(inner, bg=ui.CARD)
        row2.pack(fill="x", pady=(7, 0))
        tk.Label(row2, text="当前测试方案:", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).pack(side="left")
        var_pick = tk.StringVar()
        cb_pick = ttk.Combobox(row2, textvariable=var_pick, state="readonly",
                               width=22, values=self.station_names_of(position))
        cb_pick.pack(side="left", padx=(4, 0))
        # 没有可用方案时点击下拉直接提示去方案管理添加(不提供就地新建)
        cb_pick.bind("<Button-1>", lambda e, p=pid: self._pick_click(p), add="+")
        ttk.Button(row2, text="管理方案", style="Ghost.TButton",
                   command=self._open_station_manager).pack(side="left", padx=8)

        wb = Workbench(page, self, position)
        wb.pack(fill="both", expand=True, padx=0, pady=0)
        cb_pick.bind("<<ComboboxSelected>>",
                     lambda e, w=wb, v=var_pick: self._switch_by_name(w, v.get()))

        self.workbenches[pid] = wb
        self._wb_pages[pid] = page
        self._wb_bands[pid] = (var_pick, cb_pick, var_sum)
        self._sync_band(pid)
        self.ov_tree.insert("", "end", iid=pid, text=wb.wb_name,
                            values=((wb.station or {}).get("name") or "—",
                                    position.get("meter_port") or "—", "",
                                    "未连接", "未连接", "—", "0"))
        self._rebuild_nav()
        self._append_log(f"已创建工位: {wb.wb_name}")
        if select:
            # 用户主动创建的工位: 记入配置(下次启动自动恢复)
            try:
                position["workspace"] = True
                if not position.get("id"):
                    position["id"] = pid
                self.persist_position(position)
            except Exception:
                pass
            self._on_nav(pid)
        return wb

    def _open_auto_of(self, pid):
        """工位信息条上的「自动化测试」: 打开本工位当前方案的测试窗口。
        必须先识别到电批型号且方案库里有该型号的方案; 没有则提示去设置。"""
        wb = self.workbenches.get(pid)
        if wb is None:
            return
        models = wb.ctrl_model_names()
        if not models:
            messagebox.showinfo(
                "提示",
                "还没有识别到电批型号。\n请先在本工位「电批控制器」页连接控制器。",
                parent=self)
            return
        names = self.station_names_for(wb.position, models)
        if not names:
            if messagebox.askyesno(
                    "没有匹配的测试方案",
                    f"方案库里还没有「{models[0]}」的测试方案。\n\n"
                    "是否现在去「方案与型号」添加？", parent=self):
                self._on_nav("stations")
            return
        # 当前方案若不是识别到的型号: 只有唯一匹配方案时自动带入;
        # 多个方案时由用户在下拉里选, 绝不静默换方案(否则目标/上下限会对不上)
        st = wb.station or {}
        if st and st.get("model") in models:
            wb.open_auto_test(st)
            return
        hits = self.stations_matching(models)
        if len(hits) == 1:
            wb.switch_station(hits[0].get("id"))
            wb.open_auto_test(wb.station)
            return
        messagebox.showwarning(
            "请先选择测试方案",
            f"当前方案不是给这台电批用的（控制器读到的型号: {'/'.join(models)}）。\n\n"
            "请在上方「当前测试方案」下拉里选择匹配的方案后再进入自动化测试。",
            parent=self)

    def _pick_click(self, pid):
        """点击方案下拉: 没有可用方案时提示去方案管理添加, 有方案则正常展开选择"""
        wb = self.workbenches.get(pid)
        if wb is None:
            return None
        models = wb.ctrl_model_names()
        names = self.station_names_for(wb.position, models)
        if not models:
            messagebox.showinfo(
                "还没有读取到电批型号",
                "请先在本工位「电批控制器」页连接控制器，\n"
                "软件读取到电批型号后会自动列出匹配的测试方案。", parent=self)
            return "break"
        if not names:
            messagebox.showinfo(
                "没有可用的测试方案",
                f"方案库里还没有「{models[0]}」的测试方案。\n\n"
                "请点右侧「管理方案」到「方案与型号」页添加，"
                "添加后回到本页即可选择。", parent=self)
            return "break"
        return None

    def _switch_by_name(self, wb, name):
        for st in self.stations_matching(wb.ctrl_model_names()):
            if (st.get("name") or st.get("id")) == name:
                wb.switch_station(st.get("id"))
                self._sync_band(wb.position.get("id"))
                self._rebuild_nav()
                self.nav.set_active(wb.position.get("id"))
                break

    def _new_station_of(self, pid):
        """新建方案: 统一到「方案与型号」页创建, 与方案管理共用同一份数据库"""
        wb = self.workbenches.get(pid)
        if wb is None:
            return
        models = wb.ctrl_model_names()
        if not models:
            messagebox.showinfo(
                "提示",
                "请先在本工位「电批控制器」页连接控制器并读取电批型号，\n"
                "新建方案会自动带入该型号。", parent=self)
            return
        self._ensure_stations_page()
        self._on_nav("stations")
        try:
            self._station_tab.new_station_for(models[0], pid)
        except Exception as e:
            messagebox.showerror("打不开方案编辑", str(e), parent=self)
        return

    def _start_timed(self, pid):
        """本工位快速自动测试(参数取当前测试方案)"""
        wb = self.workbenches.get(pid)
        if wb is None:
            return
        if not wb.engine.connected:
            messagebox.showwarning(
                "控制器未连接",
                "请先在本工位「电批控制器」页连接控制器，再开始测试。", parent=self)
            return
        st = wb.station or {}
        if not st:
            messagebox.showwarning(
                "未选择测试方案",
                "请先在下拉框中选择一个测试方案（没有就点「＋ 新建方案」）。",
                parent=self)
            return
        by_time = str(st.get("timed_mode") or "count") == "time"
        wb.engine.send("timed_start", {
            "program": int(st.get("program") or 0),
            "forward_s": float(st.get("timed_fwd_s") or 3.0),
            "reverse_s": float(st.get("timed_rev_s") or 2.0),
            "cycles": int(st.get("timed_cycles") or 10),
            "duration_s": (float(st.get("timed_duration_min") or 5.0) * 60.0
                           if by_time else 0.0),
        })
        self.var_tip.set(f"{wb.wb_name} 已开始测试")

    def _stop_timed(self, pid):
        wb = self.workbenches.get(pid)
        if wb is None:
            return
        try:
            wb.engine.send("timed_stop")
            wb.engine.send("stop_run")
        except Exception:
            pass
        self.var_tip.set(f"{wb.wb_name} 已停止测试")

    def _sync_band(self, pid):
        """刷新工位信息条: 方案下拉只列方案库里与当前电批型号匹配的方案"""
        info = self._wb_bands.get(pid)
        wb = self.workbenches.get(pid)
        if not info or wb is None:
            return
        var_pick, cb_pick, var_sum = info
        try:
            models = wb.ctrl_model_names()
            names = self.station_names_for(wb.position, models)
            all_names = self._all_station_names()
            loose = False
            if models and not names and all_names:
                # 兼容旧数据: 方案还没绑定型号时先全部列出, 提示去补型号
                names, loose = all_names, True
            cur = (wb.station or {}).get("name") or ""
            if models:
                vals = names or ["(方案库无该型号方案)"]
                if tuple(cb_pick.cget("values")) != tuple(vals):
                    cb_pick.configure(values=vals, state="readonly")
                if cur in names:
                    if var_pick.get() != cur:
                        var_pick.set(cur)
                elif var_pick.get() not in vals:
                    var_pick.set(vals[0])
                st = wb.station or {}
                model = (models[0] if len(models) == 1 else "/".join(models))
                # 摘要显示"实际会执行的首个老化目标", 避免与方案里的目标字段不一致
                pairs = station_store.parse_target_pairs(
                    st.get("aging_targets"))
                target = (f"{pairs[0][0]:g}" if pairs
                          else (st.get("target_torque") or "—"))
                if names and loose:
                    var_sum.set(f"{model} · 方案未绑定型号(先列出全部)，"
                                f"请到「方案与型号」补型号")
                elif names:
                    var_sum.set(f"{model} · 目标 {target} · 可用方案 {len(names)} 个")
                else:
                    var_sum.set(f"{model} · 方案库无匹配方案, 请点「管理方案」添加")
            else:
                if tuple(cb_pick.cget("values")) != ("(请先连接控制器)",):
                    cb_pick.configure(values=["(请先连接控制器)"], state="disabled")
                var_pick.set("")
                var_sum.set("先连接控制器读取电批型号，再选择匹配的测试方案")
        except Exception:
            pass

    def _select(self, wid):
        if wid in self.workbenches:
            self._on_nav(wid)

    def _on_select(self, _evt=None):
        sel = self.ov_tree.selection()
        if sel and sel[0] in self.workbenches:
            self._on_nav(sel[0])

    def _add_workbench(self):
        """新建工位: 建一个空工位并进入; 扭矩仪串口在「设置」页配置,
        测试方案在控制器识别到电批型号后自动从方案库匹配, 无需手工添加"""
        if len(self.workbenches) >= self.MAX_WORKBENCH:
            messagebox.showinfo(
                "已达上限", f"最多同时启用 {self.MAX_WORKBENCH} 个工位。", parent=self)
            return
        used = {p.get("name") for p in self.station_data.get("positions") or []}
        n = 1
        while f"工位{n}" in used:
            n += 1
        pid = f"P{int(time.time() * 1000) % 1000000}_{n}"
        pos = station_store.normalize_position({
            "id": pid, "name": f"工位{n}", "meter_port": "", "meter_baud": 19200,
            "protocol": "TCP", "port": 502, "slave": 1,
            "station_ids": [], "active_station": "", "workspace": True,
        })
        self._upsert_position(pos)
        wb = self._create_workbench(pos, select=True)
        if wb is not None:
            self._append_log(f"已新建工位: {pos.get('name')}")
            if self.page_settings is not None:
                self._refresh_settings()

    def _remove_workbench(self):
        pid = self._current
        if pid not in self.workbenches:
            messagebox.showinfo("提示", "请先在左侧选择一个工位", parent=self)
            return
        self._remove_workbench_by_id(pid)

    def _remove_workbench_by_id(self, pid, ask=True):
        """一次删除工位: 断开连接 + 从工位列表删除(方案保留在方案库)"""
        wb = self.workbenches.get(pid)
        if wb is None:
            return
        if ask and not messagebox.askyesno(
                "删除工位",
                f"确定删除工位「{wb.wb_name}」吗？\n\n会停止它的仪表与控制器连接，"
                "并把这个工位从列表里删除（该工位的测试方案仍保留在方案库）。",
                parent=self):
            return
        pos = dict(wb.position)
        try:
            wb.shutdown()
        except Exception:
            pass
        self.workbenches.pop(pid, None)
        pg = self._wb_pages.pop(pid, None)
        if pg is not None:
            try:
                pg.destroy()
            except Exception:
                pass
        self._wb_bands.pop(pid, None)
        try:
            self.ov_tree.delete(pid)
        except Exception:
            pass
        # 一次性从工位列表删除(不再是"先停用、再删一次")
        self.station_data["positions"] = [
            p for p in self.station_data.get("positions") or []
            if p.get("id") != pid]
        self._save_stations()
        self._current = None
        was_settings = self._active_key == "settings"
        self._rebuild_nav()
        if was_settings:
            # 在设置页删除: 留在设置页, 方便连续删除多个工位
            self._active_key = "settings"
            self.nav.set_active("settings")
            self._show_page("settings")
            self._refresh_settings()
        elif self.workbenches:
            self._on_nav(next(iter(self.workbenches)))
        else:
            self._active_key = "overview"
            self.nav.set_active("overview")
            self._show_page("overview")
        self._append_log(f"已删除工位: {pos.get('name')}")
        if self.page_settings is not None:
            self._refresh_settings()

    # ---- 设置页: 工位管理(新增/编辑/排序/启用/移除) ----
    def _ensure_settings_page(self):
        if self.page_settings is not None:
            return
        pg = tk.Frame(self.content, bg=ui.BG)
        ui.card_title(pg, "设置 · 工位管理",
                      "在此新增、调整顺序或删除工位；通讯地址在上方卡片配置，"
                      "删除工位后方案仍保留在方案库")
        # 顶部并排两张配置卡: 设备通讯地址 / 网口 IP (放顶部, 下拉框向下展开不会被窗口底部挡住)
        row_cfg = tk.Frame(pg, bg=ui.BG)
        row_cfg.pack(fill="x", pady=(10, 0))
        self._build_comm_card(row_cfg)
        self._build_net_card(row_cfg)
        card = ui.Card(pg, padding=14)
        card.pack(fill="both", expand=True, pady=(10, 0))
        bar = tk.Frame(card.body, bg=ui.CARD)
        bar.pack(fill="x", pady=(0, 8))
        ttk.Button(bar, text="＋ 新建工位", style="Accent.TButton",
                   command=self._add_workbench).pack(side="left")
        ttk.Button(bar, text="上移", style="Ghost.TButton", width=7,
                   command=lambda: self._settings_move(-1)).pack(side="left")
        ttk.Button(bar, text="下移", style="Ghost.TButton", width=7,
                   command=lambda: self._settings_move(1)).pack(side="left", padx=6)
        ttk.Button(bar, text="启用", style="Ghost.TButton", width=7,
                   command=self._settings_enable).pack(side="left")
        ttk.Button(bar, text="移除工位", style="Danger.TButton",
                   command=self._settings_remove).pack(side="left", padx=6)
        ttk.Button(bar, text="删除选中", style="Danger.TButton",
                   command=self._settings_remove_selected).pack(side="left")

        cols = ("meter", "ctrl", "station", "state")
        self.settings_tree = ttk.Treeview(card.body, columns=cols, show="tree headings",
                                          height=12, selectmode="extended")
        self.settings_tree.heading("#0", text="工位")
        self.settings_tree.column("#0", width=180, anchor="w")
        for c, txt, w in (("meter", "扭矩仪串口", 120), ("ctrl", "控制器", 180),
                          ("station", "当前方案", 160), ("state", "状态", 90)):
            self.settings_tree.heading(c, text=txt)
            self.settings_tree.column(c, width=w, anchor="w")
        self.settings_tree.pack(fill="both", expand=True)
        self.page_settings = pg
        # 网口枚举放后台, 避免打开设置页时卡住主界面
        self._net_refresh_async()

    # ---- 设置页: 设备通讯地址(按工位) / 网口 IP ----
    def _build_comm_card(self, parent):
        card = ui.Card(parent, padding=12)
        card.pack(side="left", fill="both", expand=True, padx=(0, 6))
        body = card.body
        tk.Label(body, text="设备通讯地址（按工位）", bg=ui.CARD, fg=ui.TEXT,
                 font=ui.FONT_SEC).pack(anchor="w")
        tk.Label(body, text="仪表串口/波特率、控制器 IP 或 COM 统一在这里配置；"
                            "保存后到工位页重新连接生效。",
                 bg=ui.CARD, fg=ui.MUTED, font=ui.FONT_S, wraplength=440,
                 justify="left").pack(anchor="w", pady=(2, 8))
        g = tk.Frame(body, bg=ui.CARD)
        g.pack(fill="x")
        tk.Label(g, text="工位", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=0, column=0, sticky="w", pady=2)
        self.cmb_comm_pid = ttk.Combobox(g, state="readonly", width=16, values=[])
        self.cmb_comm_pid.grid(row=0, column=1, columnspan=3, sticky="w", pady=2)
        self.cmb_comm_pid.bind("<<ComboboxSelected>>",
                               lambda e: self._load_comm_fields())

        tk.Label(g, text="仪表串口", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=1, column=0, sticky="w", pady=2)
        self.cmb_comm_port = ttk.Combobox(g, width=10, values=self._port_values())
        self.cmb_comm_port.grid(row=1, column=1, sticky="w", pady=2)
        ttk.Button(g, text="刷新", style="Ghost.TButton", width=5,
                   command=lambda: self.cmb_comm_port.configure(
                       values=self._port_values())).grid(row=1, column=2, padx=4)
        tk.Label(g, text="波特率", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=1, column=3, sticky="e", padx=(8, 2))
        self.cmb_comm_baud = ttk.Combobox(
            g, width=8, values=["9600", "19200", "38400", "57600", "115200"])
        self.cmb_comm_baud.grid(row=1, column=4, sticky="w")

        tk.Label(g, text="控制器", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=2, column=0, sticky="w", pady=2)
        self.cmb_comm_proto = ttk.Combobox(g, width=8, state="readonly",
                                           values=["TCP", "RTU"])
        self.cmb_comm_proto.grid(row=2, column=1, sticky="w", pady=2)
        tk.Label(g, text="IP", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=2, column=2, sticky="e", padx=(4, 2))
        self.ent_comm_ip = ttk.Entry(g, width=15)
        self.ent_comm_ip.grid(row=2, column=3, sticky="w")
        tk.Label(g, text="端口", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=2, column=4, sticky="e", padx=(8, 2))
        self.ent_comm_porttcp = ttk.Entry(g, width=7)
        self.ent_comm_porttcp.grid(row=2, column=5, sticky="w")

        tk.Label(g, text="站号", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=3, column=0, sticky="w", pady=2)
        self.ent_comm_slave = ttk.Entry(g, width=5)
        self.ent_comm_slave.grid(row=3, column=1, sticky="w", pady=2)
        tk.Label(g, text="COM", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=3, column=2, sticky="e", padx=(4, 2))
        self.cmb_comm_com = ttk.Combobox(g, width=10, values=self._port_values())
        self.cmb_comm_com.grid(row=3, column=3, sticky="w")
        tk.Label(g, text="波特率", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=3, column=4, sticky="e", padx=(8, 2))
        self.cmb_comm_rtubaud = ttk.Combobox(
            g, width=7, values=["9600", "19200", "38400", "57600", "115200"])
        self.cmb_comm_rtubaud.grid(row=3, column=5, sticky="w")

        bar = tk.Frame(body, bg=ui.CARD)
        bar.pack(fill="x", pady=(8, 0))
        ttk.Button(bar, text="保存通讯配置", style="Accent.TButton",
                   command=self._save_comm_fields).pack(side="left")
        self.lbl_comm_tip = tk.Label(bar, text="", bg=ui.CARD, fg=ui.OK,
                                     font=ui.FONT_S)
        self.lbl_comm_tip.pack(side="left", padx=8)

    def _refresh_comm_choices(self):
        cmb = getattr(self, "cmb_comm_pid", None)
        if cmb is None:
            return
        names = [p.get("name") or p.get("id")
                 for p in self.station_data.get("positions") or []]
        cmb.configure(values=names)
        if names and not cmb.get():
            cmb.set(names[0])
            self._load_comm_fields()

    def _comm_position(self):
        cmb = getattr(self, "cmb_comm_pid", None)
        if cmb is None or not cmb.get():
            return None
        name = cmb.get()
        for p in self.station_data.get("positions") or []:
            if (p.get("name") or p.get("id")) == name:
                return p
        return None

    def _load_comm_fields(self):
        p = self._comm_position()
        if p is None:
            return
        self.cmb_comm_port.configure(values=self._port_values())
        self.cmb_comm_com.configure(values=self._port_values())
        self.cmb_comm_port.set(p.get("meter_port") or "")
        self.cmb_comm_baud.set(str(p.get("meter_baud") or 19200))
        self.cmb_comm_proto.set(str(p.get("protocol") or "TCP").upper())
        self.ent_comm_ip.delete(0, "end")
        self.ent_comm_ip.insert(0, p.get("ip") or "")
        self.ent_comm_porttcp.delete(0, "end")
        self.ent_comm_porttcp.insert(0, str(p.get("port") or 502))
        self.ent_comm_slave.delete(0, "end")
        self.ent_comm_slave.insert(0, str(p.get("slave") or 1))
        self.cmb_comm_com.set(p.get("com") or "")
        self.cmb_comm_rtubaud.set(str(p.get("baud") or 9600))
        self.lbl_comm_tip.configure(text="")

    def _save_comm_fields(self):
        p = self._comm_position()
        if p is None:
            messagebox.showinfo("提示", "请先选择一个工位", parent=self)
            return
        p["meter_port"] = self.cmb_comm_port.get().strip()
        p["meter_baud"] = self._to_int(self.cmb_comm_baud.get(), 19200)
        p["protocol"] = self.cmb_comm_proto.get().strip().upper() or "TCP"
        p["ip"] = self.ent_comm_ip.get().strip()
        p["port"] = self._to_int(self.ent_comm_porttcp.get(), 502)
        p["slave"] = self._to_int(self.ent_comm_slave.get(), 1)
        p["com"] = self.cmb_comm_com.get().strip()
        p["baud"] = self._to_int(self.cmb_comm_rtubaud.get(), 9600)
        self.persist_position(p)
        # 同步已打开的工位实例, 让连接设置显示新地址
        wb = self.workbenches.get(p.get("id"))
        if wb is not None:
            try:
                wb.var_port.set(p.get("meter_port") or "")
                wb.var_baud.set(str(p.get("meter_baud") or 19200))
            except Exception:
                pass
            try:
                wb.controller_tab._load_conn_from_station()
            except Exception:
                pass
        self._refresh_settings()
        self.lbl_comm_tip.configure(
            text="已保存；到工位页重新连接（或重启程序）后生效")
        self._append_log(f"已更新工位「{p.get('name')}」的通讯地址")

    @staticmethod
    def _to_int(text, default):
        try:
            return int(str(text).strip())
        except Exception:
            return default

    # ---- 网口 IP(与控制器同网段) ----
    def _build_net_card(self, parent):
        card = ui.Card(parent, padding=12)
        card.pack(side="left", fill="both", expand=True)
        body = card.body
        tk.Label(body, text="网口 IP（与控制器同网段）", bg=ui.CARD, fg=ui.TEXT,
                 font=ui.FONT_SEC).pack(anchor="w")
        tk.Label(body, text="控制器默认 192.168.1.123。接入新网口时，把电脑该网口的 "
                            "IPv4 改成同网段（如 192.168.1.100），不用再去 Windows "
                            "网络设置里改。修改需要以管理员身份运行本程序。",
                 bg=ui.CARD, fg=ui.MUTED, font=ui.FONT_S, wraplength=440,
                 justify="left").pack(anchor="w", pady=(2, 8))
        g = tk.Frame(body, bg=ui.CARD)
        g.pack(fill="x")
        tk.Label(g, text="网口", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=0, column=0, sticky="w", pady=2)
        self.cmb_nic = ttk.Combobox(g, width=22, values=[])
        self.cmb_nic.grid(row=0, column=1, sticky="w", pady=2)
        ttk.Button(g, text="刷新网口", style="Ghost.TButton",
                   command=self._net_refresh_async).grid(row=0, column=2, padx=4)
        tk.Label(g, text="IP 地址", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=1, column=0, sticky="w", pady=2)
        self.var_nic_ip = tk.StringVar(value="192.168.1.100")
        ttk.Combobox(g, textvariable=self.var_nic_ip, width=16,
                     values=["192.168.1.100", "192.168.1.101", "192.168.1.102",
                             "192.168.1.103", "192.168.1.110",
                             "192.168.0.100"]).grid(row=1, column=1, sticky="w")
        tk.Label(g, text="子网掩码", bg=ui.CARD, fg=ui.MUTED,
                 font=ui.FONT_S).grid(row=1, column=2, sticky="e", padx=(8, 2))
        self.var_nic_mask = tk.StringVar(value="255.255.255.0")
        ttk.Entry(g, textvariable=self.var_nic_mask, width=16).grid(
            row=1, column=3, sticky="w")
        bar = tk.Frame(body, bg=ui.CARD)
        bar.pack(fill="x", pady=(8, 0))
        ttk.Button(bar, text="应用到此网口", style="Accent.TButton",
                   command=self._net_apply).pack(side="left")
        self.lbl_nic_tip = tk.Label(bar, text="", bg=ui.CARD, fg=ui.MUTED,
                                    font=ui.FONT_S, wraplength=380,
                                    justify="left")
        self.lbl_nic_tip.pack(side="left", padx=8)

    @staticmethod
    def _run_netsh(args):
        """执行 netsh 并按正确编码解码(中文系统 UTF-8/GBK 都可能)"""
        import subprocess
        try:
            r = subprocess.run(["netsh"] + list(args), capture_output=True,
                               creationflags=getattr(subprocess,
                                                     "CREATE_NO_WINDOW", 0))
        except Exception:
            return -1, ""
        raw = r.stdout or b""
        for enc in ("utf-8-sig", "utf-8", "mbcs", "gbk", "latin-1"):
            try:
                return r.returncode, raw.decode(enc)
            except Exception:
                continue
        return r.returncode, ""

    def _net_adapters(self):
        """只列本地以太网口(去掉 WiFi/蓝牙/回环/虚拟网卡)"""
        _, out = self._run_netsh(["interface", "ipv4", "show", "interfaces"])
        names = []
        skip = ("loopback", "本地连接*", "蓝牙", "bluetooth", "vethernet",
                "vmware", "virtual", "teredo", "isatap", "隧道", "tunnel",
                "wan miniport", "pseudo")
        for line in (out or "").splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].isdigit():
                name = " ".join(parts[4:])
                low = name.lower()
                if any(k in low or k in name for k in skip):
                    continue
                # 只保留以太网(用户明确不要 WiFi)
                if "以太网" not in name and "ethernet" not in low:
                    continue
                names.append(name)
        return names

    def _net_refresh(self):
        names = self._net_adapters()
        self.cmb_nic.configure(values=names)
        if names and not self.cmb_nic.get():
            self.cmb_nic.set(names[0])
        self.lbl_nic_tip.configure(text=f"共找到 {len(names)} 个网口")

    def _net_refresh_async(self):
        """网口枚举放后台线程, 避免打开设置页时 netsh 阻塞主界面造成卡死"""
        import threading
        def work():
            names = self._net_adapters()
            def done():
                try:
                    self.cmb_nic.configure(values=names)
                    if names and not self.cmb_nic.get():
                        self.cmb_nic.set(names[0])
                    self.lbl_nic_tip.configure(text=f"共找到 {len(names)} 个网口")
                except Exception:
                    pass
            try:
                self.after(0, done)
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    def _net_apply(self):
        import ctypes
        import subprocess
        name = self.cmb_nic.get().strip()
        ip = self.var_nic_ip.get().strip()
        mask = self.var_nic_mask.get().strip()
        if not name:
            messagebox.showinfo("提示", "请先选择要修改的网口", parent=self)
            return
        if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip) or \
                not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", mask):
            messagebox.showwarning("格式错误", "IP 地址或子网掩码格式不对", parent=self)
            return
        try:
            is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            is_admin = False
        if not is_admin:
            messagebox.showwarning(
                "需要管理员权限",
                "修改网口 IP 需要以管理员身份运行本程序。\n\n"
                "请关闭程序，右键 exe →「以管理员身份运行」后再试。", parent=self)
            return
        code, out = self._run_netsh(
            ["interface", "ipv4", "set", "address",
             f"name={name}", "static", ip, mask])
        if code == 0:
            self.lbl_nic_tip.configure(
                text=f"已把「{name}」设为 {ip} / {mask}", fg=ui.OK)
            self._append_log(f"网口「{name}」IP 已设为 {ip}")
        else:
            self.lbl_nic_tip.configure(
                text="设置失败: " + (out or "").strip()[:120], fg=ui.DANGER)

    def show_settings_for(self, pid):
        """打开设置页并定位到指定工位的通讯地址"""
        self._on_nav("settings")
        p = self.position_by_id(pid) if pid else None
        if p is None or self.page_settings is None:
            return
        try:
            self.cmb_comm_pid.set(p.get("name") or p.get("id"))
            self._load_comm_fields()
            self.settings_tree.selection_set(pid)
        except Exception:
            pass

    def _refresh_settings(self):
        tree = getattr(self, "settings_tree", None)
        if tree is None:
            return
        tree.delete(*tree.get_children())
        for p in self.station_data.get("positions") or []:
            pid = p.get("id")
            wb = self.workbenches.get(pid)
            ctrl = (f"{p.get('ip')}:{p.get('port')}"
                    if str(p.get("protocol") or "TCP").upper() != "RTU"
                    else f"{p.get('com')} {p.get('baud')}")
            st = (wb.station or {}) if wb else self.station_for(p)
            state = "使用中" if wb else ("已停用" if not p.get("workspace") else "未加载")
            tree.insert("", "end", iid=pid, text=p.get("name") or pid,
                        values=(p.get("meter_port") or "—", ctrl,
                                st.get("name") or "—", state))
        self._refresh_comm_choices()

    def _settings_selected(self):
        tree = getattr(self, "settings_tree", None)
        if tree is None:
            return None
        sel = tree.selection()
        return sel[0] if sel else None

    def _settings_move(self, delta):
        pid = self._settings_selected()
        if not pid:
            messagebox.showinfo("提示", "请先在列表里选择一个工位", parent=self)
            return
        pos = self.station_data.get("positions") or []
        ids = [p.get("id") for p in pos]
        if pid not in ids:
            return
        i = ids.index(pid)
        j = i + delta
        if j < 0 or j >= len(pos):
            return
        pos[i], pos[j] = pos[j], pos[i]
        self._reorder_workbenches()
        self._refresh_settings()
        self.settings_tree.selection_set(pid)

    def _reorder_workbenches(self):
        """按方案库里的工位顺序重排导航与总览表"""
        self._save_stations()
        order = [p.get("id") for p in self.station_data.get("positions") or []
                 if p.get("id") in self.workbenches]
        self.workbenches = {k: self.workbenches[k] for k in order}
        for idx, wid in enumerate(order):
            try:
                self.ov_tree.move(wid, "", idx)
            except Exception:
                pass

    def _settings_enable(self):
        pid = self._settings_selected()
        if not pid:
            messagebox.showinfo("提示", "请先在列表里选择一个工位", parent=self)
            return
        p = self.position_by_id(pid)
        if p is None:
            return
        if pid in self.workbenches:
            messagebox.showinfo("提示", "该工位已经在使用中", parent=self)
            return
        p["workspace"] = True
        self.persist_position(p)
        wb = self._create_workbench(p, select=True)
        if wb is not None:
            self._refresh_settings()

    def _settings_remove(self):
        pid = self._settings_selected()
        if not pid:
            messagebox.showinfo("提示", "请先在列表里选择一个工位", parent=self)
            return
        if pid not in self.workbenches:
            # 已停用的工位: 直接从工位列表删除(方案保留)
            if not messagebox.askyesno(
                    "删除工位记录",
                    "该工位当前未启用，确定从工位列表删除吗？\n"
                    "它下面的测试方案仍保留在方案库里。", parent=self):
                return
            self.station_data["positions"] = [
                p for p in self.station_data.get("positions") or []
                if p.get("id") != pid]
            self._save_stations()
            self._refresh_settings()
            return
        self._remove_workbench_by_id(pid)

    def _settings_remove_selected(self):
        """批量删除: 列表支持 Ctrl/Shift 多选, 一次确认后全部删除(方案保留)"""
        tree = getattr(self, "settings_tree", None)
        sel = list(tree.selection()) if tree is not None else []
        if not sel:
            messagebox.showinfo("提示", "请先在列表里选择要删除的工位"
                                        "(可按住 Ctrl 或 Shift 多选)", parent=self)
            return
        names = "、".join(tree.item(i, "text") for i in sel)
        if not messagebox.askyesno(
                "批量删除工位",
                f"确定删除选中的 {len(sel)} 个工位吗？\n{names}\n\n"
                "会停止这些工位的连接，测试方案仍保留在方案库。", parent=self):
            return
        for pid in sel:
            if pid in self.workbenches:
                self._remove_workbench_by_id(pid, ask=False)
            else:
                self.station_data["positions"] = [
                    p for p in self.station_data.get("positions") or []
                    if p.get("id") != pid]
        self._save_stations()
        self._refresh_settings()
        self._append_log(f"已批量删除 {len(sel)} 个工位")

    def _port_values(self):
        try:
            from serial.tools import list_ports
            return [p.device for p in list_ports.comports()]
        except Exception:
            return []

    def _upsert_position(self, position):
        poss = self.station_data.setdefault("positions", [])
        for i, p in enumerate(poss):
            if p.get("id") == position.get("id"):
                poss[i] = dict(position)
                break
        else:
            poss.append(dict(position))
        self._save_stations()

    def _all_station_names(self):
        return [s.get("name") or s.get("id")
                for s in self.station_data.get("stations", [])]

    # ---- 批量操作 ----
    def _connect_all(self):
        n = 0
        for wb in self.workbenches.values():
            try:
                if wb.cfg.get("port"):
                    wb._on_connect(quiet=True)
                    n += 1
                wb._auto_connect_ctrl()
            except Exception as e:
                self._append_log(f"{wb.wb_name} 连接失败: {e}")
        self.var_tip.set(f"已向 {n} 个工位下发连接指令")

    def _disconnect_all(self):
        for wb in self.workbenches.values():
            try:
                wb._on_disconnect()
                wb.engine.send("disconnect")
            except Exception:
                pass
        self.var_tip.set("已断开全部工位")

    def _open_station_manager(self):
        self._on_nav("stations")

    def _open_results(self):
        self._on_nav("results")

    def _open_global_window(self, title, which):
        self._on_nav("stations" if which == "station" else "results")

    # ---- 定时刷新 ----
    def _tick(self):
        n_meter = n_ctrl = n_ok = n_ng = n_rec = 0
        n_lock = 0
        today = datetime.now().strftime("%Y-%m-%d")
        for wid, wb in list(self.workbenches.items()):
            try:
                ov = wb.overview()
                self.ov_tree.item(wid, text=wb.wb_name,
                                  values=(ov["station"], ov["meter"], ov["ctrl"],
                                          ov["mstate"], ov["cstate"], ov["torque"],
                                          ov["rec"]))
                online = ov["mstate"] == "在线"
                ctrl_ok = "已连接" in ov["cstate"]
                self.ov_tree.item(wid, tags=("ok",) if (online and ctrl_ok) else ())
                n_meter += 1 if online else 0
                n_ctrl += 1 if ctrl_ok else 0
                # 合格/不合格/记录数只统计当天, 第二天自动清零(按记录时间过滤)
                recs = getattr(wb, "records", []) or []
                for r in recs:
                    if str(r.get("time") or "")[:10] != today:
                        continue
                    n_rec += 1
                    judge = str(r.get("judge") or "")
                    if "OK" in judge and "不" not in judge:
                        n_ok += 1
                    elif judge and judge != "—":
                        n_ng += 1
                # 控制器锁附计数(老化时可能只有控制器连着, 仪表没接)
                try:
                    n_lock += int(getattr(wb.engine, "_prev_count", 0) or 0)
                except Exception:
                    pass
                self.nav.update_item(wid, dot=ui.OK if online else "#C3C8D2")
                self._sync_band(wid)
            except Exception:
                pass
        total = len(self.workbenches)
        # 右上角只显示仪表与控制器各自的在线数量
        self.var_online_meter.set(f"仪表 {n_meter}/{total}")
        self.var_online_ctrl.set(f"控制器 {n_ctrl}/{total}")
        self.lbl_online_meter.configure(fg=ui.OK if n_meter else ui.MUTED)
        self.lbl_online_ctrl.configure(fg=ui.OK if n_ctrl else ui.MUTED)
        self.card_meter.set(f"{n_meter}", color=ui.OK if n_meter else ui.MUTED)
        self.card_ctrl.set(f"{n_ctrl}", color=ui.OK if n_ctrl else ui.MUTED)
        self.card_ok.set(f"{n_ok}")
        self.card_ng.set(f"{n_ng}")
        self.card_rec.set(f"{n_rec}")
        self.card_lock.set(f"{n_lock}")
        self._refresh_recent()
        self.var_tip.set(f"工位 {total}/{self.MAX_WORKBENCH} · 仪表在线 {n_meter} 台 · "
                         f"控制器在线 {n_ctrl} 台")
        self.after(700, self._tick)

    def _history_dialog(self):
        """查询过去某天的记录与合格/不合格统计(读 history/*.csv + 内存)"""
        win = tk.Toplevel(self)
        win.title("历史记录查询")
        win.geometry("840x540")
        try:
            win.transient(self)
        except Exception:
            pass
        top = tk.Frame(win, bg=ui.BG)
        top.pack(fill="x", padx=12, pady=10)
        ttk.Label(top, text="日期:").pack(side="left")
        var_date = tk.StringVar(value=datetime.now().strftime("%Y-%m-%d"))
        ttk.Entry(top, textvariable=var_date, width=12).pack(side="left", padx=4)
        ttk.Label(top, text="(如 2026-12-26)").pack(side="left")
        ttk.Label(top, text="工位:").pack(side="left", padx=(12, 0))
        names = ["全部"] + [wb.wb_name for wb in self.workbenches.values()]
        cmb = ttk.Combobox(top, values=names, width=12, state="readonly")
        cmb.set("全部")
        cmb.pack(side="left", padx=4)
        var_sum = tk.StringVar(value="")
        cols = ("time", "wb", "value", "unit", "judge")
        tree = ttk.Treeview(win, columns=cols, show="headings", height=16)
        for cid, txt, w in (("time", "时间", 150), ("wb", "工位", 100),
                            ("value", "值", 100), ("unit", "单位", 80),
                            ("judge", "判定", 100)):
            tree.heading(cid, text=txt)
            tree.column(cid, width=w, anchor="center")
        tree.pack(fill="both", expand=True, padx=12)
        ttk.Label(win, textvariable=var_sum, font=ui.FONT_SEC).pack(
            anchor="w", padx=12, pady=6)

        def do_query():
            date = var_date.get().strip()
            want = cmb.get()
            rows = []
            for wb in self.workbenches.values():
                if want != "全部" and wb.wb_name != want:
                    continue
                for r in getattr(wb, "records", []) or []:
                    if str(r.get("time") or "")[:10] == date:
                        rows.append([str(r.get("time")), wb.wb_name, r.get("value"),
                                     r.get("unit"), r.get("judge")])
            path = os.path.join(_history_dir(), f"{date}.csv")
            if os.path.exists(path):
                try:
                    with open(path, newline="", encoding="utf-8-sig") as f:
                        for row in csv.reader(f):
                            if len(row) < 5 or row[0] == "工位":
                                continue
                            if want != "全部" and row[0] != want:
                                continue
                            rows.append([row[1], row[0], row[2], row[3], row[4]])
                except Exception:
                    pass
            seen = set()
            uniq = []
            for r in rows:
                key = (r[0], r[1], str(r[2]), str(r[4]))
                if key in seen:
                    continue
                seen.add(key)
                uniq.append(r)
            uniq.sort(key=lambda r: r[0])
            tree.delete(*tree.get_children())
            n_ok = n_ng = 0
            for r in uniq:
                tree.insert("", "end", values=r)
                j = str(r[4] or "")
                if "OK" in j and "不" not in j:
                    n_ok += 1
                elif j and j != "—":
                    n_ng += 1
            var_sum.set(f"{date} · {want}：共 {len(uniq)} 条，合格 {n_ok}，不合格 {n_ng}")

        ttk.Button(top, text="查询", style="Accent.TButton",
                   command=do_query).pack(side="left", padx=8)
        do_query()

    def _refresh_recent(self):
        """总览页「最近记录」: 汇总各工作台最新 8 条"""
        rows = []
        for wid, wb in self.workbenches.items():
            for r in (getattr(wb, "records", []) or [])[-8:]:
                rows.append((r.get("time") or "", wb.wb_name, r.get("value"),
                             r.get("unit"), r.get("judge") or "", r))
        rows.sort(key=lambda x: x[0], reverse=True)
        rows = rows[:8]
        try:
            self.rec_tree.delete(*self.rec_tree.get_children())
            for t, name, val, unit, judge, _r in rows:
                tag = "ok" if ("OK" in judge and "不" not in judge) else (
                    "ng" if judge else "")
                self.rec_tree.insert("", "end", values=(t, name, val, unit, judge),
                                     tags=(tag,) if tag else ())
        except Exception:
            pass

    def _on_close(self):
        busy = [wb.wb_name for wb in self.workbenches.values()
                if getattr(wb, "engine", None) is not None and wb.engine.connected]
        if busy and not messagebox.askyesno(
                "退出", "以下工位仍连接着设备：\n  " + "、".join(busy) +
                "\n\n确定退出并停止全部测试吗？", parent=self):
            return
        for wb in list(self.workbenches.values()):
            try:
                wb.shutdown()
            except Exception:
                pass
        self.destroy()


_SINGLE_INSTANCE_HANDLE = None


def _acquire_single_instance():
    """只允许运行一个实例, 避免多个进程争抢同一个串口"""
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL,
                                          wintypes.LPCWSTR]
        handle = kernel32.CreateMutexW(
            None, False, "Local\\TorqueLogger_ATF6000_SingleInstance")
        return handle, kernel32.GetLastError() == 183
    except Exception:
        return None, False


def main():
    global _SINGLE_INSTANCE_HANDLE
    handle, already = _acquire_single_instance()
    _SINGLE_INSTANCE_HANDLE = handle
    if already:
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                None, "扭矩数据记录已在运行, 请勿重复打开。\n"
                      "多个实例会争抢串口, 导致仪表/控制器连接失败。",
                "提示", 0x40)
        except Exception:
            pass
        return
    app = MainWindow()
    app.mainloop()


if __name__ == "__main__":
    main()

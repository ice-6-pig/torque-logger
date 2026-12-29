# -*- coding: utf-8 -*-
"""
ATF6000 电批控制器通讯层 (Modbus TCP / Modbus RTU-485)
--------------------------------------------------------
寄存器依据官方文档 (0 基地址):
  33  运行状态: 0 就绪 / 1 运行中 / 2 锁 OK / 3 锁 NG / 4 告警
  38  告警码
  27  RS485 设定运行程序号
  28  扭矩单位: 0 kgf.cm / 1 N.m / 2 mN.m / 3 cN.m / 4 ckgf.cm / 5 lbf.in
  47  实时过程号 + 过程状态
  48  实时扭矩 (0.01 单位, INT16)
  49  实时转速
  50  实时角度 (INT32, 2 寄存器)
  52  启动控制方式 (0 IO / 1 RS485)
  53  RS485 启动信号 (1 启动 / 0 停止)
  54  拧紧方向 (0 顺时针 / 1 逆时针)
  55  运行程序通道来源 (0 RS485 / 1 IO)
  58  波特率
  63  从站地址
  71  比例系数 K (4x-0047, UINT16, 0.1%)   72 修正截距 b (4x-0048, INT16, 0.001 单位)
      ↑ 控制器/触摸屏「线性补偿」页的 Kp / Kb 就是这两个地址
  518 过程1 目标扭矩 (0.01 单位), 519 速度, 520 角度,
      521 上限扭矩, 522 下限扭矩, 523/524 时间上下限, 525/526 角度上下限
      过程2/3/4 依次 +32 (550/582/614)
  640 拧松参数 ... 672 扭矩补偿 Kp ... 674 摩擦补偿
  8192 最新锁附记录 PRecord (16 寄存器):
       0..5 年月日时分秒, 6 程序号, 7 圈数, 8 扭矩值, 9 耗时,
       11 结果(0未完成/1 OK/2 NG), 12 错误码, 13 过程号, 14..15 锁附计数 UINT32
  8227 清除告警记录, 8228 告警复位
  8241 设置工艺参数读取/编辑程序号, 8243 保存当前程序参数
  8251 任务链号设定, 8252 任务链保存, 8254 任务链重载
  输入寄存器 (04):
    16384 角度曲线 / 18784 速度曲线 / 21184 扭矩曲线, 各最大 2400 点
"""
import threading
import time
from datetime import datetime

# 1 个控制器单位 = 多少 N.m
UNIT_TO_NM = {
    0: 0.0980665,        # kgf.cm
    1: 1.0,              # N.m
    2: 0.001,            # mN.m
    3: 0.01,             # cN.m
    4: 0.000980665,      # ckgf.cm
    5: 0.1129848290445,  # lbf.in
}
UNIT_NAMES = {0: "kgf.cm", 1: "N.m", 2: "mN.m", 3: "cN.m", 4: "ckgf.cm", 5: "lbf.in"}

REG_MODEL_TYPE = 6
REG_TEMPERATURE = 9
REG_TIME_YEAR = 14
REG_TIME_MONTH = 15
REG_TIME_DAY = 16
REG_TIME_HOUR = 17
REG_TIME_MINUTE = 18
REG_TIME_SECOND = 19
REG_VOLTAGE = 20
REG_STATUS = 33
REG_ALARM = 38
REG_PROGRAM = 27
REG_UNIT = 28
REG_PROCESS = 47
REG_TORQUE = 48
REG_SPEED = 49
REG_ANGLE = 50
REG_START_MODE = 52
REG_START = 53
REG_DIRECTION = 54
REG_PROGRAM_SOURCE = 55
REG_BAUD = 58
REG_SLAVE = 63
REG_FACTOR_KP = 71       # 系统参数 69 比例系数 K (4x-0047, UINT16)
REG_FACTOR_B = 72        # 系统参数 70 修正截距 b (4x-0048, INT16)
REG_PSTEP1 = 518
PSTEP_SIZE = 32
PSTEP_COUNT = 4        # 每个程序最多 4 段过程(过程1~过程4)
REG_RECORD = 8192
REG_CLEAR_ALARM_RECORD = 8227
REG_ALARM_RESET = 8228
REG_PSET_EDIT = 8241
REG_PSET_SAVE = 8243

# ---- 拧紧曲线缓冲 (保持寄存器 160~165 + 输入寄存器三条曲线轴) ----
REG_CURVE_META = 160          # 160..165 曲线状态; 162 = 当前缓冲内点数
REG_CURVE_POINTS = 162
CURVE_AXIS_BASE = {"torque": 21184, "angle": 16384, "speed": 18784}
CURVE_MAX_POINTS = 2400
CURVE_CHUNK = 120             # 单次 Modbus 读取的寄存器上限

STATE_NAMES = {0: "就绪", 1: "运行中", 2: "锁附 OK", 3: "锁附 NG", 4: "告警"}


class Atf6000Error(Exception):
    pass


class Atf6000CommError(Atf6000Error):
    pass


def to_signed16(v):
    v = int(v) & 0xFFFF
    return v - 65536 if v >= 32768 else v


def to_signed32(lo, hi):
    v = (int(hi) << 16) | (int(lo) & 0xFFFF)
    return v - 0x100000000 if v >= 0x80000000 else v


class ATF6000Client(object):
    """同步 Modbus 客户端, 所有请求用锁串行化 (引擎线程与轮询共用)"""

    def __init__(self, host="192.168.1.123", port=502, unit_id=1, timeout=1.0,
                 protocol="TCP", com="COM3", baudrate=115200, parity="N",
                 stopbits=1, bytesize=8):
        self.host = host
        self.port = int(port or 502)
        self.unit_id = int(unit_id or 1)
        self.timeout = float(timeout or 1.0)
        self.protocol = (protocol or "TCP").upper()
        self.com = com
        self.baudrate = int(baudrate or 115200)
        self.parity = parity or "N"
        self.stopbits = int(stopbits or 1)
        self.bytesize = int(bytesize or 8)

        self._client = None
        self._lock = threading.RLock()
        self.unit = 1                 # 扭矩单位枚举
        self.connected = False
        self.last_error = ""

    # ---- 连接 ----
    def connect(self):
        self.close()
        if self.protocol == "RTU":
            from pymodbus.client import ModbusSerialClient
            client = ModbusSerialClient(
                port=self.com, baudrate=self.baudrate, parity=self.parity,
                stopbits=self.stopbits, bytesize=self.bytesize, timeout=self.timeout,
                retries=1)
            desc = f"{self.com} {self.baudrate}-{self.bytesize}-{self.parity}-{self.stopbits}"
        else:
            from pymodbus.client import ModbusTcpClient
            client = ModbusTcpClient(self.host, port=self.port, timeout=self.timeout,
                                     retries=1)
            desc = f"{self.host}:{self.port}"
        try:
            ok = client.connect()
        except Exception as e:
            try:
                client.close()
            except Exception:
                pass
            raise Atf6000CommError(f"连接 {desc} 失败: {e}")
        if not ok:
            try:
                client.close()
            except Exception:
                pass
            raise Atf6000CommError(f"连接 {desc} 失败")
        self._client = client
        self.connected = True
        try:
            self.unit = int(self.read_registers(REG_UNIT, 1)[0])
            if self.unit not in UNIT_TO_NM:
                self.unit = 1
            self.read_status()        # 连通性验证
        except Exception as e:
            self.close()
            raise Atf6000CommError(f"控制器无响应: {e}")
        return True

    def close(self):
        c = self._client
        self._client = None
        self.connected = False
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    # ---- 底层读写 ----
    def _call(self, method, *args, **kwargs):
        if not self._client:
            raise Atf6000CommError("控制器未连接")
        last = None
        for kw_name in ("device_id", "slave", "unit"):
            try:
                return method(*args, **{kw_name: self.unit_id}, **kwargs)
            except TypeError as e:
                last = e
                continue
        raise Atf6000CommError(f"Modbus 调用失败: {last}")

    def read_registers(self, address, count):
        with self._lock:
            try:
                rr = self._call(self._client.read_holding_registers, int(address),
                                count=int(count))
            except Atf6000CommError:
                raise
            except Exception as e:
                self.last_error = str(e)
                raise Atf6000CommError(f"读寄存器 {address} 失败: {e}")
            if rr is None or rr.isError():
                self.last_error = str(rr)
                raise Atf6000CommError(f"读寄存器 {address} 返回错误: {rr}")
            return list(rr.registers)

    def write_register(self, address, value):
        with self._lock:
            try:
                v = int(value) & 0xFFFF
                rr = self._call(self._client.write_register, int(address), v)
            except Atf6000CommError:
                raise
            except Exception as e:
                self.last_error = str(e)
                raise Atf6000CommError(f"写寄存器 {address} 失败: {e}")
            if rr is None or rr.isError():
                self.last_error = str(rr)
                raise Atf6000CommError(f"写寄存器 {address} 返回错误: {rr}")
            return True

    def read_input_registers(self, address, count):
        # Modbus 单次读取上限 125 个寄存器, 大块数据自动分包
        result = []
        addr = int(address)
        left = int(count)
        while left > 0:
            n = min(120, left)
            with self._lock:
                try:
                    rr = self._call(self._client.read_input_registers, addr, count=n)
                except Atf6000CommError:
                    raise
                except Exception as e:
                    raise Atf6000CommError(f"读输入寄存器 {addr} 失败: {e}")
                if rr is None or rr.isError():
                    raise Atf6000CommError(f"读输入寄存器 {addr} 返回错误: {rr}")
                result.extend(list(rr.registers))
            addr += n
            left -= n
        return result

    # ---- 单位换算 ----
    def raw_to_nm(self, raw):
        return to_signed16(raw) * 0.01 * UNIT_TO_NM.get(self.unit, 1.0)

    def nm_to_raw(self, nm):
        per = UNIT_TO_NM.get(self.unit, 1.0) * 0.01
        if per <= 0:
            per = 0.01
        raw = int(round(float(nm) / per))
        return max(0, min(65535, raw))

    @property
    def unit_name(self):
        return UNIT_NAMES.get(self.unit, "?")

    # ---- 状态 ----
    def read_status(self):
        r = self.read_registers(0, 64)
        state = int(r[REG_STATUS])
        torque = to_signed16(r[REG_TORQUE]) * 0.01 * UNIT_TO_NM.get(self.unit, 1.0)
        return {
            "state": state,
            "state_text": STATE_NAMES.get(state, f"未知({state})"),
            "alarm": int(r[REG_ALARM]),
            "program": int(r[REG_PROGRAM]),
            "process": int(r[REG_PROCESS]),
            "torque_nm": torque,
            "speed": to_signed16(r[REG_SPEED]),
            "angle": to_signed32(r[REG_ANGLE], r[REG_ANGLE + 1]),
            "start_mode": int(r[REG_START_MODE]),
            "start_flag": int(r[REG_START]),
            "direction": int(r[REG_DIRECTION]),
            "unit": self.unit,
            "unit_name": self.unit_name,
            "voltage": round(to_signed16(r[REG_VOLTAGE]) / 10.0, 1),
            "temperature": to_signed16(r[REG_TEMPERATURE]),
            "connected": True,
        }

    def read_curve_status(self):
        """专供拧紧曲线采样: 一次只读 33~54 共 22 个寄存器,
        比 read_status() 读 64 个寄存器快 2~3 倍, 采集点更密(精度更高)。"""
        r = self.read_registers(REG_STATUS, REG_DIRECTION - REG_STATUS + 1)
        i_tor = REG_TORQUE - REG_STATUS
        i_spd = REG_SPEED - REG_STATUS
        i_ang = REG_ANGLE - REG_STATUS
        i_dir = REG_DIRECTION - REG_STATUS
        return {
            "state": int(r[0]),
            "alarm": 0,
            "torque_nm": to_signed16(r[i_tor]) * 0.01 * UNIT_TO_NM.get(self.unit, 1.0),
            "speed": to_signed16(r[i_spd]),
            "angle": to_signed32(r[i_ang], r[i_ang + 1]),
            "direction": int(r[i_dir]),
            "unit": self.unit,
            "unit_name": self.unit_name,
            "connected": True,
        }

    def read_start_mode(self):
        return int(self.read_registers(REG_START_MODE, 1)[0])

    def write_start_mode(self, mode):
        self.write_register(REG_START_MODE, int(mode))

    # ---- 控制 ----
    def start(self, program=None, direction=0):
        if program is not None:
            self.write_register(REG_PROGRAM_SOURCE, 0)
            self.write_register(REG_PROGRAM, int(program))
        st = self.read_registers(REG_START_MODE, 1)[0]
        if int(st) != 1:
            self.write_register(REG_START_MODE, 1)
        # 先清启动信号, 保证 0→1 上升沿; 否则停止后立即启动可能被控制器忽略
        self.write_register(REG_START, 0)
        time.sleep(0.05)
        self.write_register(REG_DIRECTION, 1 if int(direction) else 0)
        time.sleep(0.05)
        self.write_register(REG_START, 1)
        return True

    def stop(self):
        self.write_register(REG_DIRECTION, 0)
        self.write_register(REG_START, 0)
        return True

    def clear_alarm(self, reset=True):
        # 用脉冲写: 置1后回0, 避免 HMI 上"告警复位"按键一直处于按下状态
        self.pulse_register(REG_ALARM_RESET if reset else REG_CLEAR_ALARM_RECORD, 1)

    # ---- 控制器时间 ----
    def set_time(self, dt=None):
        """把控制器 RTC 校准为当前时间 (年/月/日/时/分/秒 = 寄存器 14~19)"""
        dt = dt or datetime.now()
        vals = [dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second]
        for i, v in enumerate(vals):
            self.write_register(REG_TIME_YEAR + i, int(v))
        return dt

    # ---- 电批参数读取 ----
    def read_system_info(self):
        r = self.read_registers(0, 29)
        return {
            "model_type": int(r[REG_MODEL_TYPE]),
            "temperature": to_signed16(r[REG_TEMPERATURE]),
            "voltage": round(to_signed16(r[REG_VOLTAGE]) / 10.0, 1),
            "program": int(r[REG_PROGRAM]),
            "unit": int(r[REG_UNIT]),
            "unit_name": UNIT_NAMES.get(int(r[REG_UNIT]), "?"),
            "version": f"{r[4]}.{r[5]}",
        }

    def read_program_params(self, program):
        """读取指定程序的过程1参数: 目标/转速/角度/扭矩上下限/时间上下限/角度上下限"""
        orig = self.read_registers(REG_PSET_EDIT, 1)[0]
        try:
            self.write_register(REG_PSET_EDIT, int(program))
            r = self.read_registers(REG_PSTEP1, 11)
        finally:
            try:
                self.write_register(REG_PSET_EDIT, orig)
            except Exception:
                pass
        return {
            "program": int(program),
            "target_nm": self.raw_to_nm(r[0]),
            "speed": to_signed16(r[1]),
            "angle": to_signed16(r[2]),
            "upper_nm": self.raw_to_nm(r[3]),
            "lower_nm": self.raw_to_nm(r[4]),
            "upper_time": to_signed16(r[5]),
            "lower_time": to_signed16(r[6]),
            "upper_angle": to_signed16(r[7]),
            "lower_angle": to_signed16(r[8]),
        }

    def read_program_target(self, program):
        """读取指定程序 过程1~4 的目标扭矩, 返回其中最大值(N.m)。
        多段程序最终目标常在过程2/3/4, 取最大值才能代表"这颗螺丝的目标扭矩"。
        目标全为0时退回用上限扭矩最大值。"""
        orig = self.read_registers(REG_PSET_EDIT, 1)[0]
        try:
            self.write_register(REG_PSET_EDIT, int(program))
            raw = self.read_registers(REG_PSTEP1,
                                      11 + PSTEP_SIZE * (PSTEP_COUNT - 1))
        finally:
            try:
                self.write_register(REG_PSET_EDIT, orig)
            except Exception:
                pass
        targets, uppers = [], []
        for i in range(PSTEP_COUNT):
            base = i * PSTEP_SIZE
            if base < len(raw):
                targets.append(self.raw_to_nm(raw[base]))
            if base + 3 < len(raw):
                uppers.append(self.raw_to_nm(raw[base + 3]))
        m = max(targets) if targets else 0.0
        if m <= 0:
            m = max(uppers) if uppers else 0.0
        return m

    def read_program_steps(self, program):
        """读取程序的过程1~4参数, 用于计算曲线纵坐标量程。
        每段 32 个寄存器, 段内前 11 个与本段目标/转速/角度/上下限对应。"""
        orig = self.read_registers(REG_PSET_EDIT, 1)[0]
        try:
            self.write_register(REG_PSET_EDIT, int(program))
            total = 11 + PSTEP_SIZE * (PSTEP_COUNT - 1)
            raw = self.read_registers(REG_PSTEP1, total)
        finally:
            try:
                self.write_register(REG_PSET_EDIT, orig)
            except Exception:
                pass
        steps = []
        for i in range(PSTEP_COUNT):
            base = i * PSTEP_SIZE
            r = raw[base:base + 11]
            if len(r) < 11:
                break
            steps.append({
                "step": i + 1,
                "target_nm": self.raw_to_nm(r[0]),
                "speed": to_signed16(r[1]),
                "angle": to_signed16(r[2]),
                "upper_nm": self.raw_to_nm(r[3]),
                "lower_nm": self.raw_to_nm(r[4]),
                "upper_angle": to_signed16(r[7]),
                "lower_angle": to_signed16(r[8]),
            })
        return steps

    # ---- 锁附记录 ----
    def read_record(self):
        r = self.read_registers(REG_RECORD, 16)
        if int(r[0]) == 0:
            return None
        count = (int(r[15]) << 16) | int(r[14])
        return {
            "year": int(r[0]), "month": int(r[1]), "day": int(r[2]),
            "hour": int(r[3]), "minute": int(r[4]), "second": int(r[5]),
            "program": int(r[6]),
            "turns": int(r[7]),
            "torque_nm": int(r[8]) * 0.01 * UNIT_TO_NM.get(self.unit, 1.0),
            "duration": int(r[9]),
            "result": int(r[11]),      # 0 未完成 / 1 OK / 2 NG
            "error": int(r[12]),
            "process": int(r[13]),
            "count": count,
        }

    def read_record_count(self):
        rec = self.read_record()
        return rec["count"] if rec else 0

    # ---- 工艺参数 ----
    def get_program_target(self, program):
        orig = self.read_registers(REG_PSET_EDIT, 1)[0]
        try:
            self.write_register(REG_PSET_EDIT, int(program))
            r = self.read_registers(REG_PSTEP1, 11)
            return self.raw_to_nm(r[0])
        finally:
            try:
                self.write_register(REG_PSET_EDIT, orig)
            except Exception:
                pass

    def set_program_target(self, program, target_nm, tol_pct=5.0,
                           auto_limits=True, speed=None, angle=None):
        """写入指定程序的目标扭矩, 并保存到控制器。
        auto_limits=True 时同步把上下限设为 目标 ±tol_pct%, 让控制器自身 OK/NG 有意义。"""
        tol = max(0.0, float(tol_pct or 0)) / 100.0
        orig = self.read_registers(REG_PSET_EDIT, 1)[0]
        try:
            self.write_register(REG_PSET_EDIT, int(program))
            self.write_register(REG_PSTEP1, self.nm_to_raw(target_nm))
            if auto_limits and tol > 0:
                self.write_register(REG_PSTEP1 + 3, self.nm_to_raw(target_nm * (1.0 + tol)))
                self.write_register(REG_PSTEP1 + 4, self.nm_to_raw(target_nm * (1.0 - tol)))
            if speed:
                self.write_register(REG_PSTEP1 + 1, int(speed))
            if angle:
                self.write_register(REG_PSTEP1 + 2, int(angle))
            self.pulse_register(REG_PSET_SAVE, 1)
        finally:
            try:
                self.write_register(REG_PSET_EDIT, orig)
            except Exception:
                pass
        return True

    def set_program_speed(self, program, speed):
        """只修改指定程序的转速并保存, 不改目标扭矩/上下限。"""
        orig = self.read_registers(REG_PSET_EDIT, 1)[0]
        try:
            self.write_register(REG_PSET_EDIT, int(program))
            self.write_register(REG_PSTEP1 + 1, int(speed))
            self.pulse_register(REG_PSET_SAVE, 1)
        finally:
            try:
                self.write_register(REG_PSET_EDIT, orig)
            except Exception:
                pass
        return True

    # ---- 校准系数 (公共-扭矩补偿 Kp / 摩擦扭矩补偿) ----
    def read_factor(self):
        r = self.read_registers(REG_FACTOR_KP, 2)   # 71 比例系数, 72 修正截距
        return int(r[0]), to_signed16(r[1])

    def set_factor(self, kp, b):
        """写 71 比例系数 K / 72 修正截距 b (控制器「线性补偿」页的 Kp/Kb)。
        直接写单寄存器, 与参考软件一致, 不切程序号、不发保存脉冲。"""
        kp = int(kp) & 0xFFFF
        b = int(b) & 0xFFFF
        self.write_register(REG_FACTOR_KP, kp)
        time.sleep(0.05)
        self.write_register(REG_FACTOR_B, b)
        time.sleep(0.05)
        return True

    def set_factor_edit(self, kp, b):
        """备用写法: 先切到"编辑程序号"上下文再写 71/72。
        个别控制器在编辑态才允许改系统参数, 主写法失败时用这个兜底。"""
        kp = int(kp) & 0xFFFF
        b = int(b) & 0xFFFF
        orig = self.read_registers(REG_PSET_EDIT, 1)[0]
        try:
            cur = int(self.read_registers(REG_PROGRAM, 1)[0])
            self.write_register(REG_PSET_EDIT, cur)
            time.sleep(0.05)
            self.write_register(REG_FACTOR_KP, kp)
            time.sleep(0.05)
            self.write_register(REG_FACTOR_B, b)
            time.sleep(0.05)
        finally:
            try:
                self.write_register(REG_PSET_EDIT, orig)
            except Exception:
                pass
        return True

    # ---- 曲线 ----
    def read_curve_meta(self):
        """原始曲线状态寄存器 160~165, 现场核对点数寄存器语义时用"""
        return self.read_registers(REG_CURVE_META, 6)

    def read_curve_points(self):
        """控制器曲线缓冲内的当前点数。
        读取失败直接抛异常, 与"当前 0 点"区分开, 由调用方决定是否回落逐点采样。"""
        st = self.read_registers(REG_CURVE_META, 6)
        try:
            n = int(st[REG_CURVE_POINTS - REG_CURVE_META])
        except Exception:
            n = 0
        return max(0, min(n, CURVE_MAX_POINTS))

    def read_curve_segment(self, start, count, axis="torque"):
        """按索引区间增量读取单条曲线 (扭矩 N.m / 角度 / 转速), 自动分块。
        区间裁剪到 [0, 2400], 避免读到非法地址。"""
        start = max(0, int(start))
        count = int(count)
        if count <= 0 or start >= CURVE_MAX_POINTS:
            return []
        count = min(count, CURVE_MAX_POINTS - start)
        base = CURVE_AXIS_BASE.get(axis, CURVE_AXIS_BASE["torque"])
        regs = self.read_input_registers(base + start, count)
        if axis == "torque":
            factor = 0.01 * UNIT_TO_NM.get(self.unit, 1.0)
            return [to_signed16(v) * factor for v in regs]
        return [to_signed16(v) for v in regs]

    def read_curve_series(self, start=0, count=None):
        """增量读取扭矩/角度/转速曲线片段。
        start 起始索引; count 本次要读的点数(None = 读到当前末尾)。
        返回 dict: points = 控制器当前总点数, coverage = 本次片段的读取覆盖率。"""
        points = self.read_curve_points()
        start = max(0, int(start))
        if count is None:
            count = points - start
        count = max(0, min(int(count), points - start))
        out = {"start": start, "points": points, "requested": count,
               "coverage": 0.0, "torque": [], "angle": [], "speed": []}
        if count <= 0:
            return out
        for axis in ("torque", "angle", "speed"):
            try:
                out[axis] = self.read_curve_segment(start, count, axis)
            except Exception:
                out[axis] = []
        got = min(len(out["torque"]), len(out["angle"]), len(out["speed"]))
        out["coverage"] = round(got / float(count), 4) if count else 0.0
        return out

    def read_curve(self):
        """返回 (整条扭矩曲线 N.m 列表, 点数)。曲线最多 2400 点。"""
        points = self.read_curve_points()
        if points <= 0:
            return [], 0
        return self.read_curve_segment(0, points, "torque"), points

    def pulse_register(self, address, value=1, hold=0.3):
        """脉冲写寄存器: 先置 value 再回 0, 避免 HMI 上对应按键一直显示被按下"""
        self.write_register(address, int(value))
        try:
            time.sleep(float(hold))
        finally:
            self.write_register(address, 0)


class MockATF6000Client(object):
    """离线测试用模拟控制器, 接口与 ATF6000Client 一致"""

    def __init__(self, *args, **kwargs):
        self.unit = 1
        self.unit_name = "N.m"
        self.connected = False
        self._programs = {i: 1.0 for i in range(1, 9)}
        self._speeds = {i: 300 for i in range(1, 9)}
        self._factor = (1000, 0)
        self._status = 0
        self._start_t = 0.0
        self._target = 1.0
        self._count = 0
        self._last_record = None
        self._run_duration = 0.35
        self._noise = 0.004
        self._fail_rate = 0.0
        self._seed = 12345
        self._direction = 0
        self._ignore_starts = 0       # 测试用: 模拟控制器忽略接下来的 N 次启动

    # 可调参数 (测试用)
    def configure(self, noise=0.004, fail_rate=0.0, duration=0.35):
        self._noise = noise
        self._fail_rate = fail_rate
        self._run_duration = duration

    def _rand(self):
        self._seed = (1103515245 * self._seed + 12345) & 0x7FFFFFFF
        return self._seed / float(0x7FFFFFFF)

    def connect(self):
        self.connected = True
        return True

    def close(self):
        self.connected = False

    def write_register(self, address, value):
        return True

    def pulse_register(self, address, value=1, hold=0.3):
        return True

    def read_curve_points(self):
        """模拟控制器曲线缓冲: 运行中点数随时间增长, 锁附后固定 100 点"""
        if self._status == 1:
            frac = (time.monotonic() - self._start_t) / max(self._run_duration, 1e-3)
            return int(20 + min(1.0, frac) * 80)
        if self._status in (2, 3):
            return 100
        return 0

    def read_curve_segment(self, start, count, axis="torque"):
        total = self.read_curve_points()
        start = max(0, int(start))
        if start >= total or count <= 0:
            return []
        count = min(int(count), total - start)
        vals = []
        for i in range(start, start + count):
            x = min(1.0, i / 100.0)
            if axis == "torque":
                vals.append(self._target * x * x)
            elif axis == "angle":
                vals.append(int(720 * x))
            else:
                vals.append(int(300 * min(1.0, x * 2)))
        return vals

    def read_curve_series(self, start=0, count=None):
        return {"start": 0, "points": 0, "requested": 0, "coverage": 0.0,
                "torque": [], "angle": [], "speed": []}

    def read_registers(self, address, count):
        return [0] * int(count)

    def read_input_registers(self, address, count):
        return [0] * int(count)

    def read_start_mode(self):
        return 1

    def read_curve_status(self):
        return self.read_status()

    def write_start_mode(self, mode):
        pass

    def read_status(self):
        if self._status == 1 and time.monotonic() - self._start_t >= self._run_duration:
            self._finish()
        torque = 0.0
        if self._status == 1:
            torque = self._target * 0.75
        elif self._status == 2:
            torque = self._target
        return {
            "state": self._status, "state_text": STATE_NAMES.get(self._status, "?"),
            "alarm": 0, "program": 1, "process": 1, "torque_nm": torque,
            "speed": 300, "angle": 120, "start_mode": 1, "start_flag": 0,
            "direction": self._direction, "unit": 1, "unit_name": "N.m",
            "connected": True,
        }

    def _finish(self):
        ng = self._rand() < self._fail_rate
        torque = self._target * (1.0 + (self._rand() * 2 - 1) * self._noise)
        self._status = 3 if ng else 2
        self._count += 1
        self._last_record = {
            "year": 2026, "month": 1, "day": 1, "hour": 8, "minute": 0, "second": 0,
            "program": 1, "turns": 3, "torque_nm": torque, "duration": 300,
            "result": 2 if ng else 1, "error": 6 if ng else 0, "process": 1,
            "count": self._count,
        }

    def start(self, program=None, direction=0):
        self._direction = 1 if int(direction) else 0
        if self._status == 1:
            return False              # 运行中不接受新的启动
        if self._ignore_starts > 0:   # 测试用: 模拟启动沿被控制器忽略
            self._ignore_starts -= 1
            return False
        if program:
            self._programs[int(program)] = self._programs.get(int(program), self._target)
        self._target = self._programs.get(int(program or 1), 1.0)
        self._status = 1
        self._start_t = time.monotonic()
        return True

    def stop(self):
        if self._status == 1:
            self._target = self._target * 0.75
        self._status = 0
        return True

    def clear_alarm(self, reset=True):
        self._status = 0

    def read_record(self):
        return self._last_record

    def read_record_count(self):
        return self._count

    def get_program_target(self, program):
        return self._programs.get(int(program), 1.0)

    def set_program_target(self, program, target_nm, tol_pct=5.0,
                           auto_limits=True, speed=None, angle=None):
        self._programs[int(program)] = float(target_nm)
        if speed:
            self._speeds[int(program)] = int(speed)
        return True

    def set_program_speed(self, program, speed):
        self._speeds[int(program)] = int(speed)
        return True

    def read_factor(self):
        return self._factor

    def set_factor(self, kp, b):
        self._factor = (int(kp), int(b))
        return True

    def set_time(self, dt=None):
        return dt or datetime.now()

    def read_system_info(self):
        return {"model_type": 6, "temperature": 32, "voltage": 24.0,
                "program": 1, "unit": 1, "unit_name": "N.m", "version": "1.0"}

    def read_program_params(self, program):
        target = self._programs.get(int(program), 1.0)
        return {"program": int(program), "target_nm": target,
                "speed": self._speeds.get(int(program), 300),
                "angle": 0, "upper_nm": target * 1.05, "lower_nm": target * 0.95,
                "upper_time": 500, "lower_time": 10,
                "upper_angle": 360, "lower_angle": 0}

    def read_program_steps(self, program):
        p = self.read_program_params(program)
        return [{"step": 1, "target_nm": p["target_nm"], "speed": p["speed"],
                 "angle": p["angle"], "upper_nm": p["upper_nm"],
                 "lower_nm": p["lower_nm"], "upper_angle": p["upper_angle"],
                 "lower_angle": p["lower_angle"]}]

    def read_program_target(self, program):
        return self.read_program_params(program)["target_nm"]

    def read_curve(self):
        n = 40
        vals = []
        for i in range(n):
            x = i / float(n)
            vals.append(self._target * (x * x) if x < 1 else self._target)
        return vals, n

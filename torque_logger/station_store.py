# -*- coding: utf-8 -*-
"""
站台 / 电批型号参数库 (JSON 文件, 类似小型数据库)
--------------------------------------------------
型号库不再内置任何默认型号, 完全由用户在「站台参数」页手动录入, 永久保存到
软件同目录的 models.json。转发软件给他人时, 只要把 扭矩数据记录.exe 与
models.json 一起复制, 对方即可看到您已录入的全部型号; 后续软件升级替换 exe
也不会覆盖 models.json 里您录入的内容。
型号按"系列"分组 (默认系列: AF / AR / EH / AP / BP / MLC, 可自行新增/排序)。
每个型号带"型号编号"(纯数字, 越小越靠前), 用于连接控制器后按控制器读到的
型号编号(寄存器 6)自动匹配型号与站台设置。
站台绑定型号, 并保存 拧紧程序号(0~15) / 通讯参数 / 测试参数。
文件: models.json (型号库, 可直接用记事本修改) + stations.json (站台), 均与 exe 同目录。
"""
import json
import os
import shutil
import tempfile
from datetime import datetime

# 默认系列标签: 仅用于首次生成空 models.json 时的分组与型号名称前缀推断,
# 不内置任何型号。用户可在界面新增系列 / 拖动排序。
SERIES = ("AF", "AR", "EH", "AP", "BP", "MLC")
DATA_VERSION = 9                       # models.json / stations.json 文件格式版本
MODELS_FILE = "models.json"            # 型号库文件(与 exe 同目录, 可直接编辑)


def default_models():
    """无内置型号库: 全新安装时型号库为空, 由用户手动录入。"""
    return []


def default_series():
    return list(SERIES)


def code_num(value):
    """型号编号转数字用于排序/显示: L=21, M=22 (如 L0->210, M1->221)"""
    s = str(value if value is not None else "").strip().upper()
    s = s.replace("L", "21").replace("M", "22")
    try:
        return float(s)
    except Exception:
        return float("inf")


def sort_models(models):
    return sorted(models, key=lambda m: (code_num(m.get("code")),
                                         str(m.get("name") or "")))


def backup_file(path):
    """保存前把现有文件备份一份, 只保留 <name>.bak 一份(覆盖上一版),
    不再按日期生成多份备份。任何异常都不影响正常保存。"""
    if not os.path.exists(path):
        return
    folder = os.path.dirname(os.path.abspath(path))
    name = os.path.basename(path)
    try:
        shutil.copy2(path, os.path.join(folder, name + ".bak"))
    except Exception:
        pass
    # 不再生成按日期累积的备份文件, 只保留上一版 .bak 一份


def models_path(data_path):
    return os.path.join(os.path.dirname(os.path.abspath(data_path)), MODELS_FILE)


def _load_models_file(path):
    """读取型号库。文件损坏/被占用时不再直接返回空库(否则随后的保存会把空库写回、
    把用户录入的型号永久覆盖), 而是先把坏文件改名留证, 再尝试 .bak 备份。"""
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except Exception as e:
        try:
            bad = "%s.corrupt_%s" % (path, datetime.now().strftime("%Y%m%d_%H%M%S"))
            shutil.copy2(path, bad)
        except Exception:
            pass
        bak = path + ".bak"
        if os.path.exists(bak):
            try:
                with open(bak, "r", encoding="utf-8") as f:
                    obj = json.load(f)
                print("models.json 读取失败(%s), 已自动从备份 %s 恢复" % (e, bak))
            except Exception:
                return None
        else:
            return None
    if isinstance(obj, list):
        models, series = obj, []
    elif isinstance(obj, dict):
        models, series = obj.get("models", []), obj.get("series", [])
    else:
        return None
    models = [normalize_model(m) for m in models if isinstance(m, dict)]
    models = [m for m in models if m["name"]]
    series = [str(s).strip().upper() for s in series if str(s).strip()]
    for m in models:
        if m["series"] not in series:
            series.append(m["series"])
    return {"models": models, "series": series or default_series()}


def save_models(path, models, series=None):
    """把型号库写到 models.json (按编号排序, 可直接用记事本修改)"""
    series = [str(s).strip().upper() for s in (series or []) if str(s).strip()]
    models = [normalize_model(m) for m in models if isinstance(m, dict)]
    models = [m for m in models if m["name"]]
    for m in models:
        if m["series"] not in series:
            series.append(m["series"])
    obj = {"version": DATA_VERSION, "series": series,
           "models": sort_models(models)}
    backup_file(path)
    folder = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
    return obj


def code_candidates(value):
    """把控制器读到的型号编号(整数)展开成匹配候选文本:
    先按十进制(52), 十进制无匹配时再按十六进制(B0 / 30 之类)。"""
    try:
        v = int(value)
    except Exception:
        return []
    return [str(v), f"{v:X}".upper()]


def find_models_by_code(data, code_value):
    """按控制器读到的型号编号找型号库中的型号 (十进制优先, 再试十六进制)"""
    cands = code_candidates(code_value)
    if not cands:
        return []
    models = data.get("models", [])
    for cand in cands:
        hit = [m for m in models if str(m.get("code", "")).strip().upper() == cand]
        if hit:
            return hit
    return []


def find_stations_by_models(data, model_names):
    names = {str(n) for n in model_names}
    return [s for s in data.get("stations", []) if s.get("model") in names]


# 全新安装(stations.json 不存在)时的默认站台, 便于用户直接改通讯参数后使用
DEFAULT_STATIONS = [
    {"id": "ST1", "name": "1号站台", "protocol": "TCP",
     "ip": "192.168.1.123", "port": 502, "slave": 1,
     "com": "COM3", "baud": 115200, "parity": "N", "stopbits": 1,
     # 2.0 多工作台: 该站台是否作为并行工作台启用, 以及它使用的扭矩测试仪串口
     "workspace": True, "meter_port": "", "meter_baud": 19200,
     "model": "", "program": 0,
     "target_torque": 0.60, "tolerance_pct": 5.0,
     "calib_reps": 10, "calib_max_iter": 6, "calib_tol_pct": 1.0,
     "calib_limit_pct": 20.0,      # 校准阶段控制器上下限 = 目标 ±20%
     "calib_enabled": True,        # 是否需要校验(关闭则直接老化)
     "calib_mode": "auto",         # 校准取点方式: auto 按量程自动 / manual 手动填点
     "aging_mode": "count",        # 老化方式: count 按次数 / time 按时间(分钟)
     "test_reps": 10, "aging_count": 100,
     "cmk_targets": "0.40,0.60,0.90", "cmk_reps": 30,
     "auto_limits": True, "fasten_timeout_s": 10,
     # 快速调试自动测试参数(电批控制器页用, 与自动化页不互通)
     "timed_fwd_s": 3.0, "timed_rev_s": 2.0, "timed_cycles": 10,
     "timed_mode": "count", "timed_duration_min": 5.0,
     # ---- 自动化测试参数 ----
     # 扭矩校准目标(逗号分隔, 每个目标统一用 calib_reps 次) / 老化目标(目标:次数)
     "calib_targets": "1.00, 1.50",
     "aging_targets": "1.00:1000",
     "aging_loop_enabled": False,  # 老化循环: 默认关闭; 勾选后整套老化目标循环 N 次
     "aging_loop_count": 1,
     "meter_unit": "N.m",          # 扭矩测试仪单位 (N.m / kgf.cm / lbf.in)
     "hold_s": 0.5,                # 控制器锁附OK后等待多少秒才允许反转
     "tighten_timeout_s": 10.0,    # 拧紧超时保护(秒)
     "auto_rev_s": 2.0},           # 反转拧松时间(秒)
]


def _num(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def _int(v, default=0):
    try:
        return int(float(v))
    except Exception:
        return default


def _migrate_calib_targets(s):
    txt = str(s.get("calib_targets") or "").strip()
    if txt:
        return txt
    old = str(s.get("auto_targets") or "").strip()
    if old:
        pairs = parse_target_pairs(old)
        if pairs:
            return ",".join(f"{t:g}" for t, _ in pairs)
    return f"{_num(s.get('target_torque'), 1.0):g}"


def _migrate_aging_targets(s):
    txt = str(s.get("aging_targets") or "").strip()
    if txt:
        return txt
    old = str(s.get("auto_targets") or "").strip()
    if old:
        return old
    return (f"{_num(s.get('target_torque'), 1.0):g}:"
            f"{max(1, _int(s.get('aging_count'), 100))}")


def _series_of(name):
    name = str(name or "").upper()
    for s in sorted(SERIES, key=len, reverse=True):
        if name.startswith(s):
            return s
    return ""


def normalize_model(m):
    name = str(m.get("name") or m.get("id") or "").strip()
    series = str(m.get("series") or _series_of(name)).strip().upper()
    # 精度按极对数默认: 一对极 7.5%, 二对极 5%; 也可手动填写
    pp = _int(m.get("pole_pairs"), 0)
    acc = _num(m.get("accuracy_pct"), 0.0)
    if acc <= 0:
        acc = 7.5 if pp == 1 else 5.0
    # 无内置型号库: 极对数/减速比/编号不再有默认值, 由用户填写
    return {
        "series": series or _series_of(name) or "AF",
        "name": name,
        "code": str(m.get("code") if m.get("code") not in (None, "") else "").strip(),
        "min_torque": _num(m.get("min_torque"), 0.1),
        "max_torque": _num(m.get("max_torque"), 1.0),
        "speed": _int(m.get("speed"), 0),
        "pole_pairs": pp,
        "gear_ratio": _num(m.get("gear_ratio"), 1.0),
        "accuracy_pct": acc,
    }


def model_accuracy_pct(model):
    """型号精度%: 优先读保存值, 否则按极对数给(1对=7.5, 2对=5)"""
    acc = float((model or {}).get("accuracy_pct") or 0.0)
    if acc > 0:
        return acc
    pp = int((model or {}).get("pole_pairs") or 0)
    return 7.5 if pp == 1 else 5.0


def normalize_station(s):
    program = _int(s.get("program"), 0)
    program = max(0, min(15, program))
    return {
        "id": str(s.get("id") or s.get("name") or "").strip(),
        "name": str(s.get("name") or s.get("id") or "").strip(),
        "protocol": "RTU" if str(s.get("protocol", "TCP")).upper() == "RTU" else "TCP",
        "ip": str(s.get("ip") or "192.168.1.123"),
        "port": _int(s.get("port"), 502),
        "slave": _int(s.get("slave"), 1),
        "com": str(s.get("com") or "COM3"),
        "baud": _int(s.get("baud"), 115200),
        "parity": str(s.get("parity") or "N"),
        "stopbits": _int(s.get("stopbits"), 1),
        # ---- 2.0 多工作台 ----
        # workspace: 该站台是否作为一个并行工作台(最多 4 个)
        # meter_port/meter_baud: 该工作台的扭矩测试仪串口(每台一个 USB 虚拟串口)
        "workspace": bool(s.get("workspace", False)),
        "meter_port": str(s.get("meter_port") or s.get("meter_com") or "").strip(),
        "meter_baud": _int(s.get("meter_baud"), 19200),
        # 2.0.2: 站台归属的工位(工位下可挂多个站台, 运行时选一个用)
        "position_id": str(s.get("position_id") or "").strip(),
        # 控制器参数是否已由用户配置过(配过一次后, 2.0 启动时自动连接)
        "ctrl_configured": bool(s.get("ctrl_configured", False)),
        "model": str(s.get("model") or s.get("model_id") or "").strip(),
        "program": program,
        "target_torque": _num(s.get("target_torque"), 1.0),
        "tolerance_pct": _num(s.get("tolerance_pct"), 5.0),
        "calib_reps": _int(s.get("calib_reps"), 10),
        "calib_max_iter": _int(s.get("calib_max_iter"), 6),
        "calib_tol_pct": _num(s.get("calib_tol_pct"), 1.0),
        "calib_limit_pct": _num(s.get("calib_limit_pct"), 20.0),
        "calib_enabled": bool(s.get("calib_enabled", True)),
        "calib_mode": ("manual" if str(s.get("calib_mode") or "auto") == "manual"
                       else "auto"),
        "aging_mode": "time" if s.get("aging_mode") == "time" else "count",
        "test_reps": _int(s.get("test_reps"), 10),
        "aging_count": _int(s.get("aging_count"), 100),
        "cmk_targets": str(s.get("cmk_targets") or ""),
        "cmk_reps": _int(s.get("cmk_reps"), 30),
        "auto_limits": bool(s.get("auto_limits", True)),
        "fasten_timeout_s": _num(s.get("fasten_timeout_s"), 10),
        # 快速调试自动测试参数(电批控制器页用, 与自动化页不互通)
        "timed_fwd_s": _num(s.get("timed_fwd_s"), 3.0),
        "timed_rev_s": _num(s.get("timed_rev_s"), 2.0),
        "timed_cycles": _int(s.get("timed_cycles"), 10),
        "timed_mode": "time" if str(s.get("timed_mode", "count")).lower() == "time" else "count",
        # ---- 自动化测试参数 ----
        # 扭矩校准目标与老化目标分开保存; 旧版 auto_targets 自动拆成两份
        "calib_targets": _migrate_calib_targets(s),
        "aging_targets": _migrate_aging_targets(s),
        "aging_loop_enabled": bool(s.get("aging_loop_enabled", False)),
        "aging_loop_count": max(1, _int(s.get("aging_loop_count"), 1)),
        "meter_unit": (str(s.get("meter_unit") or "N.m")
                       if str(s.get("meter_unit") or "N.m") in ("N.m", "kgf.cm", "lbf.in")
                       else "N.m"),
        "hold_s": _num(s.get("hold_s"), 0.5),
        "tighten_timeout_s": _num(s.get("tighten_timeout_s"), 10.0),
        "auto_rev_s": _num(s.get("auto_rev_s"), 2.0),
        "timed_duration_min": _num(s.get("timed_duration_min"), 5.0),
    }


def normalize_position(p):
    """工位: 一台扭矩测试仪 + 一台电批控制器 的物理位置, 下挂若干「工作站台」。
    设备通讯参数在工位层, 测试参数在各站台上。"""
    p = p if isinstance(p, dict) else {}
    return {
        "id": str(p.get("id") or "").strip() or "P1",
        "name": str(p.get("name") or "").strip() or "工位",
        "meter_port": str(p.get("meter_port") or "").strip(),
        "meter_baud": _int(p.get("meter_baud"), 19200),
        "protocol": "RTU" if str(p.get("protocol") or "").upper() == "RTU" else "TCP",
        "ip": str(p.get("ip") or "192.168.1.123"),
        "port": _int(p.get("port"), 502),
        "slave": _int(p.get("slave"), 1),
        "com": str(p.get("com") or "COM3"),
        "baud": _int(p.get("baud"), 115200),
        "parity": str(p.get("parity") or "N"),
        "stopbits": _int(p.get("stopbits"), 1),
        "station_ids": [str(x) for x in (p.get("station_ids") or []) if str(x)],
        "active_station": str(p.get("active_station") or ""),
        "workspace": bool(p.get("workspace", True)),
        "ctrl_configured": bool(p.get("ctrl_configured", False)),
    }


def normalize(data):
    has_models_key = isinstance(data, dict) and "models" in data
    data = data if isinstance(data, dict) else {}
    old_version = _int(data.get("version"), 0)
    models = [normalize_model(m) for m in data.get("models", []) if isinstance(m, dict)]
    models = [m for m in models if m["name"]]
    # 型号库完全由用户维护: 即使缺少 models 字段也保持为空, 不再回退任何内置库
    series = [str(s).strip().upper() for s in data.get("series", []) if str(s).strip()]
    for m in models:
        if m["series"] not in series:
            series.append(m["series"])
    if not series:
        series = default_series()
    stations = [normalize_station(s) for s in data.get("stations", []) if isinstance(s, dict)]
    if not stations:
        stations = [normalize_station(s) for s in DEFAULT_STATIONS]
    if old_version < 6:
        # 旧版 auto_rev_s 是“拧松安全超时”(默认12s), 新版是“反转时间”(默认2s)。
        # 迁移时把旧的超时值归位, 避免升级后每颗螺丝反转12秒。
        for st in stations:
            if _num(st.get("auto_rev_s"), 0) >= 10:
                st["auto_rev_s"] = 2.0
    if old_version < 7:
        # 旧版「OK后等待」默认 3 秒, 新版默认 0.5 秒; 升级时把仍为旧默认值的站台归位
        for st in stations:
            if abs(_num(st.get("hold_s"), 0) - 3.0) < 1e-9:
                st["hold_s"] = 0.5
    if old_version < 8:
        # 2.0: 站台升级为“工作台”。升级时把第一个站台启用为工作台,
        # 保证打开 2.0 至少有一个可操作的工作台; 其余站台保持关闭, 由用户自行启用。
        if stations and not any(st.get("workspace") for st in stations):
            stations[0]["workspace"] = True
    positions = [normalize_position(p) for p in data.get("positions", [])
                 if isinstance(p, dict)]
    if old_version < 9:
        # 2.0.2: 「工作台」拆成两层: 工位(物理位置+设备) -> 工作站台(测试参数)。
        # 每个已启用的工作台生成一个同名工位, 原有站台挂到该工位下。
        for st in stations:
            if not st.get("workspace"):
                continue
            pid = "P_" + str(st.get("id") or (len(positions) + 1))
            if any(p["id"] == pid for p in positions):
                st["position_id"] = pid
                continue
            positions.append(normalize_position({
                "id": pid, "name": st.get("name") or "工位",
                "meter_port": st.get("meter_port"),
                "meter_baud": st.get("meter_baud"),
                "protocol": st.get("protocol"), "ip": st.get("ip"),
                "port": st.get("port"), "slave": st.get("slave"),
                "com": st.get("com"), "baud": st.get("baud"),
                "parity": st.get("parity"), "stopbits": st.get("stopbits"),
                "station_ids": [st.get("id")],
                "active_station": st.get("id"),
                "workspace": True,
                "ctrl_configured": st.get("ctrl_configured"),
            }))
            st["position_id"] = pid
    if stations and not positions:
        # 没有任何工位: 用第一个站台建一个, 保证总有可用工位
        st0 = stations[0]
        pid = "P_" + str(st0.get("id") or "1")
        positions.append(normalize_position({
            "id": pid, "name": st0.get("name") or "工位",
            "meter_port": st0.get("meter_port"), "meter_baud": st0.get("meter_baud"),
            "protocol": st0.get("protocol"), "ip": st0.get("ip"),
            "port": st0.get("port"), "slave": st0.get("slave"),
            "com": st0.get("com"), "baud": st0.get("baud"),
            "parity": st0.get("parity"), "stopbits": st0.get("stopbits"),
            "station_ids": [st0.get("id")], "active_station": st0.get("id"),
            "workspace": True, "ctrl_configured": st0.get("ctrl_configured"),
        }))
        st0["position_id"] = pid
    pids = {p["id"] for p in positions}
    for st in stations:
        if st.get("position_id") not in pids:
            st["position_id"] = positions[0]["id"] if positions else ""
    all_ids = {st["id"] for st in stations}
    for p in positions:
        ids = [st["id"] for st in stations if st.get("position_id") == p["id"]]
        p["station_ids"] = ids
        if p["active_station"] not in ids:
            # 方案库由所有工位共用: 当前方案允许直接引用库里已有的(可能归属
            # 其它工位的)同型号方案, 新工位识别型号后自动匹配时不丢选择
            if p["active_station"] not in all_ids:
                p["active_station"] = ids[0] if ids else ""
        # 兼容旧字段: 工位是否启用同步到它下面的站台
        for st in stations:
            if st.get("position_id") == p["id"]:
                st["workspace"] = bool(p.get("workspace", True))
    names = {m["name"] for m in models}
    for st in stations:
        if st["model"] not in names:
            # 型号库为空时站台型号置空, 等用户录入型号后再选择
            st["model"] = sort_models(models)[0]["name"] if models else ""
    return {"version": DATA_VERSION, "series": series,
            "models": sort_models(models), "stations": stations,
            "positions": positions}


def load(path):
    """读取型号库(models.json, 可直接编辑) 与站台库(stations.json)。
    models.json 不存在时生成一个空型号库(仅含默认系列标签); 之后以文件内容为准。"""
    data_path = os.path.abspath(path)
    raw = {}
    if os.path.exists(data_path):
        try:
            with open(data_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    mf = _load_models_file(models_path(data_path))
    if mf is None:
        # 首次运行: 生成空型号库(默认系列标签, 无型号), 由用户手动录入
        mf = {"models": default_models(), "series": default_series()}
        save_models(models_path(data_path), mf["models"], mf["series"])
    data = normalize({
        "version": raw.get("version", 0),
        "series": mf["series"],
        "models": mf["models"],
        "stations": raw.get("stations") or DEFAULT_STATIONS,
        "positions": raw.get("positions") or [],
    })
    if not os.path.exists(data_path):
        save(data_path, data)
    return data


def save(path, data):
    """保存: 型号库写 models.json, 站台/工位写 stations.json"""
    data = normalize(data)
    data_path = os.path.abspath(path)
    save_models(models_path(data_path), data["models"], data.get("series"))
    obj = {"version": DATA_VERSION, "series": data["series"],
           "positions": data["positions"],
           "stations": data["stations"]}
    backup_file(data_path)
    folder = os.path.dirname(data_path)
    try:
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, data_path)
    except Exception:
        with open(data_path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
    return data


def find_model(data, name):
    for m in data.get("models", []):
        if m["name"] == name:
            return m
    return None


def find_station(data, station_id):
    for s in data.get("stations", []):
        if s.get("id") == station_id:
            return s
    return None


def target_in_range(model, target):
    if not model:
        return False
    return model["min_torque"] - 1e-9 <= float(target) <= model["max_torque"] + 1e-9


def torque_range_text(model):
    if not model:
        return "-"
    return f"{model['min_torque']:g} ~ {model['max_torque']:g} N.m"


# ---------------- 扭矩测试仪量程 / 校准有效区间 ----------------
KGFCM_TO_NM = 0.0980665
# 校准点位: 取电批型号扭矩范围(上限-下限)的 10/25/50/75/90%;
# 跨度很窄时降为 10/50/90% 三点(一定包含高扭矩端, 高扭矩受电源功率影响最需要校准)
CALIB_PCTS_5 = (0.10, 0.25, 0.50, 0.75, 0.90)
CALIB_PCTS_3 = (0.10, 0.50, 0.90)


def meter_full_scale_nm(meter_model):
    """按扭矩测试仪型号换算满量程(N·m)。HP-xxx 中的 xxx 是 kgf·cm 满量程,
    例如 HP-100 -> 100 kgf·cm ≈ 9.81 N·m。型号未识别返回 None。"""
    name = str(meter_model or "").strip().upper()
    if name.startswith("HP-"):
        name = name[3:]
    try:
        v = float(name)
    except Exception:
        return None
    if v <= 0:
        return None
    return round(v * KGFCM_TO_NM, 6)


def suggest_target(model):
    """按电批型号扭矩范围给出建议目标扭矩: 取范围 60% 处(常用工况).
    型号范围无效时返回 0, 由调用方保持原值。"""
    lo = float((model or {}).get("min_torque") or 0.0)
    hi = float((model or {}).get("max_torque") or 0.0)
    if hi <= 0:
        return 0.0
    if lo >= hi:
        return round(hi, 3)
    return round(lo + (hi - lo) * 0.6, 3)


def calib_plan(model, meter_model, manual_points=None):
    """扭矩校准计划(有效区间 + 点位)。

    自动模式: 有效区间 = [max(型号下限, 20%FS), min(型号上限, 80%FS)],
    下限避开仪表零点附近、上限留出 20% 余量; 区间内取 10/25/50/75/90% 五点,
    区间过窄(上限 < 2×下限)时降为 25/50/75% 三点。
    手动模式: 直接使用用户填写的校准点(manual_points), 只做仪表量程硬限制
    (不得小于 2%FS、不得大于 95%FS), 至少 2 点才能拟合。
    返回 {"error": 文本} 表示不能校准; 否则返回 fs/lo/hi/points/notes 等。"""
    fs = meter_full_scale_nm(meter_model)
    if not fs:
        return {"error": "扭矩测试仪型号未识别, 无法确定量程, 不能进行扭矩校准"}
    lo_m = float((model or {}).get("min_torque") or 0.0)
    hi_m = float((model or {}).get("max_torque") or 0.0)
    manual = sorted({round(float(p), 4) for p in (manual_points or [])
                     if float(p) > 0})
    if manual:
        if len(manual) < 2:
            return {"error": "手动模式的校准点至少需要 2 个(建议 3~5 个)"}
        low_lim, high_lim = 0.02 * fs, 0.95 * fs
        bad = [p for p in manual if p < low_lim - 1e-9 or p > high_lim + 1e-9]
        if bad:
            return {"error": (
                "手动校准点 " + ", ".join(f"{p:g}" for p in bad)
                + f" N.m 超出测试仪可用量程({low_lim:.3g} ~ {high_lim:.3g} N.m)")}
        notes = [f"手动模式: 按设定的 {len(manual)} 个校准点执行"]
        if hi_m and manual[-1] > hi_m + 1e-9:
            notes.append(f"校准点 {manual[-1]:g} N.m 超出型号标称上限 {hi_m:g} N.m")
        return {"fs": fs, "lo": manual[0], "hi": manual[-1],
                "points": manual, "three": len(manual) <= 3, "notes": notes,
                "manual": True, "model_lo": lo_m, "model_hi": hi_m}
    # 取点区间 = 电批型号扭矩范围(下限~上限): 校准必须覆盖这台电批真正会用到的高扭矩,
    # 仪表量程只作为物理上限(不超过 95%FS、不低于 2%FS), 不参与收缩取点范围。
    lo_lim, hi_lim = 0.02 * fs, 0.95 * fs
    hi = min(hi_m, hi_lim) if hi_m > 0 else hi_lim
    lo = max(lo_m, lo_lim) if lo_m > 0 else max(0.1 * hi, lo_lim)
    if hi <= lo:
        return {"error": (
            f"型号扭矩范围 {lo_m:g} ~ {hi_m:g} N.m 超出测试仪量程 {fs:g} N.m"
            f"(可用 {lo_lim:.3g} ~ {hi_lim:.3g}), 无法校准, 请换大量程测试仪")}
    notes = []
    if lo_m <= 0:
        notes.append(f"型号未填扭矩下限, 从上限的 10%({lo:.4g} N.m)开始取点")
    elif lo_m < lo_lim - 1e-9:
        notes.append(f"型号下限 {lo_m:g} N.m 低于测试仪 2%FS, "
                     f"从 {lo:.4g} N.m 开始取点")
    if hi_m > hi + 1e-9:
        notes.append(f"型号上限 {hi_m:g} N.m 超出测试仪可用量程, "
                     f"只校准到 {hi:.4g} N.m(95%FS)")
    if hi < 0.2 * fs:
        notes.append(f"型号扭矩整体低于测试仪 20%FS({0.2 * fs:.3g} N.m), "
                     f"相对误差会偏大, 建议换小量程测试仪")
    span = hi - lo
    three = (span / hi) < 0.2 if hi else False
    pcts = CALIB_PCTS_3 if three else CALIB_PCTS_5
    points = [round(lo + span * p, 4) for p in pcts]
    if three:
        notes.append("扭矩跨度较窄(不足上限的 20%), 校准点降为 10/50/90% 三点"
                     "(保留高扭矩端点)")
    return {"fs": fs, "lo": round(lo, 4), "hi": round(hi, 4),
            "points": points, "three": three, "notes": notes,
            "manual": False, "model_lo": lo_m, "model_hi": hi_m}


def five_points(low, high):
    """线性补偿校准默认5点: 下限、20%、50%、80%、上限"""
    low = float(low)
    high = float(high)
    if high <= low:
        high = low + 1.0
    rng = high - low
    return [round(low, 4), round(low + rng * 0.2, 4), round(low + rng * 0.5, 4),
            round(low + rng * 0.8, 4), round(high, 4)]


def parse_targets(text):
    vals = []
    for part in str(text or "").replace("，", ",").replace(";", ",").replace(" ", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            vals.append(float(part))
        except Exception:
            pass
    return vals


def parse_target_pairs(text):
    """解析自动化目标列表 "0.6:1000, 0.9:5000" -> [(0.6, 1000), (0.9, 5000)]。
    也兼容只写目标 "0.6,0.9" (次数取 default_count)。"""
    pairs = []
    for part in str(text or "").replace("，", ",").replace("；", ",").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            t_txt, c_txt = part.split(":", 1)
        elif "：" in part:
            t_txt, c_txt = part.split("：", 1)
        else:
            t_txt, c_txt = part, ""
        try:
            target = float(t_txt.strip())
        except Exception:
            continue
        try:
            count = int(float(c_txt.strip()))
        except Exception:
            count = 0
        pairs.append((target, count))
    return pairs


def format_target_pairs(pairs):
    """[(0.6, 1000), (0.9, 5)] -> "0.6:1000,0.9:5" """
    return ",".join(f"{float(t):g}:{int(c)}" for t, c in (pairs or []))

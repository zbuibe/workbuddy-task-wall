#!/usr/bin/env python3
"""WorkBuddy 任务监控墙（只读外挂，跨平台、零第三方依赖）。

把 WorkBuddy 当前并行运行的任务渲染成一块"监控电视墙"：左侧近期会话栏，
右侧按活动任务数自适应铺满的宫格；点击放大、悬停放大（>=4 个任务）、
右键关闭，并可一键跳回对应对话继续聊。

数据来源（全部只读，不修改 WorkBuddy 任何文件）：
  1) <wb-home>/<userId>/sidebar-list-snapshot.json  -> 任务标题/状态/工作目录
  2) <wb-home>/projects/**/<conversationId>.jsonl   -> 对话与工具调用明细

<wb-home> 解析优先级：命令行 --wb-home > 环境变量 WORKBUDDY_HOME > ~/.workbuddy

用法：
  python task_wall.py --check                 # 自检：确认数据源是否就绪
  python task_wall.py                         # 启动，本机 http://127.0.0.1:8765
  python task_wall.py --host 0.0.0.0          # 手机同局域网访问
  python task_wall.py --port 9000             # 换端口
  python start.py                             # 推荐：后台静默启动（见 start.py）
"""
import os
import sys
import json
import glob
import time
import socket
import datetime
import argparse
import threading
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ============================ 可配置项 ============================
# 这些是本脚本所有"本机相关"或"可调"的值，集中在此，便于覆盖与打包。
DEFAULT_HOST = "127.0.0.1"           # 默认只监听本机；手机访问用 0.0.0.0
DEFAULT_PORT = 8765                  # 默认端口；被占用时可用 --port 换
DEFAULT_CACHE_TTL = 0.5              # 服务端缓存秒数：高频轮询复用同一份数据（新鲜度与CPU的平衡点）
DEFAULT_POLL_MS = 150                # 前端轮询间隔（毫秒）
DEFAULT_TAIL_KB = 384                # 每次只读 jsonl 尾部 KB，避免扫大文件
DEFAULT_EVENT_LIMIT = 24             # 每张卡片取用的事件条数（前端按窗口高度裁切显示）
DEFAULT_SIDEBAR_RECENT = 16          # 左侧栏近期会话条数
DEFAULT_HOT_SECONDS = 120            # jsonl 最近写入多少秒内视为活动（补足快照滞后）
HOVER_MIN = 4                        # 活动任务数 >= 此值才启用悬停放大
DEEPLINK_SCHEME = "workbuddy://chat/"  # 跳回对话的 URL 协议（WorkBuddy 原生支持）

# ---- Strata 本地模型监控（可选数据源；不配置或取不到数时自动跳过）----
STRATA_ENV_URL = "STRATA_MONITOR_URL"    # 例 http://<Strata机器IP>:18500
STRATA_ENV_KEY = "STRATA_MONITOR_KEY"    # Strata 的 API key（/status 与 /metrics 需要）
STRATA_CACHE_TTL = 2.0                  # Strata 指标抓取缓存秒数

STATE_LABEL = {
    "working": "进行中", "pending": "待处理", "idle": "空闲",
    "completed": "已完成", "failed": "失败", "planning": "规划中",
}
ACTIVE_STATES = {"working", "pending"}

# ============================ 运行时状态 ============================
WB_HOME = ""                         # 由 main() 解析后写入
INDEX = {}                           # conversationId -> jsonl 路径
CACHE_TTL = DEFAULT_CACHE_TTL
TAIL_BYTES = DEFAULT_TAIL_KB * 1024
EVENT_LIMIT = DEFAULT_EVENT_LIMIT
SIDEBAR_RECENT = DEFAULT_SIDEBAR_RECENT
HOT_SECONDS = DEFAULT_HOT_SECONDS
_cache = {"at": 0.0, "data": None}

# ---- 多机上报（中央墙接收其他 PC 推送的任务摘要；推送模型，远端跑 reporter.py）----
PEER_STALE = 15                     # 超过此秒数未上报视为离线
_peers = {}                         # machine -> {"data": dict, "seen": float}
MACHINE_LABEL = socket.gethostname()  # 本机标识，可由 --machine-label 覆盖

# ---- Strata 数据源运行时状态 ----
STRATA_URL = ""            # 例 http://<Strata机器IP>:18500
STRATA_KEY = ""
STRATA_TIMEOUT = 2.5
_strata_cache = {"at": 0.0, "data": None}
_strata_lock = threading.Lock()
# 绕过系统代理直连局域网设备（沙箱/办公网常配 HTTP_PROXY 导致误报不可达）
_strata_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ============================ 路径解析 ============================
def resolve_wb_home(explicit=None):
    """按优先级解析 WorkBuddy 数据目录，返回 (路径, 来源说明)。"""
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit)), "命令行 --wb-home"
    env = os.environ.get("WORKBUDDY_HOME")
    if env:
        return os.path.abspath(os.path.expanduser(env)), "环境变量 WORKBUDDY_HOME"
    return os.path.join(os.path.expanduser("~"), ".workbuddy"), "默认 ~/.workbuddy"


def projects_dir():
    return os.path.join(WB_HOME, "projects")


def snapshot_glob():
    return os.path.join(WB_HOME, "*", "sidebar-list-snapshot.json")


# ============================ 数据采集 ============================
def cached_collect():
    """TTL 缓存包装：距上次采集不足 CACHE_TTL 秒则直接返回缓存。"""
    now = time.time()
    if _cache["data"] is None or (now - _cache["at"]) >= CACHE_TTL:
        _cache["data"] = collect()
        _cache["at"] = now
    return _cache["data"]


def build_index():
    idx = {}
    for p in glob.glob(os.path.join(projects_dir(), "**", "*.jsonl"), recursive=True):
        cid = os.path.splitext(os.path.basename(p))[0]
        idx.setdefault(cid, p)
    return idx


def hot_candidates():
    """返回近期写入的 conversationId 集合。

    用 os.scandir 按目录批量取 stat，避免对几百个文件逐个 getmtime（后者实测 ~700ms）。
    只扫描 projects 下各会话目录本身的文件，命中率与全量一致但快一个数量级。
    """
    out = {}
    now = time.time()
    base = projects_dir()
    if not os.path.isdir(base):
        return out
    try:
        with os.scandir(base) as dirs:
            for d in dirs:
                if not d.is_dir():
                    continue
                try:
                    with os.scandir(d.path) as files:
                        for f in files:
                            if not f.name.endswith(".jsonl"):
                                continue
                            try:
                                mt = f.stat().st_mtime
                            except Exception:
                                continue
                            if now - mt <= HOT_SECONDS:
                                out[os.path.splitext(f.name)[0]] = mt
                except Exception:
                    continue
    except Exception:
        pass
    return out


def latest_snapshot():
    files = glob.glob(snapshot_glob())
    if not files:
        return None, None
    f = max(files, key=os.path.getmtime)
    try:
        return json.load(open(f, encoding="utf-8")), f
    except Exception:
        return None, f


def msg_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                t = b.get("text") or b.get("content")
                if t:
                    parts.append(str(t))
        return "\n".join(parts)
    return ""


def read_conversation(cid, limit=None):
    """只读文件尾部，避免每次扫描整份大 jsonl（有的高达几十 MB）。"""
    limit = limit or EVENT_LIMIT
    path = INDEX.get(cid)
    if not path or not os.path.exists(path):
        return [], 0
    events = []
    try:
        size = os.path.getsize(path)
        tail = min(size, TAIL_BYTES)
        with open(path, "rb") as fh:
            fh.seek(size - tail)
            raw = fh.read().decode("utf-8", "replace")
        lines = raw.splitlines()
        if tail < size and lines:            # 丢弃可能被截断的第一行
            lines = lines[1:]
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            t = o.get("type")
            if t == "message":
                txt = msg_text(o.get("content")).strip()
                if txt:
                    events.append({"kind": "message", "role": o.get("role", ""),
                                   "text": txt, "ts": o.get("timestamp")})
            elif t == "function_call":
                events.append({"kind": "tool", "role": "tool",
                               "text": o.get("name", ""), "ts": o.get("timestamp")})
            elif t == "reasoning":
                txt = msg_text(o.get("content")).strip()
                if txt:
                    events.append({"kind": "thinking", "role": "thinking",
                                   "text": txt, "ts": o.get("timestamp")})
    except Exception:
        pass
    return events[-limit:], os.path.getmtime(path)


def fmt_time(ms):
    """今天 → HH:MM；非今天 → MM-DD HH:MM（监控墙场景秒级无意义）。
    数据源 lastActivityAt 是完整 Unix 毫秒时间戳，日期信息完整。"""
    try:
        dt = datetime.datetime.fromtimestamp(ms / 1000)
        if dt.date() == datetime.date.today():
            return dt.strftime("%H:%M")
        return dt.strftime("%m-%d %H:%M")
    except Exception:
        return ""


def collect():
    snapshot, sf = latest_snapshot()
    items = snapshot["items"] if (snapshot and isinstance(snapshot.get("items"), list)) else []
    by_id = {it.get("id", ""): it for it in items}
    tasks = []
    added = set()

    def make_task(cid, it, state, activity_ms):
        events, _ = read_conversation(cid)
        return {
            "id": cid,
            "machine": MACHINE_LABEL,
            "title": (it or {}).get("title") or "(未命名任务)",
            "state": state,
            "stateLabel": STATE_LABEL.get(state, state),
            "lastActivityAt": fmt_time(activity_ms),
            "activityAt": activity_ms,
            "workspace": ((it or {}).get("space") or {}).get("name", ""),
            "events": events,
        }

    # 信号 1：快照明确标记的活动任务（稳定但约 2 分钟才落盘一次）
    for it in items:
        state = it.get("state")
        if state not in ACTIVE_STATES:
            continue
        cid = it.get("id", "")
        tasks.append(make_task(cid, it, state, it.get("lastActivityAt", 0)))
        added.add(cid)

    # 信号 2：jsonl 近期写入补漏——正在写的会话快照可能还标 idle，
    # 用 scandir 批量取 mtime（避免逐个 getmtime 的数百毫秒开销）。
    for cid, mt in hot_candidates().items():
        if cid in added:
            continue
        tasks.append(make_task(cid, by_id.get(cid), "working", int(mt * 1000)))
        added.add(cid)

    # 进行中优先，其次按最近活跃倒序（最新任务排第一，作为主格）
    tasks.sort(key=lambda t: (t["state"] != "working", -t["activityAt"]))

    # 左侧栏：近期活动会话（active 标记同样用双信号，与宫格一致）
    recent = []
    ordered = sorted(items, key=lambda x: (x.get("lastActivityAt") or 0),
                     reverse=True)[:SIDEBAR_RECENT]
    for it in ordered:
        st = it.get("state")
        cid = it.get("id", "")
        la = it.get("lastActivityAt") or 0
        recent.append({
            "id": cid,
            "title": it.get("title") or "(未命名任务)",
            "state": st,
            "stateLabel": STATE_LABEL.get(st, st or ""),
            "active": (st in ACTIVE_STATES) or (cid in added),
            "lastActivityAt": fmt_time(la),
            "lastActivityMs": la,  # 原始毫秒时间戳，供多机混排用
        })
    result = {
        "updatedAt": datetime.datetime.now().strftime("%H:%M:%S"),
        "snapshotAt": fmt_time(snapshot.get("savedAt", 0)) if snapshot else "",
        "snapshotFile": os.path.basename(sf) if sf else "",
        "tasks": tasks,
        "recent": recent,
        "indexSize": len(INDEX),
        "wbHome": WB_HOME,
        "hotSeconds": HOT_SECONDS,
    }
    # Strata 本地模型监控卡片（配置了才显示；放在最前面作为首卡）
    if STRATA_URL:
        s = strata_collect()
        if s:
            result["tasks"] = [s] + tasks
    return result


# ============================ Strata 本地模型数据源 ============================
def strata_fetch(path):
    """GET Strata 只读端点；带 Bearer key；失败抛异常由调用方处理。"""
    req = urllib.request.Request(STRATA_URL + path,
                                 headers={"Authorization": "Bearer " + STRATA_KEY})
    with _strata_opener.open(req, timeout=STRATA_TIMEOUT) as r:
        return json.load(r)


_strata_full_cache = {"at": 0.0, "data": None}
STRATA_FULL_TTL = 1.0


def strata_full():
    """供复刻监控页使用的完整数据包：/metrics + /v1/telemetry 合并。"""
    now = time.time()
    with _strata_lock:
        if _strata_full_cache["data"] and (now - _strata_full_cache["at"]) < STRATA_FULL_TTL:
            return _strata_full_cache["data"]
        try:
            m = strata_fetch("/metrics")
        except Exception as e:
            return {"ok": False, "error": str(e)}
        try:
            t = strata_fetch("/v1/telemetry")
        except Exception:
            t = {}
        data = {"ok": True, "metrics": m, "telemetry": t, "at": now}
        _strata_full_cache["data"] = data
        _strata_full_cache["at"] = now
        return data


def _pct(used, total):
    try:
        return round(100.0 * float(used) / float(total)) if total else 0
    except Exception:
        return 0


def _fmt_mem(v):
    """Strata 硬件字段单位是字节：>=1GB 显示 GB，否则 MiB。"""
    try:
        v = float(v)
    except Exception:
        return "?"
    if v >= 1024 ** 3:
        return "%.1f GB" % (v / 1024 ** 3)
    return "%.0f MiB" % (v / 1024 ** 2)


def strata_collect():
    """抓取 Strata /metrics 并转成监控墙卡片数据结构；取不到返回 None。

    卡片事件行（最新在前）：
      硬件：GPU 利用率/显存/温度/功耗、CPU、内存、磁盘
      推理：当前阶段、排队、tok/s、上下文占用、专家缓存、剩余显存
      请求：最近请求的耗时/token/解码速度
    """
    now = time.time()
    with _strata_lock:
        if _strata_cache["data"] is not None and (now - _strata_cache["at"]) < STRATA_CACHE_TTL:
            return _strata_cache["data"]
        try:
            m = strata_fetch("/metrics")
        except Exception:
            _strata_cache["data"] = None
            _strata_cache["at"] = now
            return None
        try:
            hw = m.get("hardware") or {}
            hwst = m.get("hardware_static") or {}
            live = m.get("live") or {}
            eng = m.get("engine") or {}
            totals = m.get("totals") or {}
            reqs = m.get("requests") or []

            events = []

            def ev(kind, text):
                events.append({"kind": kind, "role": "", "text": text, "ts": now * 1000})

            # --- 硬件 ---
            gpu_name = hwst.get("gpu_name") or "GPU"
            if hw.get("gpu_util") is not None:
                ev("message", "GPU 利用率 %s%% · %s" % (hw.get("gpu_util"), gpu_name))
            if hw.get("gpu_mem_used") is not None:
                ev("message", "显存 %s / %s" % (
                    _fmt_mem(hw.get("gpu_mem_used")), _fmt_mem(hw.get("gpu_mem_total"))))
            if hw.get("gpu_temp") is not None:
                ev("message", "GPU 温度 %s°C · 功耗 %s / %s W" % (
                    hw.get("gpu_temp"), hw.get("gpu_power"), hw.get("gpu_power_limit")))
            if hw.get("cpu") is not None:
                ev("message", "CPU %s%% · 内存 %s / %s" % (
                    hw.get("cpu"), _fmt_mem(hw.get("ram_used")), _fmt_mem(hw.get("ram_total"))))
            # --- 推理 ---
            st = live.get("state") or "unknown"
            phase = live.get("phase")
            if st == "idle":
                ev("message", "引擎空闲 · 无排队请求")
            else:
                ev("message", "引擎%s · 排队 %s%s" % (
                    st, live.get("queued", 0), " · " + str(phase) if phase else ""))
            if live.get("tok_s") is not None:
                ev("message", "解码 %s tok/s（均值 %s）" % (
                    live.get("tok_s"), live.get("tok_s_mean")))
            if live.get("prefill_tok_s_mean") is not None:
                ev("message", "预填充 %s tok/s" % live.get("prefill_tok_s_mean"))
            ctx = eng.get("context") or eng.get("max_context")
            if ctx:
                ev("thinking", "上下文上限 %s tokens" % ctx)
            if eng.get("expert_cache_mib") is not None:
                ev("thinking", "专家缓存 %s MiB · 剩余显存 %s MiB" % (
                    eng.get("expert_cache_mib"), eng.get("vram_free_mib")))
            # --- 请求 ---
            if reqs:
                r = reqs[-1]
                ev("tool", "最近请求 %.1fs · 输入 %s → 输出 %s tokens · 解码 %s tok/s" % (
                    r.get("duration_s") or 0, r.get("prompt_tokens") or 0,
                    r.get("output_tokens") or 0,
                    round(r.get("decode_ms") and (r.get("output_tokens") / (r.get("decode_ms") / 1000.0)) or 0, 1)))
            if totals.get("requests"):
                ev("thinking", "累计 %s 次请求 · 输出 %s tokens · 复用 %s" % (
                    totals.get("requests"), totals.get("output_tokens"), totals.get("reused")))

            # --- 卡片摘要行 ---
            gpu_pct = _pct(hw.get("gpu_mem_used"), hw.get("gpu_mem_total"))
            summary_parts = []
            if hw.get("gpu_util") is not None:
                summary_parts.append("GPU %s%%" % hw.get("gpu_util"))
            if hw.get("gpu_temp") is not None:
                summary_parts.append("%s°C" % hw.get("gpu_temp"))
            summary_parts.append("显存 %s%%" % gpu_pct)
            if live.get("tok_s") is not None:
                summary_parts.append("%s tok/s" % live.get("tok_s"))
            sub = " · ".join(summary_parts)

            model = eng.get("model") or "strata"
            data = {
                "id": "strata-monitor",
                "kind": "strata",
                "title": "Strata 本地模型 · " + model,
                "state": "strata",
                "stateLabel": "引擎 " + str(st),
                "workspace": sub,
                "events": events[-DEFAULT_EVENT_LIMIT:],
                "sub": sub,
                "gpu_pct": gpu_pct,
                "req_total": totals.get("requests") or 0,
                # 卡片指标行用的原始值（前端直接渲染，不再解析文本）
                "m": {
                    "gpu_util": hw.get("gpu_util"),
                    "gpu_mem_used": hw.get("gpu_mem_used"),
                    "gpu_mem_total": hw.get("gpu_mem_total"),
                    "gpu_temp": hw.get("gpu_temp"),
                    "gpu_power": hw.get("gpu_power"),
                    "gpu_power_limit": hw.get("gpu_power_limit"),
                    "pcie_gen": hw.get("gpu_pcie_gen"),
                    "pcie_width": hw.get("gpu_pcie_width"),
                    "cpu": hw.get("cpu"),
                    "tok_s": live.get("tok_s") or hw.get("tok_s"),
                    "queued": live.get("queued"),
                    "phase": live.get("phase"),
                },
            }
            _strata_cache["data"] = data
            _strata_cache["at"] = now
            return data
        except Exception:
            _strata_cache["data"] = None
            _strata_cache["at"] = now
            return None


# ============================ 自检 ============================
def self_check():
    """输出数据源诊断，供首次安装时判断是否可正常运行。"""
    print("=== WorkBuddy 任务监控墙 · 自检 ===")
    print("Python      :", sys.version.split()[0])
    print("WB 主目录   :", WB_HOME)
    print("解析来源    :", CHECK_HOME_SOURCE)
    print("projects 目录:", projects_dir(), "->", "存在" if os.path.isdir(projects_dir()) else "缺失")
    snaps = glob.glob(snapshot_glob())
    print("快照文件    : 找到 %d 个" % len(snaps))
    if snaps:
        newest = max(snaps, key=os.path.getmtime)
        mt = datetime.datetime.fromtimestamp(os.path.getmtime(newest))
        print("  最新      :", os.path.basename(newest), "修改于", mt.strftime("%Y-%m-%d %H:%M:%S"))
        try:
            d = json.load(open(newest, encoding="utf-8"))
            items = d.get("items", [])
            dist = {}
            for it in items:
                s = it.get("state")
                dist[s] = dist.get(s, 0) + 1
            print("  任务状态  :", dist or "（items 为空或字段不同）")
        except Exception as e:
            print("  解析失败  :", e)
    idx = build_index()
    print("jsonl 索引  :", len(idx), "个会话文件")
    print("默认地址    : http://%s:%d" % (DEFAULT_HOST, DEFAULT_PORT))
    # Strata 数据源（可选）
    s_url = os.environ.get(STRATA_ENV_URL, "")
    if s_url:
        print("Strata 监控  :", s_url)
        try:
            h = strata_fetch("/health")
            print("  /health   :", h.get("status"), "·", h.get("model"), "· loaded =", h.get("loaded"))
        except Exception as e:
            print("  /health   : 取数失败 ->", e)
    ok = bool(snaps) and os.path.isdir(projects_dir()) and bool(idx)
    print("结论        :", "数据源就绪，可以启动 ✓" if ok
          else "数据源不齐 —— 请用 --wb-home 指定 WorkBuddy 数据目录后重试")
    return 0 if ok else 1


# ============================ 前端页面 ============================
# 内嵌单文件页面，零外部依赖。可配置项用占位符在输出时注入。
HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WorkBuddy 任务监控墙</title>
<style>
:root{--bg:#0d1117;--panel:#161b22;--line:#30363d;--fg:#e6edf3;--mut:#8b949e;
--working:#3fb950;--pending:#d29922;--idle:#6e7681;--side:224px}
*{box-sizing:border-box}html,body{height:100%}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.6 -apple-system,"Segoe UI",sans-serif;display:flex;flex-direction:row}
/* 左侧常驻会话栏 */
#side{flex:0 0 var(--side);width:var(--side);height:100vh;overflow-y:auto;border-right:1px solid var(--line);
background:#0b0f14;padding:12px 10px}
#side::-webkit-scrollbar{width:6px}#side::-webkit-scrollbar-thumb{background:#30363d;border-radius:3px}
.side-h{font-size:12px;color:var(--mut);padding:4px 8px 10px;display:flex;align-items:center;gap:6px}
.side-h b{color:var(--fg);font-weight:500}
.side-item{position:relative;display:block;text-decoration:none;padding:8px 10px 8px 16px;border-radius:7px;margin-bottom:3px;cursor:pointer;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:12.5px;color:var(--mut);border:1px solid transparent}
.side-item:hover{background:#161b22;color:var(--fg)}
.side-item.active{color:var(--fg);background:#161b22}
.side-item:before{content:"";position:absolute;left:6px;top:50%;transform:translateY(-50%);
width:6px;height:6px;border-radius:50%;background:transparent}
.side-item.working:before{background:var(--working);box-shadow:0 0 6px var(--working)}
.side-item.pending:before{background:var(--pending);box-shadow:0 0 6px var(--pending)}
.side-item .st{float:right;font-size:10px;color:var(--working);margin-left:6px}
.side-item.pending .st{color:var(--pending)}
.side-item .mc{float:right;font-size:9px;color:#58a6ff;border:1px solid #1f6feb;border-radius:4px;
 padding:0 4px;margin-left:6px;line-height:14px}
#main{flex:1 1 auto;min-width:0;height:100vh;display:flex;flex-direction:column}
header{flex:0 0 auto;display:flex;align-items:center;gap:12px;padding:12px 18px;border-bottom:1px solid var(--line)}
h1{font-size:15px;font-weight:500;margin:0}
.meta{margin-left:auto;color:var(--mut);font-size:12px}
.grid{flex:1 1 auto;min-height:0;display:grid;gap:12px;padding:16px}
.grid.solo{grid-template-columns:1fr;grid-template-rows:1fr}
.card{position:relative;display:flex;flex-direction:column;border:1px solid var(--line);border-radius:10px;background:var(--panel);
padding:14px 16px;cursor:pointer;overflow:hidden;min-height:0;min-width:0}
.card:hover{border-color:var(--working)}
.card.working{border-left:3px solid var(--working)}
.card.pending{border-left:3px solid var(--pending)}
.card.strata{border-left:3px solid #58a6ff}
.badge.strata{color:#58a6ff}
.ev .ln.strata{border-color:#58a6ff}
/* Strata 卡片：核心指标行 + 事件流 */
.strata-metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin:10px 0 4px;flex:0 0 auto}
.strata-metrics .sm{background:#11161c;border:1px solid var(--line);border-radius:7px;padding:7px 9px;min-width:0}
.strata-metrics .sm .k{font-size:10px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.strata-metrics .sm .v{font-size:15px;font-weight:600;margin-top:2px;white-space:nowrap;font-variant-numeric:tabular-nums}
.strata-metrics .sm .v small{font-size:10px;font-weight:400;color:var(--mut);margin-left:2px}
.strata-metrics .sm.hot .v{color:#f0883e}
.strata-metrics .sm.ok .v{color:var(--working)}
/* Strata 卡片标题行右侧的"监控台"按钮 */
.strata-dash{position:absolute;top:12px;right:12px;font-size:11px;color:#58a6ff;border:1px solid #58a6ff;
border-radius:6px;padding:3px 9px;background:none;cursor:pointer;z-index:2}
.strata-dash:hover{background:rgba(88,166,255,.12)}
.badge{display:inline-block;font-size:11px;padding:2px 8px;border-radius:10px;background:#21262d;align-self:flex-start}
.badge.working{color:var(--working)}.badge.pending{color:var(--pending)}
.mchip{display:inline-block;font-size:10px;color:var(--mut);border:1px solid var(--line);border-radius:8px;
padding:1px 7px;margin-left:6px;vertical-align:1px}
.peer-off{color:var(--pending)}
.title{font-size:14px;font-weight:500;margin:8px 0 4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:0 0 auto}
.sub{color:var(--mut);font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:0 0 auto}
/* 事件流占满剩余高度：无滚动条，框多大显示多少行；
   事件已倒序（最新在前），从顶部开始排，超出高度的旧内容从底部裁掉 */
.ev{flex:1 1 auto;min-height:0;margin-top:8px;overflow:hidden;display:flex;flex-direction:column;gap:2px}
.ev .ln{font-size:11.5px;line-height:1.45;color:var(--mut);padding:3px 7px;border-left:2px solid var(--line);
background:#11161c;border-radius:0 4px 4px 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:0 0 auto}
.ev .ln.message{border-color:var(--working)}
.ev .ln.tool{border-color:var(--pending)}
.ev .ln.thinking{border-color:var(--idle);opacity:.75}
.ev .ln.strata{border-color:#58a6ff}
.ev .ln b{color:var(--fg);font-weight:500}
.ev .who{font-size:10px;color:var(--mut);opacity:.7;margin-right:6px}
.empty{padding:40px;text-align:center;color:var(--mut)}
/* 放大层只覆盖右侧主区，左侧会话栏始终露出可交互 */
#overlay{display:none;position:fixed;left:var(--side);top:0;right:0;bottom:0;
background:rgba(13,17,23,.985);z-index:10;padding:28px;overflow:auto}
#overlay.on{display:block}
.ov-head{display:flex;align-items:center;gap:12px;border-bottom:1px solid var(--line);padding-bottom:12px}
.ov-title{font-size:18px;font-weight:500}
.ov-open{cursor:pointer;border:1px solid var(--working);color:var(--working);border-radius:6px;padding:4px 12px;text-decoration:none;font-size:12px;background:none}
.ov-close{margin-left:auto;cursor:pointer;border:1px solid var(--line);border-radius:6px;padding:4px 12px}
.ov-body{margin-top:16px}
#ovFrame{display:none;position:absolute;left:0;top:64px;right:0;bottom:0;width:100%;height:calc(100% - 64px);border:0;background:#fff}
.line{padding:8px 12px;border-left:2px solid var(--line);margin-bottom:8px;white-space:pre-wrap;word-break:break-word}
.line.message{border-color:var(--working)}.line.tool{border-color:var(--pending)}
.line.thinking{border-color:var(--idle);color:var(--mut)}
.who{font-size:11px;color:var(--mut);display:block;margin-bottom:2px}
</style></head><body>
<aside id="side"><div class="side-h">近期会话 · <b id="sideCnt">0</b></div><div id="sideList"></div></aside>
<div id="main">
<header><h1>WorkBuddy 任务监控墙</h1>
<div class="meta"><span id="tick"></span> · 活动 <b id="cnt">0</b><span id="peerInfo"></span> · <span id="hint">点击锁定 / 右键关闭</span></div></header>
<div class="grid" id="grid"></div>
</div>
<div id="overlay" onclick="forceClose()" oncontextmenu="event.preventDefault();forceClose()" onmouseleave="if(!locked)closeOv()">
<div class="ov-head" onclick="event.stopPropagation()" oncontextmenu="event.preventDefault();forceClose()">
<span class="ov-title" id="ovTitle"></span><span class="badge" id="ovBadge"></span>
<a class="ov-open" id="ovOpen" href="#" onclick="event.stopPropagation()">在 WorkBuddy 中打开 ↗</a>
<button class="ov-open" id="ovDash" style="display:none" onclick="event.stopPropagation();openDash()">打开监控台 ↗</button>
<span class="ov-close" onclick="forceClose()">关闭</span></div>
<div class="ov-body" id="ovBody" onclick="event.stopPropagation()" oncontextmenu="event.preventDefault();forceClose()"></div>
<iframe id="ovFrame" style="display:none" frameborder="0"></iframe></div>
<script>
let DATA={tasks:[]},locked=false,hoverTimer=null;
const HOVER_MIN=__HOVER_MIN__; /* 仅当活动任务数 >= 此值时启用悬停放大 */
const DEEPLINK='__DEEPLINK__';
const STRATA_URL='__STRATA_URL__'; /* Strata 监控台地址；空则不显示入口 */
function esc(s){return (s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
/* 侧栏骨架只在条数变化时重建，之后只更新文本与链接，hover 不被打断 */
let sideBuilt=-1;
function renderSide(){
 const sl=document.getElementById('sideList');
 const recent=DATA.recent||[];
 document.getElementById('sideCnt').textContent=recent.length;
 if(recent.length!==sideBuilt){
  sideBuilt=recent.length;
  sl.innerHTML=recent.map((t,i)=>
   '<a class="side-item" data-i="'+i+'" href="#"><span class="st"></span><span class="mc"></span><span class="tt"></span></a>').join('');
 }
 Array.from(sl.children).forEach((a,i)=>{
  const t=recent[i];if(!t)return;
  const act=(DATA.tasks||[]).some(x=>x.id===t.id);
  a.className='side-item '+t.state+(act?' active':'');
  const mc=a.querySelector('.mc');
  if(t.machine&&t.machine!==DATA.machine){
   mc.textContent=t.machine; mc.style.display='';
   a.href='#'; a.title=t.title+'\n（'+t.machine+' 上的会话，本机无法直接打开）';
  }else{
   mc.style.display='none';
   a.href=DEEPLINK+encodeURIComponent(t.id);
   a.title=t.title+'\n点击在 WorkBuddy 中打开';
  }
  a.querySelector('.st').textContent=t.active?(t.state==='working'?'进行中':'待处理'):'';
  a.querySelector('.tt').textContent=t.title;
 });
}
/* 纯数字 grid-row/grid-column 定位，不依赖 grid-template-areas 命名区域。
   每个元素: [起始行, 起始列, 跨行数, 跨列数]，行/列均从 1 开始。 */
const CELLS={
 1:{r:1,c:1,x:[[1,1,1,1]]},
 2:{r:1,c:2,x:[[1,1,1,1],[1,2,1,1]]},
 3:{r:2,c:2,x:[[1,1,2,1],[1,2,1,1],[2,2,1,1]]},
 4:{r:2,c:2,x:[[1,1,1,1],[1,2,1,1],[2,1,1,1],[2,2,1,1]]},
 5:{r:2,c:3,x:[[1,1,2,1],[1,2,1,1],[1,3,1,1],[2,2,1,1],[2,3,1,1]]},
 6:{r:2,c:3,x:[[1,1,1,1],[1,2,1,1],[1,3,1,1],[2,1,1,1],[2,2,1,1],[2,3,1,1]]}
};
const MIN_CARD_W=280; /* 单卡最小可读宽度：窗口变窄时据此减少列数 */
let gridKey='';
/* 由任务数 + 可用宽度算布局；宽度不足自动减列。返回 {r,c,x} */
function layoutOf(n,availW){
 const maxCols=Math.max(1,Math.floor((availW+12)/(MIN_CARD_W+12)));
 if(CELLS[n]&&CELLS[n].c<=maxCols)return CELLS[n];
 let cols=Math.min(maxCols,n<=9?3:n<=16?4:5);
 cols=Math.max(1,Math.min(cols,n));
 const rows=Math.ceil(n/cols),cells=[],last=n-(rows-1)*cols;
 for(let i=0;i<n;i++){
  const r=Math.floor(i/cols)+1,cc=i%cols+1;
  if(i===n-1&&last<cols)cells.push([r,cc,1,cols-last+1]);
  else cells.push([r,cc,1,1]);
 }
 return {r:rows,c:cols,x:cells};
}
function availW(){
 const g=document.getElementById('grid');
 return g.clientWidth||(window.innerWidth-224-32);
}
/* 骨架重建签名 = 任务数 + 列数 + 行数。
   只有签名变化才重建 DOM；轮询只改文本，窗口 resize 也只在布局真变了才重建。 */
function buildGrid(){
 const g=document.getElementById('grid');
 const n=DATA.tasks.length;
 if(n===0){
  const k='0|0|0';if(gridKey===k)return;gridKey=k;
  g.innerHTML='<div class="empty">当前没有进行中或待处理的任务</div>';return;
 }
 const L=layoutOf(n,availW());
 const key=n+'|'+L.c+'|'+L.r;
 if(key===gridKey)return;
 gridKey=key;
 g.style.gridTemplateColumns='repeat('+L.c+',minmax(0,1fr))';
 g.style.gridTemplateRows='repeat('+L.r+',minmax(0,1fr))';
 g.innerHTML=DATA.tasks.map((t,i)=>{
  const x=L.x[i];
  const sty='grid-row:'+x[0]+' / span '+x[2]+';grid-column:'+x[1]+' / span '+x[3]+';';
  /* 空骨架：只有结构，文本由 updateCards 填入。
     Strata 卡片额外带核心指标行与"监控台"按钮。 */
  const cls='card'+(t.kind==='strata'?' strata':'');
  const dash=t.kind==='strata'&&STRATA_URL?'<button class="strata-dash" data-dash="1">监控台 ↗</button>':'';
  const metrics=t.kind==='strata'?'<div class="strata-metrics" id="sm-'+i+'"></div>':'';
  return '<div class="'+cls+'" data-i="'+i+'" style="'+sty+'">'+dash+
   '<span class="badge"></span><span class="mchip"></span><div class="title"></div><div class="sub"></div>'+
   metrics+'<div class="ev"></div></div>'}).join('');
 document.querySelectorAll('.strata-dash').forEach(b=>{
  b.addEventListener('click',ev=>{ev.stopPropagation();openDash()});
 });
 document.querySelectorAll('.card').forEach(c=>{
  c.addEventListener('mouseenter',()=>{
   if(DATA.tasks.length<HOVER_MIN)return;
   clearTimeout(hoverTimer);
   hoverTimer=setTimeout(()=>{if(!locked)openOv(+c.dataset.i)},140);
  });
  /* 卡片 mouseleave 不关闭放大层：放大层盖住卡片时会触发它，之前导致秒关。
     悬停放大改由放大层自身 mouseleave 关闭。 */
  c.addEventListener('mouseleave',()=>{clearTimeout(hoverTimer)});
  c.addEventListener('click',()=>{clearTimeout(hoverTimer);locked=true;openOv(+c.dataset.i)});
 });
}
/* 每次轮询只更新文本节点：卡片 DOM 不动，hover 边框不会被打断。 */
function updateCards(){
 const g=document.getElementById('grid');
 document.getElementById('cnt').textContent=DATA.tasks.length;
 const hoverEnabled=DATA.tasks.length>=HOVER_MIN;
 document.getElementById('hint').textContent=hoverEnabled?'悬停放大 / 点击锁定 / 右键关闭':'点击锁定 / 右键关闭（<'+HOVER_MIN+' 不启用悬停）';
 DATA.tasks.forEach((t,i)=>{
  const c=g.querySelector('.card[data-i="'+i+'"]');if(!c)return;
  c.className='card '+(t.kind==='strata'?'strata':t.state);
  const b=c.querySelector('.badge');b.className='badge '+(t.kind==='strata'?'strata':t.state);b.textContent=t.stateLabel;
  const chip=c.querySelector('.mchip');
  if(chip){ chip.textContent=t.machine||''; chip.style.display=t.machine?'':'none'; }
  c.querySelector('.title').textContent=t.title;
  c.querySelector('.sub').textContent=t.kind==='strata'?t.sub:(t.workspace+' · '+(t.lastActivityAt||''));
  /* 事件倒序：最新在最上面；条数由服务端 EVENT_LIMIT 提供，超出卡片高度的旧行被裁掉 */
  const evs=t.events.slice().reverse().map(e=>{
   const who=e.kind==='tool'?'工具':e.kind==='thinking'?'思考':(e.role||'消息');
   const tm=e.ts?new Date(e.ts).toLocaleTimeString():'';
   const body=e.kind==='tool'?'调用 <b>'+esc(e.text)+'</b>':esc(e.text.slice(0,240));
   return '<div class="ln '+e.kind+'" title="'+esc(e.text.slice(0,500))+'">'+
    '<span class="who">'+esc(who)+(tm?' '+tm:'')+'</span>'+body+'</div>'}).join('');
  c.querySelector('.ev').innerHTML=evs||'<div class="ln">暂无活动记录</div>';
  /* Strata 卡片：刷新核心指标行（8 个小格，只改文本不动结构） */
  if(t.kind==='strata')updateStrataMetrics(i,t);
 });
}
/* Strata 指标行：利用率/显存/温度/功耗/速度/排队/PCIe/CPU */
function updateStrataMetrics(i,t){
 const box=document.getElementById('sm-'+i);if(!box)return;
 const m=t.m||{};
 const gb=v=>v==null?'—':(v/1073741824).toFixed(1);
 const cells=[
  {k:'GPU 利用率',v:m.gpu_util==null?'—':Math.round(m.gpu_util),u:'%',cls:m.gpu_util>85?'hot':'ok'},
  {k:'显存',v:gb(m.gpu_mem_used),u:'/ '+gb(m.gpu_mem_total)+' GB',cls:''},
  {k:'GPU 温度',v:m.gpu_temp==null?'—':Math.round(m.gpu_temp),u:'°C',cls:m.gpu_temp>80?'hot':'ok'},
  {k:'功耗',v:m.gpu_power==null?'—':Math.round(m.gpu_power),u:'W',cls:''},
  {k:'解码速度',v:m.tok_s==null?'—':Math.round(m.tok_s),u:'tok/s',cls:m.tok_s>0?'ok':''},
  {k:'排队',v:m.queued==null?'—':m.queued,u:m.queued>0?'个请求':'',cls:m.queued>0?'hot':''},
  {k:'PCIe',v:m.pcie_gen==null?'—':'Gen'+m.pcie_gen,u:'x'+(m.pcie_width||''),cls:''},
  {k:'CPU',v:m.cpu==null?'—':Math.round(m.cpu),u:'%',cls:m.cpu>85?'hot':''}
 ];
 if(box.children.length!==cells.length){
  box.innerHTML=cells.map(()=>'<div class="sm"><div class="k"></div><div class="v"></div></div>').join('');
 }
 Array.from(box.children).forEach((el,j)=>{
  const c=cells[j];
  el.className='sm '+(c.cls||'');
  el.querySelector('.k').textContent=c.k;
  el.querySelector('.v').innerHTML=esc(String(c.v))+(c.u?'<small>'+esc(c.u)+'</small>':'');
 });
}
function render(){
 renderSide();
 buildGrid();
 updateCards();
}
/* 窗口 resize：防抖后只在布局签名真的变化时才重建骨架 */
let resizeTimer=null;
window.addEventListener('resize',()=>{
 clearTimeout(resizeTimer);
 resizeTimer=setTimeout(()=>{buildGrid();updateCards()},150);
});
/* 鼠标移到左侧会话栏 -> 自动关闭放大的窗口 */
document.getElementById('side').addEventListener('mouseenter',()=>{
 if(document.getElementById('overlay').classList.contains('on')) forceClose();
});
function openOv(i){
 const t=DATA.tasks[i];if(!t)return;
 document.getElementById('ovTitle').textContent=t.title;
 const b=document.getElementById('ovBadge');b.textContent=t.stateLabel;b.className='badge '+t.state;
 const openBtn=document.getElementById('ovOpen');
 const dashBtn=document.getElementById('ovDash');
 const frame=document.getElementById('ovFrame');
 /* 普通任务：显示"在 WorkBuddy 中打开"，隐藏监控台按钮与 iframe */
 openBtn.style.display='';openBtn.href=DEEPLINK+encodeURIComponent(t.id);
 dashBtn.style.display='none';
 frame.style.display='none';frame.src='about:blank';
 if(t.kind==='strata'){
  /* Strata 卡片：放大层默认还是事件流，头部给"打开监控台"入口 */
  openBtn.style.display='none';
  if(STRATA_URL)dashBtn.style.display='';
 }
 document.getElementById('ovBody').innerHTML=t.events.length?t.events.slice().reverse().map(e=>
  '<div class="line '+e.kind+'"><span class="who">'+
  (e.kind==='tool'?'工具调用':e.kind==='thinking'?'思考':e.role||'状态')+
  ' · '+(e.ts?new Date(e.ts).toLocaleTimeString():'')+'</span>'+
  esc(e.text.slice(0,900))+'</div>').join(''):'<div class="empty">暂无活动记录</div>';
 document.getElementById('overlay').classList.add('on');
}
/* 在放大层内嵌 Strata 官方监控台（不跳新标签）。
   注意：必须自己打开 #overlay——按钮在卡片内且 stopPropagation，
   卡片的 click 不会触发 openOv，之前漏了这一步导致 iframe 加载了但层没开。 */
function openDash(){
 if(!STRATA_URL)return;
 const frame=document.getElementById('ovFrame');
 const body=document.getElementById('ovBody');
 document.getElementById('ovTitle').textContent='Strata 监控台';
 const b=document.getElementById('ovBadge');b.textContent='内嵌';b.className='badge strata';
 document.getElementById('ovOpen').style.display='none';
 document.getElementById('ovDash').style.display='none';
 body.style.display='none';
 frame.src=STRATA_URL+'/#monitor';
 frame.style.display='block';
 document.getElementById('overlay').classList.add('on'); /* 关键：打开放大层 */
 locked=true; /* 内嵌页里交互时不因鼠标移出而秒关 */
}
function closeOv(){if(locked)return;document.getElementById('overlay').classList.remove('on')}
function forceClose(){locked=false;const f=document.getElementById('ovFrame');f.src='about:blank';f.style.display='none';
 document.getElementById('ovBody').style.display='';document.getElementById('overlay').classList.remove('on')}
async function poll(){
 try{
  const r=await fetch('/api/data?_='+Date.now());
  DATA=await r.json();
  /* 每次只刷新文本：render 内部骨架按数量复用、文本节点就地更新，不重建卡片 DOM。 */
  document.getElementById('tick').textContent='快照 '+DATA.snapshotAt+' · 刷新 '+DATA.updatedAt;
  const pm=DATA.peersMeta||[];
  document.getElementById('peerInfo').textContent=pm.length?
   ' · 多机 '+pm.map(p=>p.machine+(p.online?'✓('+p.tasks+')':'✗')).join(' '):'';
  render()
 }catch(e){document.getElementById('tick').textContent='连接中断'}
}
poll();setInterval(poll,__POLL_MS__); /* 前端轮询；服务端 TTL 缓存兜底，实际读盘 <=1 次/秒 */
</script></body></html>"""


def render_html():
    """把可配置项注入前端占位符。"""
    return (HTML.replace("__HOVER_MIN__", str(HOVER_MIN))
               .replace("__DEEPLINK__", DEEPLINK_SCHEME)
               .replace("__STRATA_URL__", STRATA_URL)
               .replace("__POLL_MS__", str(DEFAULT_POLL_MS)))


# ============================ Strata Manager 复刻页 ============================
STRATA_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Strata 监控</title>
<style>
:root{--bg:#eef1f6;--card:#fff;--line:#e3e8ef;--fg:#1c2733;--mut:#7b8794;
--accent:#12b76a;--blue:#2f80ed;--amber:#f2a33c;--shadow:0 1px 3px rgba(16,24,40,.06)}
*{box-sizing:border-box}html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:13px/1.5 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:16px 20px 40px}
/* 顶部栏 */
.topbar{display:flex;align-items:center;gap:12px;background:var(--card);border:1px solid var(--line);
border-radius:12px;padding:10px 16px;margin-bottom:14px;box-shadow:var(--shadow)}
.topbar .logo{font-size:14px;font-weight:600;display:flex;align-items:center;gap:7px}
.topbar .model{color:var(--mut);font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.topbar .sp{margin-left:auto;display:flex;gap:8px}
.btn{border:1px solid var(--line);background:#fff;border-radius:8px;padding:5px 13px;font-size:12.5px;
color:var(--fg);cursor:pointer}
.btn:hover{background:#f6f8fa}
.btn.seg{background:#f2f4f7;border-color:transparent}
.btn.seg.on{background:#fff;border-color:var(--line);box-shadow:0 0 0 2px rgba(47,128,237,.12)}
/* 卡片通用 */
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow)}
/* 模型状态 */
.status{padding:16px 20px;margin-bottom:14px}
.status .hd{display:flex;align-items:center;gap:10px;font-size:14.5px;font-weight:600}
.dot{width:8px;height:8px;border-radius:50%;background:var(--accent);box-shadow:0 0 0 3px rgba(18,183,106,.15)}
.dot.idle{background:var(--mut);box-shadow:none}
.pill{font-size:11px;color:var(--accent);background:rgba(18,183,106,.1);border-radius:20px;padding:2px 10px;font-weight:500}
.pill.idle{color:var(--mut);background:#f0f2f5}
.status .row2{display:flex;align-items:center;margin-top:10px;color:var(--mut);font-size:12.5px}
.status .row2 .r{margin-left:auto;color:var(--fg);font-variant-numeric:tabular-nums}
.progress{height:5px;background:#eef1f5;border-radius:3px;margin-top:10px;overflow:hidden}
.progress i{display:block;height:100%;background:var(--accent);border-radius:3px;transition:width .4s}
/* 指标卡网格 */
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:14px}
@media(max-width:980px){.grid{grid-template-columns:repeat(2,1fr)}}
.metric{padding:14px 16px;min-height:150px;display:flex;flex-direction:column}
.metric .mh{display:flex;align-items:center;gap:7px;color:var(--mut);font-size:12px}
.metric .mh .ic{width:15px;height:15px;stroke:var(--mut);fill:none;stroke-width:1.7}
.metric .mh .rt{margin-left:auto;font-size:10.5px;color:#a3adba}
.metric .big{margin-top:12px;font-size:26px;font-weight:700;letter-spacing:-.5px;font-variant-numeric:tabular-nums}
.metric .big small{font-size:12px;font-weight:500;color:var(--mut);margin-left:3px}
.metric .note{color:var(--mut);font-size:11.5px;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.metric .note2{display:flex;gap:16px;color:var(--mut);font-size:11.5px;margin-top:8px}
.metric .note2 b{color:var(--fg);font-weight:600}
.spark{margin-top:auto;height:34px;width:100%}
.spark path{fill:none;stroke-width:1.6}
.spark .fill{opacity:.12;stroke:none}
/* 三小卡 */
.trio{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:14px}
.trio .card{padding:13px 18px}
.trio .lab{color:var(--mut);font-size:11.5px}
.trio .val{font-size:17px;font-weight:700;margin-top:4px;font-variant-numeric:tabular-nums}
/* 底部两栏 */
.bottom{display:grid;grid-template-columns:300px 1fr;gap:12px}
@media(max-width:980px){.bottom{grid-template-columns:1fr}}
.ctx{padding:18px}
.ctx h3,.reqs h3{margin:0 0 6px;font-size:14px}
.ring{width:150px;height:150px;margin:18px auto 6px;position:relative}
.ring svg{transform:rotate(-90deg)}
.ring .ctr{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center}
.ring .ctr b{font-size:22px;font-weight:700}
.ring .ctr span{color:var(--mut);font-size:11px}
.ctx .extra{color:var(--mut);font-size:11.5px;text-align:center}
.reqs{padding:16px 18px}
.reqs .rh{display:flex;align-items:center;margin-bottom:8px}
.reqs .rh h3{margin:0}
.reqs .rh .all{margin-left:auto;font-size:11.5px;color:var(--mut);border:1px solid var(--line);border-radius:16px;padding:3px 10px;background:#fff}
table{width:100%;border-collapse:collapse;font-size:12px}
th{color:var(--mut);font-weight:500;text-align:right;padding:7px 6px;border-bottom:1px solid var(--line);white-space:nowrap}
th:first-child,td:first-child{text-align:left}
td{padding:8px 6px;border-bottom:1px solid #f0f2f5;text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.st-badge{display:inline-block;font-size:10.5px;border-radius:5px;padding:1px 8px;background:#f0f2f5;color:var(--mut)}
.st-badge.ok{background:rgba(18,183,106,.1);color:var(--accent)}
.offline{padding:60px;text-align:center;color:var(--mut)}
</style></head><body>
<div class="wrap">
<div class="topbar">
 <span class="logo">⬡ 监控</span>
 <span class="model" id="modelLine">加载中…</span>
 <span class="sp">
  <button class="btn seg on" id="btnOv">概览</button>
  <button class="btn seg" id="btnDt">详细</button>
  <button class="btn" id="btnSnap">⬇ 保存快照</button>
 </span>
</div>

<div class="card status" id="statusCard">
 <div class="hd">模型状态 <span class="pill" id="stPill">—</span></div>
 <div class="row2"><span id="stPhase">—</span><span class="r" id="stGen">—</span></div>
 <div class="progress"><i id="stBar" style="width:0%"></i></div>
</div>

<div class="grid" id="metrics"></div>

<div class="trio">
 <div class="card"><div class="lab">启动以来的能耗</div><div class="val" id="energy">—</div></div>
 <div class="card"><div class="lab">GPU 风扇</div><div class="val" id="fan">—</div></div>
 <div class="card"><div class="lab">GPU 频率</div><div class="val" id="clock">—</div></div>
</div>

<div class="bottom">
 <div class="card ctx">
  <h3>上下文占用</h3>
  <div class="ring">
   <svg width="150" height="150" viewBox="0 0 150 150">
    <circle cx="75" cy="75" r="62" fill="none" stroke="#eef1f5" stroke-width="13"/>
    <circle id="ringArc" cx="75" cy="75" r="62" fill="none" stroke="#12b76a" stroke-width="13"
     stroke-linecap="round" stroke-dasharray="389.6" stroke-dashoffset="389.6"/>
   </svg>
   <div class="ctr"><b id="ctxPct">—</b><span id="ctxTok">—</span></div>
  </div>
  <div class="extra" id="ctxExtra">—</div>
 </div>
 <div class="card reqs">
  <div class="rh"><h3>最近请求</h3><span class="all" id="reqTotal">—</span></div>
  <table>
   <thead><tr><th>时间</th><th>状态</th><th>提示词</th><th>已复用</th><th>输出</th><th>词元/秒</th><th>显存命中率</th><th>时长</th></tr></thead>
   <tbody id="reqBody"></tbody>
  </table>
 </div>
</div>
</div>
<script>
const ICONS={
 speed:'<svg class="ic" viewBox="0 0 24 24"><path d="M12 20a8 8 0 1 1 8-8"/><path d="M12 12l4-4"/></svg>',
 gpu:'<svg class="ic" viewBox="0 0 24 24"><rect x="3" y="6" width="18" height="12" rx="2"/><circle cx="9" cy="12" r="2.4"/><path d="M15 9v6"/></svg>',
 mem:'<svg class="ic" viewBox="0 0 24 24"><path d="M4 7h16v10H4z"/><path d="M8 7v10M12 7v10M16 7v10"/></svg>',
 temp:'<svg class="ic" viewBox="0 0 24 24"><path d="M10 4a2 2 0 0 1 4 0v9a4 4 0 1 1-4 0z"/></svg>',
 power:'<svg class="ic" viewBox="0 0 24 24"><path d="M13 2L4 14h6l-1 8 9-12h-6z"/></svg>',
 pcie:'<svg class="ic" viewBox="0 0 24 24"><path d="M8 3v18M16 3v18M3 8h18M3 16h18"/></svg>',
 cpu:'<svg class="ic" viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4"/></svg>',
 disk:'<svg class="ic" viewBox="0 0 24 24"><ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6"/><path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/></svg>'
};
const METRICS=[
 {id:'speed', icon:'speed', label:'速度'},
 {id:'gpu',   icon:'gpu',   label:'GPU 负载'},
 {id:'mem',   icon:'mem',   label:'显存'},
 {id:'temp',  icon:'temp',  label:'GPU 温度'},
 {id:'power', icon:'power', label:'功率'},
 {id:'pcie',  icon:'pcie',  label:'PCIe'},
 {id:'cpu',   icon:'cpu',   label:'CPU'},
 {id:'disk',  icon:'disk',  label:'磁盘读取'}
];
const COLORS={speed:'#12b76a',gpu:'#12b76a',mem:'#12b76a',temp:'#f2a33c',power:'#12b76a',pcie:'#2f80ed',cpu:'#12b76a',disk:'#2f80ed'};
const SERIES={speed:'tok_s',gpu:'gpu_util',mem:'gpu_mem_used',temp:'gpu_temp',power:'gpu_power',pcie:'gpu_pcie_rx_mb',cpu:'cpu',disk:'disk_read_mb'};
let DATA=null, built=false;

function fmt(n,d){ if(n==null||isNaN(n))return '—';
 if(d===0)return String(Math.round(n));
 return Number(n).toFixed(d==null?1:d); }
function fmtK(n){ if(n==null)return '—';
 if(n>=1e6)return (n/1e6).toFixed(1)+'M'; if(n>=1e3)return (n/1e3).toFixed(1)+'k'; return String(Math.round(n)); }
function gb(b){ return b/1024/1024/1024; }

function sparkSVG(vals,color){
 const W=220,H=34,N=60;
 if(!vals||!vals.length)return '<svg class="spark" viewBox="0 0 '+W+' '+H+'" preserveAspectRatio="none"></svg>';
 let v=vals.slice(-N); if(v.length<N){v=new Array(N-v.length).fill(v[0]).concat(v)}
 let mn=Math.min.apply(null,v),mx=Math.max.apply(null,v);
 if(mx-mn<1e-9){mx=mn+1}
 const pts=v.map((y,i)=>[(i/(N-1))*W,H-3-((y-mn)/(mx-mn))*(H-8)]);
 let d='M'+pts.map(p=>p[0].toFixed(1)+','+p[1].toFixed(1)).join(' L');
 const fill=d+' L'+W+','+H+' L0,'+H+' Z';
 return '<svg class="spark" viewBox="0 0 '+W+' '+H+'" preserveAspectRatio="none">'+
  '<path class="fill" d="'+fill+'" fill="'+color+'"/>'+
  '<path d="'+d+'" stroke="'+color+'"/></svg>';
}

function buildGrid(){
 document.getElementById('metrics').innerHTML=METRICS.map(m=>
  '<div class="card metric" id="m-'+m.id+'">'+
  '<div class="mh">'+ICONS[m.icon]+'<span>'+m.label+'</span><span class="rt">实测</span></div>'+
  '<div class="big" id="v-'+m.id+'"></div>'+
  '<div class="note" id="n-'+m.id+'"></div>'+
  '<div class="note2" id="n2-'+m.id+'"></div>'+
  sparkSVG([],COLORS[m.id]).replace('<svg','<svg id="s-'+m.id+'"')+'</svg>').join('');
 built=true;
}

function metricVals(m){
 const h=DATA.metrics.history||{};
 return h[SERIES[m.id]]||[];
}

function render(){
 const M=DATA.metrics,T=DATA.telemetry||{};
 const hw=M.hardware||{},hwst=M.hardware_static||{},live=M.live||{},eng=M.engine||{},tot=M.totals||{};
 const reqs=(M.requests||[]).slice(-8).reverse();
 /* 顶栏 */
 document.getElementById('modelLine').textContent=
  (eng.model||'?')+' · '+hwst.gpu_name+' · '+fmtK(eng.max_context||0);
 /* 模型状态 */
 const busy=(live.state&&live.state!=='idle')||live.queued>0;
 const pill=document.getElementById('stPill');
 pill.textContent=busy?'正在生成':(live.state||'空闲');
 pill.className='pill'+(busy?'':' idle');
 document.getElementById('stPhase').textContent=busy?(live.phase||'Generating a reply'):'模型已就绪，等待请求';
 const genTxt=live.generated!=null?(live.generated+' 个词元 · '+fmt(live.tok_s)+' 词元/秒'):
  (live.tok_s_mean?('上次 '+fmt(live.tok_s_mean)+' 词元/秒'):'—');
 document.getElementById('stGen').textContent=genTxt;
 const maxT=live.max_tokens||eng.max_context||1;
 const frac=busy&&live.generated!=null?Math.min(1,live.generated/maxT):(busy?0.05:0);
 document.getElementById('stBar').style.width=(frac*100).toFixed(1)+'%';
 /* 指标卡 */
 const gpuMemPct=hw.gpu_mem_total?100*hw.gpu_mem_used/hw.gpu_mem_total:0;
 const set=(id,big,note,n2)=>{
  document.getElementById('v-'+id).innerHTML=big;
  document.getElementById('n-'+id).innerHTML=note||'';
  document.getElementById('n2-'+id).innerHTML=n2||'';
 };
 set('speed',fmt(live.tok_s??hw.tok_s)+'<small>词元/秒</small>',
   live.tok_s!=null?'当前解码':'等待生成',
   '<span>此请求的预填充 <b>'+(live.prefill_tok_s_mean?fmt(live.prefill_tok_s_mean)+' 词元/秒':'—')+'</b></span>');
 set('gpu',fmt(hw.gpu_util,0)+'<small>%</small>',hwst.gpu_name||'',
   '<span>利用率</span><span>排队 <b>'+(live.queued||0)+'</b></span>');
 set('mem',gb(hw.gpu_mem_used).toFixed(1)+'<small>/ '+gb(hw.gpu_mem_total).toFixed(1)+' GB</small>',
   '已缓存 '+fmtK(eng.expert_slots||0)+' 个专家','<span>占用 <b>'+gpuMemPct.toFixed(0)+'%</b></span>');
 set('temp',fmt(hw.gpu_temp,0)+'<small>°C</small>',hwst.gpu_name||'','<span>阈值 95°C</span>');
 set('power',fmt(hw.gpu_power,0)+'<small>W</small>','/ '+fmt(hw.gpu_power_limit,0)+' W 上限','');
 set('pcie','Gen'+(hw.gpu_pcie_gen||'?')+'<small>x'+(hw.gpu_pcie_width||'?')+'</small>',
   '传输至 GPU '+(hw.gpu_pcie_rx_mb!=null?fmt(hw.gpu_pcie_rx_mb)+' MB/s':'—'),'');
 set('cpu',fmt(hw.cpu,0)+'<small>%</small>',(hwst.cpu_name||'')+'<br>'+
   (hwst.cores?(hwst.cores+' cores · '+hwst.threads+' threads'):''),'');
 set('disk',fmt(hw.disk_read_mb,1)+'<small>MB/s</small>',
   '写入 '+fmt(hw.disk_write_mb,1)+' MB/s','');
 /* sparkline */
 METRICS.forEach(m=>{
  const el=document.getElementById('s-'+m.id);
  if(el)el.outerHTML=sparkSVG(metricVals(m),COLORS[m.id]).replace('<svg','<svg id="s-'+m.id+'"');
 });
 /* 三小卡：能耗 = 功率×运行时长积分（history 均值估算），风扇/频率 Strata 未暴露则显示 — */
 const up=(T.instance&&T.instance.boot_time)?(Date.now()/1000-T.instance.boot_time):0;
 const histP=hist(M.history,'gpu_power')||0;
 const wh=histP*up/3600;
 document.getElementById('energy').textContent=wh>0.01?(wh.toFixed(1)+' Wh'):'—';
 document.getElementById('fan').textContent='—';
 document.getElementById('clock').textContent='—';
 /* 上下文环 */
 const ctxPct=Math.min(100,gpuMemPct);
 const C=2*Math.PI*62;
 const arc=document.getElementById('ringArc');
 arc.setAttribute('stroke-dashoffset',(C*(1-ctxPct/100)).toFixed(1));
 document.getElementById('ctxPct').textContent=ctxPct.toFixed(0)+'%';
 document.getElementById('ctxTok').textContent=fmtK(eng.max_context||0)+' tokens';
 document.getElementById('ctxExtra').textContent='KV 量化 '+(eng.kv||'—')+' · 上下文上限 '+fmtK(eng.max_context||0);
 /* 请求表 */
 document.getElementById('reqTotal').textContent='显示全部 ('+(tot.requests||0)+')';
 document.getElementById('reqBody').innerHTML=reqs.map(r=>{
  const tm=new Date((r.time||0)*1000).toTimeString().slice(0,8);
  return '<tr><td>'+tm+'</td>'+
   '<td><span class="st-badge '+(r.finish==='stop'?'ok':'')+'">'+(r.finish==='stop'?'完成':(r.finish||'—'))+'</span></td>'+
   '<td>'+fmtK(r.prompt_tokens)+'</td><td>'+fmtK(r.reused)+'</td><td>'+fmtK(r.output_tokens)+'</td>'+
   '<td>'+fmt(r.decode_tok_s)+'</td><td>'+(r.hit_rate!=null?(100*r.hit_rate).toFixed(1)+'%':'—')+'</td>'+
   '<td>'+fmt(r.duration_s)+' s</td></tr>';
 }).join('')||'<tr><td colspan="8" style="text-align:center;color:var(--mut)">暂无请求记录</td></tr>';
}
function hist(h,k){ const a=h&&h[k]; if(!a||!a.length)return null;
 return a.reduce((s,v)=>s+v,0)/a.length; }

async function poll(){
 try{
  const r=await fetch('/strata-data?_='+Date.now());
  const d=await r.json();
  if(!d.ok){ document.getElementById('metrics').innerHTML='<div class="offline">Strata 连接中断：'+(d.error||'')+'</div>'; return; }
  DATA=d;
  if(!built)buildGrid();
  render();
 }catch(e){ /* 服务未起或断连：保持上一次画面 */ }
}
document.getElementById('btnSnap').onclick=()=>{
 if(!DATA)return;
 const blob=new Blob([JSON.stringify(DATA,null,2)],{type:'application/json'});
 const a=document.createElement('a');a.href=URL.createObjectURL(blob);
 a.download='strata-snapshot-'+new Date().toISOString().slice(0,19).replace(/[:T]/g,'')+'.json';
 a.click();
};
document.getElementById('btnOv').onclick=function(){this.classList.add('on');document.getElementById('btnDt').classList.remove('on')};
document.getElementById('btnDt').onclick=function(){this.classList.add('on');document.getElementById('btnOv').classList.remove('on')};
poll();setInterval(poll,2000);
</script></body></html>"""


def render_strata_html():
    return STRATA_HTML


# ============================ 多机上报 ============================
def _recent_ms(r):
    """recent 条目的排序时间戳（毫秒）：优先 lastActivityMs（完整时间戳），
    旧版 reporter 没上报该字段时回退解析 lastActivityAt 字符串：
    - 'MM-DD HH:MM' → 带日期（跨天会话）
    - 'HH:MM' 或 'HH:MM:SS' → 当天"""
    v = r.get("lastActivityMs")
    if isinstance(v, (int, float)) and v > 0:
        return float(v)
    s = str(r.get("lastActivityAt") or "").strip()
    try:
        if "-" in s and " " in s:
            # MM-DD HH:MM[:SS] → 带日期
            dt = datetime.datetime.strptime(s, "%m-%d %H:%M")
            # 替换年份为当前年（跨年会话极少，忽略）
            dt = dt.replace(year=datetime.date.today().year)
            return dt.timestamp() * 1000
        parts = s.split(":")
        if len(parts) >= 2:
            h, m = int(parts[0]), int(parts[1])
            sec = int(parts[2]) if len(parts) > 2 else 0
            base = datetime.datetime.now().replace(hour=h, minute=m, second=sec, microsecond=0)
            return base.timestamp() * 1000
    except Exception:
        pass
    return 0.0


def merge_peers(base):
    """把各远端 PC 上报的任务摘要并入中央墙数据；本机任务已带 machine 字段。
    远端的"近期会话"（recent）也一并并入左侧栏：打 machine 标记、id 加前缀防碰撞；
    合并后按最近活动时间混排（不按机器分组）。"""
    now = time.time()
    meta, extra, extra_recent = [], [], []
    for m in sorted(_peers):
        p = _peers[m]
        online = (now - p["seen"]) <= PEER_STALE
        d = p["data"] or {}
        pts = d.get("tasks") or []
        meta.append({"machine": m, "online": online, "tasks": len(pts) if online else 0})
        if online:
            for t in pts:
                t2 = dict(t)
                t2.setdefault("machine", m)
                extra.append(t2)
            for r in d.get("recent") or []:
                r2 = dict(r)
                r2["machine"] = m
                r2["id"] = m + ":" + str(r2.get("id") or "")  # 防止与本机 id 碰撞
                extra_recent.append(r2)
    out = dict(base)
    out["tasks"] = (base.get("tasks") or []) + extra
    merged_recent = (base.get("recent") or []) + extra_recent
    merged_recent.sort(key=_recent_ms, reverse=True)  # 最新在上，跨机器混排
    out["recent"] = merged_recent
    out["peersMeta"] = meta
    out["machine"] = MACHINE_LABEL
    return out


# ============================ HTTP 服务 ============================
REPORTER_FILES = {
    "/reporter.py": ("reporter.py", "text/plain; charset=utf-8"),
    "/reporter.ps1": ("reporter.ps1", "text/plain; charset=utf-8"),
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/api/data"):
            body = json.dumps(merge_peers(cached_collect()), ensure_ascii=False).encode("utf-8")
            ctype = "application/json; charset=utf-8"
        elif self.path.split("?")[0] in REPORTER_FILES:
            fn, ctype = REPORTER_FILES[self.path.split("?")[0]]
            p = os.path.join(os.path.dirname(os.path.abspath(__file__)), fn)
            body = open(p, "rb").read() if os.path.exists(p) else b"not found"
        else:
            body = render_html().encode("utf-8")
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        """接收远端 reporter 的任务摘要：{"machine":..., "tasks":[...], "recent":[...]}。"""
        if not self.path.startswith("/api/report"):
            self.send_response(404)
            self.end_headers()
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            d = json.loads(self.rfile.read(n).decode("utf-8"))
            m = str(d.get("machine") or "").strip()[:32]
            if not m or not isinstance(d.get("tasks"), list):
                raise ValueError("bad payload")
            _peers[m] = {"data": d, "seen": time.time()}
            body = b'{"ok":true}'
            ctype = "application/json"
        except Exception:
            body = b'{"ok":false}'
            ctype = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def port_in_use(host, port):
    """检测端口是否已被监听（0.0.0.0 时用 127.0.0.1 探测）。"""
    probe = "127.0.0.1" if host in ("0.0.0.0", "") else host
    s = socket.socket()
    s.settimeout(0.5)
    try:
        return s.connect_ex((probe, port)) == 0
    finally:
        s.close()


def main():
    global WB_HOME, INDEX, CACHE_TTL, TAIL_BYTES, EVENT_LIMIT, SIDEBAR_RECENT, HOT_SECONDS
    global CHECK_HOME_SOURCE, STRATA_URL, STRATA_KEY, MACHINE_LABEL
    ap = argparse.ArgumentParser(description="WorkBuddy 任务监控墙（只读外挂）")
    ap.add_argument("--machine-label", default=None,
                    help="本机在监控墙上的标识（默认主机名）；多机整合时用于区分卡片来源")
    ap.add_argument("--host", default=DEFAULT_HOST, help="监听地址，手机访问用 0.0.0.0")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口")
    ap.add_argument("--wb-home", default=None,
                    help="WorkBuddy 数据目录（默认读环境变量 WORKBUDDY_HOME，否则 ~/.workbuddy）")
    ap.add_argument("--cache-ttl", type=float, default=DEFAULT_CACHE_TTL, help="服务端缓存秒数")
    ap.add_argument("--tail-kb", type=int, default=DEFAULT_TAIL_KB, help="jsonl 尾部读取 KB")
    ap.add_argument("--hot-seconds", type=int, default=DEFAULT_HOT_SECONDS,
                    help="jsonl 最近写入多少秒内视为活动（补足快照滞后，默认 120）")
    ap.add_argument("--strata-url", default=None,
                    help="Strata 监控端点（如 http://<Strata机器IP>:18500）；也可用环境变量 STRATA_MONITOR_URL")
    ap.add_argument("--strata-key", default=None,
                    help="Strata API key；也可用环境变量 STRATA_MONITOR_KEY")
    ap.add_argument("--check", action="store_true", help="只做数据源自检，不启动服务")
    args = ap.parse_args()

    WB_HOME, CHECK_HOME_SOURCE = resolve_wb_home(args.wb_home)
    CACHE_TTL = args.cache_ttl
    TAIL_BYTES = args.tail_kb * 1024
    HOT_SECONDS = args.hot_seconds
    INDEX = build_index()
    STRATA_URL = (args.strata_url or os.environ.get(STRATA_ENV_URL, "")).rstrip("/")
    STRATA_KEY = args.strata_key or os.environ.get(STRATA_ENV_KEY, "")
    if args.machine_label:
        MACHINE_LABEL = args.machine_label

    if args.check:
        raise SystemExit(self_check())

    if port_in_use(args.host, args.port):
        print("端口 %d 已被占用，可能有实例在运行；换端口请用 --port。" % args.port)
        print("地址: http://%s:%d" % (args.host, args.port))
        return

    print("已索引会话文件:", len(INDEX))
    print("WB 主目录    :", WB_HOME)
    print("监控墙地址   : http://%s:%d" % (args.host, args.port))
    print("数据源       : sidebar-list-snapshot.json + projects/**/*.jsonl （全程只读）")
    if STRATA_URL:
        print("Strata 监控  :", STRATA_URL, "（key %s）" % ("已配置" if STRATA_KEY else "未配置"))
        print("Strata 监控台: %s/#monitor（卡片按钮内嵌打开）" % STRATA_URL)
    try:
        ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")


if __name__ == "__main__":
    main()

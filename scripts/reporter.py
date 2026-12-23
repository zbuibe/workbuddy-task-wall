#!/usr/bin/env python3
"""WorkBuddy 多机监控 · 远端上报器（零第三方依赖，自包含）。

跑在每台装了 WorkBuddy 的 PC 上：只读本机 ~/.workbuddy 落盘文件，
把任务摘要（标题/状态/最近事件）POST 到中央监控墙，由中央墙统一渲染。
本脚本不修改 WorkBuddy 任何文件，也不依赖中央墙之外的任何服务。

用法（在远端 PC 上）：
  python reporter.py --hub http://<中央墙IP>:8765 --label 4090
  可选：--wb-home 指定数据目录；--interval 上报间隔秒（默认 2）

后台常驻（Windows）：用计划任务或开机 Run 键指向本脚本即可，
它内部是无限循环，单实例重复启动会因端口/逻辑自然幂等（各自独立进程无冲突）。
"""
import os
import sys
import json
import glob
import time
import socket
import argparse
import datetime
import urllib.request

# ---- 与 task_wall.py 保持一致的采集参数 ----
ACTIVE_STATES = {"working", "pending"}
STATE_LABEL = {
    "working": "进行中", "pending": "待处理", "idle": "空闲",
    "completed": "已完成", "failed": "失败", "planning": "规划中",
}
EVENT_LIMIT = 24
TAIL_KB = 384
HOT_SECONDS = 120
SIDEBAR_RECENT = 16

WB_HOME = os.path.join(os.path.expanduser("~"), ".workbuddy")
INDEX = {}


def build_index():
    idx = {}
    base = os.path.join(WB_HOME, "projects")
    if not os.path.isdir(base):
        return idx
    for p in glob.glob(os.path.join(base, "**", "*.jsonl"), recursive=True):
        idx.setdefault(os.path.splitext(os.path.basename(p))[0], p)
    return idx


def hot_candidates():
    out = {}
    now = time.time()
    base = os.path.join(WB_HOME, "projects")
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
    files = glob.glob(os.path.join(WB_HOME, "*", "sidebar-list-snapshot.json"))
    if not files:
        return None
    try:
        return json.load(open(max(files, key=os.path.getmtime), encoding="utf-8"))
    except Exception:
        return None


def msg_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text") or b.get("content")) for b in content
            if isinstance(b, dict) and (b.get("text") or b.get("content")))
    return ""


def read_conversation(cid):
    path = INDEX.get(cid)
    if not path or not os.path.exists(path):
        return []
    events = []
    try:
        size = os.path.getsize(path)
        tail = min(size, TAIL_KB * 1024)
        with open(path, "rb") as fh:
            fh.seek(size - tail)
            raw = fh.read().decode("utf-8", "replace")
        lines = raw.splitlines()
        if tail < size and lines:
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
    return events[-EVENT_LIMIT:]


def fmt_time(ms):
    """今天 → HH:MM；非今天 → MM-DD HH:MM（监控墙场景秒级无意义）。"""
    try:
        dt = datetime.datetime.fromtimestamp(ms / 1000)
        if dt.date() == datetime.date.today():
            return dt.strftime("%H:%M")
        return dt.strftime("%m-%d %H:%M")
    except Exception:
        return ""


def collect():
    global INDEX
    INDEX = build_index()
    snapshot = latest_snapshot()
    items = snapshot["items"] if (snapshot and isinstance(snapshot.get("items"), list)) else []
    by_id = {it.get("id", ""): it for it in items}
    tasks, added = [], set()

    def make_task(cid, it, state, activity_ms):
        return {
            "id": cid,
            "title": (it or {}).get("title") or "(未命名任务)",
            "state": state,
            "stateLabel": STATE_LABEL.get(state, state),
            "lastActivityAt": fmt_time(activity_ms),
            "activityAt": activity_ms,
            "workspace": ((it or {}).get("space") or {}).get("name", ""),
            "events": read_conversation(cid),
        }

    for it in items:
        st = it.get("state")
        if st not in ACTIVE_STATES:
            continue
        cid = it.get("id", "")
        tasks.append(make_task(cid, it, st, it.get("lastActivityAt", 0)))
        added.add(cid)
    for cid, mt in hot_candidates().items():
        if cid in added:
            continue
        tasks.append(make_task(cid, by_id.get(cid), "working", int(mt * 1000)))
        added.add(cid)
    tasks.sort(key=lambda t: (t["state"] != "working", -t["activityAt"]))

    recent = []
    for it in sorted(items, key=lambda x: (x.get("lastActivityAt") or 0), reverse=True)[:SIDEBAR_RECENT]:
        st = it.get("state")
        cid = it.get("id", "")
        la = it.get("lastActivityAt") or 0
        recent.append({"id": cid, "title": it.get("title") or "(未命名任务)",
                       "state": st, "stateLabel": STATE_LABEL.get(st, st or ""),
                       "active": (st in ACTIVE_STATES) or (cid in added),
                       "lastActivityAt": fmt_time(la),
                       "lastActivityMs": la})
    return {"tasks": tasks, "recent": recent, "snapshotAt": fmt_time(snapshot.get("savedAt", 0)) if snapshot else ""}


def main():
    global WB_HOME
    ap = argparse.ArgumentParser(description="WorkBuddy 多机监控上报器")
    ap.add_argument("--hub", required=True, help="中央监控墙地址，如 http://<中央墙IP>:8765")
    ap.add_argument("--label", default=socket.gethostname(), help="本机在墙上的标识")
    ap.add_argument("--wb-home", default=None, help="WorkBuddy 数据目录（默认 ~/.workbuddy）")
    ap.add_argument("--interval", type=float, default=2.0, help="上报间隔秒")
    args = ap.parse_args()
    if args.wb_home:
        WB_HOME = os.path.abspath(os.path.expanduser(args.wb_home))
    hub = args.hub.rstrip("/") + "/api/report"
    print("reporter 启动：label=%s hub=%s wb=%s" % (args.label, hub, WB_HOME))
    while True:
        try:
            payload = json.dumps({"machine": args.label, **collect()},
                                 ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(hub, data=payload,
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as e:
            print("上报失败（稍后重试）:", e)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
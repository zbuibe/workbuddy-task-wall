#!/usr/bin/env python3
"""跨平台后台启动器：动态发现 Python 解释器，静默拉起 task_wall.py。

由用户（或 WorkBuddy）调用一次，服务即在后台常驻，关闭终端也不影响。
重复调用会自动检测端口，已在运行则不重复启动。

用法：
  python start.py                          # 本机后台启动，端口 8765
  python start.py --host 0.0.0.0           # 允许手机同 WiFi 访问
  python start.py --port 9000              # 换端口
  python start.py --wb-home /path/to/wb    # 指定 WorkBuddy 数据目录
  python start.py --stop                   # 停止后台服务
  python start.py --status                 # 查看运行状态
"""
import os
import sys
import socket
import subprocess
import argparse
import time
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "task_wall.py")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def _state_dir():
    """运行态文件放系统临时目录，不污染 skill 包（打包时更干净）。"""
    d = os.path.join(tempfile.gettempdir(), "workbuddy-task-wall")
    os.makedirs(d, exist_ok=True)
    return d


def pid_file(port):
    """按端口区分 PID 文件，避免多实例互相覆盖。"""
    return os.path.join(_state_dir(), "task_wall_%d.pid" % port)


def log_file(port):
    return os.path.join(_state_dir(), "task_wall_%d.log" % port)


def probe_port(host, port):
    probe = "127.0.0.1" if host in ("0.0.0.0", "") else host
    s = socket.socket()
    s.settimeout(0.5)
    try:
        return s.connect_ex((probe, port)) == 0
    finally:
        s.close()


def is_windows():
    return sys.platform.startswith("win")


def python_executable():
    """返回用于后台运行服务的解释器。

    Windows: 优先同目录下的 pythonw.exe（无控制台窗口），找不到则用 sys.executable。
    其他平台: 直接用 sys.executable。全程动态发现，不写死版本或路径。
    """
    exe = sys.executable
    if is_windows():
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(pyw):
            return pyw
    return exe


def read_pid(port):
    try:
        return int(open(pid_file(port), encoding="utf-8").read().strip())
    except Exception:
        return None


def pid_alive(pid):
    if not pid:
        return False
    try:
        if is_windows():
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFO
            if not h:
                return False
            ctypes.windll.kernel32.CloseHandle(h)
            return True
        else:
            os.kill(pid, 0)
            return True
    except Exception:
        return False


def stop(port):
    pid = read_pid(port)
    if pid_alive(pid):
        if is_windows():
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            try:
                os.kill(pid, 15)
            except Exception:
                pass
        print("已停止后台服务 (PID %d)" % pid)
    else:
        print("端口 %d 没有正在运行的后台服务（或 PID 已失效）" % port)
    try:
        os.remove(pid_file(port))
    except Exception:
        pass


def status(host, port):
    up = probe_port(host, port)
    pid = read_pid(port)
    if up:
        print("运行中 ✓  地址 http://%s:%d" % (host, port))
        if pid_alive(pid):
            print("PID      :", pid)
        else:
            print("PID      : 由外部进程启动（无本启动器记录）")
    else:
        print("未运行。执行 python start.py 启动。")


def start(host, port, wb_home, extra):
    if probe_port(host, port):
        print("端口 %d 已在监听，服务应该已经在运行。" % port)
        print("地址: http://%s:%d" % (host, port))
        print("如需强制重启：python start.py --stop 后再启动。")
        return

    py = python_executable()
    cmd = [py, SCRIPT, "--host", host, "--port", str(port)]
    if wb_home:
        cmd += ["--wb-home", wb_home]
    cmd += extra

    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, close_fds=True)
    if is_windows():
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：脱离父进程，关终端不掉线
        kw["creationflags"] = 0x00000008 | 0x00000200
    else:
        kw["start_new_session"] = True

    proc = subprocess.Popen(cmd, **kw)
    with open(pid_file(port), "w", encoding="utf-8") as f:
        f.write(str(proc.pid))

    # 等待端口就绪
    for _ in range(20):
        if probe_port(host, port):
            break
        time.sleep(0.2)

    print("监控墙已后台启动 ✓")
    print("PID      :", proc.pid)
    print("解释器   :", py)
    print("本机地址 : http://127.0.0.1:%d" % port)
    if host == "0.0.0.0":
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            lan_ip = s.getsockname()[0]
            s.close()
            print("手机地址 : http://%s:%d （需同一 WiFi）" % (lan_ip, port))
        except Exception:
            print("手机地址 : http://<本机局域网IP>:%d （需同一 WiFi）" % port)
    print("日志     :", log_file(port))
    print("停止     : python start.py --port %d --stop" % port)


def main():
    ap = argparse.ArgumentParser(description="监控墙后台启动器（跨平台）")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--wb-home", default=None, help="WorkBuddy 数据目录")
    ap.add_argument("--stop", action="store_true", help="停止后台服务")
    ap.add_argument("--status", action="store_true", help="查看运行状态")
    args, extra = ap.parse_known_args()
    # 透传 task_wall.py 支持的额外参数（如 --cache-ttl）
    passthrough = [x for x in extra if x.startswith("--") or x.replace(".", "", 1).isdigit()]
    passthrough += [x for x in extra if not x.startswith("--") and not x.replace(".", "", 1).isdigit()]

    if args.stop:
        stop(args.port)
    elif args.status:
        status(args.host, args.port)
    else:
        start(args.host, args.port, args.wb_home, passthrough)


if __name__ == "__main__":
    main()

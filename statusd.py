#!/usr/bin/env python3
"""Watch Trae CN + DSH task state and push it to the Pi over a persistent SSH stdin pipe."""

import glob
import json
import os
import re
import subprocess
import sys
import time

import psutil
import zstandard

PI_HOST = os.environ.get("PI_HOST", "pi@raspberrypi.local")
PI_CMD = "python3 -u %s/state_recv.py" % os.environ.get("PIUI_BASE", "/opt/piui")

HOME = os.path.expanduser("~")
TRAE_LOGS = os.environ.get("TRAE_LOGS") or \
    os.path.join(os.environ.get("APPDATA", ""), "Trae CN", "logs")
DSH_SESS = os.environ.get("DSH_SESS") or os.path.join(HOME, ".dsh", "sessions")

TRACE = re.compile(r"SessionStatusTrace\] Session status changed: (\{.*\})")
NO_WIN = 0x08000000 if os.name == "nt" else 0

# Trae session status codes: 1 idle, 3 running, 4 cancelled, 5 completed


class Tail:
    def __init__(self, path):
        self.path = path
        self.off = 0
        self.buf = ""

    def read_new(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return []
        if size < self.off:
            self.off = 0
            self.buf = ""
        if size == self.off:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self.off)
                data = f.read(size - self.off)
            self.off = size
        except OSError:
            return []
        lines = (self.buf + data.decode("utf-8", "ignore")).split("\n")
        self.buf = lines.pop()
        return lines


class TraeWatch:
    def __init__(self):
        self.tails = {}
        self.sessions = {}
        self.last_done = 0.0

    def _files(self):
        now = time.time()
        out = []
        for p in glob.glob(os.path.join(TRAE_LOGS, "*", "window*", "renderer.log")):
            try:
                if now - os.path.getmtime(p) < 2 * 86400:
                    out.append((os.path.getmtime(p), p))
            except OSError:
                pass
        out.sort()
        return [p for _, p in out[-2:]]

    def poll(self):
        for p in self._files():
            t = self.tails.get(p)
            if t is None:
                t = self.tails[p] = Tail(p)
            for line in t.read_new():
                m = TRACE.search(line)
                if not m:
                    continue
                try:
                    d = json.loads(m.group(1))
                except ValueError:
                    continue
                sid = d.get("sessionId") or "?"
                st = d.get("nextStatus")
                self.sessions[sid] = (st, time.time())
                if st == 5:
                    self.last_done = time.time()
        now = time.time()
        # 超过 30 分钟没再变过的 session 视为已结束并清理，避免字典只增不减
        self.sessions = {sid: v for sid, v in self.sessions.items()
                         if now - v[1] < 1800}
        running = sum(1 for st, ts in self.sessions.values() if st == 3)
        if running:
            return {"st": "working", "n": running, "ts": now}
        if now - self.last_done < 90:
            return {"st": "done", "n": 0, "ts": self.last_done}
        return {"st": "idle", "n": 0, "ts": self.last_done}


class DshWatch:
    def __init__(self):
        self.cache = {}

    def _files(self):
        now = time.time()
        best = []
        for p in glob.glob(os.path.join(DSH_SESS, "*", "*", "session.v4.jsonl.zstd")):
            try:
                m = os.path.getmtime(p)
            except OSError:
                continue
            best.append((m, p))
        best.sort()
        keep = [p for m, p in best[-1:]]
        for m, p in reversed(best[:-1]):
            if now - m < 180:
                keep.append(p)
        return keep

    def _parse(self, path, size):
        # 按路径缓存；文件增长时最多 5s 重解析一次，避免每 2s 全量解压 zstd
        now = time.time()
        ent = self.cache.get(path)
        if ent and (ent[0] == size or now - ent[2] < 5.0):
            return ent[1]
        try:
            with open(path, "rb") as f:
                data = zstandard.ZstdDecompressor().stream_reader(f).read()
        except Exception:
            return ent[1] if ent else None
        lines = data.decode("utf-8", "ignore").splitlines()
        opens = {}
        approvals = 0
        last_end = None
        for line in lines[-3000:]:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            t = e.get("type")
            d = e.get("data") or {}
            if t == "turn/start":
                opens[d.get("turn")] = e.get("time") or 0
            elif t == "turn/end":
                opens.pop(d.get("turn"), None)
                last_end = (e.get("time") or 0, (d.get("reason") or {}).get("kind"))
            elif t == "approval/asked":
                approvals += 1
            elif t == "approval/decided":
                approvals = max(0, approvals - 1)
        res = {"opens": list(opens.values()), "approvals": approvals, "last_end": last_end}
        self.cache[path] = (size, res, now)
        return res

    def poll(self):
        now = time.time()
        working = 0
        waiting = 0
        done_ts = 0.0
        error_ts = 0.0
        files = self._files()
        self.cache = {p: e for p, e in self.cache.items() if p in files}
        for p in files:
            try:
                size = os.path.getsize(p)
                age = now - os.path.getmtime(p)
            except OSError:
                continue
            r = self._parse(p, size)
            if not r:
                continue
            # 2 分钟没有新事件说明会话已停；未闭合的 turn 视为中断而不是仍在运行
            active = age < 120
            if active:
                working += sum(1 for t0 in r["opens"]
                               if t0 and now * 1000 - t0 < 1800000)
                if r["approvals"]:
                    waiting += 1
            if r["last_end"]:
                ts, kind = r["last_end"]
                ts = ts / 1000.0
                if kind == "completed" and ts > done_ts:
                    done_ts = ts
                elif kind == "error" and ts > error_ts:
                    error_ts = ts
        if error_ts and now - error_ts < 300 and not working:
            return {"st": "error", "n": 0, "ts": error_ts}
        if working:
            return {"st": "working", "n": working, "ts": now}
        if waiting:
            return {"st": "waiting", "n": waiting, "ts": now}
        if done_ts and now - done_ts < 90:
            return {"st": "done", "n": 0, "ts": done_ts}
        return {"st": "idle", "n": 0, "ts": done_ts or error_ts}


class Pusher:
    def __init__(self):
        self.proc = None
        self.next_try = 0.0

    def _spawn(self):
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15",
               "-o", "ConnectTimeout=8", PI_HOST, PI_CMD]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL,
                                     creationflags=NO_WIN)

    def send(self, obj):
        now = time.time()
        if self.proc is None or self.proc.poll() is not None:
            if now < self.next_try:
                return False
            self._spawn()
            self.next_try = now + 5
        try:
            self.proc.stdin.write((json.dumps(obj, separators=(",", ":")) + "\n").encode())
            self.proc.stdin.flush()
            return True
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
            self.proc = None
            self.next_try = now + 5
            return False


_net = {"t": 0.0, "recv": 0, "sent": 0}


def net_kbps():
    """本机实时网速（KB/s）：上传、下载"""
    n = psutil.net_io_counters()
    t = time.time()
    dt = t - _net["t"]
    down = up = 0.0
    if _net["t"] and dt > 0:
        down = max(0.0, (n.bytes_recv - _net["recv"]) / 1024.0 / dt)
        up = max(0.0, (n.bytes_sent - _net["sent"]) / 1024.0 / dt)
    _net.update(t=t, recv=n.bytes_recv, sent=n.bytes_sent)
    return down, up


def pc_stats():
    """本机 CPU / 内存 / 系统盘 / 网速，供 Pi 仪表盘显示"""
    vm = psutil.virtual_memory()
    disk = psutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\")
    down, up = net_kbps()
    return {"cpu": psutil.cpu_percent(interval=None),
            "mem": vm.percent,
            "mem_used": round((vm.total - vm.available) / 2 ** 30, 1),
            "mem_total": int(vm.total / 2 ** 30),
            "disk": disk.percent,
            "disk_used": int(round(disk.used / 2 ** 30)),
            "disk_total": int(round(disk.total / 2 ** 30)),
            "down": round(down, 1),
            "up": round(up, 1)}


def main():
    trae = TraeWatch()
    dsh = DshWatch()
    push = Pusher()
    while True:
        t0 = time.time()
        try:
            payload = {"ts": time.time(), "trae": trae.poll(), "dsh": dsh.poll(),
                       "pc": pc_stats()}
        except Exception as e:
            payload = {"ts": time.time(), "err": str(e)}
        push.send(payload)
        time.sleep(max(0.2, 2.0 - (time.time() - t0)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)

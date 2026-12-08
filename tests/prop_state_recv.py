# -*- coding: utf-8 -*-
"""B8 属性测试（在 Pi 上跑）：多实例并发写 /tmp/taskstatus.json 时，
目标文件在任意时刻都必须是合法 JSON，且内容只能是某个完整 payload。

若不满足，说明 tmp 文件被多进程共享（os.replace 会发布半截内容）。
"""

import glob
import json
import os
import subprocess
import sys
import threading
import time

DST = "/tmp/taskstatus.json"
N_WRITERS = 6
N_LINES = 60

payloads = [{"ts": time.time(), "trae": {"st": "working", "n": i, "ts": 0},
             "marker": "p%d" % i} for i in range(N_WRITERS)]
valid_markers = {"p%d" % i for i in range(N_WRITERS)}

procs = []
for p in payloads:
    pr = subprocess.Popen([sys.executable, "-u", "/opt/piui/state_recv.py"],
                          stdin=subprocess.PIPE, text=True)
    procs.append((pr, json.dumps(p) + "\n"))

bad = []
seen = set()
tmp_names = set()
stop = threading.Event()


def reader():
    while not stop.is_set():
        try:
            with open(DST) as f:
                d = json.load(f)
            m = d.get("marker")
            # marker 为 None 是线上 statusd 的真实写入，同样视为合法样本
            if m is not None:
                if m not in valid_markers:
                    bad.append("非法内容 %r" % m)
                else:
                    seen.add(m)
        except FileNotFoundError:
            pass
        except ValueError as e:
            bad.append("目标文件不是合法 JSON: %s" % e)
        for t in glob.glob(DST + ".tmp.*"):
            tmp_names.add(t)


th = threading.Thread(target=reader)
th.start()


def writer(pr, line):
    for _ in range(N_LINES):
        try:
            pr.stdin.write(line)
            pr.stdin.flush()
        except Exception:
            return


ths = [threading.Thread(target=writer, args=(pr, line)) for pr, line in procs]
for t in ths:
    t.start()
for t in ths:
    t.join()
for pr, _ in procs:
    try:
        pr.stdin.close()
        pr.wait(timeout=10)
    except Exception:
        pr.kill()

time.sleep(0.3)
stop.set()
th.join()

leftovers = glob.glob(DST + ".tmp.*")
print("样本数(合法 JSON 次数):", len(seen))
print("观测到的 tmp 文件:", sorted(tmp_names))
print("退出后残留 tmp:", leftovers)
print("非法样本:", bad[:3], "共", len(bad))

ok = (not bad) and (not leftovers) and seen <= valid_markers and len(seen) >= 2
if tmp_names:
    pids = {n.rsplit(".", 1)[1] for n in tmp_names}
    print("tmp 名中的 pid 数量:", len(pids))
    ok = ok and len(pids) == len(tmp_names)   # 每个 pid 各自一个文件名

print("RESULT", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)

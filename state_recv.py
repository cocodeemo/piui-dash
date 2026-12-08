#!/usr/bin/env python3
"""Read JSON status lines from stdin and atomically publish /tmp/taskstatus.json."""

import json
import os
import sys

DST = os.environ.get("PI_STATUS_JSON", "/tmp/taskstatus.json")
# tmp 名带 pid：重连残留的旧实例与新实例并发时各自原子发布，互不覆盖
TMP = "%s.tmp.%d" % (DST, os.getpid())

for line in sys.stdin:
    line = line.strip()
    if not line or not line.startswith("{"):
        continue
    try:
        obj = json.loads(line)
    except ValueError:
        continue
    with open(TMP, "w") as f:
        json.dump(obj, f)
    os.replace(TMP, DST)

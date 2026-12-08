#!/usr/bin/env python3
"""Pi 3B dashboard + pixel cat pet on ILI9486 480x320 SPI framebuffer."""

import json
import math
import os
import struct
import sys
import time
from collections import OrderedDict

W, H = 480, 320
BASE = os.environ.get("PIUI_BASE", "/opt/piui")
STATUS_JSON = os.environ.get("PI_STATUS_JSON", "/tmp/taskstatus.json")
FB = None
for _c in ("/dev/fb1", "/dev/fb0"):
    if os.path.exists(_c):
        FB = _c
        break


def rgb(r, g, b):
    v = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
    return struct.pack("<H", v)


BG = rgb(5, 9, 16)
PANEL = rgb(10, 16, 30)
PANEL2 = rgb(13, 21, 38)
GRID = rgb(20, 30, 50)
CYAN = rgb(34, 211, 238)
CYAN_D = rgb(12, 74, 92)
BLUE = rgb(99, 102, 241)
BLUE_BRIGHT = rgb(120, 190, 255)  # MEM bright blue
WHITE = rgb(226, 236, 252)
DIM = rgb(126, 142, 170)
TOPINFO = rgb(170, 188, 216)   # 顶部 uptime/温度：比 DIM 亮一档
AMBER = rgb(245, 158, 11)
RED = rgb(239, 68, 68)
GREEN = rgb(52, 211, 153)

# 息屏样式：clock（暗色大时间）| breath（呼吸光斑）| whale（趴睡鲸鱼）
SAVER = os.environ.get("PI_SAVER", "clock")


# ---------------------------------------------------------------- framebuffer
_RING_CACHE = {}


_TEXT_CACHE = OrderedDict()


def _render_text_bitmap(font, s, size, col, x_sign=0):
    """把字符串预渲染成 (w, h, rgb565 bytes)"""
    asc, desc, gl = font.sizes[size]
    total_w = 0
    lo, hi = 999, -999
    for ch in s:
        g = gl.get(ord(ch))
        if not g:
            continue
        xo, yo, gw, gh, adv, rows = g
        total_w += adv
        if gh:
            lo = min(lo, yo)
            hi = max(hi, yo + gh)
    if hi < lo:
        lo, hi = 0, 1
    w = max(1, total_w)
    h = max(1, hi)
    buf = bytearray(w * h * 2)
    cx = 0
    for ch in s:
        g = gl.get(ord(ch))
        if not g:
            continue
        xo, yo, gw, gh, adv, rows = g
        for ry in range(gh):
            yy = yo + ry
            if not (0 <= yy < h):
                continue
            b = rows[ry]
            for rx in range(gw):
                if b[rx >> 3] & (0x80 >> (rx & 7)):
                    xx = cx + xo + rx
                    if 0 <= xx < w:
                        i = (yy * w + xx) * 2
                        # 逐字节赋值：2 字节切片赋值要为每个像素创建切片对象，慢约 3 倍
                        buf[i] = col[0]
                        buf[i + 1] = col[1]
        cx += adv
    return w, h, bytes(buf)


class Canvas:
    def __init__(self):
        self.buf = bytearray(W * H * 2)

    def clear(self, col=BG):
        self.buf[:] = col * (W * H)

    def px(self, x, y, col):
        if 0 <= x < W and 0 <= y < H:
            i = (y * W + x) * 2
            self.buf[i] = col[0]
            self.buf[i + 1] = col[1]

    def fill(self, x0, y0, x1, y1, col):
        x0 = max(0, x0)
        y0 = max(0, y0)
        x1 = min(W, x1)
        y1 = min(H, y1)
        if x1 <= x0 or y1 <= y0:
            return
        row = col * (x1 - x0)
        for y in range(y0, y1):
            i = (y * W + x0) * 2
            self.buf[i:i + len(row)] = row

    def hline(self, x0, x1, y, col):
        self.fill(x0, y, x1, y + 1, col)

    def vline(self, x, y0, y1, col):
        self.fill(x, y0, x + 1, y1, col)

    def frame(self, x0, y0, x1, y1, col):
        self.hline(x0, x1, y0, col)
        self.hline(x0, x1, y1 - 1, col)
        self.vline(x0, y0, y1, col)
        self.vline(x1 - 1, y0, y1, col)

    def ring(self, cx, cy, r, thick, value, col, track=GRID):
        # 模板法：三角函数结果缓存，直接写 buffer（比逐点 px 快约 3 倍）
        import math
        key = (r, thick)
        tpl = _RING_CACHE.get(key)
        if tpl is None:
            pts = []
            steps = 60
            for k in range(steps):
                a = -math.pi / 2 + 2 * math.pi * k / steps
                ca, sa = math.cos(a), math.sin(a)
                th_ = (k + 1) / steps
                for t in range(thick):
                    pts.append((int((r - t) * ca), int((r - t) * sa), th_))
            _RING_CACHE[key] = pts
            tpl = pts
        buf = self.buf
        c = bytes((col[0], col[1]))
        tr = bytes((track[0], track[1]))
        for dx, dy, thresh in tpl:
            x = cx + dx
            y = cy + dy
            if 0 <= x < W and 0 <= y < H:
                i = (y * W + x) * 2
                buf[i:i + 2] = c if value >= thresh else tr

    def text_cached(self, font, key, x, y, s, size, col):
        """带缓存的文字绘制：LRU 淘汰，避免全清误伤可复用条目"""
        ck = (key, s, size, tuple(col))
        bmp = _TEXT_CACHE.get(ck)
        if bmp is not None:
            _TEXT_CACHE.move_to_end(ck)
        else:
            w, h, data = _render_text_bitmap(font, s, size, col, x_sign=0)
            bmp = (w, h, data)
            _TEXT_CACHE[ck] = bmp
            if len(_TEXT_CACHE) > 96:
                _TEXT_CACHE.popitem(last=False)
        w, h, data = bmp
        buf = self.buf
        for dy in range(h):
            yy = y + dy
            if not (0 <= yy < H):
                continue
            # 横向裁剪：x<0 截左、x+w>W 截右，防止错位/越界写入
            lx = max(0, -x)
            rx = min(w, W - x)
            if rx <= lx:
                continue
            row = data[(dy * w + lx) * 2:(dy * w + rx) * 2]
            base = (yy * W + x + lx) * 2
            buf[base:base + len(row)] = row


def disc(cv, cx, cy, r, col):
    for dy in range(-r, r + 1):
        dx = int(math.sqrt(max(0, r * r - dy * dy)))
        cv.hline(cx - dx, cx + dx + 1, cy + dy, col)


def screen_rect(buf, w):
    """在工作帧里找笔记本屏幕（横向大段连续浅色像素），返回内部矩形"""
    rx0, ry0, rx1, ry1 = 4, 56, 96, 126
    bx0, by0, bx1, by1 = 999, 999, -1, -1
    for y in range(ry0, ry1):
        run = best = 0
        start = best_start = 0
        for x in range(rx0, rx1):
            i = (y * w + x) * 2
            v = buf[i] | (buf[i + 1] << 8)
            white = (((v >> 11) & 0x1F) > 27 and ((v >> 5) & 0x3F) > 56
                     and (v & 0x1F) > 27)
            if white:
                if run == 0:
                    start = x
                run += 1
                if run > best:
                    best, best_start = run, start
            else:
                run = 0
        if best >= 24 and best_start <= 45:
            bx0 = min(bx0, best_start)
            bx1 = max(bx1, best_start + best)
            by0 = min(by0, y)
            by1 = max(by1, y + 1)
    if bx1 < 0:
        return None
    return bx0, by0, bx1, by1


# ---------------------------------------------------------------- text
class Font:
    def __init__(self, path):
        self.sizes = {}
        with open(path, "rb") as f:
            assert f.read(4) == b"FNT2"
            n = struct.unpack("<B", f.read(1))[0]
            for _ in range(n):
                size, asc, desc, cnt = struct.unpack("<BBBB", f.read(4))
                glyphs = {}
                for _ in range(cnt):
                    cp = struct.unpack("<H", f.read(2))[0]
                    xo, yo, gw, gh, adv = struct.unpack("<bbBBB", f.read(5))
                    rows = [f.read((gw + 7) // 8) for _ in range(gh)]
                    glyphs[cp] = (xo, yo, gw, gh, adv, rows)
                self.sizes[size] = (asc, desc, glyphs)

    def width(self, s, size):
        asc, desc, gl = self.sizes[size]
        return sum(gl[ord(ch)][4] for ch in s if ord(ch) in gl)

    def vbox(self, s, size):
        """字符串在 em 框内的可见纵向范围（用于垂直居中）"""
        asc, desc, gl = self.sizes[size]
        lo, hi = 999, -999
        for ch in s:
            g = gl.get(ord(ch))
            if not g:
                continue
            yo, gh = g[1], g[3]
            lo = min(lo, yo)
            hi = max(hi, yo + gh)
        return lo, hi

    def draw(self, cv, x, y, s, size, col, scale=1, shear=0.0):
        asc, desc, gl = self.sizes[size]
        cx = x
        for ch in s:
            g = gl.get(ord(ch))
            if not g:
                continue
            xo, yo, gw, gh, adv, rows = g
            for ry in range(gh):
                b = rows[ry]
                off = int(round(shear * (yo + ry))) if shear else 0
                for rx in range(gw):
                    if b[rx >> 3] & (0x80 >> (rx & 7)):
                        if scale == 1:
                            cv.px(cx + xo + rx + off, y + yo + ry, col)
                        else:
                            cv.fill(cx + xo + rx * scale + off, y + yo + ry * scale,
                                    cx + xo + (rx + 1) * scale + off,
                                    y + yo + (ry + 1) * scale, col)
            cx += adv * scale
        return cx


# ---------------------------------------------------------------- pet
class Pet:
    """kinds: 0 resting, 1 working, 2 waiting, 3 sleeping, 4 celebrate, 5 error"""
    # 每帧显示时长（秒）。数值越小动画越流畅，代价是 SPI 带宽按比例上升：
    # 单次推 150 行 × 960B ≈ 144KB，6fps 约 0.86MB/s（链路 2.5MB/s）
    FRAME_SEC = {0: 0.40, 1: 0.20, 2: 0.32, 3: 0.70, 4: 0.13, 5: 0.13}

    def __init__(self, path):
        self.kinds = {}
        with open(path, "rb") as f:
            assert f.read(4) == b"PET1"
            w, h, n = struct.unpack("<HHH", f.read(6))
            self.w = w
            self.h = h
            row = w * h * 2
            for _ in range(n):
                kind = struct.unpack("<B", f.read(1))[0]
                f.read(1)
                base = f.read(row)
                f.read(row)
                self.kinds.setdefault(kind, []).append(base)
        self.pose = 0
        self.seq = 0
        self._next = None
        self.x = 300 + (178 - self.w) // 2
        self.py = H - self.h - 2
        self._rects = {}

    def screen_rect(self):
        """当前工作帧里笔记本屏幕内部矩形（实测并缓存）"""
        key = self.seq
        r = self._rects.get(key)
        if r is not None:
            return r
        frames = self.kinds.get(1) or []
        if not frames:
            return None
        r = screen_rect(frames[key % len(frames)], self.w)
        self._rects[key] = r
        return r

    def set_pose(self, kind):
        if kind not in self.kinds:
            kind = 0
        if kind != self.pose:
            self.pose = kind
            self.seq = 0
            self._next = None       # 换姿态后立即从第 0 帧开始计时

    def step(self, now):
        """按时间推进动画帧：调用频率与视觉帧率解耦，返回是否换帧"""
        if self._next is None:
            self._next = now
        if now < self._next:
            return False
        frames = self.kinds.get(self.pose) or self.kinds[0]
        self.seq = (self.seq + 1) % len(frames)
        self._next = now + self.FRAME_SEC.get(self.pose, 0.3)
        return True

    def blit(self, cv):
        frames = self.kinds.get(self.pose) or self.kinds[0]
        buf = frames[self.seq % len(frames)]
        x0 = int(self.x)
        y0 = self.py
        # 目标矩形可能越界（换帧尺寸/改布局），先裁剪再贴，避免 slice 赋值撑长缓冲区
        left = max(0, -x0)
        right = min(self.w, W - x0)
        top = max(0, -y0)
        bot = min(self.h, H - y0)
        if right <= left or bot <= top:
            return
        row = self.w * 2
        span = (right - left) * 2
        for y in range(top, bot):
            i = ((y0 + y) * W + x0 + left) * 2
            s = y * row + left * 2
            cv.buf[i:i + span] = buf[s:s + span]


# ---------------------------------------------------------------- data
def read(p, default=""):
    try:
        with open(p) as f:
            return f.read().strip()
    except Exception:
        return default


def _num(v):
    """非数值或非有限值（NaN/Inf）统一返回 None"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _clean(d):
    """净化外部推送数据：JSON 允许 NaN/Inf 字面量，直接参与绘制会抛异常"""
    if not isinstance(d, dict):
        return {}
    d["ts"] = _num(d.get("ts")) or 0.0
    for k in ("trae", "dsh"):
        e = d.get(k)
        if isinstance(e, dict):
            e["ts"] = _num(e.get("ts")) or 0.0
            e["n"] = int(_num(e.get("n")) or 0)
    pc = d.get("pc")
    if isinstance(pc, dict):
        for k in pc:
            pc[k] = _num(pc[k])
    return d


def arrow(cv, x, y, up, col):
    """9x9 实心箭头，y 为顶部（字体图集里没有 ↑↓，直接画）"""
    cx = x + 4
    for i in range(5):
        half = i if up else 4 - i
        yy = y + i if up else y + 4 + i
        cv.fill(cx - half, yy, cx + half + 1, yy + 1, col)
    if up:
        cv.fill(cx - 1, y + 5, cx + 2, y + 10, col)
    else:
        cv.fill(cx - 1, y, cx + 2, y + 5, col)


_CHART_CACHE = {"key": None, "rows": None}


def chart(cv, x0, y0, x1, y1, hist, col, fillcol):
    """面积图：hist 不变时复用预渲染的行，仅做 slice 写入"""
    n = len(hist)
    if n < 2:
        return
    key = (x0, y0, x1, y1, tuple(hist),
           col[0], col[1], fillcol[0], fillcol[1])
    rows = _CHART_CACHE["rows"]
    if _CHART_CACHE["key"] != key or rows is None:
        ww = x1 - x0
        hh = y1 - y0
        cb = bytes((col[0], col[1]))
        fb = bytes((fillcol[0], fillcol[1]))
        bg = bytes((BG[0], BG[1]))
        tops = []
        for x in range(ww):
            idx = int(x * (n - 1) / max(1, ww - 1))
            v = hist[idx]
            if v != v:            # NaN 参与比较恒为 False，必须显式判定
                v = 0.0
            elif v < 0.0:
                v = 0.0
            elif v > 1.0:
                v = 1.0
            top = int(y1 - v * hh)
            if top < y0:
                top = y0
            elif top > y1:
                top = y1
            tops.append(top - y0)
        rows = []
        for y in range(hh):
            # join 一次成形：逐像素 += 会为每个像素分配一个 bytes，慢一个数量级
            rows.append(b"".join(
                bg if y < t else (cb if (y - t) % 3 == 0 else fb) for t in tops))
        _CHART_CACHE["key"] = key
        _CHART_CACHE["rows"] = rows
    buf = cv.buf
    for y, row in enumerate(rows):
        base = ((y0 + y) * W + x0) * 2
        buf[base:base + len(row)] = row


def fmt_kb(v):
    return "%.1fM" % (v / 1024.0) if v >= 1024 else "%dK" % int(v)


_TASK_CACHE = {"mtime": None, "data": None}


def task_status():
    # 按 mtime 缓存：主循环 20Hz 调用，但数据 2s 才更新一次
    try:
        mt = os.path.getmtime(STATUS_JSON)
    except OSError:
        return None
    if mt != _TASK_CACHE["mtime"]:
        try:
            with open(STATUS_JSON) as f:
                d = _clean(json.load(f))
        except Exception:
            return None
        _TASK_CACHE["mtime"] = mt
        _TASK_CACHE["data"] = d
    d = _TASK_CACHE["data"]
    if time.time() - (d.get("ts") or 0) > 40:
        return None
    return d


# ---------------------------------------------------------------- ui
class UI:
    def __init__(self):
        self.cv = Canvas()
        self.font = Font(os.path.join(BASE, "fontatlas.dat"))
        self.pet = Pet(os.path.join(BASE, "pet.bin"))
        self.hist = [0.0] * 30
        self.pet_rect = (0, 46, 196, 280)
        self.last_active = time.time()
        self.work_count = 0
        self._task_sig = None
        self._pet_key = None
        # (姿态, 帧, 任务数) -> 已合成的宠物矩形像素：动画循环第二轮起直接贴回
        self._pet_cache = OrderedDict()
        self._task_layer = None     # 任务栏整条像素，签名不变时直接贴回
        self._rp_key = None         # 右侧数据区依赖的数值元组
        self._rp_layer = None       # 右侧数据区像素，数值不变时直接贴回
        self._hist_key = None
        self._dirty = None          # 本次绘制真正改变了像素的行范围 [y0, y1)

    def _mark(self, y0, y1):
        """记录脏行：只把真正变化的行推给 framebuffer，避免整屏 300KB 淹没时钟更新"""
        if self._dirty is None:
            self._dirty = [y0, y1]
        else:
            d = self._dirty
            d[0] = min(d[0], y0)
            d[1] = max(d[1], y1)

    def draw_header(self):
        """顶部栏单独成方法：秒数变化时只重绘这 46 行，不必整屏重画"""
        cv, f = self.cv, self.font
        cv.fill(0, 0, W, 44, BG)
        cv.fill(0, 0, W, 2, CYAN_D)
        # 必须显式传入时间元组：无参 strftime/localtime 走内核粗粒度时钟，
        # 整秒后几毫秒内仍返回上一秒，会让秒数偶尔整秒跳过
        now = time.localtime(time.time())
        # 时钟在前
        clock_s = time.strftime("%H:%M:%S", now)
        cv.text_cached(f, "clock", 10, 2, clock_s, 28, CYAN)
        x = 10 + f.width(clock_s, 28) + 14
        # 星期
        wd = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")[now.tm_wday]
        cv.text_cached(f, "wd", x, 2, wd, 28, CYAN)
        x += f.width(wd, 28) + 14
        # 日期在后
        dt = time.strftime("%m-%d", now)
        cv.text_cached(f, "date", x, 2, dt, 28, CYAN)

        up = int(float(read("/proc/uptime", "0").split()[0]))
        up_s = "up %dd%02dh" % (up // 86400, (up % 86400) // 3600) if up > 86400 else \
               "up %02dh%02dm" % (up // 3600, (up % 3600) // 60)
        pi_temp = int(read("/sys/class/thermal/thermal_zone0/temp", "0")) / 1000.0
        up_s += " | %d\u00b0C" % pi_temp
        cv.text_cached(f, "up", W - 10 - f.width(up_s, 16), 14, up_s, 16, TOPINFO)
        if read("/sys/class/hwmon/hwmon1/in0_lcrit_alarm", "0") == "1":
            lx = W - 10 - f.width(up_s, 16) - 14
            for dy in range(12):
                w = 4 - dy if dy < 4 else (2 if dy < 8 else dy - 6)
                for dx in range(w):
                    cv.px(lx + dx, 14 + dy, RED)
        cv.hline(8, W - 8, 44, GRID)
        self._mark(0, 46)

    def draw(self, st=None):
        cv, f = self.cv, self.font
        self._dirty = None
        self.draw_header()

        # ---------- 右：数据区 ----------
        # 左区由宠物图层、右区由数据图层整块覆盖，无需每帧无条件全清
        pc = (st or {}).get("pc") or {}
        cp, mem = pc.get("cpu"), pc.get("mem")
        used, total = pc.get("mem_used"), pc.get("mem_total")
        du, dt_g = pc.get("disk_used"), pc.get("disk_total")
        dsk = pc.get("disk")
        down, upn = pc.get("down"), pc.get("up")

        rx = 196
        rkey = (cp, mem, used, total, du, dt_g, dsk, down, upn)
        if rkey == self._rp_key and self._rp_layer is not None:
            self._paste_rect(rx, 46, W, 280, self._rp_layer)
        else:
            self._rp_key = rkey
            self._mark(rx, 280)
            cv.fill(rx, 46, W, 280, BG)
            cv.text_cached(f, "pcpu", rx, 50, "PC CPU", 16, DIM)
            cv.text_cached(f, "cpuv", rx, 64,
                           "--" if cp is None else "%d%%" % int(cp), 44, CYAN)

            for i, (label, val, txt, col) in enumerate((
                    ("MEM", (mem or 0) / 100.0,
                     "--" if used is None else "%.1f/%dG" % (used, total), BLUE_BRIGHT),
                    ("DSK", (dsk or 0) / 100.0,
                     "--" if du is None else "%.0f/%dG" % (du, dt_g), GREEN),
                    ("NET", min(1.0, (down or 0) / 2000.0),
                     "--" if down is None else "%s/%s" % (fmt_kb(down), fmt_kb(upn or 0)),
                     AMBER))):
                yy = 118 + i * 30
                # 圆环按 20px 字高放大
                cv.ring(rx + 11, yy + 9, 11, 3, val, col)
                cv.text_cached(f, "lbl" + label, rx + 30, yy, label, 20, DIM)
                vx = rx + 30 + f.width(label, 20) + 8
                if label == "NET" and down is not None:
                    dv = fmt_kb(down)
                    uv = fmt_kb(upn or 0)
                    arrow(cv, vx, yy + 5, False, GREEN)
                    cv.text_cached(f, "netd", vx + 15, yy, dv, 20, WHITE)
                    ux = vx + 15 + f.width(dv, 20) + 12
                    arrow(cv, ux, yy + 5, True, AMBER)
                    cv.text_cached(f, "netu", ux + 15, yy, uv, 20, WHITE)
                else:
                    cv.text_cached(f, "val" + label, vx, yy, txt, 20, col)
            self._rp_layer = self._crop_rect(rx, 46, W, 280)

        # ---------- 左：鲸鱼 ----------
        self.update_pet(st)
        self.work_count = work_count(st)
        # 左区不再被清空，宠物没变化时无需重贴（屏保会覆盖它，届时作废缓存）
        r = self.draw_pet()
        if r:
            self._mark(r[0], r[1])

        # ---------- 底部曲线横贯 ----------
        # 只在数据更新时推进历史：整屏 5Hz 重绘，否则曲线会 5 倍速滚动
        hkey = (st or {}).get("ts") if st else None
        if hkey is not None and hkey != self._hist_key:
            self._hist_key = hkey
            self.hist.append((cp or 0.0) / 100.0)
            self.hist = self.hist[-30:]
        cv.fill(196, 208, W, 210, GRID)
        prev_chart = _CHART_CACHE["key"]
        chart(cv, 196, 210, W, 274, self.hist, CYAN, rgb(8, 40, 52))
        if _CHART_CACHE["key"] != prev_chart:
            self._mark(208, 276)

        # ---------- 底部任务单行 ----------
        if self.draw_tasks(st):
            self._mark(276, 320)
        return self._dirty

    def update_pet(self, st):
        now = time.time()
        items = [st[k] for k in ("trae", "dsh") if st and st.get(k)]
        states = [d.get("st") for d in items]
        if "error" in states:
            self.pet.set_pose(5)
        elif "waiting" in states:
            self.pet.set_pose(2)
        elif "working" in states:
            self.pet.set_pose(1)
        elif any(d.get("st") == "done" and now - (d.get("ts") or 0) < 10 for d in items):
            self.pet.set_pose(4)
        elif now - self.last_active > 180:
            self.pet.set_pose(3)
        else:
            self.pet.set_pose(0)
        if any(s in ("working", "waiting", "error") for s in states) or \
                any(d.get("st") == "done" and now - (d.get("ts") or 0) < 10 for d in items):
            self.last_active = now

    def draw_tasks(self, st):
        # 内容签名：只有状态变化时才重新排版（28px 大字很贵）
        sig = []
        for key in ("trae", "dsh"):
            d = (st or {}).get(key) if st else None
            if not d:
                sig.append((key, None, None, None))
            else:
                s = d.get("st")
                # working/waiting/error 不显示时间，ts 每 2s 变，纳入签名会白白重绘
                ts = None if s in ("working", "waiting", "error") else d.get("ts")
                sig.append((key, s, d.get("n"), ts))
        sig.append(st is None)
        sig = tuple(sig)
        if sig == self._task_sig:
            # 上方区域每帧被清空，这里贴回缓存的任务栏图层（含分隔线/红框）
            if self._task_layer is not None:
                self._paste_band(276, 320, self._task_layer)
            return False
        self._task_sig = sig

        cv, f = self.cv, self.font
        cv.fill(0, 276, W, 320, BG)
        cv.hline(0, W, 276, PANEL2)
        if st is None:
            cv.frame(0, 276, W, 319, RED)

        for i, (label, key) in enumerate((("TRAE", "trae"), ("DSH", "dsh"))):
            d = (st or {}).get(key) if st else None
            s = (d or {}).get("st", "off")
            col = {"working": AMBER, "done": GREEN, "waiting": CYAN,
                   "error": RED}.get(s, DIM) if d else RED
            ts = (d or {}).get("ts") or 0
            hm = time.strftime("%H:%M", time.localtime(ts)) if ts else ""
            if not d:
                txt, extra = "OFF", ""
            elif s == "working":
                n = int(d.get("n") or 0)
                txt, extra = "RUN", ("x%d" % n if n > 1 else "")
            elif s == "waiting":
                txt, extra = "WAIT", ""
            elif s == "done":
                txt, extra = "DONE", hm
            elif s == "error":
                txt, extra = "ERROR", ""
            else:
                txt, extra = "IDLE", hm

            x = 12 + i * 234
            y = 288
            f.draw(cv, x, y, label, 28, WHITE)
            sx = x + f.width(label, 28) + 10
            cv.fill(sx, y + 9, sx + 11, y + 20, col)
            sx += 17
            f.draw(cv, sx, y, txt, 28, col)
            if extra:
                # 时间/数量用 20px，塞在状态字右边
                ex_size = 20
                f.draw(cv, sx + f.width(txt, 28) + 8,
                       y + 8, extra, ex_size, DIM)
        self._task_layer = self._crop_band(276, 320)
        return True

    def _crop_band(self, y0, y1):
        buf = self.cv.buf
        w = W * 2
        out = bytearray()
        for y in range(y0, y1):
            i = y * w
            out += buf[i:i + w]
        return bytes(out)

    def _paste_band(self, y0, y1, data):
        buf = self.cv.buf
        w = W * 2
        for k, y in enumerate(range(y0, y1)):
            i = y * w
            j = k * w
            buf[i:i + w] = data[j:j + w]

    def draw_pet(self, repaint=False):
        """repaint=True：目标矩形刚被清空，必须写回像素（优先复用已合成图层）。
        返回需推送到屏幕的行范围 (y0, y1)，None 表示无需刷新。"""
        cv = self.cv
        x0, y0, x1, y1 = self.pet_rect
        self.pet.x = x0 + (x1 - x0 - self.pet.w) // 2
        self.pet.py = y0 + (y1 - y0 - self.pet.h) // 2
        key = (self.pet.pose, self.pet.seq, self.work_count)
        pose_changed = self._pet_key is None or self._pet_key[0] != key[0]
        if key == self._pet_key and not repaint:
            return None
        layer = self._pet_cache.get(key)
        if layer is not None:
            # 合成结果整块贴回：省掉每帧 25 次 fill（光晕 6 圈）+ 字形逐点绘制
            self._paste_rect(x0, y0, x1, y1, layer)
        else:
            cv.fill(x0, y0, x1, y1, BG)
            glow = {1: CYAN_D, 2: rgb(90, 70, 10), 4: rgb(8, 70, 45),
                    5: rgb(90, 20, 20), 3: rgb(18, 24, 38)}.get(self.pet.pose)
            if glow:
                cx = (x0 + x1) // 2
                cy = (y0 + y1) // 2
                for r in range(76, 40, -6):
                    cv.frame(cx - r, cy - r * 3 // 4, cx + r, cy + r * 3 // 4, glow)
            self.pet.blit(cv)
            n = self.work_count
            if n > 0 and self.pet.pose == 1:
                r = self.pet.screen_rect()
                if r:
                    txt = "99+" if n > 99 else str(n)
                    size = 44 if len(txt) == 1 else (28 if len(txt) == 2 else 20)
                    tw = self.font.width(txt, size)
                    rx0, ry0, rx1, ry1 = r
                    lo, hi = self.font.vbox(txt, size)
                    tx = int(self.pet.x) + (rx0 + rx1) // 2 + 7 - tw // 2
                    ty = int(self.pet.py) + (ry0 + ry1) // 2 + 7 - (lo + hi) // 2
                    self.font.draw(cv, tx, ty, txt, size, rgb(40, 58, 133), shear=0.12)
            layer = self._crop_rect(x0, y0, x1, y1)
            self._pet_cache[key] = layer
            if len(self._pet_cache) > 12:      # 12 × 92KB ≈ 1.1MB，覆盖 6 帧 × 2 种任务数
                self._pet_cache.popitem(last=False)
        self._pet_key = key
        if repaint:
            return None      # 整屏刷新路径会推送全部行
        # 光晕只在姿态变化时重画；同一姿态内换帧只需推宠物贴图所在行（150 行 ≈ 144KB）
        if pose_changed:
            return y0, y1
        return int(self.pet.py), int(self.pet.py) + self.pet.h

    def _crop_rect(self, x0, y0, x1, y1):
        buf = self.cv.buf
        w = (x1 - x0) * 2
        out = bytearray()
        for y in range(y0, y1):
            i = (y * W + x0) * 2
            out += buf[i:i + w]
        return bytes(out)

    def _paste_rect(self, x0, y0, x1, y1, data):
        buf = self.cv.buf
        w = (x1 - x0) * 2
        for k, y in enumerate(range(y0, y1)):
            i = (y * W + x0) * 2
            j = k * w
            buf[i:i + w] = data[j:j + w]

    def draw_saver(self, now):
        self._pet_key = None      # 屏保会覆盖左上区域，唤醒后必须重新合成宠物
        if SAVER == "whale":
            self.draw_saver_whale(now)
        elif SAVER == "breath":
            self.draw_saver_breath(now)
        else:
            self.draw_saver_clock(now)

    def draw_saver_clock(self, now):
        cv, f = self.cv, self.font
        cv.fill(0, 0, W, H, BG)
        # 极暗时钟：接近息屏，仅留时间
        lt = time.localtime(now)
        hm = time.strftime("%H:%M", lt)
        sc = 3
        col_main = rgb(52, 82, 108)       # 统一亮色
        col_date = col_main
        w = f.width(hm, 44) * sc
        f.draw(cv, (W - w) // 2, 96, hm, 44, col_main, sc)
        dt = time.strftime("%m-%d", lt) + "  " + \
             ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")[lt.tm_wday]
        f.draw(cv, (W - f.width(dt, 20)) // 2, 210, dt, 20, col_date)

    def draw_saver_whale(self, now):
        """息屏待机：鲸鱼趴睡轻轻起伏，右下角暗色时间"""
        cv = self.cv
        off = int(round(math.sin(now * 0.9) * 2))
        cv.fill(0, 0, W, H, BG)
        self.pet.set_pose(3)
        self.pet.x = (W - self.pet.w) // 2
        self.pet.py = H - self.pet.h - 10 + off
        self.pet.blit(cv)
        hm = time.strftime("%H:%M", time.localtime(now))
        self.font.draw(cv, W - 12 - self.font.width(hm, 20), 292, hm, 20, rgb(62, 78, 104))

    def draw_saver_breath(self, now):
        """呼吸待机：近黑背景 + 中央一点极弱的呼吸光斑，右下角暗时间"""
        cv = self.cv
        cv.fill(0, 0, W, H, BG)
        ph = 0.5 + 0.5 * math.sin(now * 0.85)
        cx, cy = W // 2, 140
        hv = int(8 + 26 * ph)
        disc(cv, cx, cy, 30, rgb(hv // 3, hv, hv))
        cvv = int(26 + 66 * ph)
        disc(cv, cx, cy, 9, rgb(cvv // 2, cvv, cvv))
        cvv2 = min(160, cvv + 30)
        disc(cv, cx, cy, 4, rgb(cvv2 // 2, cvv2, cvv2))
        hm = time.strftime("%H:%M", time.localtime(now))
        self.font.draw(cv, W - 12 - self.font.width(hm, 20), 292, hm, 20, rgb(40, 50, 68))

    def flush(self):
        with open(FB, "wb") as f:
            f.write(self.cv.buf)

    def flush_rows(self, y0, y1):
        """整行连续写入；逐行写会触发 fbtft 脏区判断异常，导致整屏重刷闪烁"""
        fd = os.open(FB, os.O_WRONLY)
        try:
            i = y0 * W * 2
            os.pwrite(fd, self.cv.buf[i:y1 * W * 2], i)
        finally:
            os.close(fd)

    def flush_saver(self):
        self.flush_rows(100 if SAVER != "whale" else 150, 320)


def backlight(on):
    """有 sysfs 背光就切亮度；这块 35A 屏的背光引脚被驱动占用，退化为黑屏"""
    base = "/sys/class/backlight"
    if not os.path.isdir(base):
        return
    for dev in os.listdir(base):
        try:
            with open(os.path.join(base, dev, "brightness"), "w") as f:
                f.write("1" if on else "0")
        except OSError:
            pass


def work_count(st):
    """正在跑的任务数：与插件前台显示的 working 会话数一致"""
    n = 0
    for key in ("trae", "dsh"):
        d = (st or {}).get(key) or {}
        if d.get("st") == "working":
            n += max(1, int(d.get("n") or 0))
    return n


def any_active(st):
    # 数据链路断开时按“活跃”处理：保持仪表盘可见（红框 OFF），
    # 否则屏保黑屏会掩盖掉链路故障，用户无法判断是空闲还是推送挂了
    if st is None:
        return True
    for key in ("trae", "dsh"):
        d = st.get(key) or {}
        if d.get("st") in ("working", "waiting", "done", "error"):
            return True
    return False


def main():
    idle_off = int(os.environ.get("PI_IDLE_SEC", "600"))
    ui = UI()
    ui.draw(task_status())
    ui.flush()
    last_full = 0.0
    last_dkey = None
    last_sec = 0
    last_saver = 0.0
    last_pet = 0.0
    last_active = time.time()
    sleeping = False
    while True:
        now = time.time()
        st = task_status()
        active = any_active(st)
        if sleeping:
            if active:
                sleeping = False
                last_active = now
                backlight(True)
                ui.draw(st)
                ui.flush()
            else:
                if now - last_saver >= 2.0:
                    ui.draw_saver(now)
                    ui.flush_saver()
                    last_saver = now
                time.sleep(0.2)
                continue
        if active:
            last_active = now
        elif now - last_active > idle_off:
            sleeping = True
            ui.draw_saver(now)
            ui.flush()
            last_saver = now
            backlight(False)
            continue
        # 宠物动画：20Hz 检查换帧，实际帧率由 Pet.FRAME_SEC 决定，只推宠物所在行
        if now - last_pet >= 0.05:
            if ui.pet.step(now):
                r = ui.draw_pet()
                if r:
                    ui.flush_rows(r[0], r[1])
            last_pet = now
        # 两级刷新：数据变了整屏重画；只有秒数变了就只重画顶部 46 行
        sec = int(now)
        dkey = ((st or {}).get("ts") if st else None, st is not None)
        if dkey != last_dkey and now - last_full >= 0.2:
            r = ui.draw(st)
            if r:                       # 只推真正变化的行，不整屏推 300KB
                ui.flush_rows(r[0], r[1])
            last_full = now
            last_dkey = dkey
            last_sec = sec
        elif sec != last_sec:
            ui.draw_header()
            ui.flush_rows(0, 46)
            last_sec = sec
        # 睡到下个整秒与常规间隔中较近的那个：秒数准点跳，唤醒次数不变
        time.sleep(min(0.05, 1.0 - (time.time() % 1.0) + 0.002))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)

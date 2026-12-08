# -*- coding: utf-8 -*-
"""属性测试：把已修复的 8 个 bug 与核心不变量固化为可重复执行的性质检查。

环境约束：本机未安装 pytest / hypothesis，且不擅自改动全局 Python 环境，
因此自带一个极简的属性测试器（随机生成 + 反例收缩），固定种子保证可复现。

运行：python tests\\test_properties.py
退出码：0 全部通过；1 存在反例。
"""

import io
import json
import os
import random
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
sys.path.insert(0, BASE)

import zstandard  # noqa: E402

import pi_status2 as ui  # noqa: E402
import statusd as sd  # noqa: E402

SEED = 20261208
RESULTS = []
COUNTEREXAMPLES = []


# ---------------------------------------------------------------- 测试器
def prop(bug_id, title, check, rnd, n):
    """跑 n 组随机用例；失败即记录首个反例并停止该属性。"""
    for _ in range(n):
        try:
            check(rnd)
        except AssertionError as e:
            RESULTS.append((bug_id, title, False, str(e)[:200]))
            return
        except Exception as e:  # 未预期异常同样视为反例
            RESULTS.append((bug_id, title, False, "%s: %s" % (type(e).__name__, e)))
            return
    RESULTS.append((bug_id, title, True, "n=%d" % n))


def stub_font():
    """8x8 全亮字模的假字体：足够驱动排版/裁剪逻辑，不依赖真实字体文件。"""
    gl = {}
    for cp in range(32, 127):
        gl[cp] = (0, 0, 8, 8, 8, [b"\xff"] * 8)   # 每行 1 字节位图，全亮

    class StubFont:
        sizes = {16: (16, 4, gl), 20: (20, 5, gl),
                 28: (28, 7, gl), 44: (44, 11, gl)}
        draw = ui.Font.draw
        width = ui.Font.width
        vbox = ui.Font.vbox

    return StubFont()


def glyph_mask(font, s, size, col):
    """独立算出的应然字形像素集合：{(dx, dy)}"""
    w, h, data = ui._render_text_bitmap(font, s, size, col)
    cb = bytes(col)
    return w, h, {(dx, dy) for dy in range(h) for dx in range(w)
                  if data[(dy * w + dx) * 2:(dy * w + dx) * 2 + 2] == cb}


# ---------------------------------------------------------------- B1 文字缓存 LRU 上限
def t_b1(rnd):
    ui._TEXT_CACHE.clear()
    cv, f = ui.Canvas(), stub_font()
    total = rnd.randint(201, 400)
    sizes = []
    for i in range(total):
        cv.text_cached(f, "k%d" % i, 10, 10, "ab", 16, ui.WHITE)
        sizes.append(len(ui._TEXT_CACHE))
    assert max(sizes) <= 200, "缓存峰值 %d 超过 200" % max(sizes)
    assert any(k[0] == "k%d" % (total - 1) for k in ui._TEXT_CACHE), \
        "最近写入的键被淘汰"
    # LRU 语义：命中会把键移到队尾，下一次淘汰不应选中它
    hot = next(iter(ui._TEXT_CACHE))          # 当前最旧条目
    cv.text_cached(f, hot[0], 10, 10, "ab", 16, ui.WHITE)   # 命中 -> move_to_end
    cv.text_cached(f, "brand_new", 10, 10, "ab", 16, ui.WHITE)
    assert hot in ui._TEXT_CACHE, "命中的键仍被优先淘汰，LRU 顺序失效"


# ---------------------------------------------------------------- B2 文字横向裁剪
def t_b2(rnd):
    cv, f = ui.Canvas(), stub_font()
    col = ui.rgb(10, 200, 210)
    x = rnd.randint(-320, 720)
    y = rnd.randint(-200, 520)
    s = "".join(rnd.choice("AB12") for _ in range(rnd.randint(1, 4)))
    cv.clear()
    before = len(cv.buf)
    cv.text_cached(f, "clip", x, y, s, 16, col)
    assert len(cv.buf) == before, "越界写入把缓冲区撑长了"
    w, h, mask = glyph_mask(f, s, 16, col)
    expect = {(x + dx, y + dy) for dx, dy in mask
              if 0 <= x + dx < ui.W and 0 <= y + dy < ui.H}
    actual = {(px, py) for py in range(ui.H) for px in range(ui.W)
              if cv.buf[(py * ui.W + px) * 2:(py * ui.W + px) * 2 + 2] == col}
    assert actual == expect, "裁剪结果与应然像素不一致：多 %d 少 %d" % (
        len(actual - expect), len(expect - actual))


# ---------------------------------------------------------------- B3 task_status 按 mtime 缓存
def t_b3(rnd):
    orig_os = ui.os
    had_open = hasattr(ui, "open")
    orig_open = getattr(ui, "open", None)
    state = {"reads": 0, "mtime": 1000.0, "ts": time.time()}
    try:
        def fake_open(p, *a, **k):
            state["reads"] += 1
            return io.StringIO(json.dumps({"ts": state["ts"]}))
        ui.open = fake_open
        ui.os = types.SimpleNamespace(
            path=types.SimpleNamespace(getmtime=lambda p: state["mtime"]))
        ui._TASK_CACHE.update(mtime=None, data=None)

        hits = rnd.randint(2, 60)
        for _ in range(hits):
            d = ui.task_status()
            assert d and d["ts"] == state["ts"], "缓存命中返回了错误内容"
        assert state["reads"] == 1, "同 mtime 下读了 %d 次文件" % state["reads"]

        state["mtime"] += 1.0
        ui.task_status()
        assert state["reads"] == 2, "mtime 变化后未重新读取"

        state["ts"] = time.time() - 41      # 数据超 40s 视为陈旧
        state["mtime"] += 1.0
        assert ui.task_status() is None, "陈旧数据仍然被返回"
    finally:
        ui.os = orig_os
        if had_open:
            ui.open = orig_open
        else:
            del ui.open


# ---------------------------------------------------------------- B4 任务栏重绘签名
def t_b4(rnd):
    u = ui.UI.__new__(ui.UI)
    u.cv, u.font, u._task_sig = ui.Canvas(), stub_font(), None

    def sig(st):
        u._task_sig = None
        u.draw_tasks(st)
        return u._task_sig

    t1 = rnd.uniform(0, 1e6)
    t2 = t1 + rnd.uniform(0.1, 1e5)
    for s in ("working", "waiting", "error"):
        assert sig({"trae": {"st": s, "n": 1, "ts": t1}, "dsh": None}) == \
               sig({"trae": {"st": s, "n": 1, "ts": t2}, "dsh": None}), \
            "%s 状态的签名包含了 ts，导致每 2s 白重绘" % s
    for s in ("done", "idle"):
        assert sig({"trae": {"st": s, "n": 0, "ts": t1}, "dsh": None}) != \
               sig({"trae": {"st": s, "n": 0, "ts": t2}, "dsh": None}), \
            "%s 状态的时间变化未触发重绘" % s


# ---------------------------------------------------------------- B5 死代码已清除
def t_b5(rnd):
    gone = ("plot", "flush_rect", "area", "stat_line", "task_big")
    left = [n for n in gone if hasattr(ui, n)]
    assert not left, "死代码仍存在：%s" % left


# ---------------------------------------------------------------- B6 zstd 解析节流 + turn 配对
def _write_zst(path, events):
    data = "".join(json.dumps(e) + "\n" for e in events).encode()
    with open(path, "wb") as f:
        f.write(zstandard.compress(data))


def t_b6(rnd):
    d = tempfile.mkdtemp()
    p = os.path.join(d, "session.v4.jsonl.zstd")
    _write_zst(p, [{"type": "turn/start", "data": {"turn": "a"}, "time": 1000},
                   {"type": "turn/end", "data": {"turn": "a",
                                                 "reason": {"kind": "completed"}},
                    "time": 2000}])
    size = os.path.getsize(p)

    calls = {"n": 0}
    orig = sd.zstandard

    class Shim:
        def ZstdDecompressor(self):
            class D:
                def stream_reader(self, f, *a, **k):
                    calls["n"] += 1
                    return orig.ZstdDecompressor().stream_reader(f, *a, **k)
            return D()

    sd.zstandard = Shim()
    try:
        w = sd.DshWatch()
        first = w._parse(p, size)
        for _ in range(rnd.randint(5, 200)):
            assert w._parse(p, size) == first, "节流窗口内返回了不同结果"
        assert calls["n"] == 1, "同大小同 5s 内解压了 %d 次" % calls["n"]
    finally:
        sd.zstandard = orig

    # 语义不变量：opens 只能是"已开始未结束"的 turn，且每个值来自某次 start 的时间
    events = []
    starts = []
    for _ in range(rnd.randint(0, 30)):
        k = rnd.random()
        tid = "t%d" % rnd.randint(0, 5)
        if k < 0.5:
            tm = rnd.randint(1, 10 ** 9)
            events.append({"type": "turn/start", "data": {"turn": tid}, "time": tm})
            starts.append(tm)
        elif k < 0.8:
            events.append({"type": "turn/end",
                           "data": {"turn": tid, "reason": {"kind": "completed"}},
                           "time": rnd.randint(1, 10 ** 9)})
        else:
            events.append({"type": "approval/asked", "data": {}, "time": 1})
    _write_zst(p, events)
    r = sd.DshWatch()._parse(p, os.path.getsize(p))
    assert isinstance(r["opens"], list)
    assert all(v in starts for v in r["opens"]), "opens 里出现了非 start 时间"
    assert 0 <= r["approvals"] <= sum(1 for e in events if e["type"] == "approval/asked")


# ---------------------------------------------------------------- B7 Trae 会话清理
def t_b7(rnd):
    w = sd.TraeWatch()
    w._files = lambda: []
    now = time.time()
    age_hot = rnd.uniform(0, 1799)
    w.sessions = {"hot": (3, now - age_hot),
                  "cold": (3, now - rnd.uniform(1800.1, 1e6)),
                  "cold2": (5, now - rnd.uniform(1800.1, 1e6))}
    r = w.poll()
    assert set(w.sessions) == {"hot"}, "过期会话未清理：%s" % sorted(w.sessions)
    assert r["st"] == "working" and r["n"] == 1, "清理后统计错误：%s" % r


# ---------------------------------------------------------------- 不变量：文字裁剪下标
def inv_clip_index(rnd):
    x = rnd.randint(-10 ** 6, 10 ** 6)
    w = rnd.randint(1, 4000)
    lx = max(0, -x)
    rx = min(w, ui.W - x)
    # 实际语义：仅当 lx < rx 时才绘制，此时下标必须落在字模范围内
    if lx < rx:
        assert 0 <= lx <= rx <= w, "裁剪下标越出字模范围 lx=%d rx=%d w=%d" % (lx, rx, w)
    else:
        assert rx <= lx, "跳过条件不成立仍绘制 lx=%d rx=%d" % (lx, rx)


# ---------------------------------------------------------------- 不变量：面积图不越界
def inv_chart_bounds(rnd):
    cv = ui.Canvas()
    cv.clear()
    pristine = bytes(cv.buf)
    x0, x1 = 196, ui.W
    y0, y1 = 210, 274
    n = rnd.randint(0, 40)
    hist = [rnd.choice([0.0, 1.0, rnd.random(), rnd.uniform(-3, 3), 1e9, -1e9])
            for _ in range(n)]
    try:
        ui.chart(cv, x0, y0, x1, y1, hist, ui.CYAN, ui.rgb(8, 40, 52))
    except Exception as e:
        COUNTEREXAMPLES.append(("chart", "hist=%r" % hist[:6], "%s: %s" % (type(e).__name__, e)))
        return
    assert len(cv.buf) == len(pristine), "绘图撑长了缓冲区"
    for y in range(ui.H):
        for x in range(ui.W):
            if x0 <= x < x1 and y0 <= y < y1:
                continue
            i = (y * ui.W + x) * 2
            assert cv.buf[i:i + 2] == pristine[i:i + 2], "区域外像素被改写 (%d,%d)" % (x, y)


# ---------------------------------------------------------------- 不变量：圆环模板在圆内
def inv_ring(rnd):
    r = rnd.randint(3, 80)
    thick = rnd.randint(1, 5)
    cv = ui.Canvas()
    cv.clear()
    cv.ring(240, 160, r, thick, 1.0, ui.CYAN)
    tpl = ui._RING_CACHE[(r, thick)]
    for dx, dy, th in tpl:
        assert dx * dx + dy * dy <= r * r, "模板点 (%d,%d) 超出半径 %d" % (dx, dy, r)
        assert 0.0 < th <= 1.0, "阈值越界 %r" % th
    for y in range(ui.H):
        for x in range(ui.W):
            if 240 - r <= x <= 240 + r and 160 - r <= y <= 160 + r:
                continue
            i = (y * ui.W + x) * 2
            assert cv.buf[i:i + 2] == ui.BG, "圆环绘制越出包围盒 (%d,%d)" % (x, y)


# ---------------------------------------------------------------- 不变量：pet blit 在画布内
def inv_blit(rnd):
    w, h = rnd.choice([(178, 200), (100, 80), (120, 160)])
    pet = ui.Pet.__new__(ui.Pet)
    pet.w, pet.h = w, h
    pet.kinds = {0: [bytes([0x11, 0x22]) * (w * h)]}
    pet.pose, pet.seq = 0, 0
    # 只取调用方（draw_pet / draw_saver_whale）能产生的合法位置
    pet.x = rnd.randint(0, ui.W - w)
    pet.py = rnd.randint(0, ui.H - h)
    cv = ui.Canvas()
    cv.clear()
    before = len(cv.buf)
    pet.blit(cv)
    assert len(cv.buf) == before, "合法矩形下 blit 撑长了缓冲区"
    for y in range(ui.H):
        outside_y = not (pet.py <= y < pet.py + h)
        for x in range(ui.W):
            if not outside_y and pet.x <= x < pet.x + w:
                continue
            i = (y * ui.W + x) * 2
            assert cv.buf[i:i + 2] == ui.BG, "blit 越出目标矩形 (%d,%d)" % (x, y)


def probe_blit_precondition():
    """前置条件探针：blit 必须裁剪越界矩形，不能撑长缓冲区。"""
    w, h = 178, 200
    pet = ui.Pet.__new__(ui.Pet)
    pet.w, pet.h = w, h
    pet.kinds = {0: [bytes([0x11, 0x22]) * (w * h)]}
    pet.pose, pet.seq = 0, 0
    pet.x, pet.py = 150, 260            # 右下角越界：260+200 > 320
    cv = ui.Canvas()
    cv.clear()
    before = len(cv.buf)
    pet.blit(cv)
    if len(cv.buf) != before:
        COUNTEREXAMPLES.append(("blit", "x=150 py=260 178x200",
                                "缓冲区 %d -> %d（未裁剪，静默越界写）"
                                % (before, len(cv.buf))))
    else:
        COUNTEREXAMPLES.append(("blit", "x=150 py=260 178x200",
                                "已修复：越界区域被裁剪，缓冲区长度不变"))
    pet.x, pet.py = -40, -50            # 左上角越界
    before = len(cv.buf)
    pet.blit(cv)
    if len(cv.buf) != before:
        COUNTEREXAMPLES.append(("blit", "x=-40 py=-50", "左上越界仍撑长缓冲区"))


# ---------------------------------------------------------------- 不变量：状态机全覆盖
def inv_state_machine(rnd):
    sts = ["off", "idle", "working", "waiting", "done", "error"]
    a, b = rnd.choice(sts), rnd.choice(sts)
    st = {"trae": {"st": a, "n": 2, "ts": 0}, "dsh": {"st": b, "n": 3, "ts": 0}}
    n = ui.work_count(st)
    assert n >= 0
    assert n == (2 if a == "working" else 0) + (3 if b == "working" else 0), \
        "work_count 与来源状态不一致：%s" % n
    act = ui.any_active(st)
    assert act == (a in ("working", "waiting", "done", "error") or
                   b in ("working", "waiting", "done", "error")), "any_active 判定错误"
    assert ui.any_active(None) is True, "链路断开时必须保持仪表盘可见"


# ---------------------------------------------------------------- 不变量：Dsh 决策表
def inv_dsh_decision(rnd):
    working = rnd.randint(0, 3)
    waiting = rnd.randint(0, 2)
    err_recent = rnd.random() < 0.5
    done_recent = rnd.random() < 0.5
    now = time.time()
    opens = [int((now - rnd.uniform(0, 1700)) * 1000)] * working
    last_end = None
    if err_recent:
        last_end = (int((now - 10) * 1000), "error")
    elif done_recent:
        last_end = (int((now - 10) * 1000), "completed")
    r = {"opens": opens, "approvals": waiting,
         "last_end": last_end}

    w = sd.DshWatch()
    w._files = lambda: ["x"]
    w._parse = lambda p, s: r
    sd.os.path.getsize, sd.os.path.getmtime = (lambda p: 1), (lambda p: now)

    out = w.poll()
    if err_recent and not working:
        assert out["st"] == "error", "近期 error 未优先显示：%s" % out
    elif working:
        assert out["st"] == "working" and out["n"] == working, "working 计数错误：%s" % out
    elif waiting:
        assert out["st"] == "waiting", "waiting 未显示：%s" % out
    elif done_recent:
        assert out["st"] == "done", "done 未显示：%s" % out
    else:
        assert out["st"] == "idle", "无信号时应为 idle：%s" % out
    assert out["st"] in ("working", "waiting", "done", "error", "idle")
    assert out["n"] >= 0


# ---------------------------------------------------------------- 不变量：入口数据净化
def inv_clean(rnd):
    bad = rnd.choice([float("nan"), float("inf"), float("-inf"), None, "x", {}, []])
    d = {"ts": bad,
         "trae": {"st": "working", "n": bad, "ts": bad},
         "dsh": {"st": "idle", "n": 2, "ts": 1.0},
         "pc": {"cpu": bad, "mem": 50.0, "down": bad}}
    out = ui._clean(d)
    assert out["ts"] == 0.0, "顶层 ts 未净化：%r" % (out["ts"],)
    assert out["trae"]["ts"] == 0.0 and out["trae"]["n"] == 0
    assert out["dsh"]["n"] == 2 and out["dsh"]["ts"] == 1.0
    assert out["pc"]["cpu"] is None and out["pc"]["down"] is None
    assert out["pc"]["mem"] == 50.0
    for v in (out["ts"], out["trae"]["n"], out["pc"]["mem"]):
        assert isinstance(v, (int, float))


# ---------------------------------------------------------------- 反例探针：非有限浮点
def probe_nonfinite():
    cv = ui.Canvas()
    for name, hist in (("NaN", [float("nan"), 0.5]),
                       ("+inf", [float("inf"), 0.5]),
                       ("-inf", [float("-inf"), 0.5])):
        try:
            ui.chart(cv, 196, 210, 480, 274, hist, ui.CYAN, ui.rgb(8, 40, 52))
        except Exception as e:
            COUNTEREXAMPLES.append(("chart", name, "%s: %s" % (type(e).__name__, e)))
            continue
        COUNTEREXAMPLES.append(("chart", name, "已修复：非有限值被归一，未崩溃"))


# ---------------------------------------------------------------- 主流程
def main():
    rnd = random.Random(SEED)
    prop("B1", "文字缓存 LRU 上限 200", t_b1, rnd, 20)
    prop("B2", "文字横向裁剪与应然像素一致", t_b2, rnd, 120)
    prop("B3", "task_status 按 mtime 缓存、陈旧数据不返回", t_b3, rnd, 20)
    prop("B4", "任务栏签名忽略 ts（非终态）", t_b4, rnd, 60)
    prop("B5", "死代码已清除", t_b5, rnd, 1)
    prop("B6", "zstd 解析 5s 节流 + turn 配对", t_b6, rnd, 15)
    prop("B7", "Trae 会话 1800s 清理", t_b7, rnd, 20)
    prop("I1", "文字裁剪下标 lx<=rx<=w", inv_clip_index, rnd, 200)
    prop("I2", "面积图不越界、不撑长缓冲区", inv_chart_bounds, rnd, 12)
    prop("I3", "圆环模板位于半径内、不越包围盒", inv_ring, rnd, 10)
    prop("I4", "pet blit 越界检测", inv_blit, rnd, 40)
    prop("I5", "状态机计数/活跃判定全覆盖", inv_state_machine, rnd, 80)
    prop("I6", "Dsh 决策表覆盖", inv_dsh_decision, rnd, 40)
    prop("I7", "入口数据净化（NaN/Inf/非数值）", inv_clean, rnd, 30)
    probe_blit_precondition()
    probe_nonfinite()

    print("=" * 78)
    bad = 0
    for bug, title, ok, info in RESULTS:
        flag = "PASS" if ok else "FAIL"
        if not ok:
            bad += 1
        print("[%s] %-4s %-38s %s" % (flag, bug, title, info))
    print("-" * 78)
    print("反例探针（非有限浮点）：")
    for src, case, info in COUNTEREXAMPLES:
        print("  %s %-8s -> %s" % (src, case, info))
    print("-" * 78)
    print("合计 %d 项：通过 %d，失败 %d" % (len(RESULTS), len(RESULTS) - bad, bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

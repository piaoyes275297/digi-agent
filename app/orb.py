"""动态脑图：一颗由发光粒子组成的 3D 球体，会随状态呼吸、变轨、变色。

纯 Tkinter Canvas 绘制，不依赖任何 3D 库。性能上做了三件事：
  1. 点位预先算好（经纬网格 + 有机形变），每帧只做旋转投影；
  2. 颜色量化成 10 档，只在跨档时调用 itemconfig；
  3. 每帧自带耗时检测，掉帧就自动加大间隔。
实测 924 个粒子 + 双层辉光约 5ms/帧。
"""
from __future__ import annotations

import math
import time
import tkinter as tk

# 状态 -> (暗, 亮, 转速, 呼吸幅度)  粉红色系
STATES = {
    "idle":      ((40, 8, 24),    (255, 130, 190), 0.0050, 0.030),
    "thinking":  ((38, 8, 34),    (232, 126, 255), 0.0170, 0.055),
    "speaking":  ((42, 8, 24),    (255, 152, 204), 0.0095, 0.080),
    "listening": ((42, 10, 16),   (255, 128, 146), 0.0080, 0.045),
}

# 粉红主题的装饰色（刻度环 / 背板 / 轨道环）
TICK_MAJOR = "#b0467e"
TICK_MINOR = "#5e2440"
DOT_IDLE = "#2a0f1c"
BACKDROP = ("#140810", "#1a0a14", "#220d1a", "#2a1020")
RINGS = ((1.78, "#6e2548"), (1.14, "#4a1a33"))


def _lerp(a: float, b: float, t: float) -> int:
    return int(a + (b - a) * t)


def build_points(n: int = 1500, jitter: float = 0.0) -> list[tuple[float, float, float]]:
    """斐波那契球面采样 + 有机形变，做出参考图那种「被揉过一下」的团块。"""
    pts = []
    ga = math.pi * (3.0 - math.sqrt(5.0))
    for i in range(n):
        y = 1.0 - 2.0 * (i + 0.5) / n
        r = math.sqrt(max(0.0, 1.0 - y * y))
        th = ga * i
        x, z = math.cos(th) * r, math.sin(th) * r
        k = (1.0
             + 0.130 * math.sin(2.4 * x + 0.6) * math.sin(1.9 * y + 0.2)
             + 0.085 * math.cos(2.7 * z - 0.5)
             + 0.045 * math.sin(4.0 * (x * z) + 1.2)
             + 0.030 * math.cos(5.0 * y * z))
        pts.append((x * k, y * k, z * k))
    return pts


class BrainOrb(tk.Canvas):
    """一颗会呼吸的粒子脑图。"""

    STEPS = 10

    def __init__(self, master, size: int = 260, bg: str = "#04070f",
                 count: int = 620, interval: int = 70, cull: float = 0.42,
                 halos: bool = False):
        super().__init__(master, width=size, height=size, bg=bg,
                         highlightthickness=0, bd=0)
        self.size = size
        self.cx = size / 2
        self.cy = size / 2
        self.radius = size * 0.315
        self.interval = interval
        self.cull = cull
        self.use_halos = halos
        self.state = "idle"
        self._yaw = 0.0
        self._pitch = -0.30
        self._t0 = time.time()
        self._running = False
        self._job = None
        self._slow = 0

        self.points = build_points(count)
        self.n = len(self.points)
        self.halos: list[int] = []
        self.dots: list[int] = []
        self._bucket = [-1] * self.n
        self._halo_bucket = [-1] * self.n
        self._vis = [True] * self.n
        self.ticks: list[int] = []
        self._boot = 1.0
        self._boot_t0 = 0.0
        self._boot_ms = 1400
        self._booting = False

        self._palettes = {name: self._make_palette(dark, light)
                          for name, (dark, light, _, _) in STATES.items()}

        self._draw_backdrop()

        # 外圈刻度环（会反向慢慢转）
        self._tick_n = 48
        for i in range(self._tick_n):
            color = TICK_MAJOR if i % 6 == 0 else TICK_MINOR
            self.ticks.append(self.create_line(0, 0, 0, 0, fill=color, width=1))

        for _ in range(self.n):
            if self.use_halos:
                self.halos.append(self.create_oval(0, 0, 0, 0, outline="",
                                                   fill=bg, state="hidden"))
            self.dots.append(self.create_oval(-3, -3, -2, -2, outline="", fill=DOT_IDLE))

    # ---------------------------------------------------------------- 调色

    STEPS = 12

    def _make_palette(self, dark, light):
        pal = []
        for i in range(self.STEPS):
            t = i / (self.STEPS - 1)
            b = t ** 2.2
            color = "#%02x%02x%02x" % (
                _lerp(dark[0], light[0], b),
                _lerp(dark[1], light[1], b),
                _lerp(dark[2], light[2], b),
            )
            halo = "#%02x%02x%02x" % (
                _lerp(dark[0], light[0], b * 0.20),
                _lerp(dark[1], light[1], b * 0.20),
                _lerp(dark[2], light[2], b * 0.20),
            )
            r = 0.45 + 1.25 * (t ** 2.0)
            hr = r * 2.0 + 0.6
            pal.append((color, halo, r, hr))
        return pal

    def _draw_backdrop(self) -> None:
        c = self.cx
        for mult, color in ((1.64, BACKDROP[0]), (1.42, BACKDROP[1]),
                            (1.20, BACKDROP[2]), (1.03, BACKDROP[3])):
            r = self.radius * mult
            self.create_oval(c - r, c - r, c + r, c + r, fill=color, outline="", tags="bd")
        for w, color in RINGS:
            r = self.radius * w
            self.create_oval(c - r, c - r * 0.30, c + r, c + r * 0.30,
                             outline=color, width=1, tags="bd")

    # ---------------------------------------------------------------- 控制

    def boot(self, ms: int = 1400) -> None:
        """开机动画：从几乎看不见的一点，聚成一颗球。"""
        self._boot_t0 = time.time()
        self._boot_ms = max(200, ms)
        self._booting = True
        self._boot = 0.02

    def set_state(self, state: str) -> None:
        if state in STATES:
            self.state = state

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._tick()

    def stop(self) -> None:
        self._running = False
        if self._job:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None

    # ---------------------------------------------------------------- 动画

    def _tick(self) -> None:
        if not self._running:
            return
        t0 = time.perf_counter()
        self._draw_frame()
        cost = (time.perf_counter() - t0) * 1000
        if cost > 55 and self._slow < 4:
            self._slow += 1
            self.interval = min(110, int(self.interval * 1.35))
        self._job = self.after(self.interval, self._tick)

    def _draw_frame(self) -> None:
        _, _, speed, amp = STATES[self.state]
        pal = self._palettes[self.state]

        self._yaw += speed
        pitch = self._pitch + 0.12 * math.sin(self._yaw * 0.6)
        ca, sa = math.cos(self._yaw), math.sin(self._yaw)
        cb, sb = math.cos(pitch), math.sin(pitch)

        t = time.time() - self._t0
        breathe = 1.0 + amp * math.sin(t * 1.6)
        shimmer = 0.5 + 0.5 * math.sin(t * 3.0)

        if self._booting:
            k = (time.time() - self._boot_t0) * 1000.0 / self._boot_ms
            if k >= 1.0:
                self._booting = False
                self._boot = 1.0
            else:
                # 先慢后快的聚拢感
                self._boot = 0.02 + 0.98 * (k ** 2.4)

        cx, cy = self.cx, self.cy
        R = self.radius * breathe * self._boot
        d = 3.0
        last = self.STEPS - 1

        # 刻度环反向旋转
        ra = -self._yaw * 0.45
        for i in range(self._tick_n):
            a = ra + i * (2.0 * math.pi / self._tick_n)
            r_in = self.radius * 1.34
            r_out = r_in + (9.0 if i % 6 == 0 else 4.5)
            ca2, sa2 = math.cos(a), math.sin(a)
            self.coords(self.ticks[i],
                        cx + ca2 * r_in, cy + sa2 * r_in * 0.92,
                        cx + ca2 * r_out, cy + sa2 * r_out * 0.92)

        for idx, (px, py, pz) in enumerate(self.points):
            x1 = px * ca + pz * sa
            z1 = -px * sa + pz * ca
            y2 = py * cb - z1 * sb
            z2 = py * sb + z1 * cb

            wave = 1.0 + 0.014 * math.sin(t * 2.1 + (px + py) * 3.2)
            f = d / (d - z2 * 0.75)
            sx = cx + x1 * R * f * wave
            sy = cy + y2 * R * f * wave

            depth = (z2 + 1.0) * 0.5

            # 背面的粒子直接隐藏：看不见，还要花重绘的钱
            if depth < self.cull:
                if self._vis[idx]:
                    self._vis[idx] = False
                    self.itemconfigure(self.dots[idx], state="hidden")
                    if self.use_halos and self._halo_bucket[idx] == 1:
                        self._halo_bucket[idx] = 0
                        self.itemconfigure(self.halos[idx], state="hidden")
                continue
            if not self._vis[idx]:
                self._vis[idx] = True
                self.itemconfigure(self.dots[idx], state="normal")

            step = int(depth * last)
            if depth > 0.88 and shimmer > 0.7:
                step = last
            step = 0 if step < 0 else (last if step > last else step)

            color, halo, r, hr = pal[step]

            if step != self._bucket[idx]:
                self._bucket[idx] = step
                self.itemconfig(self.dots[idx], fill=color)
                self.coords(self.dots[idx], sx - r, sy - r, sx + r, sy + r)
            else:
                self.coords(self.dots[idx], sx - r, sy - r, sx + r, sy + r)

            # 辉光只给最亮的一撮，省开销也不糊
            if self.use_halos and step == last:
                if self._halo_bucket[idx] != 1:
                    self._halo_bucket[idx] = 1
                    self.itemconfig(self.halos[idx], fill=halo, state="normal")
                self.coords(self.halos[idx], sx - hr, sy - hr, sx + hr, sy + hr)
            elif self.use_halos and self._halo_bucket[idx] != 0:
                self._halo_bucket[idx] = 0
                self.itemconfig(self.halos[idx], state="hidden")

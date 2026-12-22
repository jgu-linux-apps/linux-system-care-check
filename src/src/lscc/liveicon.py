"""Live tray icon: draws CPU / RAM / temperature / network as a tiny graph or a number into ARGB pixels
for the StatusNotifierItem IconPixmap (no GTK in here — plain pycairo on an image surface)."""
import time
import cairo

from . import health, hw
from .procs import Sampler

SIZE = 32
HIST = 12
WHITE = (1, 1, 1)
GREEN = (0.54, 0.89, 0.20)      # Tango green, like the htop view
ORANGE = (1.0, 0.55, 0.24)
RED = (0.94, 0.16, 0.16)


def to_argb(surface):
    """cairo ARGB32 (native little-endian BGRA, premultiplied) -> SNI ARGB bytes (big-endian, straight)."""
    surface.flush()
    src = bytes(surface.get_data())
    out = bytearray(len(src))
    for i in range(0, len(src), 4):
        b, g, r, a = src[i], src[i + 1], src[i + 2], src[i + 3]
        if a and a < 255:
            r, g, b = min(255, r * 255 // a), min(255, g * 255 // a), min(255, b * 255 // a)
        out[i:i + 4] = bytes((a, r, g, b))
    return bytes(out)


def level_color(frac):
    return RED if frac >= 0.9 else ORANGE if frac >= 0.7 else WHITE


def draw_graph(series, colors, lo=0.0, hi=100.0, mirror=False):
    """Bar history like the classic system-monitor applets. mirror: two series, up (first) and down (second)."""
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, SIZE, SIZE)
    cr = cairo.Context(surf)
    cr.set_source_rgba(1, 1, 1, 0.22)
    cr.rectangle(0.5, 0.5, SIZE - 1, SIZE - 1)
    cr.set_line_width(1)
    cr.stroke()
    w = (SIZE - 4) / HIST
    for si, ser in enumerate(series):
        vals = ser[-HIST:]
        for i, v in enumerate(vals):
            if v is None:
                continue
            f = max(0.0, min(1.0, (v - lo) / (hi - lo))) if hi > lo else 0
            x = 2 + (HIST - len(vals) + i) * w
            col = colors[si] if colors[si] else level_color(f)
            cr.set_source_rgb(*col)
            if mirror:
                hh = f * (SIZE / 2 - 3)
                if si == 0:
                    cr.rectangle(x, SIZE / 2 - hh, max(1, w - 0.6), hh)
                else:
                    cr.rectangle(x, SIZE / 2, max(1, w - 0.6), hh)
            else:
                hh = max(1, f * (SIZE - 4))
                cr.rectangle(x, SIZE - 2 - hh, max(1, w - 0.6), hh)
            cr.fill()
    return to_argb(surf)


def draw_number(text, frac, sub=None):
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, SIZE, SIZE)
    cr = cairo.Context(surf)
    cr.select_font_face("Ubuntu Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    size = 19 if len(text) <= 2 else 14 if len(text) <= 3 else 11
    cr.set_font_size(size)
    ext = cr.text_extents(text)
    cr.set_source_rgb(*level_color(frac))
    cr.move_to((SIZE - ext.x_advance) / 2, 21 if sub is None else 17)
    cr.show_text(text)
    # bar at the bottom
    cr.set_source_rgba(1, 1, 1, 0.25)
    cr.rectangle(3, SIZE - 6, SIZE - 6, 3)
    cr.fill()
    cr.set_source_rgb(*level_color(frac))
    cr.rectangle(3, SIZE - 6, (SIZE - 6) * max(0.0, min(1.0, frac)), 3)
    cr.fill()
    return to_argb(surf)


# ------------------------------------------------ symbolic SVG (GNOME Shell)
# GNOME Shell paints a "-symbolic.svg" icon in the text colour of the top bar / menu
# (light and dark panels alike) and gives elements with the class "warning", "error" or
# "success" the theme's state colours. Only fills are recoloured, so text becomes a path.

def _svg(body):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{SIZE}" height="{SIZE}" '
            f'viewBox="0 0 {SIZE} {SIZE}">{body}</svg>\n')


def _level_class(frac):
    return ' class="error"' if frac >= 0.9 else ' class="warning"' if frac >= 0.7 else ''


def _text_path(text, size, base):
    rec = cairo.RecordingSurface(cairo.CONTENT_ALPHA, None)
    cr = cairo.Context(rec)
    cr.select_font_face("Ubuntu Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(size)
    cr.move_to((SIZE - cr.text_extents(text).x_advance) / 2, base)
    cr.text_path(text)
    out = []
    for kind, pts in cr.copy_path():
        if kind == cairo.PATH_MOVE_TO:
            out.append("M%.2f %.2f" % pts)
        elif kind == cairo.PATH_LINE_TO:
            out.append("L%.2f %.2f" % pts)
        elif kind == cairo.PATH_CURVE_TO:
            out.append("C%.2f %.2f %.2f %.2f %.2f %.2f" % pts)
        else:
            out.append("Z")
    return "".join(out)


_FRAME = f'<path opacity=".3" fill-rule="evenodd" d="M0 0H{SIZE}V{SIZE}H0ZM1 1V{SIZE - 1}H{SIZE - 1}V1Z"/>'


def svg_number(text, frac, colored=True):
    size = 19 if len(text) <= 2 else 14 if len(text) <= 3 else 11
    cls = _level_class(frac) if colored else ""
    f = max(0.0, min(1.0, frac))
    return _svg(f'<path{cls} d="{_text_path(text, size, 21)}"/>'
                f'<rect opacity=".3" x="3" y="{SIZE - 6}" width="{SIZE - 6}" height="3" rx="1"/>'
                f'<rect{cls} x="3" y="{SIZE - 6}" width="{(SIZE - 6) * f:.2f}" height="3" rx="1"/>')


def svg_graph(series, classes, lo=0.0, hi=100.0, mirror=False):
    """Same bars as draw_graph. classes: per series a fixed class ("success"...) or None = by level."""
    body = [_FRAME]
    w = (SIZE - 4) / HIST
    for si, ser in enumerate(series):
        vals = ser[-HIST:]
        for i, v in enumerate(vals):
            if v is None:
                continue
            f = max(0.0, min(1.0, (v - lo) / (hi - lo))) if hi > lo else 0
            x = 2 + (HIST - len(vals) + i) * w
            cls = f' class="{classes[si]}"' if classes[si] else _level_class(f)
            if mirror:
                hh = f * (SIZE / 2 - 3)
                y = SIZE / 2 - hh if si == 0 else SIZE / 2
            else:
                hh = max(1, f * (SIZE - 4))
                y = SIZE - 2 - hh
            body.append(f'<rect{cls} x="{x:.2f}" y="{y:.2f}" width="{max(1, w - 0.6):.2f}" height="{hh:.2f}"/>')
    return _svg("".join(body))


def short_rate(bps):
    if bps is None:
        return "0"
    for unit in ("", "K", "M", "G"):
        if bps < 1000:
            return f"{bps:.0f}{unit}"
        bps /= 1000
    return f"{bps:.0f}T"


class LiveIcon:
    """Keeps the history and returns (argb_bytes, tooltip) for the chosen metric."""

    def __init__(self):
        self.sampler = Sampler()
        self.hist = {"cpu": [], "ram": [], "temp": [], "rx": [], "tx": []}
        self.shown = {}                                    # metric -> (value, time) last drawn as a number
        self.graph_at = {}                                 # metric -> (time, (img, tip)) of the last drawn graph

    def _steady(self, key, v, step=3, every=15):
        """The value to draw: keep the last one while it moves less than `step` and is under `every` s old,
        so the icon (and the tray host, which redraws on each change) is not refreshed for noise."""
        now = time.monotonic()
        last = self.shown.get(key)
        if last and v is not None and abs(v - last[0]) < step and now - last[1] < every:
            return last[0]
        self.shown[key] = (v or 0, now)
        return v or 0

    def _push(self, key, v):
        h = self.hist[key]
        h.append(v)
        del h[:-HIST]

    def update(self, metric, style, symbolic=False):
        """(icon, tooltip): ARGB pixels, or with symbolic=True the text of a symbolic SVG."""
        d = self.sampler.sample(with_procs=False)
        cpu = d["cpu"]
        ram = 100 * d["mem_used"] / d["mem_total"] if d["mem_total"] else 0
        temp = health.cpu_temp()
        self._push("cpu", cpu)
        self._push("ram", ram)
        self._push("temp", temp)
        self._push("rx", d["rx"])
        self._push("tx", d["tx"])
        if style != "number":                              # graphs: redraw every 6 s at most
            last = self.graph_at.get(metric)
            if last and last[2] == symbolic and time.monotonic() - last[0] < 6:
                return last[1]
        else:
            cpu, ram, temp = (self._steady("cpu", cpu), self._steady("ram", ram, 2, 30),
                              self._steady("temp", temp, 2, 30))
        number = (lambda text, frac, colored=True: svg_number(text, frac, colored)) if symbolic else \
            (lambda text, frac, colored=True: draw_number(text, frac))
        if symbolic:
            def graph(series, colors, lo=0.0, hi=100.0, mirror=False):
                return svg_graph(series, [{GREEN: "success", ORANGE: "warning"}.get(c) for c in colors], lo, hi, mirror)
        else:
            graph = draw_graph
        if metric == "cpu":
            tip = f"CPU {cpu or 0:.0f}%"
            img = number(f"{cpu or 0:.0f}", (cpu or 0) / 100) if style == "number" else graph([self.hist["cpu"]], [None])
        elif metric == "ram":
            tip = f"RAM {ram:.0f}% ({d['mem_used'] / 1e9:.1f} / {d['mem_total'] / 1e9:.1f} GB)"
            img = number(f"{ram:.0f}", ram / 100) if style == "number" else graph([self.hist["ram"]], [None])
        elif metric == "temp":
            t = temp or 0
            tip = f"CPU {t:.0f}°C"
            img = number(f"{t:.0f}°", (t - 30) / 70) if style == "number" else graph([self.hist["temp"]], [None], 30, 100)
        else:
            rx, tx = d["rx"] or 0, d["tx"] or 0
            tip = f"↓ {short_rate(rx)}B/s  ↑ {short_rate(tx)}B/s"
            if style == "number":
                img = number(short_rate(max(rx, tx)), 0, colored=False)
            else:
                top = max([v or 0 for v in self.hist["rx"] + self.hist["tx"]] + [50_000])
                img = graph([self.hist["rx"], self.hist["tx"]], [GREEN, ORANGE], 0, top, mirror=True)
        if style != "number":
            self.graph_at[metric] = (time.monotonic(), (img, tip), symbolic)
        return img, tip

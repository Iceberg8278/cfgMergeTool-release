"""One look for the whole window: colours, fonts, icons and the ttk styles built from them.

  C             colour tokens, every widget takes its colours from here
  FONT ...      fonts (MONO is chosen in apply(): Cascadia Mono if installed, else Consolas)
  px(n)         n pixels at 100% scaling -> pixels on this screen
  apply(root)   creates the ttk styles; call once, before any widget is made
  icon_label()  a glyph of the Windows icon font as a label (sharp at any scaling, no image files)

Tk has no rounded corners: cards, buttons and inputs are drawn from small anti-aliased pictures that ttk stretches
(corners stay as they are, the middle is repeated). They are computed here, so nothing has to be shipped.
"""
import base64
import struct
import tkinter as tk
import zlib
from tkinter import font as tkfont, ttk

C = {
    # surfaces and lines
    "bg": "#ffffff", "panel": "#ffffff", "alt": "#f7f8fa", "off": "#f5f6f8",
    "page": "#f3f4f6",                              # around the cards of both pages
    "chip": "#eef1f5", "hover": "#e9edf2", "press": "#dde2e8",
    "line": "#dfe3e8", "line2": "#c5ccd4", "scroll": "#c4cbd3", "scroll2": "#a7b0ba",
    # text
    "text": "#1f2933", "text2": "#52606d", "muted": "#7a8794", "faint": "#aab3bd",
    # accent and states
    "accent": "#1565c0", "accent_d": "#0f56a8", "accent_bg": "#e3eefb", "accent_soft": "#9fb6d3",
    "ok": "#2e7d32", "warn": "#c75000", "err": "#c62828",
    # marks in the compared texts
    "add": "#e8f5e9", "del": "#ffebee", "chg": "#fff8ec", "src": "#eef5fd", "mark": "#ffcc80",
    "cur": "#cfe0f6", "dline": "#fde68a", "dchar": "#f59e0b",
}
UI = "Microsoft YaHei UI"
FONT = (UI, 9)
FONT_B = (UI, 9, "bold")
FONT_L, FONT_LB = (UI, 10), (UI, 10, "bold")      # the settings page
FONT_S = (UI, 9)
FONT_H = (UI, 12, "bold")
FONT_N = (UI, 15, "bold")
MONO = ["Consolas", 10]                 # a list: apply() may change the family in place

GLYPH = {"example": "\uea80", "open": "\ue8e5", "save": "\ue74e", "copy": "\ue8c8", "help": "\ue897",
         "update": "\ue896",
         "search": "\ue721", "new": "\ue710", "folder": "\ue8b7", "clear": "\ue75c", "restart": "\ue72c",
         "trash": "\ue74d", "up": "\ue70e", "down": "\ue70d", "full": "\ue740", "back": "\ue73f", "swap": "\ue8ab"}

_scale = 1.0
_icon_font = None
_images = {}                             # kept: Tk drops a picture nobody refers to


def px(n):
    return int(round(n * _scale))


# ---------------------------------------------------------------- pictures
def _rgb(c):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def _photo(root, rows):
    """rows of (r, g, b, a) -> PhotoImage"""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\0" + bytes(v for p in row for v in p) for row in rows)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", len(rows[0]), len(rows), 8, 6, 0, 0, 0)) + \
        chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    return tk.PhotoImage(master=root, data=base64.b64encode(png))


def _cover(d):
    """signed distance to an edge (inside < 0) -> how much of the pixel is covered"""
    return max(0.0, min(1.0, 0.5 - d))


def _round_rows(r, fill, line=None, lw=1.0, mid=40):
    """a rounded rectangle of 2 * r + mid pixels; only one corner is computed, the rest is mirrored / repeated"""
    f, l = _rgb(fill), _rgb(line or fill)
    corner = []
    for y in range(r):
        row = []
        for x in range(r):
            d = ((r - x - .5) ** 2 + (r - y - .5) ** 2) ** .5 - r
            inner = _cover(d + lw)
            row.append(tuple(round(l[i] + (f[i] - l[i]) * inner) for i in range(3)) + (round(255 * _cover(d)),))
        corner.append(row)
    top = [row + [row[-1]] * mid + row[::-1] for row in corner]
    return top + [top[-1]] * mid + top[::-1]


def _check_rows(size, on, off=False):
    """a check box"""
    r = max(3, size // 4)
    fill = (C["accent_soft"] if off else C["accent"]) if on else (C["off"] if off else C["panel"])
    rows = _round_rows(r, fill, fill if on else C["line2"], max(1.0, _scale), size - 2 * r)
    if on:
        pts = [(.24 * size, .52 * size), (.43 * size, .70 * size), (.77 * size, .32 * size)]
        rows = _strokes(rows, [(pts[0], pts[1]), (pts[1], pts[2])], size * .065)
    return rows


def _strokes(rows, segs, half, dots=(), ink=(255, 255, 255)):
    """lines (and dots: (x, y, radius)) over a picture"""
    out = []
    for y, row in enumerate(rows):
        new = []
        for x, p in enumerate(row):
            cx, cy, d = x + .5, y + .5, 1e9
            for (x1, y1), (x2, y2) in segs:
                dx, dy = x2 - x1, y2 - y1
                t = max(0.0, min(1.0, ((cx - x1) * dx + (cy - y1) * dy) / ((dx * dx + dy * dy) or 1)))
                d = min(d, ((cx - x1 - t * dx) ** 2 + (cy - y1 - t * dy) ** 2) ** .5 - half)
            for x0, y0, r in dots:
                d = min(d, ((cx - x0) ** 2 + (cy - y0) ** 2) ** .5 - r)
            k = _cover(d)
            new.append(tuple(round(v + (i - v) * k) for v, i in zip(p, ink)) + (max(p[3], round(255 * k)),) if k else p)
        out.append(new)
    return out


def logo(root, size):
    """the program's mark: a branch joining the main line"""
    r = round(size * .24)
    rows = _round_rows(r, C["accent"], mid=size - 2 * r)
    s = size / 32
    curve = [(22, 11), (21.6, 14), (20, 16.6), (17, 18.4), (13.5, 19.6), (10.5, 21)]
    segs = [((10 * s, 9 * s), (10 * s, 23 * s))] + \
        [((a[0] * s, a[1] * s), (b[0] * s, b[1] * s)) for a, b in zip(curve, curve[1:])]
    rows = _strokes(rows, segs, 1.15 * s, [(10 * s, 8.5 * s, 2.9 * s), (22 * s, 9.5 * s, 2.9 * s), (10 * s, 23.5 * s, 2.9 * s)])
    _images[f"logo{size}"] = img = _photo(root, rows)
    return img


# ---------------------------------------------------------------- styles
def apply(root):
    global _scale, _icon_font
    _scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
    have = set(tkfont.families(root))
    MONO[0] = next((f for f in ("Cascadia Mono", "Consolas") if f in have), "Consolas")
    _icon_font = next((f for f in ("Segoe Fluent Icons", "Segoe MDL2 Assets") if f in have), None)
    root.configure(bg=C["bg"])
    # named fonts, not "*Font": an option of the database would win over the fonts of the ttk styles below
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
        tkfont.nametofont(name, root=root).configure(family=UI, size=FONT[1], weight="normal")
    root.option_add("*Menu.background", C["panel"])
    root.option_add("*Menu.foreground", C["text"])
    root.option_add("*Menu.activeBackground", C["accent_bg"])
    root.option_add("*Menu.activeForeground", C["text"])

    st = ttk.Style(root)
    try:
        st.theme_use("clam")
    except tk.TclError:
        pass
    lw = max(1.0, _scale)
    r = px(6)

    def image(key, fill, line=None, radius=None, width=None, mid=40):
        _images[key] = img = _photo(root, _round_rows(radius or r, fill, line, width or lw, mid))
        return img

    def element(name, base, *states, radius=None):
        st.element_create(name, "image", base, *states, border=radius or r, sticky="nsew")

    st.configure(".", font=FONT, background=C["panel"], foreground=C["text"], focuscolor=C["accent"],
                 selectbackground=C["cur"], selectforeground=C["text"])

    # frames
    st.configure("TFrame", background=C["bg"])
    st.configure("Panel.TFrame", background=C["panel"])
    st.configure("Line.TFrame", background=C["line"])
    element("Card.border", image("card", C["panel"], C["line"], px(8), mid=160), radius=px(8))
    st.layout("Card.TFrame", [("Card.border", {"sticky": "nsew"})])
    st.configure("Card.TFrame", background=C["bg"])
    for name, fill, around in (("PageCard", "panel", "page"), ("Node", "alt", "panel")):
        element(name + ".border", image(name, C[fill], C["line"], px(8), mid=160), radius=px(8))
        st.layout(name + ".TFrame", [(name + ".border", {"sticky": "nsew"})])
        st.configure(name + ".TFrame", background=C[around])
    for name, key, fill, line in (("Branch", "branch", "panel", "line2"), ("Small", "small", "alt", "line")):
        st.element_create(name + ".border", "image", image(key, C[fill], C[line], mid=px(60)), border=r, sticky="nsew",
                          width=2 * r, height=2 * r)              # as small as what is in it
    st.layout("Small.TFrame", [("Small.border", {"sticky": "nsew"})])
    st.configure("Small.TFrame", background=C["panel"])
    st.layout("Branch.TLabel", [("Branch.border", {"sticky": "nsew", "children": [
        ("Label.padding", {"sticky": "nsew", "children": [("Label.label", {"sticky": "nsew"})]})]})])
    st.configure("Branch.TLabel", background=C["alt"], foreground=C["text"], font=FONT_LB, padding=(px(10), px(2)))
    st.configure("Setup.TFrame", background=C["page"])
    st.configure("Alt.TFrame", background=C["alt"])
    st.configure("Banner.TFrame", background=C["accent_bg"])

    # labels
    for name, bg, fg, font in (
            ("TLabel", "panel", "text", FONT), ("Panel.TLabel", "panel", "text", FONT),
            ("Muted.TLabel", "panel", "muted", FONT_S), ("MutedBg.TLabel", "panel", "text2", FONT_S),
            ("Title.TLabel", "panel", "text", FONT_H),
            ("Stat.TLabel", "panel", "text", FONT_N),
            ("Form.TLabel", "panel", "text2", FONT), ("AltForm.TLabel", "alt", "text2", FONT_L),
            ("AltTitle.TLabel", "alt", "text", FONT_LB), ("AltMuted.TLabel", "alt", "muted", FONT_S), ("Banner.TLabel", "accent_bg", "accent", FONT_B)):
        st.configure(name, background=C[bg], foreground=C[fg], font=font)

    # buttons
    def button(style, normal, hover, press, off, fg, fg_off, bg, font, padding):
        """each colour: (fill, line)"""
        base = style.replace(".TButton", "") or "Plain"
        imgs = [image(f"{base}{i}", *c) for i, c in enumerate((normal, hover, press, off))]
        element(base + ".rbutton", imgs[0], ("disabled", imgs[3]), ("pressed", imgs[2]), ("active", imgs[1]))
        st.layout(style, [(base + ".rbutton", {"sticky": "nsew", "children": [
            ("Button.focus", {"sticky": "nsew", "children": [
                ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})]})]})])
        st.configure(style, background=C[bg], foreground=C[fg], font=font, padding=padding, width=0, anchor="center",
                     focusthickness=0, borderwidth=0)
        st.map(style, background=[("disabled", C[bg]), ("active", C[bg])], foreground=[("disabled", C[fg_off])])

    plain = ((C["panel"], C["line2"]), (C["hover"], C["line2"]), (C["press"], C["line2"]), (C["off"], C["line"]))
    acc = tuple((c, c) for c in (C["accent"], C["accent_d"], C["accent_d"], C["accent_soft"]))
    chosen = ((C["accent_bg"], C["accent"]),) * 3 + ((C["off"], C["line"]),)
    small, big = (px(12), px(2)), (px(18), px(5))
    button("TButton", *plain, "text", "faint", "panel", FONT, small)
    button("Alt.TButton", *plain, "text", "faint", "alt", FONT_L, small)
    button("Set.TButton", *plain, "text", "faint", "panel", FONT_L, small)
    button("SetRun.TButton", *acc, "panel", "panel", "panel", FONT_LB, (px(18), px(5)))
    button("Banner.TButton", *plain, "text", "faint", "accent_bg", FONT, small)
    flat = ((C["panel"], C["panel"]), (C["hover"], C["hover"]), (C["press"], C["press"]), (C["panel"], C["panel"]))
    button("Tool.TButton", *flat, "text2", "faint", "panel", FONT_S, (px(6), 0))
    button("Accent.TButton", *acc, "panel", "panel", "panel", FONT_B, (px(18), px(5)))

    # inputs
    element("RField.field", image("field", C["panel"], C["line2"]),
            ("disabled", image("field_off", C["off"], C["line"])),
            ("focus", image("field_on", C["panel"], C["accent"], width=lw * 1.4)))
    st.layout("TEntry", [("RField.field", {"sticky": "nsew", "children": [
        ("Entry.padding", {"sticky": "nsew", "children": [("Entry.textarea", {"sticky": "nsew"})]})]})])
    st.configure("TEntry", padding=(px(7), px(2)), foreground=C["text"], insertcolor=C["text"], background=C["panel"])
    st.map("TEntry", foreground=[("disabled", C["muted"])])
    size = px(16)
    for key, col in (("chev", "text2"), ("chev_off", "faint")):
        rows = _strokes([[_rgb(C[col]) + (0,)] * (size + px(6)) for _ in range(size)],
                        [((size * a, size * b), (size * c, size * d_)) for a, b, c, d_ in
                         ((.28, .4, .5, .62), (.5, .62, .72, .4))], size * .05, ink=_rgb(C[col]))
        _images[key] = _photo(root, rows)
    st.element_create("RCombo.arrow", "image", _images["chev"], ("disabled", _images["chev_off"]))
    st.layout("TCombobox", [("RField.field", {"sticky": "nsew", "children": [
        ("RCombo.arrow", {"side": "right", "sticky": ""}),
        ("Combobox.padding", {"expand": "1", "sticky": "nsew", "children": [("Combobox.textarea", {"sticky": "nsew"})]})]})])
    st.configure("TCombobox", padding=(px(7), px(2), 0, px(2)), foreground=C["text"], insertcolor=C["text"],
                 background=C["panel"])
    st.map("TCombobox", foreground=[("disabled", C["muted"])])
    for name in ("Alt.TEntry", "Alt.TCombobox"):
        st.configure(name, background=C["alt"])
    for opt, val in (("background", C["panel"]), ("foreground", C["text"]), ("selectBackground", C["accent_bg"]),
                     ("selectForeground", C["text"]), ("borderWidth", 0)):
        root.option_add("*TCombobox*Listbox." + opt, val)
    root.bind_class("TCombobox", "<MouseWheel>", lambda e: "break")      # the wheel must not change what is chosen
    for key, on in (("radio1", True), ("radio0", False)):
        r2 = size // 2
        rows = _round_rows(r2, C["accent"] if on else C["panel"], C["accent"] if on else C["line2"], lw, size - 2 * r2)
        _images[key] = _photo(root, _strokes(rows, [], 0, [(size / 2, size / 2, size * .19)]) if on else rows)
    st.element_create("RRadio.indicator", "image", _images["radio0"], ("selected", _images["radio1"]),
                      width=size + px(6), sticky="w")
    st.layout("TRadiobutton", [("Radiobutton.padding", {"sticky": "nsew", "children": [
        ("RRadio.indicator", {"side": "left", "sticky": ""}), ("Radiobutton.label", {"side": "left", "sticky": "nsew"})]})])
    st.map("TRadiobutton", background=[("active", C["panel"])], foreground=[("disabled", C["faint"])])
    st.configure("TSpinbox", fieldbackground=C["panel"], background=C["panel"], bordercolor=C["line2"],
                 lightcolor=C["panel"], darkcolor=C["panel"], arrowcolor=C["text2"], arrowsize=px(11), padding=px(3))
    size = px(16)
    for key, on, off in (("check1", True, False), ("check0", False, False)):
        _images[key] = _photo(root, _check_rows(size, on, off))
    st.element_create("RCheck.indicator", "image", _images["check0"], ("selected", _images["check1"]),
                      width=size + px(6), sticky="w")
    st.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nsew", "children": [
        ("RCheck.indicator", {"side": "left", "sticky": ""}), ("Checkbutton.label", {"side": "left", "sticky": "nsew"})]})])
    st.map("TCheckbutton", background=[("active", C["panel"])])

    # scroll bars: a thin thumb, no arrows
    t = px(3)
    long = px(100)                               # drawing a long bar from many short pieces takes noticeable time
    thumb = [_photo(root, _round_rows(t, C[c], mid=long)) for c in ("scroll", "scroll2")]
    _images["thumb"], _images["thumb_on"] = thumb
    _images["thumb_off"] = off = _photo(root, _round_rows(t, C["panel"], mid=long))       # everything is visible
    st.element_create("RThumb.thumb", "image", thumb[0], ("disabled", off), ("active", thumb[1]), border=t, sticky="nsew",
                      width=2 * t, height=2 * t)
    for o, side in (("Vertical", "ns"), ("Horizontal", "ew")):
        st.layout(f"{o}.TScrollbar", [(f"{o}.Scrollbar.trough", {"sticky": side, "children": [
            ("RThumb.thumb", {"expand": "1", "sticky": "nsew"})]})])
        st.configure(f"{o}.TScrollbar", troughcolor=C["panel"], bordercolor=C["panel"], background=C["panel"],
                     lightcolor=C["panel"], darkcolor=C["panel"], borderwidth=0, troughrelief="flat")

    # the terminals are grey, also where their scroll bar is
    _images["thumb_alt"] = _photo(root, _round_rows(t, C["alt"], mid=long))
    st.element_create("TThumb.thumb", "image", thumb[0], ("disabled", _images["thumb_alt"]), ("active", thumb[1]), border=t,
                      sticky="nsew", width=2 * t, height=2 * t)
    st.layout("Term.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
        ("TThumb.thumb", {"expand": "1", "sticky": "nsew"})]})])
    st.configure("Term.Vertical.TScrollbar", troughcolor=C["alt"], bordercolor=C["alt"], background=C["alt"],
                 lightcolor=C["alt"], darkcolor=C["alt"], borderwidth=0, troughrelief="flat")

    # list
    st.layout("Treeview", [("Treeview.treearea", {"sticky": "nsew"})])
    st.configure("Treeview", rowheight=px(29), background=C["panel"], fieldbackground=C["panel"], borderwidth=0,
                 indent=px(16), indicatorsize=px(10))
    st.configure("Treeview.Heading", font=FONT_S, background=C["panel"], foreground=C["muted"], relief="flat",
                 borderwidth=0, padding=(px(8), px(6)))
    st.map("Treeview.Heading", background=[("active", C["panel"])])
    st.map("Treeview", background=[("selected", C["accent_bg"])], foreground=[])
    st.configure("Alt.Treeview", background=C["alt"], fieldbackground=C["alt"])                # in a grey box
    st.configure("Alt.Treeview.Heading", background=C["alt"])
    st.map("Alt.Treeview.Heading", background=[("active", C["alt"])])

    st.configure("Horizontal.TProgressbar", background=C["accent"], troughcolor=C["chip"], bordercolor=C["chip"],
                 lightcolor=C["accent"], darkcolor=C["accent"], thickness=px(5))
    st.configure("TPanedwindow", background=C["bg"])
    st.configure("Alt.TPanedwindow", background=C["alt"])
    st.configure("Setup.TPanedwindow", background=C["page"])
    st.configure("Sash", sashthickness=px(10), gripcount=0, background=C["page"], bordercolor=C["page"],
                 lightcolor=C["page"], darkcolor=C["page"])
    return st


# ---------------------------------------------------------------- small widgets
def check_image(on):
    return _images["check1" if on else "check0"]


def icon_label(parent, name, color=None, size=11, bg="panel"):
    """a glyph as a label; an empty one when the icon font is missing"""
    lab = tk.Label(parent, text=GLYPH[name] if _icon_font else "", bg=C[bg], fg=color or C["text2"], bd=0, padx=0, pady=0)
    if _icon_font:
        lab.configure(font=(_icon_font, size))
    lab._no_copy = True
    return lab


def tool_button(parent, name, text, command):
    """flat button of the top bar: glyph + text, grey while the mouse is over it"""
    f = tk.Frame(parent, bg=C["panel"], cursor="hand2", padx=px(10), pady=px(5))
    parts = [icon_label(f, name), tk.Label(f, text=text, bg=C["panel"], fg=C["text"], bd=0, padx=0, pady=0)]
    parts[0].pack(side="left", padx=(0, px(6)))
    parts[1].pack(side="left")

    def paint(color):
        for w in [f] + parts:
            w.configure(bg=color)
    f.bind("<Enter>", lambda e: paint(C["hover"]))
    f.bind("<Leave>", lambda e: paint(C["panel"]))
    for w in [f] + parts:
        w.bind("<Button-1>", lambda e: command())
    return f


def hint(w, text):
    """text() shows under w while the mouse is on it (nothing when it is empty)"""
    note = []

    def leave(_e=None):
        while note:
            note.pop().destroy()

    def enter(_e=None):
        leave()
        if text():
            top = w.winfo_toplevel()
            note.append(tk.Label(top, text=text(), bg=C["text"], fg=C["panel"], font=FONT_S, bd=0, padx=px(8), pady=px(3)))
            note[0].place(x=w.winfo_rootx() - top.winfo_rootx(), y=w.winfo_rooty() - top.winfo_rooty() + w.winfo_height() + px(4))
    w.bind("<Enter>", enter)
    w.bind("<Leave>", leave)
    w.bind("<Destroy>", leave)


class IconButton(tk.Label):
    """a small glyph to click; what it does shows while the mouse is on it (as text when the icon font is missing)"""

    def __init__(self, parent, name, tip, command, bg="panel"):
        super().__init__(parent, bg=C[bg], fg=C["text2"], bd=0, padx=px(6), pady=px(4), cursor="hand2")
        self._no_copy, self.bg, self.tip, self.command, self.on, self.note = True, C[bg], tip, command, True, None
        self.show(name, tip)
        self.bind("<Button-1>", lambda e: (self._leave(), self.on and self.command()))
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<Destroy>", self._leave)

    def show(self, name, tip):
        self.tip = tip
        self.configure(text=GLYPH[name] if _icon_font else tip, font=(_icon_font, 10) if _icon_font else FONT_S)

    def enable(self, on):
        self.on = on
        self.configure(fg=C["text2"] if on else C["faint"], cursor="hand2" if on else "")

    def _enter(self, _e=None):
        if not self.on:
            return
        self.configure(bg=C["press"])
        top = self.winfo_toplevel()
        self.note = n = tk.Label(top, text=self.tip, bg=C["text"], fg=C["panel"], font=FONT_S, bd=0, padx=px(8), pady=px(3))
        x = self.winfo_rootx() - top.winfo_rootx() + self.winfo_width() // 2
        n.place(x=min(x, top.winfo_width() - n.winfo_reqwidth() // 2 - px(6)), y=self.winfo_rooty() - top.winfo_rooty() - px(4),
                anchor="s")

    def _leave(self, _e=None):
        if self.note is not None:
            self.note.destroy()
            self.note = None
        if self.winfo_exists():
            self.configure(bg=self.bg)


class TabBar(tk.Canvas):
    """flat tabs with a line under the current one; a tab may carry a number (what is left to do there)"""

    def __init__(self, parent, tabs, command):
        super().__init__(parent, height=px(42), bg=C["panel"], highlightthickness=0, bd=0, cursor="hand2")
        self.tabs, self.command = [[t, "", True] for t in tabs], command          # text, number, enabled
        self.fonts = [tkfont.Font(root=self, font=f) for f in ((UI, 10), (UI, 10, "bold"), FONT_B)]
        self.cur, self.hover, self.at = 0, None, []
        self.bind("<Button-1>", lambda e: self._click(self._hit(e.x)))
        self.bind("<Motion>", lambda e: self._over(self._hit(e.x)))
        self.bind("<Leave>", lambda e: self._over(None))
        self.draw()

    def select(self, i):
        self.cur = i
        self.draw()

    def set(self, i, number=None, enabled=None):
        t = self.tabs[i]
        new = [t[0], t[1] if number is None else number, t[2] if enabled is None else enabled]
        if new != t:
            self.tabs[i] = new
            self.draw()

    def _hit(self, x):
        return next((i for i, (a, b) in enumerate(self.at) if a <= x < b and self.tabs[i][2]), None)

    def _click(self, i):
        if i is not None:
            self.command(i)

    def _over(self, i):
        if i != self.hover:
            self.hover = i
            self.draw()

    def draw(self):
        self.delete("all")
        self.at, x, h = [], 0, px(42)
        for i, (text, number, on) in enumerate(self.tabs):
            tw = self.fonts[1].measure(text)         # the bold width: nothing moves when another tab is chosen
            nw = self.fonts[2].measure(number) + px(14) if number else 0
            w = tw + 2 * px(18) + (nw + px(6) if number else 0)
            cur = i == self.cur
            self.create_text(x + px(18) + tw / 2, h / 2, text=text, font=self.fonts[1 if cur else 0],
                             fill=C["text"] if cur or i == self.hover else C["text2"] if on else C["faint"])
            if number:
                a, r = x + px(24) + tw, px(9)
                self.create_line(a + r, h / 2, a + max(nw - r, r + 1), h / 2, width=2 * r, capstyle="round", fill=C["del"])
                self.create_text(a + nw / 2, h / 2, text=number, font=self.fonts[2], fill=C["err"])
            if cur:
                self.create_line(x + px(14), h - px(2), x + w - px(14), h - px(2), width=px(3), capstyle="round",
                                 fill=C["accent"])
            self.at.append((x, x + w))
            x += w
        self.configure(width=x)


def badge(parent, text, bg="panel"):
    """a small filled square with a number"""
    key = f"badge{px(22)}"
    if key not in _images:
        r = px(6)
        _images[key] = _photo(parent, _round_rows(r, C["accent"], mid=px(22) - 2 * r))
    return tk.Label(parent, image=_images[key], text=text, compound="center", fg=C["panel"], bg=C[bg], font=FONT_B, bd=0)

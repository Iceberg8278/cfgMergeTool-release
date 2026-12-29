"""Two texts side by side, like Beyond Compare: left to read, right to edit.

Lines that belong together stand at the same height (gaps are left where one side has no line), both sides scroll
together. Only what somebody has to decide (`items`) is coloured and has its marks between the sides; what was merged
by itself and other differences are plain text.
"""
import bisect
import difflib
import tkinter as tk
from tkinter import ttk

from .theme import C, FONT_B, FONT_S, MONO, px

# kind of a line: background, background of the characters that differ, colour in the overview
KIND = {"done": ("#dff3e2", "#a3d9ab", "#4caf50"), "open": ("#fde3e3", "#f6a5a5", "#d64545")}
CHARS_MAX = 300                          # longer differences: whole lines only


def fast_opcodes(a, b):
    """difflib opcodes, computed only on the middle part where the two line lists differ (large XML stays fast)"""
    n = min(len(a), len(b))
    p = 0
    while p < n and a[p] == b[p]:
        p += 1
    q = 0
    while q < n - p and a[len(a) - 1 - q] == b[len(b) - 1 - q]:
        q += 1
    out = [("equal", 0, p, 0, p)] if p else []
    for op, i1, i2, j1, j2 in _opcodes(a[p:len(a) - q], b[p:len(b) - q]):
        out.append((op, i1 + p, i2 + p, j1 + p, j2 + p))
    if q:
        out.append(("equal", len(a) - q, len(a), len(b) - q, len(b)))
    return out


def _anchors(a, b, k=8):
    """places where k lines in a row are the same and occur only once in either text, in order in both -> [(i, j)]"""
    def once(x):
        at = {}
        for i in range(len(x) - k + 1):
            key = tuple(x[i:i + k])
            at[key] = None if key in at else i
        return at
    in_b = once(b)
    tails, ends, back, pairs = [], [], {}, []
    for key, i in once(a).items():
        j = in_b.get(key)
        if i is not None and j is not None:
            pairs.append((i, j))
    pairs.sort()
    for n, (_, j) in enumerate(pairs):              # the longest run that also rises in b
        at = bisect.bisect_left(tails, j)
        back[n] = ends[at - 1] if at else None
        tails[at:at + 1], ends[at:at + 1] = [j], [n]
    out, n = [], ends[-1] if ends else None
    while n is not None:
        out.append(pairs[n])
        n = back[n]
    return out[::-1]


def _opcodes(a, b):
    """like difflib, but long texts are first split where they surely belong together (difflib alone needs seconds
    for files that repeat the same few lines)"""
    same, i, j = [], 0, 0                           # (i, j, how many lines)

    def rest(i2, j2):
        sm = difflib.SequenceMatcher(None, a[i:i2], b[j:j2], autojunk=i2 - i + j2 - j > 20000)
        same.extend((i + m.a, j + m.b, m.size) for m in sm.get_matching_blocks() if m.size)
    for x, y in _anchors(a, b) if len(a) + len(b) > 600 else ():
        if x < i or y < j:
            continue
        while x > i and y > j and a[x - 1] == b[y - 1]:
            x, y = x - 1, y - 1
        if x > i or y > j:
            rest(x, y)
        n = 0
        while x + n < len(a) and y + n < len(b) and a[x + n] == b[y + n]:
            n += 1
        same.append((x, y, n))
        i, j = x + n, y + n
    rest(len(a), len(b))
    out, i, j = [], 0, 0
    for x, y, n in same + [(len(a), len(b), 0)]:
        if x > i or y > j:
            out.append(("replace" if x > i and y > j else "delete" if x > i else "insert", i, x, j, y))
        if n:
            if out and out[-1][0] == "equal":
                x, y, n = out[-1][1], out[-1][3], n + x - out[-1][1]
                out.pop()
            out.append(("equal", x, x + n, y, y + n))
        i, j = x + n, y + n
    return out


def norm(line):
    """what is compared: not how a line is indented"""
    return " ".join(line.split())


class Side(ttk.Frame):
    """line numbers and text"""

    def __init__(self, parent):
        super().__init__(parent, style="Node.TFrame", padding=px(5))
        self.num = tk.Canvas(self, width=px(60), bg=C["alt"], highlightthickness=0, bd=0)
        self.num.pack(side="left", fill="y")
        self.text = t = tk.Text(self, wrap="none", font=MONO, relief="flat", bd=0, padx=px(6), pady=0, undo=True, maxundo=-1,
                                background=C["alt"], foreground=C["text"], insertbackground=C["accent"],
                                highlightthickness=0, width=10, height=5, spacing1=0, spacing3=0)
        t.pack(side="left", fill="both", expand=True)
        for k, (line, char, _) in KIND.items():
            t.tag_configure(k, background=line)
        for k, (line, char, _) in KIND.items():
            t.tag_configure("c_" + k, background=char)
        t.tag_raise("sel")
        self.gaps = set()
        self.pos = 0.0                       # where it was scrolled to when both sides were last brought together

    def px_x(self):
        """how many pixels the text is scrolled to the right"""
        d = self.text.dlineinfo("@0,0")
        return max(0, self._x0() - d[0]) if d else 0

    def _x0(self):
        return int(str(self.text.cget("padx")))


class Compare(ttk.Frame):
    """on_change(text): the right side was edited; on_item(x): the lines of item x were clicked;
    on_take(x, key): in the middle "source" / "target" was chosen for it, or None: not decided after all"""

    def __init__(self, parent, on_change, on_item, on_take):
        super().__init__(parent, style="Panel.TFrame")
        self.on_change, self.on_item, self.on_take = on_change, on_item, on_take
        self.L, self.blocks, self.items, self.focus_x = [""], [], [], None
        self.ops, self.rows, self.spans = [], 1, []
        self._can_edit = self._loading = self._sync = False
        self._job = self._paint_job = None
        self.names = []
        self.map = tk.Canvas(self, width=px(14), bg=C["alt"], highlightthickness=0, bd=0, cursor="hand2")
        self.map.grid(row=1, column=0, sticky="ns", padx=(0, px(4)))
        self.left, self.right = Side(self), Side(self)
        self.mid = tk.Canvas(self, width=px(56), bg=C["panel"], highlightthickness=0, bd=0)
        self.mid.grid(row=1, column=2, sticky="ns", padx=px(4))
        self.tips, self.over, self.hot = {}, None, []
        self.tip = tk.Label(self, bg=C["text"], fg=C["panel"], font=FONT_S, bd=0, padx=px(8), pady=px(3))
        self.ybar = ttk.Scrollbar(self, orient="vertical", command=self._yview)
        self.ybar.grid(row=1, column=4, sticky="ns")
        for i, s in ((1, self.left), (3, self.right)):
            n = ttk.Label(self, text="", style="Muted.TLabel", font=FONT_B)
            n.grid(row=0, column=i, sticky="w", pady=(0, px(3)))
            self.names.append(n)
            s.grid(row=1, column=i, sticky="nsew")
            bar = ttk.Scrollbar(self, orient="horizontal", command=s.text.xview)
            bar.grid(row=2, column=i, sticky="ew")
            s.text.configure(yscrollcommand=lambda a, b, s=s: self._scrolled(s, a, b),
                             xscrollcommand=lambda a, b, s=s, bar=bar: (bar.set(a, b), self._xscrolled(s)))
            s.text.bind("<ButtonRelease-1>", lambda e, s=s: self._clicked(s))
            s.text.bind("<Configure>", lambda e: self._paint_soon())
            self.columnconfigure(i, weight=1, uniform="side")
        self.rowconfigure(1, weight=1)
        self.mid.bind("<Button-1>", self._arrow)
        self.mid.bind("<Motion>", self._hover)
        self.mid.bind("<Leave>", self._hover)
        self.mid.bind("<MouseWheel>", lambda e: self.right.text.event_generate("<MouseWheel>", delta=e.delta))
        self.map.bind("<Button-1>", self._map_click)
        self.map.bind("<B1-Motion>", self._map_click)
        self.map.bind("<Configure>", lambda e: self._paint_soon())
        self.left.text.configure(insertwidth=0)
        self.right.text.bind("<<Modified>>", self._modified)

    # ------------------------------------------------------------ content
    def load(self, left, right, items, names, can_edit, keep=False):
        """items: [(x, state, left span, right span)], state "open" or "done", spans (first, last) or None; keep: the same file again, stay where the user is"""
        r = self.right.text
        at, y = r.index("insert"), r.yview()[0]
        self._stop()
        self._loading = True
        self.L = left.split("\n")
        self.items = []
        for t, s in ((self.left.text, left), (r, right)):
            t.configure(state="normal")
            t.delete("1.0", "end")
            t.insert("1.0", s)
        self.left.text.configure(state="disabled")
        for m in r.mark_names():
            if m.startswith(("ia", "ib")):
                r.mark_unset(m)
        for k, (x, state, ls, rs) in enumerate(items):
            if rs:                               # marks: they move with the text while it is edited
                r.mark_set(f"ia{k}", f"{rs[0]}.0")
                r.mark_gravity(f"ia{k}", "left")
                r.mark_set(f"ib{k}", f"{rs[1]}.end")
            self.items.append([x, state, ls, k if rs else None])
        r.edit_reset()
        r.edit_modified(False)
        self._loading = False
        self.set_editable(can_edit)
        for lab, n in zip(self.names, names):
            lab.configure(text=n)
        self.render()
        if keep:
            r.mark_set("insert", at)
        else:
            r.mark_set("insert", "1.0")
        self._move(y if keep else 0)

    def value(self, x):
        """the lines of item x in the right text"""
        it = next((it for it in self.items if it[0]["id"] == x["id"]), None)
        rs = self._span(it[3]) if it else None
        return self.right.text.get(f"{rs[0]}.0", f"{rs[1]}.end") if rs else ""

    def set_editable(self, yes):
        self._can_edit = yes
        self.right.text.configure(state="normal" if yes else "disabled", insertwidth=px(2) if yes else 0)
        self._paint_soon()

    def lines(self):
        return self.right.text.get("1.0", "end-1c").split("\n")

    def _span(self, k):
        if k is None:
            return None
        r = self.right.text
        return tuple(int(r.index(f"{m}{k}").split(".")[0]) for m in ("ia", "ib"))

    def states(self, states):
        """{item id: state} after an edit"""
        for it in self.items:
            it[1] = states.get(it[0]["id"], it[1])
        self.render()

    def render(self):
        """compare again and colour the lines of the items on both sides"""
        L, R, lt, rt = self.L, self.lines(), self.left.text, self.right.text
        ops = self.ops = fast_opcodes([norm(x) for x in L], [norm(x) for x in R])
        spans = [(x, st, ls, self._span(k)) for x, st, ls, k in self.items]
        for s in (self.left, self.right):
            for tag in ("open", "done", "c_open", "c_done", *s.gaps):
                s.text.tag_remove(tag, "1.0", "end")
        self.blocks, row, shown = [], 0, set()

        def part(span, a, b):                    # the lines of a..b (0-based, end excluded) that are in the span
            a, b = (max(a, span[0] - 1), min(b, span[1])) if span else (a, a)
            return a, max(a, b)
        at_line = {}, {}                         # line (0-based) of either side -> the items it belongs to
        for k, s in enumerate(spans):
            for lines, span in zip(at_line, s[2:4]):
                for n in range(span[0] - 1, span[1]) if span else ():
                    lines.setdefault(n, []).append(k)
        for op, i1, i2, j1, j2 in ops:
            n = max(i2 - i1, j2 - j1)
            if op != "equal":
                here = {k for lines, a, b in ((at_line[0], i1, i2), (at_line[1], j1, j2)) for i in range(a, b)
                        for k in lines.get(i, ())}
                for x, st, ls, rs in [spans[k] for k in sorted(here)]:
                    (a1, a2), (b1, b2) = part(ls, i1, i2), part(rs, j1, j2)
                    if a1 == a2 and b1 == b2:
                        continue
                    shown.add(id(x))
                    for t, a, b in ((lt, a1, a2), (rt, b1, b2)):
                        if a < b:
                            t.tag_add(st, f"{a + 1}.0", f"{b + 1}.0")
                    if n <= CHARS_MAX:
                        for k in range(min(i2 - i1, j2 - j1)):
                            if a1 <= i1 + k < a2 or b1 <= j1 + k < b2:
                                self._chars(st, i1 + k, L[i1 + k], j1 + k, R[j1 + k])
                    at = [a1 - i1] * (a1 < a2) + [b1 - j1] * (b1 < b2)
                    end = [a2 - i1] * (a1 < a2) + [b2 - j1] * (b1 < b2)
                    if a1 == a2:
                        a1 = a2 = min(i1 + min(at), i2)
                    if b1 == b2:
                        b1 = b2 = min(j1 + min(at), j2)
                    self.blocks.append((a1, a2, b1, b2, st, x, row + min(at), max(end) - min(at)))
                gap = (i2 - i1) - (j2 - j1)
                if gap > 0:
                    self._gap(self.right, R, j2, gap)
                elif gap < 0:
                    self._gap(self.left, L, i2, -gap)
            row += n
        # an item that reads the same on both sides now: still coloured, it was decided
        for x, st, ls, rs in spans:
            if id(x) not in shown and (ls or rs):
                for t, s in ((lt, ls), (rt, rs)):
                    if s:
                        t.tag_add(st, f"{s[0]}.0", f"{s[1] + 1}.0")
                i, j = ls and ls[0] - 1, rs and rs[0] - 1
                at = self._row(j) if rs else self._row(i, left=True)
                i, j = self._partner(j, left=False) if i is None else i, self._partner(i, left=True) if j is None else j
                a, b = ls or (1, 0), rs or (1, 0)
                self.blocks.append((i or 0, (i or 0) + a[1] - a[0] + 1, j or 0, (j or 0) + b[1] - b[0] + 1, st, x, at,
                                    max(a[1] - a[0], b[1] - b[0]) + 1))
        self.blocks.sort(key=lambda b: b[6])
        self.spans = spans
        self.rows = max(1, row)
        self.over = None
        self.tip.place_forget()
        for t in (lt, rt):                      # the heights of all lines, so that both sides scroll alike
            t.tk.call(t._w, "sync")
        self._paint_soon()

    def _chars(self, kind, i, a, j, b):
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes() \
                if len(a) + len(b) < 2000 else ():
            if tag != "equal":
                if a[i1:i2].strip():
                    self.left.text.tag_add("c_" + kind, f"{i + 1}.{i1}", f"{i + 1}.{i2}")
                if b[j1:j2].strip():
                    self.right.text.tag_add("c_" + kind, f"{j + 1}.{j1}", f"{j + 1}.{j2}")

    def _gap(self, side, lines, at, n):
        """room for n lines before line `at` (0-based)"""
        h = n * self._line_h(side.text)
        below = at < len(lines) - 1 or (at == len(lines) - 1 and lines[at] != "")
        tag = f"{'gap' if below else 'end'}{n}"
        side.text.tag_configure(tag, **{"spacing1" if below else "spacing3": h})
        side.gaps.add(tag)
        k = at + 1 if below else max(1, at)
        side.text.tag_add(tag, f"{k}.0", f"{k}.0 lineend+1c")

    def _line_h(self, t):
        from tkinter import font as tkfont
        if not hasattr(self, "_font"):
            self._font = tkfont.Font(root=self, font=MONO)
        return self._font.metrics("linespace")

    # ------------------------------------------------------------ editing
    def _modified(self, e=None):
        r = self.right.text
        if self._loading or not r.edit_modified():
            return
        r.edit_modified(False)
        self._stop()
        self._job = self.after(350, self.flush)

    def _stop(self):
        if self._job:
            self.after_cancel(self._job)
            self._job = None

    def flush(self):
        """take what was typed now (it is taken by itself after a short pause)"""
        if self._job is None and not (self._can_edit and self.right.text.edit_modified()):
            return
        self._stop()
        self.right.text.edit_modified(False)
        self.render()
        self.on_change("\n".join(self.lines()))

    # ------------------------------------------------------------ moving
    def _yview(self, *a):
        self.right.text.yview(*a)

    def _move(self, y):
        """both sides to the same place"""
        for s in (self.right, self.left):
            s.text.yview_moveto(y)
            s.pos = s.text.yview()[0]

    def _scrolled(self, side, a, b):
        """a text was moved (wheel, keys, selecting, scroll bar): the other one follows; calls that only report where
        a text was put by _move are not a move"""
        if side is self.right:
            self.ybar.set(a, b)
        px_total = self.rows * self._line_h(side.text)
        if not self._loading and abs(side.pos - float(a)) * px_total >= 1:
            other = self.left if side is self.right else self.right
            side.pos = float(a)
            other.text.yview_moveto(a)
            other.pos = other.text.yview()[0]
        self._paint_soon()

    def _xscrolled(self, side):
        other = self.left if side is self.right else self.right
        if self._sync or self._loading or not self.winfo_ismapped():
            return
        x, o = side.px_x(), other.px_x()
        if x != o and side.text.focus_displayof() is not other.text:
            self._sync = True
            other.text.xview_scroll(x - o, "pixels")
            self._sync = False

    def go(self, step):
        """to the next / previous item -> (its number, how many)"""
        bl = self.places()
        if not bl:
            return 0, 0
        at = int(self.right.text.index("insert").split(".")[0]) - 1
        ks = [k for k, b in enumerate(bl) if (b[2] > at if step > 0 else b[2] < at)]
        k = (ks[0] if step > 0 else ks[-1]) if ks else (0 if step > 0 else len(bl) - 1)
        self.focus_x = bl[k][5]
        self._show(bl[k])
        return k + 1, len(bl)

    def places(self):
        """where each item begins, from top to bottom"""
        first = {}
        for b in self.blocks:
            first.setdefault(b[5]["id"], b)
        return list(first.values())

    def _show(self, b):
        r = self.right.text
        r.mark_set("insert", f"{min(b[2] + 1, len(self.lines()))}.0")
        h = max(1, r.winfo_height() // self._line_h(r))
        self._move(max(0, b[6] - max(2, (h - b[7]) // 3)) / self.rows)

    def go_line(self, n, word=""):
        """to line n (from 1) of the right side; the word in it is selected so that it is seen"""
        r = self.right.text
        n = max(1, min(n, len(self.lines())))
        h = max(1, r.winfo_height() // self._line_h(r))
        self._move(max(0, self._row(n - 1) - h // 3) / max(1, self.rows))
        r.mark_set("insert", f"{n}.0")
        r.tag_remove("sel", "1.0", "end")
        k = self.lines()[n - 1].find(word) if word else -1
        if k >= 0:
            r.mark_set("insert", f"{n}.{k}")
            r.tag_add("sel", f"{n}.{k}", f"{n}.{k + len(word)}")
        r.configure(inactiveselectbackground=r.cget("selectbackground"))
        self._paint_soon()

    def show_item(self, x):
        self.focus_x = x
        b = next((b for b in self.blocks if b[5]["id"] == x["id"]), None)
        if b:
            self._show(b)
        self._paint_soon()

    def _row(self, n, left=False):
        """how far down line n (0-based) of one side is, the gaps counted"""
        row = 0
        for op, i1, i2, j1, j2 in self.ops:
            a, b = (i1, i2) if left else (j1, j2)
            if n < b:
                return row + max(0, n - a)
            row += max(i2 - i1, j2 - j1)
        return row

    def _partner(self, n, left):
        """line n (0-based) of one side -> its line on the other side or None"""
        for op, i1, i2, j1, j2 in self.ops:
            a, b, c, d = (i1, i2, j1, j2) if left else (j1, j2, i1, i2)
            if a <= n < b:
                return c + n - a if c + n - a < d else None
        return None

    def _clicked(self, side):
        n = int(side.text.index("insert" if side is self.right else "current").split(".")[0]) - 1
        lo = 0 if side is self.left else 2
        for b in self.blocks:
            if b[lo] <= n < b[lo + 1]:
                self.focus_x = b[5]
                self._paint_soon()
                self.on_item(b[5])
                return

    # ------------------------------------------------------------ line numbers, arrows, overview
    def _paint_soon(self):
        if self._paint_job is None:
            self._paint_job = self.after_idle(self._paint)

    def _paint(self):
        self._paint_job = None
        h = self._line_h(self.left.text)
        for s, n in ((self.left, len(self.L)), (self.right, int(self.right.text.index("end-1c").split(".")[0]))):
            c, t = s.num, s.text
            w = self._font.measure("0") * max(3, len(str(n))) + px(12)
            if int(float(c.cget("width"))) != w:
                c.configure(width=w)
            c.delete("all")
            s.at = {}
            k = int(t.index("@0,0").split(".")[0])
            while True:
                d = t.dlineinfo(f"{k}.0")
                if d is None or k > n:
                    break
                y = d[1] + d[4] - self._font.metrics("ascent")
                s.at[k - 1] = (d[1], y)
                c.create_text(w - px(6), y, text=str(k), anchor="ne", font=MONO, fill=C["faint"])
                k += 1
        for b in self.blocks:
            i1, i2, j1, j2, kind, x = b[:6]
            y = None
            if i1 in self.left.at:
                y = self.left.at[i1][1 if i1 < i2 else 0]
            elif i1 < i2:
                k = min((k for k in self.left.at if i1 <= k < i2), default=None)
                y = self.left.at[k][1] if k is not None else None
            if y is None:
                continue
            if self.focus_x is not None and x["id"] == self.focus_x["id"]:
                self.left.num.create_rectangle(0, y, px(3), y + h * max(1, b[7]), fill=C["accent"], width=0)
        self._paint_mid(h)
        m, mh = self.map, self.map.winfo_height()
        m.delete("all")
        mw = int(float(m.cget("width")))
        for order in KIND:
            for b in self.blocks:
                if b[4] == order:
                    y = b[6] / self.rows * mh
                    m.create_rectangle(px(2), y, mw - px(2), max(y + px(2), (b[6] + b[7]) / self.rows * mh),
                                       fill=KIND[order][2], width=0)
        a, b = self.right.text.yview()
        m.create_rectangle(0, a * mh, mw - 1, max(b * mh - 1, a * mh + 2), outline=C["muted"])

    def _paint_mid(self, h):
        """between the sides: for each item ➜ (take the left), ✓ (keep the right) and ＋ (both, where that is possible),
        the chosen one filled"""
        c, self.hot, taken = self.mid, [], set()
        n = max([2] + [2 + ("both" in x["options"]) + (st == "done" and x.get("choice") in ("value", "text", "edit"))
                       for x, st, *_ in self.items])
        if int(float(c.cget("width"))) != px(4 + 26 * n):
            c.configure(width=px(4 + 26 * n))
        c.delete("all")

        def row(left, right):                    # where the first visible line of one of the two spans is drawn
            for side, span in ((self.left, left), (self.right, right)):
                for k in range(span[0], min(span[1], span[0] + 400)) if span else ():
                    if k in side.at:
                        return side.at[k][1] + side.text.winfo_y()          # the text stands in a frame
            return None

        def button(y, col, sign, kind, chosen, tip, do):
            x0 = px(3) + col * px(26)
            box = (x0, y, x0 + px(23), y + h)
            on = self.over == (y, col)
            c.create_rectangle(*box, width=0, fill=KIND[kind][2 if chosen else 1 if on else 0])
            c.create_text((box[0] + box[2]) / 2, y + h / 2, text=sign, font=FONT_B,
                          fill=C["panel"] if chosen else C["text"] if on else KIND[kind][2])
            self.hot.append((box, (y, col), tip, do))
        seen = [(min(s.at), max(s.at)) if s.at else (0, -1) for s in (self.left, self.right)]
        for x, st, ls, rs in self.spans:
            if (ls or rs) and not any(v and v[0] - 1 <= b and v[1] > a for v, (a, b) in zip((ls, rs), seen)):
                continue                         # not on the screen
            y = row(ls and (ls[0] - 1, ls[1]), rs and (rs[0] - 1, rs[1]))
            if not ls and not rs and self.focus_x is not None and x["id"] == self.focus_x["id"]:
                y = 0                            # in neither text (a whole file, a missing value): at the top
            if y is None:
                continue
            while any(abs(y - z) < h for z in taken):
                y += h
            taken.add(y)
            for col, key, sign in ((0, "source", "➜"), (1, "target", "✓"), (2, "both", "＋")):
                if key in x["options"]:
                    was = st == "done" and x.get("choice") == key
                    button(y, col, sign, st, was, self.tips.get(None if was else key, ""),
                           lambda x=x, key=None if was else key: self.on_take(x, key))
            if st == "done" and x.get("choice") in ("value", "text", "edit"):
                button(y, 3 if "both" in x["options"] else 2, "↶", st, False, self.tips.get(None, ""),
                       lambda x=x: self.on_take(x, None))

    def _at(self, e):
        return next((t for t in self.hot if t[0][0] <= e.x <= t[0][2] and t[0][1] <= e.y < t[0][3]), None)

    def _hover(self, e):
        t = self._at(e)
        over = t[1] if t else None
        if over != self.over:
            self.over = over
            self.mid.configure(cursor="hand2" if t else "")
            self._paint_mid(self._line_h(self.left.text))
            if t:
                self.tip.configure(text=t[2])
                self.tip.place(x=self.mid.winfo_x() + self.mid.winfo_width() // 2,
                               y=self.mid.winfo_y() + t[0][3] + px(4), anchor="n")
                self.tip.lift()
            else:
                self.tip.place_forget()

    def _arrow(self, e):
        t = self._at(e)
        if t:
            self.over = None
            self.tip.place_forget()
            t[3]()

    def _map_click(self, e):
        a, b = self.right.text.yview()
        self._move(max(0, e.y / max(1, self.map.winfo_height()) - (b - a) / 2))

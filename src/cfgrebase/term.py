"""PowerShell inside the window: a real Windows pseudo console (ConPTY through pywinpty), its output kept by a terminal
emulator (pyte) and drawn on a canvas. Keys go straight to PowerShell: Tab completion, history, Ctrl+C and colours work.

  TerminalPanel   up to MAX terminals side by side
Without pywinpty / pyte the panel says how to install them; the rest of the program does not need them.
"""
import base64
import os
import queue
import shutil
import sys
import threading
import tkinter as tk
from tkinter import font as tkfont, ttk
from unicodedata import east_asian_width

from .theme import C, FONT, FONT_B, FONT_S, IconButton, MONO, UI, px

try:
    import pyte
    from winpty import PtyProcess
    MISSING = ""
except ImportError as e:
    pyte = PtyProcess = None
    MISSING = str(e)

MAX, HISTORY = 4, 5000
MARKS = ("#1565c0", "#2e7d32", "#c75b00", "#7b3fb5")          # the colour of each terminal
SHELL = "powershell"                       # the one every Windows has
FG, BG, CURSOR, SELECTION = "#24292f", C["alt"], "#4b5563", "#cfd8e3"          # dark on light grey
COLORS = {"black": "#24292f", "red": "#c62828", "green": "#1b7a34", "brown": "#8a6100", "blue": "#0b5cad",
          "magenta": "#9c2a78", "cyan": "#0b7480", "white": "#5b6572", "brightblack": "#6b7480",
          "brightred": "#b3400e", "brightgreen": "#1b7a34", "brightbrown": "#8a6100", "brightblue": "#0b5cad",
          "brightmagenta": "#6a4bc0", "bfightmagenta": "#6a4bc0", "brightcyan": "#0b7480", "brightwhite": "#24292f"}
DECCKM, BRACKETED_PASTE = 1 << 5, 2004 << 5            # pyte keeps private modes shifted by 5
# after the user's profile: line editing with grey predictions where this PSReadLine has them, git completion
SETUP = r"""
try { Import-Module PSReadLine -ErrorAction Stop } catch { }
if ((Get-Module PSReadLine) -and (Get-Module PSReadLine).Version -ge [version]'2.1' -and
    (Get-PSReadLineOption).PredictionSource -eq 'None') { Set-PSReadLineOption -PredictionSource History }
try { Import-Module posh-git -ErrorAction Stop } catch { }
"""


def install_command():
    return f'& "{sys.executable}" -m pip install pywinpty pyte'


class Session:
    """one shell; a thread puts what it prints on the queue (None = it has ended)"""

    def __init__(self, exe, cwd, rows, cols):
        self.q = queue.Queue()
        try:                                       # else the shell may inherit "ignore Ctrl+C" from this process
            import ctypes
            ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
        except (ImportError, AttributeError, OSError):
            pass
        setup = base64.b64encode(SETUP.encode("utf-16-le")).decode("ascii")
        self.pty = PtyProcess.spawn([exe, "-NoLogo", "-ExecutionPolicy", "RemoteSigned", "-NoExit",
                                     "-EncodedCommand", setup], cwd=cwd, dimensions=(rows, cols))
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        while True:
            try:
                data = self.pty.read(65536)
            except Exception:                      # noqa: BLE001  (EOFError / OSError / the library's own)
                break
            if data:
                self.q.put(data)
        self.q.put(None)

    def write(self, text):
        try:
            self.pty.write(text)
        except Exception:                          # noqa: BLE001  (it has just ended)
            pass

    def resize(self, rows, cols):
        try:
            self.pty.setwinsize(rows, cols)
        except Exception:                          # noqa: BLE001
            pass

    def stop(self):
        try:
            self.pty.terminate(force=True)
        except Exception:                          # noqa: BLE001
            pass


class Screen(pyte.HistoryScreen if pyte else object):
    def __init__(self, cols, rows, answer):
        super().__init__(cols, rows, history=HISTORY, ratio=0.5)
        self.answer = answer

    def write_process_input(self, data):           # the shell asked for the cursor position etc.
        self.answer(data)

    def draw(self, data):
        """pyte leaves half of a wide character in the last column: it belongs on the next line"""
        if data.isascii():
            super().draw(data)
            return
        for ch in data:
            if self.cursor.x == self.columns - 1 and east_asian_width(ch) in "WF":
                self.cursor.x = self.columns
            super().draw(ch)

    def select_graphic_rendition(self, *attrs):
        """pyte drops "faint", which the grey predictions use: kept as blink, drawn faint"""
        out, i = [], 0
        while i < len(attrs):
            a = attrs[i]
            if a in (38, 48) and i + 1 < len(attrs):
                n = {5: 3, 2: 5}.get(attrs[i + 1], 1)
                out += attrs[i:i + n]
                i += n
                continue
            out += [5] if a == 2 else [22, 25] if a == 22 else [a]
            i += 1
        super().select_graphic_rendition(*out)

    def resize(self, lines=None, columns=None):
        """like ConPTY: shorter moves top rows into the history, taller takes them back (pyte cuts them off)"""
        lines = lines or self.lines
        if lines > self.lines and self.history.top:
            pull = min(lines - self.lines, len(self.history.top))
            for row in range(self.lines - 1, -1, -1):
                self.buffer[row + pull] = self.buffer[row]
            for row in range(pull - 1, -1, -1):
                self.buffer[row] = self.history.top.pop()
            self.cursor.y += pull
            self.lines += pull
            self.set_margins()
        if lines < self.lines:
            over = self.cursor.y - (lines - 1)
            if over > 0:
                y, x = self.cursor.y, self.cursor.x
                self.margins = None
                self.cursor.y = self.lines - 1
                for _ in range(over):
                    self.index()
                self.cursor.y, self.cursor.x = y - over, x
            for row in range(lines, self.lines):
                self.buffer.pop(row, None)
            self.lines = lines
            self.set_margins()
        super().resize(lines, columns)
        self.dirty.update(range(self.lines))


class TermView(tk.Canvas):
    KEYS = {"Up": "A", "Down": "B", "Right": "C", "Left": "D", "Home": "H", "End": "F"}
    TILDE = {"Insert": 2, "Delete": 3, "Prior": 5, "Next": 6, "F5": 15, "F6": 17, "F7": 18, "F8": 19, "F9": 20,
             "F10": 21, "F12": 24}
    FN = {"F1": "P", "F2": "Q", "F3": "R", "F4": "S"}

    def __init__(self, parent, write, on_resize):
        super().__init__(parent, bg=BG, bd=0, highlightthickness=0, cursor="xterm", takefocus=1, width=px(200),
                         height=px(120))
        self.write, self.on_resize = write, on_resize
        self.fonts = {(b, i): tkfont.Font(self, family=MONO[0], size=MONO[1], weight="bold" if b else "normal",
                                          slant="italic" if i else "roman") for b in (0, 1) for i in (0, 1)}
        self.wide_font = tkfont.Font(self, family=UI, size=MONO[1])
        self.cw, self.ch = self.fonts[0, 0].measure("M"), self.fonts[0, 0].metrics("linespace")
        self.rows, self.cols = 24, 80
        self.screen = Screen(self.cols, self.rows, write)
        self.stream = pyte.Stream(self.screen)
        self.back = 0                              # lines scrolled back
        self.sel = None                            # ((line, column), (line, column)), lines counted from the history's top
        self.scrollbar = None
        self._pending = self._fit_job = None
        self._focus = self.typed = False         # typed: something was typed or pasted since the shell started
        self.bindtags((str(self), "all"))          # not the window's shortcuts: every key belongs to the shell
        self.bind("<Configure>", self._configure)
        self.bind("<Key>", self._key)
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<Button-3>", lambda e: self.copy() or self.paste())
        self.bind("<MouseWheel>", lambda e: self.scroll(3 if e.delta > 0 else -3))
        self.bind("<FocusIn>", lambda e: self._focused(True))
        self.bind("<FocusOut>", lambda e: self._focused(False))

    # ---- output
    def feed(self, data):
        top = self.screen.history.top
        before = len(top)
        self.stream.feed(data)
        if self.back:                              # stay on the same text
            self.back = min(self.back + len(top) - before, len(top))
        self.redraw(everything=len(top) != before or bool(self.back))

    def redraw(self, everything=True):
        if everything:
            self.screen.dirty.update(range(self.rows))
        if self._pending is None:
            self._pending = self.after(15, self._draw)

    def _line(self, n):
        top = self.screen.history.top
        return top[n] if n < len(top) else self.screen.buffer[n - len(top)]

    @staticmethod
    def _color(name, default):
        return default if name == "default" else COLORS.get(name) or ("#" + name if len(name) == 6 else default)

    def _style(self, c, selected):
        fg, bg = self._color(c.fg, FG), self._color(c.bg, BG)
        if c.reverse:
            fg, bg = bg, fg
        if c.blink:                                # faint
            mix = [(int(fg[i:i + 2], 16) + int(bg[i:i + 2], 16)) // 2 for i in (1, 3, 5)]
            fg = "#%02x%02x%02x" % tuple(mix)
        return fg, SELECTION if selected else bg, (1 if c.bold else 0, 1 if c.italics else 0)

    def _draw(self):
        self._pending = None
        first = len(self.screen.history.top) - self.back
        a, b = sorted(self.sel) if self.sel else ((0, 0), (0, 0))
        for r in sorted(self.screen.dirty):
            if r >= self.rows:
                continue
            self.delete(f"r{r}")
            line, y, x = self._line(first + r), r * self.ch, 0
            while x < self.cols:
                look = self._style(line[x], a <= (first + r, x) < b)
                text, start = line[x].data or " ", x
                x += 1
                wide = ord(text[0]) > 0x7f
                if wide:
                    if x < self.cols and line[x].data == "":
                        x += 1
                else:
                    while x < self.cols:
                        d = line[x].data or " "
                        if ord(d[0]) > 0x7f or self._style(line[x], a <= (first + r, x) < b) != look:
                            break
                        text += d
                        x += 1
                fg, bg, font = look
                if bg != BG:
                    self.create_rectangle(start * self.cw, y, x * self.cw, y + self.ch, fill=bg, width=0, tags=f"r{r}")
                if text.strip():
                    self.create_text(start * self.cw, y, text=text.rstrip(), anchor="nw", fill=fg, tags=f"r{r}",
                                     font=self.wide_font if wide and x - start == 2 else self.fonts[font])
        self.screen.dirty.clear()
        self.delete("cursor")
        cur = self.screen.cursor
        if not self.back and not cur.hidden and cur.y < self.rows:
            x, y = min(cur.x, self.cols - 1) * self.cw, cur.y * self.ch
            self.create_rectangle(x, y, x + self.cw - 1, y + self.ch - 1, outline=CURSOR, tags="cursor",
                                  fill=CURSOR if self._focus else "")
            c = self.screen.buffer[cur.y][min(cur.x, self.cols - 1)].data
            if self._focus and c.strip():
                self.create_text(x, y, text=c, anchor="nw", fill=BG, font=self.fonts[0, 0], tags="cursor")
        if self.scrollbar:
            total = len(self.screen.history.top) + self.rows
            self.scrollbar.set(first / total, (first + self.rows) / total)

    def _focused(self, on):
        self._focus = on
        self.redraw(False)

    # ---- size
    def _configure(self, _e):
        if self._fit_job:
            self.after_cancel(self._fit_job)
        self._fit_job = self.after(60, self.fit)

    def fit(self):
        self._fit_job = None
        size = max(4, self.winfo_height() // self.ch), max(20, self.winfo_width() // self.cw)
        if size != (self.rows, self.cols):
            self.rows, self.cols = size
            self.sel = None
            self.screen.resize(*size)
            self.back = min(self.back, len(self.screen.history.top))
            self.delete("all")
            self.on_resize(*size)
            self.redraw()

    # ---- scrolling, selection
    def scroll(self, lines):
        self.back = max(0, min(len(self.screen.history.top), self.back + lines))
        self.redraw()

    def yview(self, *a):
        total = len(self.screen.history.top)
        if a[0] == "moveto":
            self.back = max(0, min(total, total - int(float(a[1]) * (total + self.rows))))
            self.redraw()
        else:
            self.scroll(-int(a[1]) * (self.rows if a[2] == "pages" else 1))

    def _cell(self, e):
        row = min(self.rows - 1, max(0, e.y // self.ch))
        return len(self.screen.history.top) - self.back + row, min(self.cols, max(0, (e.x + self.cw // 2) // self.cw))

    def _press(self, e):
        self.focus_set()
        self._start, self.sel = self._cell(e), None
        self.redraw()

    def _drag(self, e):
        self.sel = (self._start, self._cell(e))
        self.redraw()

    def selected(self):
        if not self.sel or self.sel[0] == self.sel[1]:
            return ""
        (l1, c1), (l2, c2) = sorted(self.sel)
        return "\n".join("".join(self._line(n)[x].data for x in range(c1 if n == l1 else 0, c2 if n == l2 else self.cols))
                         .rstrip() for n in range(l1, l2 + 1))

    def copy(self):
        text = self.selected()
        if text:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.sel = None
            self.redraw()
        return bool(text)

    def paste(self):
        try:
            text = self.clipboard_get()
        except tk.TclError:
            return
        text = text.replace("\r\n", "\r").replace("\n", "\r")
        self.send("\x1b[200~" + text + "\x1b[201~" if BRACKETED_PASTE in self.screen.mode else text)

    # ---- keys
    def send(self, text):
        if self.back or self.sel:
            self.back, self.sel = 0, None
            self.redraw()
        self.typed = True
        self.write(text)

    def _key(self, e):
        shift, ctrl, alt = bool(e.state & 1), bool(e.state & 4), bool(e.state & 0x20000)
        k = e.keysym
        if k == "F11" or (ctrl and k == "grave"):
            e.widget.winfo_toplevel().event_generate("<F11>" if k == "F11" else "<Control-grave>")
        elif ctrl and k.lower() == "c" and self.sel and self.copy():
            pass
        elif (ctrl and k.lower() == "v") or (shift and k == "Insert"):
            self.paste()
        elif shift and k in ("Prior", "Next"):
            self.scroll(self.rows if k == "Prior" else -self.rows)
        else:
            seq = self._sequence(k, shift, ctrl, alt, e.char)
            if seq:
                self.send(seq)
        return "break"

    def _sequence(self, k, shift, ctrl, alt, char):
        mod = 1 + shift + 2 * alt + 4 * ctrl
        if k in self.KEYS:
            return f"\x1b[1;{mod}{self.KEYS[k]}" if mod > 1 else \
                ("\x1bO" if DECCKM in self.screen.mode else "\x1b[") + self.KEYS[k]
        if k in self.TILDE:
            return f"\x1b[{self.TILDE[k]};{mod}~" if mod > 1 else f"\x1b[{self.TILDE[k]}~"
        if k in self.FN:
            return f"\x1b[1;{mod}{self.FN[k]}" if mod > 1 else "\x1bO" + self.FN[k]
        if k in ("Return", "KP_Enter"):
            return "\r"
        if k == "BackSpace":
            return "\x08" if ctrl else "\x1b\x7f" if alt else "\x7f"
        if k == "Tab":
            return "\x1b[Z" if shift else "\t"
        if k == "Escape":
            return "\x1b"
        if ctrl and not alt and len(k) == 1 and k.isascii() and k.isalpha():
            return chr(ord(k.lower()) - 96)
        if ctrl and k == "space":
            return "\0"
        if char and char.isprintable() or char and ctrl and not alt:
            return "\x1b" + char if alt and not ctrl else char       # Ctrl+Alt is AltGr: the character itself
        return ""


class Pane(ttk.Frame):
    """one terminal"""

    def __init__(self, panel, number, cwd):
        super().__init__(panel.panes, style="Alt.TFrame")
        self.panel, self.number, self.cwd, self.session = panel, number, cwd, None
        self.mark = tk.Frame(self, bg=C["alt"], height=px(2))            # its colour, when there are several
        self.mark.pack(side="top", fill="x")
        self.line = ttk.Frame(self, style="Line.TFrame", width=1)          # between two terminals
        box = ttk.Frame(self, style="Alt.TFrame", padding=(px(10), px(2), px(2), px(2)))
        box.pack(side="right", fill="both", expand=True)
        self.view = TermView(box, self.write, lambda r, c: self.session and self.session.resize(r, c))
        ys = ttk.Scrollbar(box, orient="vertical", style="Term.Vertical.TScrollbar", command=self.view.yview)
        self.view.scrollbar = ys
        ys.pack(side="right", fill="y")
        self.view.pack(side="left", fill="both", expand=True)
        self.view.bind("<FocusIn>", lambda e: panel.use(self), add="+")

    def write(self, text):
        if self.session:
            self.session.write(text)

    def open(self, focus=False, tries=100):
        """start when the place on the screen is settled: the shell gets its real width from the beginning"""
        if not self.winfo_exists():
            return
        self.panel.panes.update_idletasks()
        if tries and not (self.view.winfo_ismapped() and self.view.winfo_width() > px(60)):
            self.after(20, lambda: self.open(focus, tries - 1))
        elif self.session is None:
            self.start(focus)

    def start(self, focus=False):
        """also a restart: the shell and what runs in it end"""
        self.view.typed = False
        self.stop()
        self.view.fit()
        self.view.screen.reset()
        self.view.screen.history.top.clear()
        self.view.back = 0
        self.view.redraw()
        if not shutil.which(SHELL):
            self.view.feed("没有找到 PowerShell\r\n")
            return
        try:
            self.cols = self.view.cols
            self.session = Session(SHELL, self.cwd if os.path.isdir(self.cwd) else os.path.expanduser("~"),
                                   self.view.rows, self.view.cols)
        except Exception as e:                     # noqa: BLE001
            self.view.feed(f"启动 PowerShell 失败：{e}\r\n")
            return
        if focus:
            self.view.focus_set()

    def stop(self):
        if self.session:
            s, self.session = self.session, None
            s.stop()

    def clear(self):
        self.view.screen.history.top.clear()
        self.view.send("\x0c")
        self.view.focus_set()

    def drain(self):
        s, data, ended = self.session, [], False
        while s and len(data) < 40:
            try:
                x = s.q.get_nowait()
            except queue.Empty:
                break
            if x is None:
                ended = True
                break
            data.append(x)
        if data:
            self.view.feed("".join(data))
        if ended:
            self.session = None
            self.view.feed("\r\n\x1b[93m[PowerShell 已退出，点右上角的重启重新打开]\x1b[0m\r\n")


class TerminalPanel(ttk.Frame):
    """One title line over up to MAX terminals side by side. folder(): where a new terminal starts; on_drag(y): the upper
    edge is pulled to y (screen), None: double click, its usual place; on_max(): the whole page for it, or back"""

    def __init__(self, parent, folder, on_drag, on_max):
        super().__init__(parent, style="Setup.TFrame", height=px(130))
        self.pack_propagate(False)
        self.folder, self.list, self.active, self._job = folder, [], None, None
        edge = tk.Frame(self, bg=C["page"], height=px(12), cursor="sb_v_double_arrow")
        edge.pack(fill="x")
        edge.bind("<B1-Motion>", lambda e: on_drag(e.y_root))
        edge.bind("<Double-Button-1>", lambda e: on_drag(None))
        self.edge = edge
        card = ttk.Frame(self, style="PageCard.TFrame", padding=(px(16), px(8), px(16), px(14)))         # like the settings above
        card.pack(fill="both", expand=True, padx=px(14), pady=(0, px(12)))
        head = ttk.Frame(card, style="Panel.TFrame", padding=(0, 0, 0, px(6)))
        head.pack(fill="x")
        self.names = ttk.Frame(head, style="Panel.TFrame")
        self.names.pack(side="left")
        self.btn = {}
        for key, tip, cmd in (("up", "放大终端", on_max), ("trash", "关闭终端", lambda: self.active and self.close(self.active)),
                              ("restart", "重启终端", lambda: self.active and self.active.start(focus=True)),
                              ("clear", "清屏", lambda: self.active and self.active.clear()),
                              ("folder", "到代码仓目录", self.go_repo), ("new", "新建终端", lambda: self.new(focus=True))):
            self.btn[key] = b = IconButton(head, key, tip, cmd)
            b.pack(side="right", padx=px(1))
        box = ttk.Frame(card, style="Node.TFrame", padding=px(5))
        box.pack(fill="both", expand=True)
        self.panes = ttk.PanedWindow(box, orient="horizontal", style="Alt.TPanedwindow")
        self.panes.pack(fill="both", expand=True)
        self.titles()
        if MISSING:
            for k in ("new", "folder", "clear", "restart", "trash"):
                self.btn[k].enable(False)
            f = ttk.Frame(self.panes, style="Alt.TFrame", padding=(px(10), px(4)))
            self.panes.add(f, weight=1)
            if sys.platform != "win32":
                tk.Label(f, text="内嵌 PowerShell 只在 Windows 上可用，其他功能不受影响。", bg=C["alt"], fg=C["text"], font=FONT).pack(anchor="w")
                return
            tk.Label(f, text="内嵌终端需要 pywinpty 和 pyte。在命令行运行下面这行，再重新打开工具：", bg=C["alt"], fg=C["text"],
                     font=FONT).pack(anchor="w")
            e = ttk.Entry(f, font=MONO)
            e.insert(0, install_command())
            e.configure(state="readonly")
            e.pack(fill="x", pady=px(6))

    def maximized(self, on):
        self.btn["up"].show("down" if on else "up", "还原终端" if on else "放大终端")

    def use(self, pane):
        """the buttons are about this terminal"""
        if pane is not self.active:
            self.active = pane
            self.titles()

    def titles(self):
        """the name of every terminal, the one in use underlined"""
        for w in self.names.winfo_children():
            w.destroy()
        for p in self.list or [None]:
            on, many = p is self.active or len(self.list) < 2, len(self.list) > 1
            color = MARKS[p.number - 1] if p else C["text"]
            bg = C["page"] if on and many else C["panel"]
            f = tk.Frame(self.names, bg=bg, cursor="hand2" if p else "")
            f.pack(side="left", padx=(0, px(4)))
            row = tk.Frame(f, bg=bg)
            row.pack(padx=px(10) if many else 0)
            dot = tk.Label(row, text="●" if many else "", bg=bg, fg=color, font=FONT_S, bd=0, padx=0)
            dot.pack(side="left", padx=(0, px(5) if many else 0))
            t = tk.Label(row, text="PowerShell" + (f" {p.number}" if many else ""), bg=bg, bd=0, padx=0, pady=px(2),
                         fg=(color if many else C["text"]) if on else C["muted"], font=FONT_B if on else FONT)
            t.pack(side="left")
            tk.Frame(f, bg=color if on and many else bg, height=px(2)).pack(fill="x")
            if p:
                p.mark.configure(bg=color if many else C["alt"])
            for w in (f, row, dot, t):
                w.bind("<Button-1>", lambda e, p=p: p and p.view.focus_set())
        for k, p in enumerate(self.list):
            if k:
                p.line.pack(side="left", fill="y")
            else:
                p.line.pack_forget()
        if not MISSING:
            for k in ("clear", "restart", "trash"):
                self.btn[k].enable(bool(self.list))
            self.btn["new"].enable(len(self.list) < MAX)

    def show(self):
        """to the terminal"""
        if not MISSING:
            if not self.list:
                self.new(focus=True)
            else:
                (self.active or self.list[-1]).view.focus_set()

    def begin(self):
        """the first terminal, opened with the window: the cursor stays where it is"""
        if not MISSING and not self.list:
            self.new()

    def moved(self):
        """another repository: terminals nothing was typed in start again there, the others are left alone"""
        for p in self.list:
            cwd = self.folder()
            if p.session and not p.view.typed and os.path.normcase(p.cwd) != os.path.normcase(cwd):
                p.cwd = cwd
                p.start()

    def focused(self):
        return any(p.view is self.winfo_toplevel().focus_lastfor() for p in self.list)

    def new(self, focus=False):
        if len(self.list) >= MAX:
            return
        number = next(n for n in range(1, MAX + 1) if n not in [p.number for p in self.list])
        p = Pane(self, number, self.folder())
        self.list.append(p)
        self.panes.add(p, weight=1)
        self.active = p
        self.titles()
        self.after(40, self._share)                  # first the widths, then the shell
        self.after(120, lambda: p.open(focus))
        if self._job is None:
            self._drain()

    def close(self, pane):
        pane.stop()
        self.list.remove(pane)
        self.panes.forget(pane)
        pane.destroy()
        self.active = self.list[-1] if self.list else None
        self.titles()
        self.after_idle(self._share)

    def _share(self):
        """all terminals equally wide"""
        self.update_idletasks()
        n, w = len(self.list), self.panes.winfo_width()
        for k in range(1, n):
            self.panes.sashpos(k - 1, w * k // n)
        self.after(250, self._again)

    def _again(self):
        """the width changed: the prompt is drawn anew where nothing was typed yet"""
        for p in self.list:
            if p.session and not p.view.typed and p.cols != p.view.cols:
                p.cols = p.view.cols
                p.write("\x0c")

    def go_repo(self):
        """the terminal used last"""
        if not self.list:
            self.new(focus=True)
            return
        p = self.active or self.list[-1]
        p.write("Set-Location -LiteralPath '" + self.folder().replace("'", "''") + "'\r")
        p.view.focus_set()

    def _drain(self):
        for p in list(self.list):
            p.drain()
        self._job = self.after(25, self._drain)

    def stop_all(self):
        if self._job is not None:
            self.after_cancel(self._job)
            self._job = None
        for p in self.list:
            p.stop()

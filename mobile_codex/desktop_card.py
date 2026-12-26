"""A local window for ordinary questions. No authority or system approval API."""

POLL_MS = 350


class _Group:
    """The caller owns the data. Never select an option on behalf of the user."""

    def __init__(self, count, poll, submit, cancel):
        self.remaining = set(range(count))
        self.poll, self.submit, self.cancel = poll, submit, cancel
        self.notice = ""

    def refresh(self):
        if not self.remaining:
            return
        try:
            snapshot = self.poll()
            if snapshot["status"] in ("done", "closed"):
                self.remaining.clear()
            elif snapshot["status"] == "pending":
                self.remaining.difference_update(snapshot.get("answers", {}))
            else:
                raise ValueError()
        except Exception:
            self.notice = "暂时无法同步，正在重试"
            return False
        self.notice = ""
        return True

    def choose(self, idx, answer):
        if not answer.strip():
            self.notice = "请先填写回答"
            return
        if not self.refresh() or idx not in self.remaining:
            return
        try:
            if self.submit(idx, answer):
                self.remaining.discard(idx)
                return
        except Exception:
            pass
        self.notice = "尚未确认提交，会自动同步最新状态"

    def close(self):
        if self.remaining:
            self.cancel()
            self.remaining.clear()


def _show(root):
    """Start minimized on Windows and restore our own window without activation."""
    import sys

    if sys.platform != "win32":
        root.deiconify()
        return
    import ctypes
    from ctypes import wintypes

    root.iconify()
    root.update_idletasks()
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user.GetAncestor.restype = wintypes.HWND
    user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user.ShowWindow.restype = wintypes.BOOL
    parent = user.GetAncestor(root.winfo_id(), 2)  # GA_ROOT of this Tk window
    if parent:
        user.ShowWindow(parent, 4)  # SW_SHOWNOACTIVATE


def run_card(label, questions, poll, submit, cancel):
    """Display pending choices. Closing the title bar only minimizes the window."""
    group = _Group(len(questions), poll, submit, cancel)
    group.refresh()
    if not group.remaining:
        return

    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.withdraw()
    root.title("待回答 · " + str(label))
    root.geometry("560x520")
    root.minsize(390, 300)
    root.protocol("WM_DELETE_WINDOW", root.iconify)
    bg, ink, muted, accent = "#f3f6fa", "#172635", "#53697a", "#11665d"
    font = ("Microsoft YaHei UI", 10)
    root.configure(bg=bg)
    heading = tk.Label(
        root,
        text=str(label),
        bg=bg,
        fg=ink,
        font=(font[0], 12, "bold"),
        anchor="w",
        wraplength=490,
        justify="left",
    )
    heading.pack(fill="x", padx=20, pady=(16, 8))
    footer = tk.Frame(root, bg=bg)
    footer.pack(side="bottom", fill="x", padx=18, pady=12)
    status = tk.Label(footer, bg=bg, fg=muted, font=font, anchor="w", justify="left")
    area = tk.Frame(root, bg=bg)
    area.pack(fill="both", expand=True, padx=(14, 5))
    canvas = tk.Canvas(area, bg=bg, highlightthickness=0, yscrollincrement=18)
    bar = ttk.Scrollbar(area, orient="vertical", command=canvas.yview)
    bar.pack(side="right", fill="y")
    canvas.configure(yscrollcommand=bar.set)
    canvas.pack(side="left", fill="both", expand=True)
    body = tk.Frame(canvas, bg=bg)
    window = canvas.create_window(0, 0, window=body, anchor="nw")
    body.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
    root.bind("<MouseWheel>", lambda e: canvas.yview_scroll(-3 if e.delta > 0 else 3, "units"))
    cards = {}
    wraps = {}

    def resize(event):
        width = event.width
        canvas.itemconfigure(window, width=width)
        heading.configure(wraplength=max(200, width - 10))
        status.configure(wraplength=max(120, width - 150))
        for controls in wraps.values():
            for control in controls:
                control.configure(wraplength=max(160, width - 90))

    canvas.bind("<Configure>", resize)

    def render():
        if not group.remaining:
            root.destroy()
            return False
        for idx in set(cards) - group.remaining:
            cards.pop(idx).destroy()
            wraps.pop(idx)
        status.configure(text=group.notice or f"待答 {len(group.remaining)} 题 · 与 QQ 同步")
        return True

    def choose(idx, value):
        group.choose(idx, value)
        render()

    def close():
        try:
            group.close()
        except Exception:
            status.configure(text="关闭失败，请稍后重试")
            return
        render()

    ttk.Button(footer, text="关闭本组问题", command=close).pack(side="right")
    status.pack(side="left", fill="x", expand=True)
    for idx in sorted(group.remaining):
        item = questions[idx]
        card = cards[idx] = tk.Frame(
            body, bg="white", padx=16, pady=14, highlightthickness=1, highlightbackground="#dce6ec"
        )
        card.pack(fill="x", padx=3, pady=5)
        title = tk.Label(
            card,
            text=f"{idx + 1}. {item['title']}",
            bg="white",
            fg=ink,
            font=(font[0], 11, "bold"),
            justify="left",
            anchor="w",
            wraplength=430,
        )
        title.pack(fill="x", pady=(0, 7))
        wraps[idx] = [title]
        for value in item.get("options", []):
            button = tk.Button(
                card,
                text=value,
                font=font,
                anchor="w",
                justify="left",
                bg="#ebf5f3",
                fg=accent,
                activebackground="#d4ebe7",
                relief="flat",
                padx=12,
                pady=7,
                wraplength=430,
                command=lambda i=idx, v=value: choose(i, v),
            )
            button.pack(fill="x", pady=3)
            wraps[idx].append(button)
        row = tk.Frame(card, bg="white")
        row.pack(fill="x", pady=(10, 0))
        entry = ttk.Entry(row, font=font)
        ttk.Button(
            row, text="提交文字", command=lambda i=idx, field=entry: choose(i, field.get())
        ).pack(side="right", padx=(8, 0))
        entry.pack(side="left", fill="x", expand=True, ipady=3)
        entry.bind("<Return>", lambda e, i=idx: choose(i, e.widget.get()))

    def tick():
        group.refresh()
        if render():
            root.after(POLL_MS, tick)

    render()
    root.after(POLL_MS, tick)
    _show(root)
    root.mainloop()

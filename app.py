"""AntiGravity Chat Manager — desktop GUI over the agcm engine."""

import os
import queue
import threading
from tkinter import filedialog, messagebox

import customtkinter as ctk

from agcm import __version__, inventory, profiles
from agcm.archive import ArchiveError
from agcm.models import uri_to_path
from agcm.ops import Manager, OpError, Result

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")

STATUS = {
    inventory.VISIBLE: ("Visible", "#2E7D32"),
    inventory.HIDDEN: ("Hidden", "#B26A00"),
    inventory.GHOST: ("Ghost", "#C62828"),
    inventory.ORPHAN: ("Orphan", "#6A1B9A"),
}
MODE = {
    "live": ("LIVE — IDE running, changes go through the IDE", "#2E7D32"),
    "offline": ("OFFLINE — IDE closed, changes apply on next start", "#1565C0"),
    "blocked": ("BLOCKED — IDE running but unreachable; sidebar changes disabled", "#C62828"),
}


TIPS = {
    "profile": "Which AntiGravity installation to manage.\n\n"
               "• ide — Antigravity IDE (current, ~/.gemini/antigravity-ide)\n"
               "• legacy — the older standalone Antigravity app (~/.gemini/antigravity)\n\n"
               "Backups from legacy can be restored into the IDE.",
    "mode": "How changes are applied right now.\n\n"
            "• LIVE — the IDE is running: every change goes through the IDE itself, so its "
            "sidebar updates immediately.\n"
            "• OFFLINE — the IDE is closed: the sidebar index is edited directly (a backup of it "
            "is kept); you see the result when the IDE starts.\n"
            "• BLOCKED — the IDE is running but not reachable yet (still starting?): sidebar "
            "changes are refused because the IDE would undo them. Wait a moment and Refresh.",
    "refresh": "Re-scan conversations on disk, the sidebar index and the running IDE.\n"
               "Use after working in the IDE or if the mode badge looks wrong.",
    "All": "Show every conversation.",
    "Visible": "On disk AND listed in the IDE sidebar — everything is healthy.",
    "Hidden": "Complete on disk but missing from the IDE sidebar (the IDE lost its list entry, "
              "typically after a crash or restart).\nSelect them and press Revive to bring them back.",
    "Ghost": "Listed in the IDE sidebar but its data is gone — clicking it in the IDE fails.\n"
             "Restore it from a backup, or Delete to remove the broken entry.",
    "Orphan": "Only leftover folders (brain artifacts / browser recordings) remain; the "
              "conversation itself is gone and cannot be opened.\nBackup to keep the files, or Delete to free space.",
    "search": "Filter the list by title, conversation id or workspace folder name.",
    "open_backups": "Open the backup folder (%USERPROFILE%\\AGCM_Backups) in Explorer.\n\n"
                    "• ide\\ , legacy\\ — your backups\n"
                    "• _state\\ — last 5 snapshots of the IDE's sidebar index file, taken before the "
                    "tool edits it (protects the IDE itself; not a chat backup)",
    "backup": "Back up the SELECTED conversations to .agcm archives.\n\n"
              "Includes the chat history, artifacts, uploads, browser recordings and its exact "
              "sidebar entry. Every file is checksummed. Safe while the IDE is running.\n"
              "Unchanged conversations are skipped (already backed up).",
    "backup_all": "Back up EVERY conversation that has data (no selection needed).\n\n"
                  "Incremental: only new or changed conversations are archived again, so "
                  "running it regularly is fast. Nothing in the IDE is changed.",
    "restore": "Pick one or more .agcm backups (or old *_global_backup.zip files) to restore.\n\n"
               "Files are verified, put back in place and the conversation is added to the IDE "
               "sidebar with its original title. An existing conversation is never overwritten.",
    "revive": "Make the SELECTED hidden conversations appear in the IDE sidebar again.\n\n"
              "Nothing is copied or changed on disk — the IDE just gets its list entry back. "
              "Tip: filter by Hidden, tick them all, then press Revive.",
    "delete": "Permanently delete the SELECTED conversations, deeply and cleanly:\n"
              "• removed from the IDE sidebar (through the IDE itself when it is running)\n"
              "• all files: chat history, artifacts, uploads, browser recordings\n"
              "• IDE traces: artifact review state, notifications, open tabs, recent files\n\n"
              "NO backup is made — press Backup first if you may want it back. Every delete "
              "ends with a check that nothing is left. You are asked to confirm.",
}


class Tooltip:
    """Hover caption for a widget (shows after a short delay, follows screen edges)."""

    def __init__(self, widget, text, delay=450, wrap=380):
        self.widget, self.text, self.delay, self.wrap = widget, text, delay, wrap
        self._after = None
        self._tip = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _e=None):
        self._cancel()
        self._after = self.widget.after(self.delay, self._show)

    def _cancel(self):
        if self._after:
            self.widget.after_cancel(self._after)
            self._after = None

    def _show(self):
        text = self.text() if callable(self.text) else self.text
        if self._tip or not text:
            return
        self._tip = tw = ctk.CTkToplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.attributes("-topmost", True)
        ctk.CTkLabel(tw, text=text, justify="left", wraplength=self.wrap, fg_color="#263238",
                     text_color="#ECEFF1", corner_radius=6, padx=10, pady=8).pack()
        tw.update_idletasks()
        x = self.widget.winfo_pointerx() + 14
        y = self.widget.winfo_pointery() + 18
        sw, sh = tw.winfo_screenwidth(), tw.winfo_screenheight()
        w, h = tw.winfo_reqwidth(), tw.winfo_reqheight()
        x = min(x, sw - w - 8)
        if y + h > sh - 40:
            y = self.widget.winfo_pointery() - h - 12
        tw.geometry(f"+{x}+{y}")

    def _hide(self, _e=None):
        self._cancel()
        if self._tip:
            self._tip.destroy()
            self._tip = None


def tip_segments(seg, texts):
    for value, button in seg._buttons_dict.items():
        if value in texts:
            Tooltip(button, texts[value])


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title(f"AntiGravity Chat Manager {__version__}")
        self.geometry("1180x720")
        self.minsize(960, 560)
        self.mgr = None
        self.convs = []
        self.checks = {}           # cid -> BooleanVar
        self.busy = False
        self.events = queue.Queue()

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)
        self._build_header()
        self._build_toolbar()
        self._build_list()
        self._build_log()
        self.after(100, self._pump)
        self.refresh()

    # -- layout ----------------------------------------------------------------
    def _build_header(self):
        h = ctk.CTkFrame(self, fg_color="transparent")
        h.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 4))
        h.grid_columnconfigure(2, weight=1)
        ctk.CTkLabel(h, text="AntiGravity Chat Manager", font=ctk.CTkFont(size=22, weight="bold")).grid(row=0, column=0, sticky="w")
        keys = [p.key for p in profiles.ALL]
        self.profile_var = ctk.StringVar(value="ide")
        seg = ctk.CTkSegmentedButton(h, values=keys, variable=self.profile_var,
                                     command=lambda _v: self.refresh())
        seg.grid(row=0, column=1, padx=16)
        tip_segments(seg, {k: TIPS["profile"] for k in keys})
        self.mode_label = ctk.CTkLabel(h, text="", corner_radius=6, padx=10)
        self.mode_label.grid(row=0, column=2, sticky="e", padx=8)
        Tooltip(self.mode_label, TIPS["mode"])
        b = ctk.CTkButton(h, text="Refresh", width=90, command=self.refresh)
        b.grid(row=0, column=3)
        Tooltip(b, TIPS["refresh"])

    def _build_toolbar(self):
        t = ctk.CTkFrame(self, fg_color="transparent")
        t.grid(row=1, column=0, sticky="ew", padx=16, pady=4)
        self.filter_var = ctk.StringVar(value="All")
        seg = ctk.CTkSegmentedButton(t, values=["All", "Visible", "Hidden", "Ghost", "Orphan"],
                                     variable=self.filter_var, command=lambda _v: self.render())
        seg.pack(side="left")
        tip_segments(seg, TIPS)
        self.search_var = ctk.StringVar()
        e = ctk.CTkEntry(t, placeholder_text="search title / id / workspace", width=260, textvariable=self.search_var)
        e.pack(side="left", padx=10)
        Tooltip(e, TIPS["search"])
        self.search_var.trace_add("write", lambda *_: self.render())
        self.sel_label = ctk.CTkLabel(t, text="")
        self.sel_label.pack(side="left", padx=6)

        buttons = [  # packed right-to-left
            ("Delete", 80, self.on_delete, "delete", dict(fg_color="#B71C1C", hover_color="#7F0000")),
            ("Revive", 80, self.on_revive, "revive", {}),
            ("Restore…", 90, self.on_restore, "restore", {}),
            ("Backup all", 100, self.on_backup_all, "backup_all", {}),
            ("Backup", 80, self.on_backup, "backup", {}),
            ("Open backups", 110, self.on_open_backups, "open_backups", dict(fg_color="#37474F", hover_color="#263238")),
        ]
        for text, width, cmd, tip, style in buttons:
            b = ctk.CTkButton(t, text=text, width=width, height=30, command=cmd, **style)
            b.pack(side="right", padx=3)
            Tooltip(b, TIPS[tip])

    def _build_list(self):
        self.list = ctk.CTkScrollableFrame(self)
        self.list.grid(row=2, column=0, sticky="nsew", padx=16, pady=4)
        self.list.grid_columnconfigure(2, weight=1)

    def _build_log(self):
        f = ctk.CTkFrame(self)
        f.grid(row=3, column=0, sticky="ew", padx=16, pady=(4, 12))
        f.grid_columnconfigure(0, weight=1)
        self.progress = ctk.CTkProgressBar(f, height=8)
        self.progress.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 2))
        self.progress.set(0)
        self.log = ctk.CTkTextbox(f, height=110, font=ctk.CTkFont(family="Consolas", size=12))
        self.log.grid(row=1, column=0, sticky="ew", padx=8, pady=(2, 8))

    # -- data ------------------------------------------------------------------
    def say(self, text):
        self.log.insert("end", text + "\n")
        self.log.see("end")

    def refresh(self):
        if self.busy:
            return
        key = self.profile_var.get()      # Tk variables are main-thread only
        self._run("Scanning…", lambda report: self._scan_job(key), on_done=self._scanned)

    @staticmethod
    def _scan_job(key):
        prof = profiles.get(key)
        if not prof.exists:
            return None, []
        mgr = Manager(prof)
        convs = mgr.scan()
        if mgr.mode == "offline" and mgr.stale_ids():
            # IDE references left behind by deletes done while the IDE was running
            mgr.clean_stale()
            convs = mgr.scan()
        return mgr, convs

    def _scanned(self, value):
        self.mgr, self.convs = value
        if self.mgr is None:
            self.mode_label.configure(text="profile not found on this machine", fg_color="#424242")
        else:
            text, color = MODE[self.mgr.mode]
            self.mode_label.configure(text=text, fg_color=color)
        self.checks = {c.id: self.checks.get(c.id) or ctk.BooleanVar() for c in self.convs}
        self.render()

    def visible_convs(self):
        f = self.filter_var.get().lower()
        q = self.search_var.get().strip().lower()
        out = []
        for c in self.convs:
            if f != "all" and c.status != f:
                continue
            if q and q not in (c.title + " " + c.id + " " + uri_to_path(c.workspace)).lower():
                continue
            out.append(c)
        return out

    def render(self):
        for w in self.list.winfo_children():
            w.destroy()
        heads = ["", "#", "Title", "Status", "Steps", "Modified", "Size", "Workspace"]
        for col, h in enumerate(heads):
            ctk.CTkLabel(self.list, text=h, font=ctk.CTkFont(weight="bold"), anchor="w").grid(
                row=0, column=col, sticky="w", padx=6, pady=(0, 4))
        for r, c in enumerate(self.visible_convs(), start=1):
            ctk.CTkCheckBox(self.list, text="", width=20, variable=self.checks[c.id],
                            command=self._update_sel).grid(row=r, column=0, padx=(6, 0))
            ctk.CTkLabel(self.list, text=str(self.convs.index(c) + 1), text_color="gray60").grid(row=r, column=1, sticky="w", padx=6)
            title = c.title if len(c.title) <= 70 else c.title[:67] + "…"
            ctk.CTkLabel(self.list, text=f"{title}\n{c.id}", anchor="w", justify="left",
                         font=ctk.CTkFont(size=12)).grid(row=r, column=2, sticky="w", padx=6, pady=2)
            label, color = STATUS.get(c.status, (c.status, "#424242"))
            chip = ctk.CTkLabel(self.list, text=label, fg_color=color, corner_radius=6, width=70)
            chip.grid(row=r, column=3, padx=6)
            Tooltip(chip, TIPS.get(label, ""))
            ctk.CTkLabel(self.list, text=str(c.step_count or "-")).grid(row=r, column=4, sticky="e", padx=6)
            ctk.CTkLabel(self.list, text=c.modified.astimezone().strftime("%Y-%m-%d %H:%M") if c.modified else "-").grid(
                row=r, column=5, sticky="w", padx=6)
            ctk.CTkLabel(self.list, text=human(c.size)).grid(row=r, column=6, sticky="e", padx=6)
            ctk.CTkLabel(self.list, text=os.path.basename(uri_to_path(c.workspace)), text_color="gray60").grid(
                row=r, column=7, sticky="w", padx=6)
        self._update_sel()

    def selected(self):
        return [c for c in self.convs if self.checks.get(c.id) and self.checks[c.id].get()]

    def _update_sel(self):
        s = self.selected()
        total = sum(c.size for c in s)
        self.sel_label.configure(text=f"{len(s)} selected ({human(total)})" if s else "")

    # -- background work -----------------------------------------------------------
    def _run(self, title, job, on_done=None):
        self.busy = True
        self.progress.set(0)
        self.say(title)

        def report(kind, payload=None):
            self.events.put((kind, payload))

        def worker():
            try:
                value = job(report)
                self.events.put(("done", (on_done, value)))
            except Exception as e:     # surfaced in the log, never lost
                self.events.put(("error", e))

        threading.Thread(target=worker, daemon=True).start()

    def _pump(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self.say(payload)
                elif kind == "progress":
                    self.progress.set(payload)
                elif kind == "result":
                    r = payload
                    self.say(("✔ " if r.ok else "✘ ") + f"{r.cid[:8]} {r.message}")
                    for d in r.details:
                        self.say("     " + d)
                elif kind == "error":
                    self.busy = False
                    self.say(f"✘ {payload}")
                    messagebox.showerror("AntiGravity Chat Manager", str(payload))
                elif kind == "done":
                    self.busy = False
                    self.progress.set(1)
                    cb, value = payload
                    if cb:
                        cb(value)
        except queue.Empty:
            pass
        self.after(100, self._pump)

    def _batch(self, title, items, fn, rescan=True):
        if self.busy or not self.mgr:
            return

        key = self.profile_var.get()

        def job(report):
            for i, item in enumerate(items):
                try:
                    report("result", fn(item))
                except (OpError, ArchiveError, OSError) as e:
                    report("result", Result(False, getattr(item, "id", os.path.basename(str(item))), str(e)))
                report("progress", (i + 1) / max(1, len(items)))
            return self._scan_job(key) if rescan else None

        self._run(title, job, on_done=self._scanned if rescan else None)

    # -- actions ---------------------------------------------------------------
    def _need_selection(self):
        s = self.selected()
        if not s:
            messagebox.showinfo("AntiGravity Chat Manager", "Select one or more conversations first.")
        return s

    def on_backup(self):
        s = self._need_selection()
        if s:
            self._batch(f"Backing up {len(s)} conversation(s)…", s, lambda c: self.mgr.backup(c), rescan=False)

    def on_backup_all(self):
        s = [c for c in self.convs if c.status != inventory.GHOST]
        self._batch(f"Backing up all {len(s)} conversations (incremental)…", s, lambda c: self.mgr.backup(c), rescan=False)

    def on_restore(self):
        paths = filedialog.askopenfilenames(title="Choose backups to restore",
                                            initialdir=self.mgr.backup_root if self.mgr else None,
                                            filetypes=[("Chat backups", "*.agcm *.zip"), ("All files", "*.*")])
        if paths:
            self._batch(f"Restoring {len(paths)} archive(s)…", list(paths), lambda p: self.mgr.restore(p))

    def on_revive(self):
        s = self._need_selection()
        if s:
            self._batch(f"Reviving {len(s)} conversation(s)…", s, lambda c: self.mgr.revive(c))

    def on_delete(self):
        s = self._need_selection()
        if not s:
            return
        names = "\n".join(f"• {c.title[:60]}" for c in s[:12]) + ("\n…" if len(s) > 12 else "")
        if messagebox.askyesno("Delete conversations",
                               f"Permanently delete {len(s)} conversation(s) from disk and from the IDE?\n\n{names}\n\n"
                               "No backup is made. This cannot be undone."):
            self._batch(f"Deleting {len(s)} conversation(s)…", s, lambda c: self.mgr.delete(c))

    def on_open_backups(self):
        root = self.mgr.backup_root if self.mgr else os.path.join(profiles.home(), "AGCM_Backups")
        os.makedirs(root, exist_ok=True)
        os.startfile(root)


if __name__ == "__main__":
    App().mainloop()

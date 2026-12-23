#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""phonefs Windows 客户端 — tkinter GUI，套在 phonefs.py 上。

用法: py -3.11 phonefs_gui.py   (或双击 phonefs_gui.bat)
"""
import os
import sys
import sqlite3
import subprocess
import threading
import traceback
import importlib
from types import SimpleNamespace
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import phonefs as pf

DEF_HTTP = "http://127.0.0.1:8787"


class _Out:
    """把 print 的输出接到 GUI 日志。"""

    def __init__(self, app):
        self.app = app

    def write(self, s):
        if s and s.strip():
            self.app.root.after(0, self.app.log, s)

    def flush(self):
        pass


class App:
    def __init__(self, root):
        self.root = root
        root.title("phonefs — Windows 客户端")
        root.geometry("960x640")

        self.var_mode = tk.StringVar(value="http")
        self.var_http = tk.StringVar(value=DEF_HTTP)

        frm = ttk.Frame(root, padding=8)
        frm.pack(fill="both", expand=True)

        top = ttk.Frame(frm)
        top.pack(fill="x")
        ttk.Label(top, text="传输:").pack(side="left")
        ttk.Radiobutton(top, text="adb (USB push)", variable=self.var_mode, value="adb").pack(side="left")
        ttk.Radiobutton(top, text="http", variable=self.var_mode, value="http").pack(side="left")
        ttk.Entry(top, textvariable=self.var_http, width=64).pack(side="left", padx=4, fill="x", expand=True)
        ttk.Button(top, text="应用", command=self.apply_transport).pack(side="left")

        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=4)
        for label, cmd in [
            ("握手 connect", self.do_connect),
            ("status", self.do_status),
            ("put…", self.do_put),
            ("get…", self.do_get),
            ("rm", self.do_rm),
            ("gc", self.do_gc),
            ("scrub", self.do_scrub),
            ("刷新", self.refresh),
        ]:
            ttk.Button(btns, text=label, command=cmd).pack(side="left", padx=2)

        cols = ("name", "size", "state")
        self.tree = ttk.Treeview(frm, columns=cols, show="headings", height=14)
        self.tree.heading("name", text="文件")
        self.tree.heading("size", text="大小 (B)")
        self.tree.heading("state", text="状态")
        self.tree.column("name", width=600)
        self.tree.column("size", width=120, anchor="e")
        self.tree.column("state", width=90)
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self.do_get())

        self.log_text = tk.Text(frm, height=12)
        self.log_text.pack(fill="both", expand=False, pady=(4, 0))

        self.apply_transport(silent=True)
        self.refresh()

    # ------------------------------------------------------------ helpers
    def log(self, s):
        self.log_text.insert("end", s if s.endswith("\n") else s + "\n")
        self.log_text.see("end")

    def apply_transport(self, silent=False):
        mode = self.var_mode.get()
        hp = self.var_http.get().strip()
        os.environ["PHONEFS_TRANSPORT"] = mode
        if mode == "http":
            os.environ["PHONEFS_HTTP"] = hp
            if "127.0.0.1:8787" in hp:          # USB HTTP 需要先 adb forward
                try:
                    subprocess.run([pf.ADB, "forward", "tcp:8787", "tcp:8788"],
                                   capture_output=True, timeout=10)
                except Exception:
                    pass
        else:
            os.environ.pop("PHONEFS_HTTP", None)
        importlib.reload(pf)
        if not silent:
            self.log("transport = %s %s" % (mode, hp if mode == "http" else ""))
        self.refresh()

    def bg(self, fn):
        def run():
            old = sys.stdout
            sys.stdout = _Out(self)
            try:
                fn()
            except SystemExit as e:
                self.root.after(0, self.log, "[exit] %s\n" % e)
            except Exception:
                self.root.after(0, self.log, traceback.format_exc())
            finally:
                sys.stdout = old
                self.root.after(0, self.refresh)

        threading.Thread(target=run, daemon=True).start()

    def refresh(self):
        try:
            con = sqlite3.connect(pf.DB)
            rows = con.execute("SELECT name,size,state FROM files ORDER BY created DESC").fetchall()
            con.close()
        except Exception:
            rows = []
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for name, size, state in rows:
            self.tree.insert("", "end", values=(name, size, state))

    def selected_name(self):
        sel = self.tree.selection()
        if not sel:
            return None
        return self.tree.item(sel[0], "values")[0]

    # ------------------------------------------------------------ actions
    def do_connect(self):
        self.apply_transport(silent=True)
        self.bg(lambda: pf.cmd_connect(pf.db(), SimpleNamespace(mb=8)))

    def do_status(self):
        self.apply_transport(silent=True)
        self.bg(lambda: pf.cmd_status(pf.db(), None))

    def do_put(self):
        p = filedialog.askopenfilename(title="选个要 put 的文件")
        if not p:
            return
        self.apply_transport(silent=True)
        name = os.path.basename(p)
        self.bg(lambda: pf.cmd_put(pf.db(), SimpleNamespace(file=p, name=name, force=True)))

    def do_get(self):
        name = self.selected_name()
        if not name:
            messagebox.showinfo("phonefs", "先在列表里选一个文件")
            return
        out = filedialog.asksaveasfilename(initialfile=os.path.basename(name))
        if not out:
            return
        self.apply_transport(silent=True)
        self.bg(lambda: pf.cmd_get(pf.db(), SimpleNamespace(name=name, out=out, no_ec=False)))

    def do_rm(self):
        name = self.selected_name()
        if not name:
            return
        if not messagebox.askyesno("phonefs", "送进 recycle 吗: %s ?" % name):
            return
        self.apply_transport(silent=True)
        self.bg(lambda: pf.cmd_rm(pf.db(), SimpleNamespace(name=name)))

    def do_gc(self):
        self.apply_transport(silent=True)
        self.bg(lambda: pf.cmd_gc(pf.db(), SimpleNamespace(grace=0)))

    def do_scrub(self):
        self.apply_transport(silent=True)
        self.bg(lambda: pf.cmd_scrub(pf.db(), SimpleNamespace(sample=3)))


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()

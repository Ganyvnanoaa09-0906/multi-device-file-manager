#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""phonefs Python API — 给训练脚本 / 程序调用（不用看 CLI 输出）。

    from phonefs_api import PhoneFS
    fs = PhoneFS("http://127.0.0.1:8787")        # http transport（或 PhoneFS(transport="adb")）
    fs.connect()                                  # 握手 + 测速 + 分级
    fs.put("D:/data/train.parquet")               # 存（默认 name=basename, 同名覆盖）
    fs.get("train.parquet", "D:/tmp/train.parquet")
    fs.ls(); fs.where("train.parquet"); fs.rm("train.parquet"); fs.gc()

所有方法都返回 Python 值（dict / list / str）；要原始 CLI 文本可以传 quiet=False。
"""
import os
import sys
import io
import contextlib
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import phonefs as pf


class PhoneFS:
    def __init__(self, http=None, transport=None, quiet=True):
        if transport is None:
            transport = "http" if http else "adb"
        self.transport = transport
        self.http = http
        self.quiet = quiet
        self._apply()

    def _apply(self):
        pf.TRANSPORT = self.transport
        if self.http:
            bases = [b.strip().rstrip("/") for b in self.http.split(",") if b.strip()]
            pf.HTTP_BASES = bases
            pf.HTTP_BASE = bases[0]

    def _run(self, fn, **kw):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fn(pf.db(), SimpleNamespace(**kw))
        text = buf.getvalue()
        if not self.quiet:
            print(text.rstrip())
        return text

    # ------------------------------------------------------------ ops
    def connect(self, mb=8):
        return self._run(pf.cmd_connect, mb=mb)

    def status(self):
        return self._run(pf.cmd_status)

    def ls(self, state="live"):
        con = pf.db()
        if state == "all":
            rows = con.execute("SELECT name,size,state FROM files ORDER BY created").fetchall()
        else:
            rows = con.execute("SELECT name,size,state FROM files WHERE state=? ORDER BY created",
                               (state,)).fetchall()
        return [{"name": n, "size": s, "state": st} for n, s, st in rows]

    def exists(self, name):
        return pf.db().execute("SELECT 1 FROM files WHERE name=? AND state='live'",
                               (name,)).fetchone() is not None

    def put(self, path, name=None, force=True):
        name = name or os.path.basename(path)
        self._run(pf.cmd_put, file=path, name=name, force=force)
        return {"name": name, "size": os.path.getsize(path)}

    def get(self, name, out=None):
        out = out or os.path.basename(name)
        self._run(pf.cmd_get, name=name, out=out, no_ec=False)
        return out

    def where(self, name, limit=50):
        return self._run(pf.cmd_where, name=name, limit=limit)

    def rm(self, name):
        return self._run(pf.cmd_rm, name=name)

    def gc(self, grace=0):
        return self._run(pf.cmd_gc, grace=grace)

    def scrub(self, sample=0):
        return self._run(pf.cmd_scrub, sample=sample)

    def probe(self, mb=16):
        return self._run(pf.cmd_probe, mb=mb)

    def repair(self):
        return self._run(pf.cmd_repair)


def demo():
    fs = PhoneFS("http://127.0.0.1:8787")
    print("ls:", fs.ls())
    fs.put(r"D:\work\_img_try\img06.jpg", name="api_demo.jpg")
    print("where:", fs.where("api_demo.jpg"))
    out = fs.get("api_demo.jpg", r"D:\work\phonefs\_api_demo_got.jpg")
    import hashlib
    a = hashlib.sha256(open(r"D:\work\_img_try\img06.jpg", "rb").read()).hexdigest()
    b = hashlib.sha256(open(out, "rb").read()).hexdigest()
    print("sha ok:", a == b)
    fs.rm("api_demo.jpg")
    fs.gc()
    os.remove(out)


if __name__ == "__main__":
    demo()

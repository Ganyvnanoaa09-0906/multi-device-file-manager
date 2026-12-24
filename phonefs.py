#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""phonefs.py — 3FS-lite: 把 Android 手机当「chunk 存储节点」的迷你分布式文件系统。

抄 3FS (DeepSeek 3FS vnext system paper, 2026-12) 的几样：
  * 512 KiB 固定 chunk（3FS 默认）; chunk id = sha256 -> 内容寻址（天然去重 + 读校验）
  * 元数据在 SQLite（≈ FoundationDB）: file -> [chunk...]; chunk -> 节点 replicas
  * 链式放置: chunk 的副本放「同一条链」= 本机当前在线的手机（CRAQ 的 read-any：读任意副本）
  * recycle + 后台 GC：rm 只打标记，gc 才真删（过了 grace 才删）
  * scrub：按 sha256 验 chunk，坏了再从别的 replica 读
  * repair：缺副本的 chunk 从有货的节点补一份
  * 不做（TODO）：FUSE 旁路共享内存、BIBD 链表、EC 纠删码、LRU

用法:
  py -3.11 phonefs.py status
  py -3.11 phonefs.py put <file> [--name NAME]
  py -3.11 phonefs.py ls
  py -3.11 phonefs.py get <name> <out>
  py -3.11 phonefs.py rm <name>
  py -3.11 phonefs.py gc [--grace SECONDS]
  py -3.11 phonefs.py scrub [--sample N]
  py -3.11 phonefs.py repair
"""
import argparse
import hashlib
import os
import random
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import json

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "meta.db")
STAGE = os.path.join(BASE, "stage")
PARITY_DIR = os.path.join(BASE, "parity")
ADB = r"D:\work\platform-tools\adb.exe"
CHUNK = 512 * 1024
REMOTE_ROOT = "/sdcard/phonefs"
REMOTE_CHUNKS = REMOTE_ROOT + "/chunks"

# HTTP 传输（APK client，adb forward tcp:8787 tcp:8788 / 或 WiFi 直连）
#   PHONEFS_TRANSPORT=http 才用；默认 adb
TRANSPORT = os.environ.get("PHONEFS_TRANSPORT", "adb")
HTTP_BASES = [b.strip().rstrip("/") for b in os.environ.get("PHONEFS_HTTP", "http://127.0.0.1:8787").split(",") if b.strip()]
HTTP_BASE = HTTP_BASES[0]

# ============================================================================
# 3FS §3.5 BIBD chain table —— 思路存根，整段注释掉，未启用
# ----------------------------------------------------------------------------
# 3FS: chain table = 预计算的 chains 列表（每条 chain 是 k 个 storage node）。
#   - 每个节点出现在相同条数的 chain 里
#   - 每对节点一起出现在相同条数的 chain 里  (BIBD: 点=node, 块=chain)
#   → 某节点挂了，它链上的流量能均匀摊给其他节点。
# 文件 inode 里存一个 shuffle seed → 客户端本地从表里确定性挑 chain，
#   不必在 inode 存 chain list、也不用问 metadata。
# 我们只有 1–2 台手机：用不上 → 只留代码（注释状态）。
#
# def bibd_chain_table(nodes, k=3):
#     """循环差集构造 BIBD chain table（要求 lam=k(k-1)/(v-1) 是整数）."""
#     import itertools
#     v = len(nodes)
#     lam, rem = divmod(k * (k - 1), v - 1)
#     assert rem == 0, "no cyclic difference set for v=%d k=%d" % (v, k)
#     for comb in itertools.combinations(range(v), k):
#         diffs = [(b - a) % v for a in comb for b in comb if a != b]
#         if all(diffs.count(d) == lam for d in range(1, v)):
#             return [tuple(nodes[(i + x) % v] for x in comb) for i in range(v)]
#     raise ValueError("no difference set")
#
# def chains_for_inode(table, seed, n):
#     """inode 存 seed → 本地确定性选 n 条 chain（3FS 的做法）."""
#     import random
#     return random.Random(seed).sample(table, min(n, len(table)))
#
# # 7 nodes, 3-way（paper Table 4）: bibd_chain_table(nodes, 3) → 7 条 chain
# # 将来多节点时的接入点：
# #   CHAIN_TABLE = bibd_chain_table(devices_or_bases, k=2)
# #   chains = chains_for_inode(CHAIN_TABLE, seed, nchunks)   # 替代权重循环
# ============================================================================


def _http_base(base, method, path, data=None, timeout=300):
    req = urllib.request.Request(base + path, data=data, method=method)
    try:
        return urllib.request.urlopen(req, timeout=timeout).read()
    except Exception:
        return None


def _http(method, path, data=None, timeout=300):
    for b in HTTP_BASES:
        r = _http_base(b, method, path, data, timeout)
        if r is not None:
            return r
    return None


def _http_read_race(cid, timeout=60):
    """3FS 式 read-any/hedged: 所有 HTTP base 同时 GET 整块, 先回且 sha 对的那份就收。"""
    bases = HTTP_BASES[:]
    if len(bases) <= 1:
        r = _http_base(bases[0], "GET", "/chunk/" + cid, timeout=timeout) if bases else None
        return r if r is not None and hx(r) == cid else None
    import queue
    q = queue.Queue()

    def fetch(b):
        try:
            q.put(_http_base(b, "GET", "/chunk/" + cid, timeout=timeout))
        except Exception:
            q.put(None)

    for b in bases:
        threading.Thread(target=fetch, args=(b,), daemon=True).start()
    deadline = time.time() + timeout
    for _ in range(len(bases)):
        try:
            r = q.get(timeout=max(0.05, deadline - time.time()))
        except queue.Empty:
            break
        if r is not None and hx(r) == cid:
            return r
    return None


def _http_batch(base, items):
    """PUT /batch: 头 X-Ids/X-Sizes + body 拼接 —— 一个请求塞多个 chunk（512K/请求开销太大）。"""
    ids = ",".join(cid for cid, _ in items)
    sizes = ",".join(str(len(d)) for _, d in items)
    body = b"".join(d for _, d in items)
    req = urllib.request.Request(base + "/batch", data=body, method="PUT",
                                 headers={"X-Ids": ids, "X-Sizes": sizes})
    try:
        return urllib.request.urlopen(req, timeout=300).read() == b"ok"
    except Exception:
        return False


# ---------------------------------------------------------------- infra
def db():
    con = sqlite3.connect(DB)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript("""
    CREATE TABLE IF NOT EXISTS files(
        id INTEGER PRIMARY KEY, name TEXT UNIQUE, size INTEGER, mtime REAL,
        created REAL, state TEXT DEFAULT 'live', recycled_at REAL);
    CREATE TABLE IF NOT EXISTS file_chunks(
        file_id INTEGER, seq INTEGER, chunk TEXT, PRIMARY KEY(file_id, seq));
    CREATE TABLE IF NOT EXISTS chunks(id TEXT PRIMARY KEY, size INTEGER, first_seen REAL);
    CREATE TABLE IF NOT EXISTS replicas(
        chunk TEXT, node TEXT, path TEXT, ok INTEGER DEFAULT 1, PRIMARY KEY(chunk, node));
    CREATE TABLE IF NOT EXISTS nodes(serial TEXT PRIMARY KEY, model TEXT);
    CREATE TABLE IF NOT EXISTS links(name TEXT PRIMARY KEY, wr_mbs REAL, rd_mbs REAL, tier TEXT, probed_at REAL);
    """)
    cols = [r[1] for r in con.execute("PRAGMA table_info(files)")]
    if "codec" not in cols:
        con.execute("ALTER TABLE files ADD COLUMN codec TEXT DEFAULT ''")
    con.commit()
    return con


def _adb(*args, timeout=120):
    return subprocess.run([ADB, *args], capture_output=True, timeout=timeout)


def devices():
    out = _adb("devices").stdout.decode(errors="replace")
    devs = []
    for line in out.splitlines()[1:]:
        p = line.split()
        if len(p) >= 2 and p[1] == "device":
            devs.append(p[0])
    return devs


def node_model(con, serial):
    row = con.execute("SELECT model FROM nodes WHERE serial=?", (serial,)).fetchone()
    if row and row[0]:
        return row[0]
    r = _adb("-s", serial, "shell", "getprop ro.product.model")
    m = r.stdout.decode(errors="replace").strip() or serial
    con.execute("INSERT OR REPLACE INTO nodes(serial, model) VALUES(?,?)", (serial, m))
    con.commit()
    return m


def node_label(con, serial):
    return "%s(%s)" % (node_model(con, serial), serial[-4:])


def free_bytes(serial):
    r = _adb("-s", serial, "shell", "df -k /data/media | tail -1")
    try:
        toks = r.stdout.decode(errors="replace").split()
        # Filesystem Size Used Avail Use% Mounted -> take the numeric "Avail"
        nums = [int(t) for t in toks if t.isdigit()]
        if len(nums) >= 3:
            return nums[2] * 1024     # Size Used Avail
    except Exception:
        pass
    return None


def hx(b):
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------- commands
def cmd_status(con, a):
    devs = devices()
    print("== nodes (在线) ==")
    for s in devs:
        f = free_bytes(s)
        print("  %-24s %s  free %.1f GB" % (s, node_model(con, s), (f or 0) / 1e9))
    if not devs:
        print("  (没有在线手机)")
    rows = con.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM files WHERE state='live'").fetchone()
    ch = con.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM chunks").fetchone()
    rc = con.execute("SELECT COUNT(*) FROM replicas WHERE ok=1").fetchone()[0]
    rec = con.execute("SELECT COUNT(*) FROM files WHERE state='recycled'").fetchone()[0]
    print("== files: %d live (%.2f GB logical), %d recycled" % (rows[0], rows[1] / 1e9, rec))
    print("== chunks: %d unique (%.2f GB stored on disk, %.2fx dedupe)" %
          (ch[0], ch[1] / 1e9, (rows[1] / ch[1]) if ch[1] else 0))
    print("== replicas: %d (%.2fx copies)" % (rc, rc / ch[0] if ch[0] else 0))
    if TRANSPORT == "http":
        st = _http("GET", "/stat")
        print("== HTTP %s -> %s" % (HTTP_BASE, (st or b"<no response>").decode(errors="replace")[:200]))
    for nm, w, r, t in con.execute("SELECT name, wr_mbs, rd_mbs, tier FROM links ORDER BY tier, name"):
        print("== link [tier %s] %-32s write %6.1f MB/s  read %6.1f MB/s" % (t, nm, w, r))
    if con.execute("SELECT COUNT(*) FROM links").fetchone()[0] == 0:
        print("== (还没测速: 跑 phonefs probe)")


def cmd_put(con, a):
    path = a.file
    name = a.name or os.path.basename(path)
    force = a.force
    devs = devices()
    if TRANSPORT != "http" and not devs:
        raise SystemExit("没有在线手机，put 需要至少一台 adb device")
    # ↑ HTTP 模式走 PHONEFS_HTTP 的 base, 不需要 adb (adb 断了照样能 put)
    # 分级：tier C 的链路不参与写入；没测过速就先测（首次启用）
    bases = HTTP_BASES
    if TRANSPORT == "http":
        if con.execute("SELECT COUNT(*) FROM links").fetchone()[0] == 0:
            print("[first use] 先测速分级 ...")
            class _A: mb = 16
            cmd_probe(con, _A)
        _tier = dict(con.execute("SELECT name, tier FROM links").fetchall())
        bases = [b for b in HTTP_BASES if _tier.get(b, "") != "C"] or HTTP_BASES
    old = con.execute("SELECT id FROM files WHERE name=? AND state='live'", (name,)).fetchone()
    if old:
        if not force:
            raise SystemExit("name 已存在: %s (用 --force 覆盖: 旧的进 recycle)" % name)
        con.execute("UPDATE files SET state='recycled', recycled_at=? WHERE id=?", (time.time(), old[0]))
        con.execute("UPDATE files SET name=? WHERE id=?", (name + " (recycled %d)" % old[0], old[0]))
        con.commit()

    t0 = time.time()
    size = os.path.getsize(path)
    mt = os.path.getmtime(path)
    codec = ""
    zlvl = getattr(a, "zstd", None)
    if zlvl:
        import zstandard
        ztmp = path + ".phonefs.zst"
        with open(path, "rb") as fi, open(ztmp, "wb") as fo:
            zstandard.ZstdCompressor(level=int(zlvl)).copy_stream(fi, fo)
        csz = os.path.getsize(ztmp)
        if csz < size * 0.95:
            print("[zstd] %s: %d -> %d B (%.2fx, level %s)" % (os.path.basename(path), size, csz, size / csz, zlvl))
            codec = "zstd"
            path = ztmp
        else:
            print("[zstd] %s: %.2fx not worth, store raw" % (os.path.basename(path), size / max(1, csz)))
            os.remove(ztmp)
    f = open(path, "rb")
    idents = []
    while True:
        c = f.read(CHUNK)
        if not c:
            break
        idents.append(hx(c))
    if not idents:               # 空文件：一个空 chunk
        idents = [hx(b"")]
    f.close()
    print("put %s -> %d chunks (%d B, %.1f KB/chunk)" % (name, len(idents), size, CHUNK / 1024))

    uploaded = skipped = 0
    os.makedirs(STAGE, exist_ok=True)
    f = open(path, "rb")
    todo = []
    for seq, cid in enumerate(idents):
        c = f.read(CHUNK)
        if TRANSPORT == "http":
            # HTTP 模式: replicas.node 存 base URL (不是 adb serial) → 去重看 chunks 表
            if con.execute("SELECT 1 FROM chunks WHERE id=? LIMIT 1", (cid,)).fetchone():
                skipped += 1
            else:
                todo.append((cid, c, seq))
            continue
        have = {r[0] for r in con.execute(
            "SELECT node FROM replicas WHERE chunk=? AND ok=1", (cid,))}
        missing = [d for d in devs if d not in have]
        if missing:
            todo.append((cid, c, seq))
        else:
            skipped += 1
    f.close()

    if TRANSPORT == "http" and todo:
        BS = max(1, int(os.environ.get("PHONEFS_BATCH", "4")))
        groups = [todo[i:i + BS] for i in range(0, len(todo), BS)]
        from collections import deque
        import threading
        n = len(bases)
        wmap = dict(con.execute("SELECT name, wr_mbs FROM links").fetchall())
        ws = [max(1.0, float(wmap.get(b) or 1.0)) for b in bases]
        fastest = max(range(n), key=lambda i: ws[i])
        REPL = (os.environ.get("PHONEFS_REPL", "1") != "0") and n > 1
        if REPL:
            # 2 副本: 每台手机都传全部 groups → 任意一台掉线仍可读 (防"掉一台丢一半")
            assign = ["all"] * len(groups)
            qs = [deque(range(len(groups))) for _ in range(n)]
        else:
            if n > 1:
                mn = min(ws)
                cycle = []
                for i in range(n):
                    cycle += [i] * max(1, round(ws[i] / mn))      # 按实测写速度加权
                tail = min(len(groups), n)                        # 去尾
                assign = [fastest if gi >= len(groups) - tail else cycle[gi % len(cycle)]
                          for gi in range(len(groups))]
            else:
                assign = [0] * len(groups)
            qs = [deque() for _ in range(n)]
            for gi in range(len(groups)):
                qs[assign[gi]].append(gi)
        lock = threading.Lock()
        results = [None] * len(groups)
        gbase = [None] * len(groups)          # 哪个 base 真正接了这组（where 用）
        okmap = [[False] * len(groups) for _ in range(n)] if REPL else None
        stats = [0] * n
        steals = [0] * n
        t_bw = [0.0] * n
        t_tm = [0.0] * n

        def worker(bi):
            while True:
                with lock:
                    gi = None
                    if qs[bi]:
                        gi = qs[bi].popleft()
                    elif not REPL:
                        for bj in range(n):            # work-stealing: 谁空了谁偷（实测放开偷更快）
                            if bj != bi and qs[bj]:
                                gi = qs[bj].pop(); steals[bi] += 1
                                break
                    if gi is None:
                        return
                g = groups[gi]
                items = [(cid, c) for cid, c, seq in g]
                tt0 = time.time()
                ok = _http_batch(bases[bi], items)
                tt = time.time() - tt0
                if ok:
                    results[gi] = g
                    gbase[gi] = bases[bi]
                    with lock:
                        if REPL:
                            okmap[bi][gi] = True
                        stats[bi] += 1
                        t_bw[bi] += sum(len(c) for _, c in items)
                        t_tm[bi] += tt
                    for cid, c, seq in g:          # EC parity here (overlaps with next upload)
                        if not os.path.exists(_parity_path(cid)):
                            _write_parity(cid, c)

        W = max(1, int(os.environ.get("PHONEFS_WORKERS", "4")))   # 每条链路并发连接数（吃满 USB 带宽）
        ths = [threading.Thread(target=worker, args=(bi,)) for bi in range(n) for _ in range(W)]
        for th in ths: th.start()
        for th in ths: th.join()
        if REPL:
            for bi in range(n):
                miss_gi = [gi for gi in range(len(groups)) if not okmap[bi][gi]]
                if miss_gi:
                    raise SystemExit("put 未完成: %s 掉线/失败, %d/%d 组没传上 — 文件未登记; 设备恢复后重跑同一 put 即可补齐 (内容寻址幂等)" %
                                     (bases[bi], len(miss_gi), len(groups)))
        for gi, g in enumerate(results):
            if g is None:
                raise SystemExit("HTTP batch PUT failed")
            for cid, c, seq in g:
                for nb in (bases if REPL else [gbase[gi] or (devs[0] if devs else "http")]):
                    con.execute("INSERT OR REPLACE INTO replicas(chunk,node,path,ok) VALUES(?,?,?,1)",
                                (cid, nb, "http:" + cid))
                con.execute("INSERT OR IGNORE INTO chunks(id,size,first_seen) VALUES(?,?,?)",
                            (cid, len(c), time.time()))
                uploaded += 1

        # 自适应权重：按这轮实测吞吐回写 links.wr_mbs（EMA 0.5），下一轮按新权重分
        upd = []
        for bi in range(n):
            if (not REPL) and t_tm[bi] > 0.05:
                mbps = t_bw[bi] / t_tm[bi] / 1e6
                old = float(wmap.get(bases[bi]) or 0)
                neww = mbps if old <= 0 else (0.5 * old + 0.5 * mbps)
                con.execute("UPDATE links SET wr_mbs=? WHERE name=?", (neww, bases[bi]))
                upd.append("%s %.1f->%.1f" % (bases[bi].split("//")[-1], old, neww))
        con.commit()
        if upd:
            print("  [adaptive wr_mbs] " + " | ".join(upd))
        if REPL:
            print("  [replicated x%d: %d chunks/req, %d groups, done=%s]" % (n, BS, len(groups), stats))
        else:
            print("  [weighted+steal: %d chunks/req, %d groups, assign=%s, done=%s, stolen=%s, tail->%s]" %
                  (BS, len(groups), assign, stats, steals, bases[fastest]))
    else:
        for cid, c, seq in todo:
            tmp = os.path.join(STAGE, cid)
            with open(tmp, "wb") as w:
                w.write(c)
            for d in devs:
                _adb("-s", d, "shell", "mkdir -p " + REMOTE_CHUNKS)
                _adb("-s", d, "push", tmp, REMOTE_CHUNKS + "/" + cid)
                con.execute("INSERT OR REPLACE INTO replicas(chunk,node,path,ok) VALUES(?,?,?,1)",
                            (cid, d, REMOTE_CHUNKS + "/" + cid))
            os.remove(tmp)
            con.execute("INSERT OR IGNORE INTO chunks(id,size,first_seen) VALUES(?,?,?)",
                        (cid, len(c), time.time()))
            uploaded += 1

    cur = con.execute("INSERT INTO files(name,size,mtime,created,state) VALUES(?,?,?,?,'live')",
                      (name, size, mt, time.time()))
    fid = cur.lastrowid
    if codec:
        con.execute("UPDATE files SET codec=? WHERE id=?", (codec, fid))
    for seq, cid in enumerate(idents):
        con.execute("INSERT INTO file_chunks(file_id,seq,chunk) VALUES(?,?,?)", (fid, seq, cid))
    con.commit()
    print("done: %s  %d chunks (%d new uploaded, %d dedupe) in %.1fs" %
          (name, len(idents), uploaded, skipped, time.time() - t0))


def cmd_ls(con, a):
    for name, size, state, created in con.execute(
            "SELECT name,size,state,created FROM files ORDER BY created"):
        print("%-8s %10d  %s" % (state, size, name))


def _read_chunk(con, cid, devs=None):
    """CRAQ read-any: 按 replica 顺序试读，sha 对才收。返回 bytes 或 None。"""
    if TRANSPORT == "http":
        return _http_read_race(cid)
    devs = devs or devices()
    rows = con.execute("SELECT node, path FROM replicas WHERE chunk=? AND ok=1", (cid,)).fetchall()
    rows.sort(key=lambda r: (r[0] not in devs,))   # 在线的先
    for node, path in rows:
        if node not in devs:
            continue
        r = _adb("-s", node, "exec-out", "cat", path)
        if r.returncode == 0 and hx(r.stdout) == cid:
            return r.stdout
    return None


def _xor(a, b):
    return (int.from_bytes(a, "big") ^ int.from_bytes(b, "big")).to_bytes(len(a), "big")


def _parity_path(cid):
    return os.path.join(PARITY_DIR, cid + ".bin")


def _write_parity(cid, c):
    """整 512K chunk 的 2+1 校验片 P = D0 xor D1（存本机 parity/）。"""
    if len(c) != CHUNK:
        return False
    os.makedirs(PARITY_DIR, exist_ok=True)
    half = len(c) // 2
    open(_parity_path(cid), "wb").write(_xor(c[:half], c[half:]))
    return True


def _read_chunk_ec(cid, timeout=None):
    """hedged read: D0 走 link0, D1 走 link1 并行；谁慢/丢就 XOR 本地算（约 0.3ms）。
    返回 512K bytes 或 None（回退普通整块读）。"""
    if timeout is None:
        timeout = float(os.environ.get("PHONEFS_EC_TIMEOUT", "1.0"))
    pp = _parity_path(cid)
    if len(HTTP_BASES) < 2 or not os.path.exists(pp):
        return None
    parity = open(pp, "rb").read()
    import queue
    q = queue.Queue()

    def fetch(i):
        r = _http_base(HTTP_BASES[i % len(HTTP_BASES)], "GET",
                       "/chunk/" + cid + "?half=%d" % i, timeout=timeout)
        q.put((i, r))

    for i in (0, 1):
        threading.Thread(target=fetch, args=(i,), daemon=True).start()
    deadline = time.time() + timeout + 0.5
    while time.time() < deadline:
        try:
            i, r = q.get(timeout=max(0.05, deadline - time.time()))
        except queue.Empty:
            break
        if r is None or len(r) != CHUNK // 2:
            continue                                  # 这一路慢/挂了，等另一片
        # 谁先到就用谁 + 本地 parity 立即算出另一半（0.3ms），不 !等另一路
        c = (r + _xor(r, parity)) if i == 0 else (_xor(r, parity) + r)
        if hx(c) == cid:
            return c
    return None


def cmd_get(con, a):
    row = con.execute("SELECT id,size,codec FROM files WHERE name=? AND state='live'", (a.name,)).fetchone()
    if not row:
        raise SystemExit("no such live file: " + a.name)
    fid, size, codec = row
    ids = [r[0] for r in con.execute(
        "SELECT chunk FROM file_chunks WHERE file_id=? ORDER BY seq", (fid,))]
    devs = devices()
    out = a.out or os.path.basename(a.name)
    tmp = out + ".phonefs.part"
    use_ec = TRANSPORT == "http" and not getattr(a, "no_ec", False)
    t0 = time.time()

    def one(cid):
        b = _read_chunk_ec(cid) if use_ec else None
        if b is None:
            b = _read_chunk(con, cid, devs)
        return b

    with open(tmp, "wb") as w:
        if TRANSPORT == "http":
            from concurrent.futures import ThreadPoolExecutor
            W = max(1, int(os.environ.get("PHONEFS_GET_WORKERS", "8")))
            with ThreadPoolExecutor(max_workers=W) as ex:
                pend = {}
                nxt = 0
                for i in range(len(ids)):
                    while nxt < len(ids) and len(pend) < W * 2:
                        pend[nxt] = ex.submit(one, ids[nxt]); nxt += 1
                    b = pend.pop(i).result()
                    if b is None:
                        raise SystemExit("chunk missing/corrupt: %s (seq %d)" % (ids[i][:16], i))
                    w.write(b)
        else:
            for i, cid in enumerate(ids):
                b = one(cid)
                if b is None:
                    raise SystemExit("chunk missing/corrupt: %s (seq %d)" % (cid[:16], i))
                w.write(b)
    if codec == "zstd":
        import zstandard
        uz = out + ".phonefs.unz"
        with open(tmp, "rb") as fi, open(uz, "wb") as fo:
            zstandard.ZstdDecompressor().copy_stream(fi, fo)
        os.remove(tmp)
        os.replace(uz, out)
    else:
        os.replace(tmp, out)
    print("get %s -> %s (%d B, %d chunks) in %.2fs (workers=%s)" %
          (a.name, out, size, len(ids), time.time() - t0,
           (os.environ.get("PHONEFS_GET_WORKERS", "8") if TRANSPORT == "http" else "seq")))


def cmd_rm(con, a):
    row = con.execute("SELECT id FROM files WHERE name=? AND state='live'", (a.name,)).fetchone()
    if not row:
        raise SystemExit("no such live file: " + a.name)
    con.execute("UPDATE files SET state='recycled', recycled_at=? WHERE id=?", (time.time(), row[0]))
    con.commit()
    print("recycled:", a.name, "(还没真删; phonefs gc 才清)")


def cmd_gc(con, a):
    cutoff = time.time() - a.grace
    dead = con.execute("SELECT id, name FROM files WHERE state='recycled' AND recycled_at<=?",
                       (cutoff,)).fetchall()
    freed_bytes = 0
    for fid, name in dead:
        con.execute("DELETE FROM file_chunks WHERE file_id=?", (fid,))
        con.execute("DELETE FROM files WHERE id=?", (fid,))
    con.commit()
    # chunks no longer referenced by any live/recycled file
    orphan = [r[0] for r in con.execute(
        "SELECT id FROM chunks WHERE id NOT IN (SELECT chunk FROM file_chunks)")]
    devs = devices()
    for cid in orphan:
        if TRANSPORT == "http":
            for _b in HTTP_BASES:                     # 多台手机: 每台都要删
                _http_base(_b, "DELETE", "/chunk/" + cid, timeout=60)
        else:
            for node, path in con.execute("SELECT node, path FROM replicas WHERE chunk=?", (cid,)).fetchall():
                if node in devs:
                    _adb("-s", node, "shell", "rm -f " + path)
        pp = _parity_path(cid)
        if os.path.exists(pp):
            os.remove(pp)                        # 顺手删本机 parity 片
        freed_bytes += (con.execute("SELECT size FROM chunks WHERE id=?", (cid,)).fetchone() or [0])[0]
        con.execute("DELETE FROM replicas WHERE chunk=?", (cid,))
        con.execute("DELETE FROM chunks WHERE id=?", (cid,))
    con.commit()
    # 兜底: 扫各 base 的 /list, 删掉不在 DB 的孤儿块 (put 半途失败 / 旧版 bug 留下的)
    if TRANSPORT == "http":
        dbids = set(r[0] for r in con.execute("SELECT id FROM chunks"))
        for _b in HTTP_BASES:
            lst = _http_base(_b, "GET", "/list", timeout=60)
            if not lst:
                continue
            extras = [x for x in lst.decode().split() if x and x not in dbids]
            for x in extras:
                _http_base(_b, "DELETE", "/chunk/" + x, timeout=60)
            if extras:
                print("gc: swept %d orphan chunk(s) from %s" % (len(extras), _b))
    print("gc: %d files, %d orphan chunks, freed %.2f GB" % (len(dead), len(orphan), freed_bytes / 1e9))


def cmd_scrub(con, a):
    ids = [r[0] for r in con.execute("SELECT id FROM chunks")]
    if a.sample and a.sample < len(ids):
        ids = random.sample(ids, a.sample)
    devs = devices()
    bad = 0
    for cid in ids:
        b = _read_chunk(con, cid, devs)
        if b is None:
            bad += 1
            print("BAD:", cid)
    print("scrub: %d checked, %d bad" % (len(ids), bad))


def cmd_repair(con, a):
    """缺副本的 chunk 从有货的节点补一份到每个在线节点（链上应有所有在线节点）。"""
    devs = devices()
    n = 0
    if TRANSPORT == "http":
        # HTTP 模式: node 是 base URL, 也不是 adb push —— 走 /batch 补副本
        for (cid,) in con.execute("SELECT id FROM chunks").fetchall():
            have = {r[0] for r in con.execute(
                "SELECT node FROM replicas WHERE chunk=? AND ok=1", (cid,))}
            miss = [b for b in HTTP_BASES if b not in have]
            if not miss:
                continue
            b = _read_chunk(con, cid, devs)
            if b is None:
                print("cannot repair (no good copy):", cid); continue
            for dst in miss:
                if _http_batch(dst, [(cid, b)]):
                    con.execute("INSERT OR REPLACE INTO replicas(chunk,node,path,ok) VALUES(?,?,?,1)",
                                (cid, dst, "http:" + cid))
                    n += 1
        con.commit()
        print("repair: %d replica(s) added" % n)
        return
    for (cid,) in con.execute("SELECT id FROM chunks"):
        have = {r[0] for r in con.execute(
            "SELECT node FROM replicas WHERE chunk=? AND ok=1", (cid,))}
        miss = [d for d in devs if d not in have]
        if not miss:
            continue
        b = _read_chunk(con, cid, devs)
        if b is None:
            print("cannot repair (no good copy):", cid); continue
        os.makedirs(STAGE, exist_ok=True)
        tmp = os.path.join(STAGE, cid)
        open(tmp, "wb").write(b)
        for d in miss:
            _adb("-s", d, "shell", "mkdir -p " + REMOTE_CHUNKS)
            _adb("-s", d, "push", tmp, REMOTE_CHUNKS + "/" + cid)
            con.execute("INSERT OR REPLACE INTO replicas(chunk,node,path,ok) VALUES(?,?,?,1)",
                        (cid, d, REMOTE_CHUNKS + "/" + cid))
            n += 1
        os.remove(tmp)
    con.commit()
    print("repair: %d replica(s) added" % n)


def cmd_probe(con, a):
    """首次启用时测速 → 给链路分级 (tier A/B/C)。
    tier A: write>=15 MB/s → 热数据/主副本;  B: >=3 → 普通冷数据;  C: <3 → 只当慢速归档。
    http 走每个 HTTP_BASE 测 (PUT/GET/DELETE 一段随机数据); adb 走 adb push/exec-out。
    """
    size = int(a.mb * 1024 * 1024)
    data = os.urandom(size)
    chs = [data[i:i + CHUNK] for i in range(0, size, CHUNK)]
    ids = [hx(c) for c in chs]
    if TRANSPORT == "http":
        import concurrent.futures as cf
        BS = max(1, int(os.environ.get("PHONEFS_BATCH", "4")))
        WW = max(1, int(os.environ.get("PHONEFS_WORKERS", "4")))
        GW = max(1, int(os.environ.get("PHONEFS_GET_WORKERS", "8")))
        items = list(zip(ids, chs))
        groups = [items[j:j + BS] for j in range(0, len(items), BS)]
        for base in HTTP_BASES:
            t0 = time.time()
            with cf.ThreadPoolExecutor(max_workers=WW) as ex:
                oks = list(ex.map(lambda g: bool(_http_batch(base, g)), groups))
            wt = time.time() - t0
            if not all(oks):
                print("link", base, "PUT failed -> tier C")
                con.execute("INSERT OR REPLACE INTO links(name,wr_mbs,rd_mbs,tier,probed_at) VALUES(?,?,?,?,?)",
                            (base, 0, 0, "C", time.time())); con.commit(); continue

            def _g1(cid, _b=base):
                r = _http_base(_b, "GET", "/chunk/" + cid)
                return r is not None and hx(r) == cid

            t0 = time.time()
            with cf.ThreadPoolExecutor(max_workers=GW) as ex:
                good = all(list(ex.map(_g1, ids)))
            rt = time.time() - t0
            for cid in ids: _http_base(base, "DELETE", "/chunk/" + cid)
            wr = size / wt / 1e6; rd = size / max(rt, 1e-6) / 1e6
            tier = "A" if wr >= 15 else ("B" if wr >= 3 else "C")
            con.execute("INSERT OR REPLACE INTO links(name,wr_mbs,rd_mbs,tier,probed_at) VALUES(?,?,?,?,?)",
                        (base, wr, rd, tier, time.time())); con.commit()
            print("link %-32s write %6.1f MB/s read %6.1f MB/s -> tier %s" % (base, wr, rd, tier))
    else:
        os.makedirs(STAGE, exist_ok=True)
        for d in devices():
            p = os.path.join(STAGE, "probe.tmp"); open(p, "wb").write(data)
            t0 = time.time(); _adb("-s", d, "push", p, REMOTE_ROOT + "/probe.tmp"); wt = time.time() - t0
            t0 = time.time(); _adb("-s", d, "exec-out", "cat", REMOTE_ROOT + "/probe.tmp"); rt = time.time() - t0
            _adb("-s", d, "shell", "rm -f " + REMOTE_ROOT + "/probe.tmp"); os.remove(p)
            wr = size / wt / 1e6; rd = size / rt / 1e6
            tier = "A" if wr >= 15 else ("B" if wr >= 3 else "C")
            con.execute("INSERT OR REPLACE INTO links(name,wr_mbs,rd_mbs,tier,probed_at) VALUES(?,?,?,?,?)",
                        ("adb:" + d, wr, rd, tier, time.time())); con.commit()
            print("link adb:%s write %.1f MB/s read %.1f MB/s -> tier %s" % (d, wr, rd, tier))


def cmd_where(con, a):
    """KV 查表: chunk -> 在哪些节点。files -> file_chunks -> replicas 一步到位，不逐个设备问。"""
    row = con.execute("SELECT id,size,state FROM files WHERE name=?", (a.name,)).fetchone()
    if row:
        fid, size, state = row
        rows = con.execute("""SELECT fc.seq, fc.chunk, r.node, r.ok
                              FROM file_chunks fc LEFT JOIN replicas r ON r.chunk=fc.chunk
                              WHERE fc.file_id=? ORDER BY fc.seq""", (fid,)).fetchall()
        print("%s  %d B  %d chunks  state=%s" % (a.name, size, len(set(x[1] for x in rows)), state))
        for seq, cid, node, ok in rows[:a.limit]:
            print("  %4d  %s  ->  %s%s" % (seq, cid[:20], node or "-", "" if ok else " (bad)"))
        if len(rows) > a.limit:
            print("  ... %d more" % (len(rows) - a.limit))
    else:
        rows = con.execute("SELECT chunk, node, ok FROM replicas WHERE chunk LIKE ? ORDER BY chunk LIMIT ?",
                           (a.name + "%", a.limit)).fetchall()
        if not rows:
            raise SystemExit("no file / no chunk match: " + a.name)
        for cid, node, ok in rows:
            print("%s  %s%s" % (cid[:20], node, "" if ok else " (bad)"))


def cmd_connect(con, a):
    """连接握手：每条链路 /ping 测 RTT，然后顺手把测速数据发了（probe）→ 分级。
    雨：测速数据在握手那会儿就传过去，不用等第一次 put。"""
    print("== handshake ==")
    for base in HTTP_BASES:
        t0 = time.time(); r = _http_base(base, "GET", "/ping", timeout=5); rtt = (time.time() - t0) * 1000
        print("  %-32s %s  %.1f ms" % (base, "pong" if r == b"pong" else "fail", rtt))
    class _A: mb = a.mb
    cmd_probe(con, _A)


def discover(timeout=3.0):
    """mDNS/Bonjour 发现局域网里的 phonefs（_phonefs._tcp.local.）-> ['http://ip:port', ...]"""
    try:
        from zeroconf import Zeroconf, ServiceBrowser
    except ImportError:
        raise SystemExit("需要 zeroconf: py -3.11 -m pip install zeroconf")
    found = []

    class _L:
        def add_service(self, z, svc_type, name):
            info = z.get_service_info(svc_type, name)
            if info:
                for addr in info.parsed_addresses():
                    if ":" not in addr:
                        u = "http://%s:%d" % (addr, info.port)
                        if u not in found:
                            found.append(u)

        def remove_service(self, *a):
            pass

        def update_service(self, *a):
            pass

    zc = Zeroconf()
    ServiceBrowser(zc, "_phonefs._tcp.local.", _L())
    t0 = time.time()
    while time.time() - t0 < timeout and not found:
        time.sleep(0.1)
    zc.close()
    return found


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    p = sub.add_parser("put"); p.add_argument("file"); p.add_argument("--name", default=None)
    p.add_argument("--force", action="store_true")
    p.add_argument("--zstd", nargs="?", const=3, default=3, type=int,
                   help="zstd level (default 3; 0 = no compression)")
    p.add_argument("--no-zstd", dest="zstd", action="store_const", const=None,
                   help="disable compression")
    sub.add_parser("ls")
    p = sub.add_parser("get"); p.add_argument("name"); p.add_argument("out", nargs="?")
    p.add_argument("--no-ec", action="store_true")
    p = sub.add_parser("rm"); p.add_argument("name")
    p = sub.add_parser("gc"); p.add_argument("--grace", type=float, default=0)
    p = sub.add_parser("scrub"); p.add_argument("--sample", type=int, default=0)
    p = sub.add_parser("probe"); p.add_argument("--mb", type=float, default=16)
    p = sub.add_parser("connect"); p.add_argument("--mb", type=float, default=8)
    p = sub.add_parser("discover"); p.add_argument("--timeout", type=float, default=3.0)
    p = sub.add_parser("where"); p.add_argument("name"); p.add_argument("--limit", type=int, default=20)
    sub.add_parser("repair")
    a = ap.parse_args()
    if a.cmd == "discover":
        got = discover(a.timeout)
        for u in got:
            print(u)
        if not got:
            print("no phonefs service found (mDNS _phonefs._tcp)", file=sys.stderr)
        return
    if "auto" in HTTP_BASES:
        global HTTP_BASE
        got = discover()
        if not got:
            raise SystemExit("mDNS: no phonefs service found")
        HTTP_BASES[:] = got
        HTTP_BASE = HTTP_BASES[0]
        print("[discover] " + ", ".join(got), file=sys.stderr)
    con = db()
    {"status": cmd_status, "put": cmd_put, "ls": cmd_ls, "get": cmd_get,
     "rm": cmd_rm, "gc": cmd_gc, "scrub": cmd_scrub, "repair": cmd_repair,
     "probe": cmd_probe, "connect": cmd_connect, "where": cmd_where}[a.cmd](con, a)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ec.py — 2+1 纠删码原型（拿 EC 当 straggler hedge 用）。

一个 512 KiB chunk 切成 D0(256K) / D1(256K) + 校验 P = D0 XOR D1。
丢任意 1 片：用剩下 2 片 XOR 就能算回来（erasure 恢复；静默损坏靠 sha256 scrub 兜）。
测速/自测:  py -3.11 ec.py
"""
import time
import numpy as np

CHUNK = 512 * 1024
HALF = CHUNK // 2


def encode(chunk: bytes):
    """-> [D0, D1, P] 三片，各 256 KiB。"""
    a = np.frombuffer(chunk, dtype=np.uint8)
    assert a.size == CHUNK
    d0 = a[:HALF].copy()
    d1 = a[HALF:].copy()
    p = np.bitwise_xor(d0, d1)
    return [d0.tobytes(), d1.tobytes(), p.tobytes()]


def recover(shards):
    """shards: 长度 3 的 list，其中恰好/至少有一片为 None（缺失）。
    返回还原出的 512 KiB chunk 或 None。"""
    d0, d1, p = shards
    if d0 is not None and d1 is not None:
        return (np.concatenate([np.frombuffer(d0, np.uint8), np.frombuffer(d1, np.uint8)])).tobytes()
    if d0 is not None and p is not None:      # 缺 D1
        b = np.bitwise_xor(np.frombuffer(d0, np.uint8), np.frombuffer(p, np.uint8))
        return (np.concatenate([np.frombuffer(d0, np.uint8), b])).tobytes()
    if d1 is not None and p is not None:      # 缺 D0
        a = np.bitwise_xor(np.frombuffer(d1, np.uint8), np.frombuffer(p, np.uint8))
        return (np.concatenate([a, np.frombuffer(d1, np.uint8)])).tobytes()
    return None


def selftest():
    rng = np.random.default_rng(0)
    chunk = rng.integers(0, 256, CHUNK, dtype=np.uint8).tobytes()
    t0 = time.perf_counter(); s = encode(chunk); te = time.perf_counter() - t0
    print("encode 512K -> 3x256K: %.2f ms" % (te * 1000))
    ok = True
    for miss in range(3):
        sh = list(s); sh[miss] = None
        t0 = time.perf_counter(); r = recover(sh); tr = time.perf_counter() - t0
        good = (r == chunk)
        ok &= good
        print("missing %d -> recover %.2f ms, identical=%s" % (miss, tr * 1000, good))
    print("all ok:", ok)


if __name__ == "__main__":
    selftest()

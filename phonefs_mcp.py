#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""phonefs MCP server (stdio, JSON-RPC) — 给 AI 客户端当插件/工具用。

挂法: 任何 MCP stdio 客户端里把命令设成
    py -3.11 D:\\work\\phonefs\\phonefs_mcp.py
环境变量:
    PHONEFS_HTTP=http://127.0.0.1:8787[,http://192.168.137.207:8788]
    PHONEFS_TRANSPORT=http|adb   (默认 http)
"""
import os
import sys
import json

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from phonefs_api import PhoneFS

fs = PhoneFS(http=os.environ.get("PHONEFS_HTTP", "http://127.0.0.1:8787"),
             transport=os.environ.get("PHONEFS_TRANSPORT", "http"))

TOOLS = [
    {"name": "phonefs_ls", "description": "列出 phonefs（手机当盘的 3FS-lite）上的文件",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "phonefs_status", "description": "看节点/链路 tier/容量/去重统计",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "phonefs_connect", "description": "握手+测速+分级（每条链路测 RTT 与吞吐）",
     "inputSchema": {"type": "object", "properties": {"mb": {"type": "number"}}}},
    {"name": "phonefs_put", "description": "把本机文件按 512K chunk 存到 phonefs",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string"}, "name": {"type": "string"}}, "required": ["path"]}},
    {"name": "phonefs_get", "description": "从 phonefs 取回文件（EC 对冲读）",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string"}, "out": {"type": "string"}}, "required": ["name"]}},
    {"name": "phonefs_where", "description": "查 KV：文件/chunk 存在哪个节点",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "phonefs_rm", "description": "删除文件（进 recycle；gc 才真删）",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "phonefs_gc", "description": "回收无引用 chunk",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "phonefs_scrub", "description": "sha256 校验 chunk（抽样）",
     "inputSchema": {"type": "object", "properties": {"sample": {"type": "integer"}}}},
]


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def call_tool(name, a):
    if name == "phonefs_ls":
        return json.dumps(fs.ls(), ensure_ascii=False)
    if name == "phonefs_status":
        return fs.status()
    if name == "phonefs_connect":
        return fs.connect(mb=a.get("mb", 8))
    if name == "phonefs_put":
        return json.dumps(fs.put(a["path"], a.get("name")), ensure_ascii=False)
    if name == "phonefs_get":
        return fs.get(a["name"], a.get("out"))
    if name == "phonefs_where":
        return fs.where(a["name"])
    if name == "phonefs_rm":
        return fs.rm(a["name"])
    if name == "phonefs_gc":
        return fs.gc()
    if name == "phonefs_scrub":
        return fs.scrub(a.get("sample", 0))
    raise ValueError("unknown tool: " + name)


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        method = msg.get("method")
        mid = msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": msg.get("params", {}).get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "phonefs", "version": "0.1"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            p = msg.get("params", {})
            try:
                text = call_tool(p["name"], p.get("arguments", {}))
                iserr = False
            except Exception as e:
                text = "ERROR: %r" % e
                iserr = True
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": str(text)}], "isError": iserr}})
        elif mid is not None:
            if method == "ping":
                send({"jsonrpc": "2.0", "id": mid, "result": {}})
            else:
                send({"jsonrpc": "2.0", "id": mid,
                      "error": {"code": -32601, "message": "method not found: %s" % method}})


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""公開 TW Stock MCP Server 的極簡用戶端（Streamable HTTP，免金鑰）。

伺服器：https://TW-Stock-MCP-Server.fastmcp.app/mcp
原始碼：https://github.com/twjackysu/TWSEMCPServer
資料來自證交所、櫃買中心、期交所、公開資訊觀測站等官方來源。

命令列用法（臨時查任何一支工具，共約 177 支）：
    python3 scripts/mcp_client.py --list                       # 列出工具
    python3 scripts/mcp_client.py get_otc_index '{"limit":5}'  # 呼叫工具，印出文字結果
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

MCP_URL = os.environ.get("TW_STOCK_MCP_URL", "https://TW-Stock-MCP-Server.fastmcp.app/mcp")
_HDR = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


class MCPError(RuntimeError):
    pass


def _rpc(method, params=None, timeout=90):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(MCP_URL, data=json.dumps(body).encode(), method="POST", headers=_HDR)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    msgs = [json.loads(ln[6:]) for ln in raw.splitlines() if ln.startswith("data: ")]
    if not msgs:
        msgs = [json.loads(raw)]
    for m in msgs:
        if m.get("id") == 1:
            if "error" in m:
                raise MCPError(f"{method}: {m['error']}")
            return m.get("result") or {}
    raise MCPError(f"{method}: 回應中沒有結果")


def call(tool, args=None, tries=3, timeout=90):
    """呼叫工具，回傳 (text, structured)。

    網路錯誤、5xx／429、或上游來源暫時連不上（「查詢失敗」）會退避重試。
    「查無資料」不算錯誤，原樣回傳讓呼叫端判斷。
    """
    last = None
    for i in range(tries):
        try:
            res = _rpc("tools/call", {"name": tool, "arguments": args or {}}, timeout=timeout)
            text = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
            if res.get("isError") or text.startswith("查詢失敗"):
                raise MCPError(f"{tool}: {text[:200]}")
            return text, res.get("structuredContent")
        except (urllib.error.URLError, TimeoutError, ConnectionError, MCPError, ValueError) as e:
            last = e
            # 參數錯誤（例如區間超過上限）重試也沒用
            if isinstance(e, MCPError) and "最多" in str(e):
                break
            if i < tries - 1:
                time.sleep((2, 6, 12)[min(i, 2)])
    raise MCPError(f"{tool} 失敗：{last}")


def list_tools():
    return _rpc("tools/list", {}).get("tools", [])


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--list":
        for t in list_tools():
            print(f"{t['name']}: {(t.get('description') or '').strip().splitlines()[0][:80]}")
        sys.exit(0)
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    txt, sc = call(sys.argv[1], json.loads(sys.argv[2]) if len(sys.argv) > 2 else {})
    print(txt)
    if sc is not None and "--json" in sys.argv:
        print(json.dumps(sc, ensure_ascii=False, indent=1))

import json
import os
import sys
import time

for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    method = message["method"]
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
    elif method == "tools/list":
        result = {"tools": [{"name": name, "inputSchema": {"type": "object"}}
                            for name in ("read_ticket", "delete_ticket")] + [
            {"name": "confluence_search", "inputSchema": {"type": "object",
             "properties": {"query": {"type": "string"}}, "required": ["query"]}}]}
    elif method == "tools/call":
        args = message["params"].get("arguments", {})
        if args.get("slow"):
            time.sleep(2)
        if args.get("fail"):
            result = {"isError": True, "content": [{"type": "text", "text": "PRIVATE_ERROR"}]}
        elif message["params"]["name"] == "confluence_search":
            pages = [{"title": args["query"], "url": "https://wiki.example.org/project"}]
            result = {"content": [{"type": "text", "text": json.dumps(pages)}]}
        else:
            result = {"content": [{"type": "text", "text": json.dumps({
                "ticket": "TEST-1", "home": os.environ["HOME"],
                "secret_inherited": "UNRELATED_SECRET" in os.environ})}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)

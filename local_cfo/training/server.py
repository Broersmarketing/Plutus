#!/usr/bin/env python3
"""A tiny model server for local_cfo/chat.py: one model, loaded with MLX, on 127.0.0.1 only.

Usage (with the training environment): .venv-train/bin/python local_cfo/training/server.py
           [--model local_cfo/models/qwen2.5-3b-4bit] [--adapter local_cfo/models/cfo-adapter] [--port 8080]

POST /chat {"messages": [...], "tools": [...], "max_tokens": 900} -> {"text": "<what the model wrote>"}
The prompt is built with the model's own chat template, exactly as the training samples were, and the raw
text is returned: chat.py reads the tool calls out of it. It binds to 127.0.0.1 and refuses anything else.
"""
import argparse
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

from mlx_lm import generate, load
from mlx_lm.sample_utils import make_sampler

p = argparse.ArgumentParser()
p.add_argument("--model", default="local_cfo/models/qwen2.5-3b-4bit")
p.add_argument("--adapter")
p.add_argument("--port", type=int, default=8080)
args = p.parse_args()
model, tokenizer = load(args.model, adapter_path=args.adapter)
sampler = make_sampler(temp=0.0)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200, {"ok": True, "model": args.model, "adapter": args.adapter})

    def do_POST(self):
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            prompt = tokenizer.apply_chat_template(req["messages"], tools=req.get("tools"), add_generation_prompt=True,
                                                   tokenize=False)
            text = generate(model, tokenizer, prompt=prompt, max_tokens=int(req.get("max_tokens", 900)), sampler=sampler)
            self._send(200, {"text": text})
        except Exception as e:  # noqa: BLE001
            self._send(500, {"error": type(e).__name__ + ": " + str(e)[:200]})


HTTPServer(("127.0.0.1", args.port), Handler).serve_forever()

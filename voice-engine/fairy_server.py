#!/usr/bin/env python3
"""Fairy 语音引擎适配层：DSH 插件(dsh-fairy-zzz) <-> MOSS-TTS-Nano。

dsh-fairy-zzz 插件对引擎的约定（见其 index.js）：
  启动方式:  <python> fairy_server.py --port <port>   （cwd = 引擎目录）
  GET  /health -> 200 即认为就绪
  POST /tts    -> body: {"text": str, "out": <wav 绝对路径>, "speed": float}
                  引擎把合成的 wav 写到 out，返回 JSON（含 seconds）

本脚本不跑任何模型，只把请求转发给本机 MOSS-TTS-Nano 服务：
  GET  http://127.0.0.1:18083/health
  POST http://127.0.0.1:18083/api/generate
       multipart: text / enable_text_normalization=0 /
                  enable_normalize_tts_text=1 / cpu_threads=4 /
                  prompt_audio=<参考音频 wav>
       -> JSON {"audio_base64": <wav bytes base64>}

参考音频查找顺序：
  1. FAIRY_REF_AUDIO 环境变量
  2. <引擎目录>/reference/fairy_ref.wav
  3. ~/.dsh/fairy-voice/reference/fairy_ref.wav

只依赖 Python 标准库。环境变量：
  FAIRY_MOSS_BASE   MOSS 服务地址，默认 http://127.0.0.1:18083
  FAIRY_REF_AUDIO   参考音频路径
  FAIRY_CPU_THREADS 传给 MOSS 的 cpu_threads，默认 4
"""
import argparse
import base64
import json
import mimetypes
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MOSS_BASE = os.environ.get("FAIRY_MOSS_BASE", "http://127.0.0.1:18083").rstrip("/")
CPU_THREADS = os.environ.get("FAIRY_CPU_THREADS", "4")
HOME = Path(__file__).resolve().parent

REF_CANDIDATES = [
    os.environ.get("FAIRY_REF_AUDIO") or "",
    str(HOME / "reference" / "fairy_ref.wav"),
    str(Path.home() / ".dsh" / "fairy-voice" / "reference" / "fairy_ref.wav"),
]


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def find_ref_audio() -> Path:
    for cand in REF_CANDIDATES:
        if cand and Path(cand).is_file():
            return Path(cand)
    raise FileNotFoundError(
        "找不到参考音频 fairy_ref.wav（查找: "
        + ", ".join(c for c in REF_CANDIDATES if c)
        + "）。请放一段 3-10 秒的干净 Fairy 人声。"
    )


REF_CACHE = {"path": None, "bytes": None, "mtime": 0}


def ref_audio_bytes() -> bytes:
    path = find_ref_audio()
    mtime = path.stat().st_mtime
    if REF_CACHE["path"] != str(path) or REF_CACHE["mtime"] != mtime:
        REF_CACHE["path"] = str(path)
        REF_CACHE["mtime"] = mtime
        REF_CACHE["bytes"] = path.read_bytes()
        log(f"参考音频已加载: {path} ({len(REF_CACHE['bytes'])} bytes)")
    return REF_CACHE["bytes"]


MOSS_BRIDGE = HOME / "moss_bridge.py"  # tools/moss-tts-server/server.py 的副本
MOSS_REPO = os.environ.get("MOSS_REPO") or str(HOME / "MOSS-TTS-Nano")
_moss_proc = None


def moss_up(timeout: float = 2.0) -> bool:
    try:
        host = urllib.parse.urlparse(MOSS_BASE).hostname or "127.0.0.1"
        port = urllib.parse.urlparse(MOSS_BASE).port or 80
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def ensure_moss() -> None:
    """MOSS 桥接服务不在就自动拉起（与适配层同生命周期）。"""
    global _moss_proc
    if moss_up() or not MOSS_BRIDGE.is_file():
        return
    env = {**os.environ, "MOSS_REPO": MOSS_REPO}
    log(f"启动 MOSS 桥接服务: {MOSS_BRIDGE}")
    _moss_proc = subprocess.Popen(
        [sys.executable, str(MOSS_BRIDGE), "--port", str(urllib.parse.urlparse(MOSS_BASE).port or 18083)],
        cwd=str(HOME), env=env,
        stdout=open(HOME / "moss.log", "a"), stderr=subprocess.STDOUT,
    )
    for _ in range(30):
        if moss_up():
            log("MOSS 桥接服务已就绪")
            return
        time.sleep(1)
    log("[警告] MOSS 桥接服务 30 秒内未就绪")


def wav_seconds(data: bytes) -> float:
    """从 wav 字节里读时长，读不出就按 32kHz/16bit 估算。"""
    try:
        if len(data) >= 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
            i = 12
            byte_rate = 32000 * 2
            while i + 8 <= len(data):
                cid = data[i:i + 4]
                size = struct.unpack("<I", data[i + 4:i + 8])[0]
                if cid == b"fmt " and size >= 16:
                    byte_rate = struct.unpack("<I", data[i + 16:i + 20])[0] or byte_rate
                if cid == b"data":
                    return round(size / max(byte_rate, 1), 2)
                i += 8 + size + (size & 1)
    except Exception:
        pass
    return round(len(data) / 64000.0, 2)


def moss_generate(text: str) -> bytes:
    """调 MOSS-TTS-Nano，返回 wav 字节。"""
    ensure_moss()
    boundary = "----FairyBoundary" + uuid.uuid4().hex
    audio = ref_audio_bytes()
    parts = []
    for name, value in (
        ("text", text),
        ("enable_text_normalization", "0"),
        ("enable_normalize_tts_text", "1"),
        ("cpu_threads", CPU_THREADS),
    ):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )
    mime = mimetypes.guess_type("fairy_ref.wav")[0] or "audio/wav"
    parts.append(
        (
            f"--{boundary}\r\n"
            "Content-Disposition: form-data; name=\"prompt_audio\"; filename=\"fairy_ref.wav\"\r\n"
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8")
        + audio
        + b"\r\n"
    )
    body = b"".join(parts) + f"--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        f"{MOSS_BASE}/api/generate",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=230) as res:
        payload = json.loads(res.read().decode("utf-8"))
    b64 = payload.get("audio_base64")
    if not b64:
        raise RuntimeError(payload.get("error") or "MOSS 没有返回音频")
    return base64.b64decode(b64)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静默默认的请求日志，server.log 里只留关键行
        pass

    def _json(self, code: int, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.split("?")[0] in ("/health", "/"):
            try:
                with urllib.request.urlopen(f"{MOSS_BASE}/health", timeout=3) as res:
                    moss_ok = res.status == 200
            except Exception:
                moss_ok = False
            self._json(200, {
                "ok": True,
                "engine": "moss-tts-nano",
                "moss": "up" if moss_ok else "down",
            })
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?")[0] != "/tts":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            text = str(req.get("text") or "").strip()
            out = str(req.get("out") or "").strip()
            if not text:
                self._json(400, {"error": "text 为空"})
                return
            if not out:
                self._json(400, {"error": "缺少 out（wav 输出路径）"})
                return
            started = time.time()
            wav = moss_generate(text)
            out_path = Path(out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(wav)
            seconds = round(time.time() - started, 2)
            log(f"合成完成: {len(text)} 字 -> {out_path.name} ({len(wav)} bytes, {seconds}s)")
            self._json(200, {"ok": True, "seconds": seconds, "bytes": len(wav)})
        except FileNotFoundError as cause:
            log(f"失败: {cause}")
            self._json(400, {"error": str(cause)})
        except Exception as cause:  # 5xx：插件会对启动期失败重试一次
            log(f"失败: {cause!r}")
            self._json(502, {"error": str(cause)})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=int(os.environ.get("FAIRY_TTS_PORT") or 9800))
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    try:
        ref_audio_bytes()
    except FileNotFoundError as cause:
        log(f"[警告] {cause}（仍会启动，合成时再报错）")
    try:
        ensure_moss()
    except Exception as cause:
        log(f"[警告] 自动启动 MOSS 失败: {cause!r}（合成时会再试）")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    log(f"fairy_server(MOSS 适配层) 就绪: http://{args.host}:{args.port} -> {MOSS_BASE}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

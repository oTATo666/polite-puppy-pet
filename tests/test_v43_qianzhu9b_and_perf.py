"""v4.3.0 9B 千逐模型切换与全链路性能优化回归测试。"""
from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from PIL import Image, ImageDraw

from app import main as app_main
from app.core import db
from app.pet_shell.bridge import PetBridge
from app.pet_shell.hit_region import AlphaUnionMask
from puppy_agent.core.model_router import (
    DEFAULT_LOCAL_MODEL,
    DEFAULT_NUM_CTX,
    ModelRouter,
    load_model_config,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FROZEN_SAFETY_SHA = "f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41"


def test_v43_version_and_default_qianzhu_9b_stage2_v2_config():
    assert app_main.__version__ == "4.3.0"
    assert DEFAULT_LOCAL_MODEL == "qianzhu-9b-stage2-v2:latest"
    assert DEFAULT_NUM_CTX == 6144

    for rel in (
        Path("app") / "pet_shell" / "defaults" / "PuppyAgent.config.json",
        Path("legacy_v29") / "PuppyAgent.config.json",
    ):
        mc = load_model_config(REPO_ROOT / rel)
        assert mc["local_model"] == "qianzhu-9b-stage2-v2:latest"
        assert mc["local_num_ctx"] == 6144
        loc = mc["tiers"]["local"]
        assert loc["think"] is False
        assert loc["keep_alive"] == "15m"
        assert loc["temperature"] == 0.6
        assert loc["top_p"] == 0.95
        assert loc["top_k"] == 20
        assert loc["casual_max_tokens"] == 128


def test_model_router_native_ollama_api_chat_and_stream():
    received: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            body = json.dumps({"models": [{"name": "qianzhu-9b-stage2-v2:latest"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append({"path": self.path, "body": payload})
            if payload.get("stream"):
                chunks = [
                    json.dumps({"message": {"content": "汪，"}, "done": False}, ensure_ascii=False) + "\n",
                    json.dumps(
                        {"message": {"content": "9B 千逐已就绪！"}, "done": True, "prompt_eval_count": 18, "eval_count": 9},
                        ensure_ascii=False,
                    ) + "\n",
                ]
                raw = "".join(chunks).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                raw = json.dumps(
                    {
                        "message": {"content": "好呀，马上处理"},
                        "done": True,
                        "prompt_eval_count": 15,
                        "eval_count": 7,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}/v1"
        router = ModelRouter(
            base_url=base,
            model="qianzhu-9b-stage2-v2:latest",
            tiers={
                "local": {
                    "base_url": base,
                    "model": "qianzhu-9b-stage2-v2:latest",
                    "num_ctx": 6144,
                    "max_tokens": 2048,
                    "temperature": 0.6,
                    "top_p": 0.95,
                    "top_k": 20,
                    "think": False,
                    "keep_alive": "15m",
                    "timeout": 10.0,
                }
            },
        )

        # 1) 非流式原生 /api/chat
        r1 = router.chat_tiered("", "在吗", prefer_tier="local", cloud_allowed=False)
        assert r1["ok"] is True and r1["text"] == "好呀，马上处理"
        assert received[-1]["path"] == "/api/chat"
        b1 = received[-1]["body"]
        assert b1["think"] is False
        assert b1["keep_alive"] == "15m"
        assert b1["options"]["num_ctx"] == 6144
        assert b1["options"]["top_k"] == 20
        assert b1["options"]["top_p"] == 0.95

        # 2) 流式原生 /api/chat NDJSON
        deltas: list[str] = []
        r2 = router.chat_tiered(
            "",
            "打个招呼",
            prefer_tier="local",
            cloud_allowed=False,
            max_tokens=128,
            on_delta=deltas.append,
        )
        assert r2["ok"] is True
        assert deltas == ["汪，", "9B 千逐已就绪！"]
        assert r2["text"] == "汪，9B 千逐已就绪！"
        assert received[-1]["body"]["stream"] is True
        assert received[-1]["body"]["options"]["num_predict"] == 128
    finally:
        srv.shutdown()
        srv.server_close()


def test_sqlite_pragmas_migration_cache_and_mask_lru_and_bridge_cfg_cache(tmp_path):
    # 1) SQLite PRAGMAs & init_db 迁移缓存
    db_file = tmp_path / "perf.db"
    c1 = db.init_db(db_file)
    try:
        assert c1.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
        assert c1.execute("PRAGMA cache_size").fetchone()[0] == -8000
    finally:
        c1.close()

    # 第二次 init_db 命中缓存不出错且表完整
    c2 = db.init_db(db_file)
    try:
        cnt = c2.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        assert cnt > 0
    finally:
        c2.close()

    # 2) AlphaUnionMask.from_file LRU 缓存命中（同一路径+尺寸返回同一实例）
    img_path = tmp_path / "pet.webp"
    im = Image.new("RGBA", (80, 80), (0, 0, 0, 0))
    ImageDraw.Draw(im).ellipse((15, 15, 65, 65), fill=(80, 140, 220, 255))
    im.save(img_path, format="WEBP")
    m1 = AlphaUnionMask.from_file(img_path, 180, 180)
    m2 = AlphaUnionMask.from_file(img_path, 180, 180)
    assert m1 is not None and m1 is m2

    # 3) PetBridge._load_cfg() mtime 缓存防变脏拷贝
    bridge = PetBridge(tmp_path / "ud")
    cfg_a = bridge._load_cfg()
    cfg_a["pet_window"]["size_preset"] = "mutated_local_only"
    cfg_b = bridge._load_cfg()
    assert cfg_b["pet_window"]["size_preset"] != "mutated_local_only"

    # 4) safety.py 冻结哈希零改动
    assert hashlib.sha256((REPO_ROOT / "puppy_agent" / "core" / "safety.py").read_bytes()).hexdigest() == FROZEN_SAFETY_SHA

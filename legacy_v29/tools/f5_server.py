# -*- coding: utf-8 -*-
r"""本地 F5-TTS 克隆音色服务（常驻 HTTP）。

桌宠后端 CloneTTS / VoicePlayer 配 VOICE_TTS_URL 指向这里，把任意文本合成为小狗的克隆音色。

接口（OpenAI 兼容 + 简化版）：
    POST /v1/audio/speech   body={"model":"f5","input":"文本","voice":"小狗","nfe_step":12,"speed":1.15}
    POST /tts               body={"text":"文本","nfe_step":12,"speed":1.15}
    GET  /health            返回 {"ok":true,...}
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
sys.path.insert(0, str(TOOLS_DIR))
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
_VOICES_DIR_OVERRIDE: Path | None = None

DEFAULT_NFE_STEP = 12
DEFAULT_SPEED = 1.15


def voices_root() -> Path:
    """返回外置或内置 voices 根目录（优先 --voices-dir / PUPPY_VOICES_DIR，其次 ROOT/voices）。"""
    if _VOICES_DIR_OVERRIDE is not None:
        return _VOICES_DIR_OVERRIDE
    env_v = (os.environ.get("PUPPY_VOICES_DIR") or "").strip()
    if env_v:
        return Path(env_v).expanduser().resolve()
    return ROOT / "voices"


def _load_env() -> None:
    """读项目根目录 .env 里的 F5_* 配置。"""
    try:
        raw = (ROOT / ".env").read_text("utf-8-sig")
    except OSError:
        return
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip('"').strip("'")
        if key.startswith("F5_") and key not in os.environ:
            os.environ[key] = val


_load_env()


def _default_nfe() -> int:
    try:
        val = int(os.environ.get("F5_NFE") or str(DEFAULT_NFE_STEP))
    except ValueError:
        val = DEFAULT_NFE_STEP
    return max(4, min(32, val))


def _default_speed() -> float:
    try:
        val = float(os.environ.get("F5_SPEED") or str(DEFAULT_SPEED))
    except ValueError:
        val = DEFAULT_SPEED
    return max(0.6, min(2.0, val))


# 合成是重活，串行排队，别让并发把机器拖垮
_synth_lock = threading.Lock()
_state: dict[str, object] = {
    "ready": False,
    "device": "",
    "model_dtype": "",
    "vocoder_dtype": "",
    "default_nfe": _default_nfe(),
    "default_speed": _default_speed(),
    "error": "",
    "profile": "",
    "busy": False,
    "warmup_ms": None,
}
_synth_stats: dict[str, int] = {"total": 0, "retries": 0}
_last_use = time.time()


def _cpu_threads() -> None:
    """CPU 设备时限制 torch 线程数（GPU 不动），避免合成时抢占界面 CPU。"""
    try:
        import torch

        if not torch.cuda.is_available():
            default_t = min(4, max(1, (os.cpu_count() or 2) // 2))
            n = int(os.environ.get("F5_THREADS") or default_t)
            if n > 0:
                torch.set_num_threads(n)
                print(f"[f5-server] CPU 线程上限设为 {n}", flush=True)
    except Exception as exc:
        print(f"[f5-server] 设 CPU 线程上限失败：{exc}", flush=True)


def _vram_cap() -> None:
    """给这块 GPU 显存封顶，别让语音把显卡吃满。"""
    frac = os.environ.get("F5_VRAM_FRACTION") or ""
    try:
        frac_val = float(frac)
    except ValueError:
        frac_val = 0.0
    if frac_val <= 0 or frac_val > 1:
        return
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.set_per_process_memory_fraction(frac_val)
            print(f"[f5-server] 显存上限设为 {frac_val:.0%}", flush=True)
    except Exception as exc:
        print(f"[f5-server] 设显存上限失败：{exc}", flush=True)


def _free_vram() -> None:
    """仅在异常或空闲卸载时释放显存缓存；正常合成后不清空以免重复申请显存拖慢推理。"""
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def _idle_watch() -> None:
    """没人说话超过 N 分钟就把模型卸掉，显存归零（下次自动重新加载）。"""
    try:
        minutes = float(os.environ.get("F5_IDLE_UNLOAD_MIN") or "0")
    except ValueError:
        minutes = 0.0
    if minutes <= 0:
        return
    while True:
        time.sleep(30)
        try:
            if time.time() - _last_use < minutes * 60:
                continue
            import f5_clone

            if getattr(f5_clone, "_ENGINE", None) is None:
                continue
            f5_clone.unload_engine()
            _state["ready"] = False
            print(f"[f5-server] 空闲 {minutes:.0f} 分钟，模型已卸载，显存已释放", flush=True)
        except Exception:
            pass


def active_profile() -> dict:
    """读 voices/active.json → 音色档案（参考音频 + 参考文本）。"""
    vroot = voices_root()
    try:
        data = json.loads((vroot / "active.json").read_text("utf-8"))
        pid = str(data.get("id") or "")
    except (OSError, ValueError):
        pid = ""
    if not pid:
        return {}
    pdir = vroot / "profiles" / pid
    try:
        prof = json.loads((pdir / "profile.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    ref = pdir / str(prof.get("ref") or "ref.wav")
    prof["_id"] = pid
    prof["_ref"] = str(ref) if ref.exists() else ""
    prof["_dir"] = str(pdir)

    try:
        import voice_identity

        ident = voice_identity.sync_now()
        if ident.get("ok") and ident.get("ref_abs"):
            prof["_ref"] = ident["ref_abs"]
            prof["ref_text"] = ident.get("ref_text") or prof.get("ref_text") or ""
            prm = ident.get("params") or {}
            if prm.get("seed"):
                prof["seed"] = prm["seed"]
            prof["_voice_id"] = ident.get("voice_id")
    except Exception:
        pass
    return prof


def _warmup() -> None:
    """开机预载模型、声码器与参考音特征张量到显存，并跑极短热身触发 CUDA kernel 预编译。"""
    try:
        import f5_clone

        prof = active_profile()
        _state["device"] = f5_clone.DEVICE
        _state["profile"] = prof.get("_id") or ""
        print(
            f"[f5-server] 预载模型（device={f5_clone.DEVICE}，dtype={f5_clone.DTYPE}，"
            f"nfe={_default_nfe()}，speed={_default_speed()}，音色={prof.get('name') or '默认'}）…",
            flush=True,
        )
        t0 = time.time()
        print("[f5-server] 开始加载模型与声码器…", flush=True)
        f5_clone._load_engine()
        info = f5_clone.engine_info()
        _state["device"] = info.get("device") or f5_clone.DEVICE
        _state["model_dtype"] = info.get("model_dtype") or ""
        _state["vocoder_dtype"] = info.get("vocoder_dtype") or ""
        print("[f5-server] 模型与声码器已加载", flush=True)
        ref_audio = prof.get("_ref") or ""
        ref_text = prof.get("ref_text") or ""
        if ref_audio:
            from f5_tts.infer.utils_infer import preprocess_ref_audio_text

            print("[f5-server] 开始预处理并固化小狗参考音特征张量…", flush=True)
            f5_clone._prep_ref(ref_audio, ref_text, preprocess_ref_audio_text)
            print(f"[f5-server] 小狗参考音特征已预载：{Path(ref_audio).name}", flush=True)
            if (os.environ.get("F5_SKIP_KERNEL_WARMUP") or "").strip() != "1":
                with _synth_lock:
                    f5_clone.warmup_kernels(
                        ref_audio=ref_audio,
                        ref_text=ref_text,
                        speed=_default_speed(),
                    )
        elapsed_ms = round((time.time() - t0) * 1000.0, 1)
        _state["warmup_ms"] = elapsed_ms
        _state["ready"] = True
        print(
            f"[f5-server] 预载完成，{elapsed_ms/1000:.1f}s"
            f"（device={_state['device']}，model={_state['model_dtype']}，vocoder={_state['vocoder_dtype']}）",
            flush=True,
        )
    except Exception as exc:
        _state["error"] = str(exc)
        print(f"[f5-server] 预载失败：{exc}", flush=True)


def do_synth(
    text: str,
    speed: float = DEFAULT_SPEED,
    prof: dict | None = None,
    nfe_step: int | None = None,
) -> tuple[bytes, int]:
    """合成并返回 (wav 字节, 重试次数)；内部走零落盘纯内存推理与 GPU 预缓存参考特征。"""
    data, retries, _dur, _timings = do_synth_detailed(
        text, speed=speed, prof=prof, nfe_step=nfe_step
    )
    return data, retries


def do_synth_detailed(
    text: str,
    speed: float = DEFAULT_SPEED,
    prof: dict | None = None,
    nfe_step: int | None = None,
) -> tuple[bytes, int, float, dict[str, float]]:
    """合成并返回 (wav 字节, 重试次数, 音频秒数, 分段耗时字典)。"""
    import f5_clone

    prof = prof or {}
    ref_audio = prof.get("_ref") or None
    ref_text = prof.get("ref_text") or None
    seed0 = int(prof.get("seed") or 20261025)
    expect_min = max(0.30, 0.09 * len(text) + 0.25)
    seeds = [seed0, 42]
    nfe = _default_nfe() if nfe_step is None else max(4, min(32, int(nfe_step)))
    use_speed = max(0.6, min(2.0, float(speed or _default_speed())))

    retries = 0
    _synth_stats["total"] += 1
    wav_bytes = b""
    dur = 0.0
    timings: dict[str, float] = {}
    with _synth_lock:
        _state["busy"] = True
        try:
            for i, seed in enumerate(seeds):
                wav_bytes, dur, timings = f5_clone.synth_bytes(
                    text,
                    speed=use_speed,
                    nfe=nfe,
                    seed=seed,
                    ref_audio=ref_audio,
                    ref_text=ref_text,
                )
                if dur >= expect_min:
                    break
                retries += 1
                _synth_stats["retries"] += 1
                print(
                    f"[f5-server] 第 {i + 1} 次生成只有 {dur:.2f}s（期望>={expect_min:.2f}s），换种子重试",
                    flush=True,
                )
            else:
                raise RuntimeError(f"连续 {len(seeds)} 次合成都退化（文本可能不适合当前参考音色）")
        finally:
            _state["busy"] = False

    return wav_bytes, retries, dur, timings


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _wav(
        self,
        data: bytes,
        ms: float = 0.0,
        retries: int = 0,
        duration_s: float = 0.0,
        timings: dict[str, float] | None = None,
        nfe_step: int = DEFAULT_NFE_STEP,
        speed: float = DEFAULT_SPEED,
    ):
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Synth-Ms", str(int(round(ms))))
        self.send_header("X-Synth-Retries", str(int(retries)))
        self.send_header("X-Synth-Nfe", str(int(nfe_step)))
        self.send_header("X-Synth-Speed", f"{float(speed):.2f}")
        self.send_header("X-Audio-Duration-S", f"{float(duration_s):.3f}")
        if timings:
            self.send_header("X-Ref-Prep-Ms", f"{timings.get('ref_prep_ms', 0.0):.2f}")
            self.send_header("X-Model-Ms", f"{timings.get('model_ms', 0.0):.2f}")
            self.send_header("X-Vocoder-Ms", f"{timings.get('vocoder_ms', 0.0):.2f}")
            self.send_header("X-Wav-Ms", f"{timings.get('wav_ms', 0.0):.2f}")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.split("?")[0] in ("/health", "/"):
            total = _synth_stats["total"]
            self._json(
                200,
                {
                    "ok": True,
                    "engine": "f5-tts",
                    "device": _state.get("device") or "",
                    "model_dtype": _state.get("model_dtype") or "",
                    "vocoder_dtype": _state.get("vocoder_dtype") or "",
                    "default_nfe": _default_nfe(),
                    "default_speed": _default_speed(),
                    "warmup_ms": _state.get("warmup_ms"),
                    "ready": bool(_state.get("ready")),
                    "busy": bool(_state.get("busy")),
                    "retry_rate": round(_synth_stats["retries"] / total, 4) if total > 0 else 0.0,
                    "error": _state.get("error") or "",
                    "ts": int(time.time() * 1000),
                },
            )
            return
        if self.path.split("?")[0] in ("/voice", "/voice/id"):
            try:
                import voice_identity

                self._json(200, dict(ok=True, **voice_identity.verify()))
            except Exception as exc:
                self._json(500, {"ok": False, "message": str(exc)})
            return
        self._json(404, {"ok": False, "message": "not found"})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._json(400, {"ok": False, "message": "bad json"})
            return

        text = str(payload.get("input") or payload.get("text") or "").strip()
        if not text:
            self._json(400, {"ok": False, "message": "no text"})
            return
        if len(text) > 200:
            text = text[:200]

        try:
            raw_speed = payload.get("speed")
            speed = float(raw_speed) if raw_speed is not None else _default_speed()
        except (TypeError, ValueError):
            speed = _default_speed()

        raw_nfe = payload.get("nfe_step")
        if raw_nfe is None:
            raw_nfe = payload.get("nfe")
        try:
            nfe_step = int(raw_nfe) if raw_nfe is not None else _default_nfe()
        except (TypeError, ValueError):
            nfe_step = _default_nfe()
        nfe_step = max(4, min(32, nfe_step))

        global _last_use
        t0 = time.perf_counter()
        _last_use = time.time()
        prof = active_profile()
        try:
            data, retries, dur, timings = do_synth_detailed(
                text, speed=speed, prof=prof, nfe_step=nfe_step
            )
        except Exception as exc:
            _free_vram()
            self._json(500, {"ok": False, "message": f"合成失败：{exc}"})
            return
        finally:
            _last_use = time.time()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        rtf = (elapsed_ms / 1000.0 / dur) if dur > 0 else 0.0
        print(
            f"[f5-server] 合成 {len(text)} 字，耗时 {elapsed_ms:.0f}ms（音频 {dur:.2f}s，RTF={rtf:.2f}，"
            f"nfe={nfe_step}，speed={speed:.2f}，model={timings.get('model_ms', 0):.0f}ms，"
            f"vocoder={timings.get('vocoder_ms', 0):.0f}ms，重试 {retries} 次，音色={prof.get('name') or '默认'}）",
            flush=True,
        )
        self._wav(
            data,
            elapsed_ms,
            retries=retries,
            duration_s=dur,
            timings=timings,
            nfe_step=nfe_step,
            speed=speed,
        )


def main():
    global _VOICES_DIR_OVERRIDE
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9880)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--voices-dir", default="", help="外置音色根目录（如 user_data/voices）")
    args = ap.parse_args()

    if args.voices_dir:
        _VOICES_DIR_OVERRIDE = Path(args.voices_dir).expanduser().resolve()
        os.environ["PUPPY_VOICES_DIR"] = str(_VOICES_DIR_OVERRIDE)
        try:
            import voice_identity

            voice_identity.set_voices_dir(_VOICES_DIR_OVERRIDE)
        except Exception:
            pass
    # 硬锁仅绑本机回环地址，防止暴露到局域网
    bind_host = args.host if args.host in ("127.0.0.1", "localhost") else "127.0.0.1"

    _cpu_threads()
    _vram_cap()
    srv = ThreadingHTTPServer((bind_host, args.port), Handler)
    print(
        f"[f5-server] 监听 http://{bind_host}:{args.port} "
        f"(engine=f5-tts, nfe={_default_nfe()}, speed={_default_speed()}, voices={voices_root()})",
        flush=True,
    )
    threading.Thread(target=_warmup, name="warmup", daemon=True).start()
    threading.Thread(target=_idle_watch, name="idle-watch", daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()

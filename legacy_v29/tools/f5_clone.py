# -*- coding: utf-8 -*-
"""F5-TTS 本地克隆引擎（GPU bf16/fp16 + 参考音频张量/梅尔特征一次性缓存 + 内存直出 WAV）。

用小狗的参考录音（ref_voice）把任意中文文本合成克隆音色。
可命令行调用，也可被本地 TTS 服务 import 后调用 ``synth_bytes()`` / ``synth()``。

依赖：voice-clone-env（torch + f5_tts + vocos + soundfile）。
权重：.voice_cache/f5/ 或本机 HuggingFace 离线缓存。
"""
from __future__ import annotations

import argparse
import contextlib
import io
import os
import sys
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

import torch  # noqa: E402


def _patch_torchaudio() -> None:
    """用 soundfile 顶替 torchaudio.load，绕开 Windows 下 torchcodec DLL 缺失问题。"""
    import types

    def _load(path, *a, **k):
        import soundfile as sf

        data, sr = sf.read(path, dtype="float32", always_2d=True)  # (T, C)
        return torch.from_numpy(data.T).contiguous(), sr

    try:
        import torchaudio

        torchaudio.load = _load
        print("[f5] torchaudio.load 已用 soundfile 顶替（绕开 torchcodec）", flush=True)
        return
    except Exception as exc:
        print(f"[f5] torchaudio 不可用（{exc}），装一个最小替身", flush=True)

    mod = types.ModuleType("torchaudio")
    mod.load = _load
    mod.__version__ = "0.0-shim"
    sys.modules["torchaudio"] = mod


_patch_torchaudio()

APP_DIR = Path(__file__).resolve().parent.parent


def _resolve_cache_dir() -> Path:
    env_cache = (os.environ.get("F5_CACHE_DIR") or "").strip()
    if env_cache:
        return Path(env_cache).expanduser().resolve()
    env_voices = (os.environ.get("PUPPY_VOICES_DIR") or "").strip()
    if env_voices:
        return Path(env_voices).expanduser().resolve().parent / ".voice_cache"
    return APP_DIR / ".voice_cache"


CACHE = _resolve_cache_dir()
F5_DIR = CACHE / "f5"
CKPT = F5_DIR / "F5TTS_v1_Base" / "model_1250000.safetensors"
VOCOS_DIR = F5_DIR / "vocos"
REF_AUDIO = CACHE / "ref_clean.wav"
REF_TEXT_FILE = CACHE / "ref_text.txt"

DEFAULT_NFE = 12
DEFAULT_SPEED = 1.15
TARGET_SAMPLE_RATE = 24000
HOP_LENGTH = 256
TARGET_RMS = 0.1


def _fallback_ref() -> Path:
    """参考音频的兜底位置：F5_REF_WAV > 外置 PUPPY_VOICES_DIR > 音色档案里的 ref.wav。"""
    raw = (os.environ.get("F5_REF_WAV") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_absolute() else APP_DIR / p
    env_voices = (os.environ.get("PUPPY_VOICES_DIR") or "").strip()
    if env_voices:
        ext_ref = Path(env_voices).expanduser().resolve() / "profiles" / "小狗" / "ref.wav"
        if ext_ref.is_file():
            return ext_ref
    return APP_DIR / "voices" / "profiles" / "小狗" / "ref.wav"


REF_FALLBACK = _fallback_ref()

DEVICE = "cuda" if torch.cuda.is_available() else "cpu"


def _resolve_dtype() -> torch.dtype:
    """GPU 优先使用 bf16（不支持则回退 fp16），CPU 使用 fp32。"""
    if DEVICE != "cuda":
        return torch.float32
    raw = (os.environ.get("F5_DTYPE") or "").strip().lower()
    if raw in ("fp32", "float32"):
        return torch.float32
    if raw in ("fp16", "float16"):
        return torch.float16
    if raw in ("bf16", "bfloat16"):
        return torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    if (os.environ.get("F5_FP16") or "").strip() == "1":
        return torch.float16
    return torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16


DTYPE: torch.dtype = _resolve_dtype()

if DEVICE == "cuda":
    try:
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        torch.backends.cudnn.benchmark = True
    except Exception:
        pass
else:
    try:
        _default_threads = min(4, max(1, (os.cpu_count() or 2) // 2))
        _threads = int(os.environ.get("F5_THREADS") or _default_threads)
        if _threads > 0:
            torch.set_num_threads(_threads)
    except (ValueError, RuntimeError):
        pass


def _model_cls():
    from hydra.utils import get_class
    from importlib.resources import files
    from omegaconf import OmegaConf

    model = "F5TTS_v1_Base"
    model_cfg = OmegaConf.load(str(files("f5_tts").joinpath(f"configs/{model}.yaml")))
    cls = get_class(f"f5_tts.model.{model_cfg.model.backbone}")
    return cls, model_cfg.model.arch, model_cfg


def _ref_audio() -> str:
    """参考音频：优先按「音色身份证」取，保证是小狗自己那条声线。"""
    try:
        _here = os.path.dirname(os.path.abspath(__file__))
        if _here not in sys.path:
            sys.path.insert(0, _here)
        from voice_identity import resolve

        return resolve()["ref_audio"]
    except Exception:
        pass
    for p in (REF_AUDIO, REF_FALLBACK):
        if p.exists():
            return str(p)
    raise FileNotFoundError(
        "找不到参考音频，也没有可用的音色身份证"
        f"（查过：{REF_AUDIO}、{REF_FALLBACK}）"
    )


def _ref_text() -> str:
    """参考文本同样以身份证为准。"""
    try:
        _here = os.path.dirname(os.path.abspath(__file__))
        if _here not in sys.path:
            sys.path.insert(0, _here)
        from voice_identity import resolve

        t = (resolve().get("ref_text") or "").strip()
        if t:
            return t
    except Exception:
        pass
    if REF_TEXT_FILE.exists():
        t = REF_TEXT_FILE.read_text(encoding="utf-8").strip()
        if t:
            return t
    return "主要是实属大瓜，以后可以解释了。"


# 惰性加载：服务常驻时只加载一次（同时保持 _ENGINE 别名兼容空闲卸载逻辑）
_engine: tuple[Any, Any] | None = None
_ENGINE: tuple[Any, Any] | None = None
_engine_meta: dict[str, Any] = {
    "device": DEVICE,
    "model_dtype": str(DTYPE).replace("torch.", ""),
    "vocoder_dtype": "float32",
    "torch_version": torch.__version__,
    "cuda_version": getattr(torch.version, "cuda", None) or "",
    "bf16_supported": bool(torch.cuda.is_available() and torch.cuda.is_bf16_supported()),
}


def engine_info() -> dict[str, Any]:
    return dict(_engine_meta)


def unload_engine() -> None:
    """空闲时释放模型、声码器与参考特征张量缓存。"""
    global _engine, _ENGINE
    _engine = None
    _ENGINE = None
    _ref_bundle_cache.clear()
    if DEVICE == "cuda":
        try:
            torch.cuda.empty_cache()
        except Exception:
            pass


def _load_engine():
    global _engine, _ENGINE
    if _engine is not None:
        return _engine

    from f5_tts.infer.utils_infer import load_model, load_vocoder

    cls, arch, _model_cfg = _model_cls()
    t0 = time.time()
    ckpt_path = str(CKPT)
    if not CKPT.is_file():
        try:
            from huggingface_hub import hf_hub_download

            try:
                ckpt_path = hf_hub_download(
                    "SWivid/F5-TTS",
                    "F5TTS_v1_Base/model_1250000.safetensors",
                    local_files_only=True,
                )
            except Exception:
                ckpt_path = hf_hub_download(
                    "SWivid/F5-TTS",
                    "F5TTS_v1_Base/model_1250000.safetensors",
                )
        except Exception:
            from cached_path import cached_path

            ckpt_path = str(cached_path("hf://SWivid/F5-TTS/F5TTS_v1_Base/model_1250000.safetensors"))

    print(f"[f5] 加载模型 {Path(ckpt_path).name} @ {DEVICE} (target_dtype={DTYPE}) ...", flush=True)
    model = load_model(
        cls,
        arch,
        ckpt_path,
        mel_spec_type="vocos",
        vocab_file="",
        device=DEVICE,
    )
    model = model.eval().to(device=DEVICE, dtype=DTYPE)
    # MelSpec STFT 窗/滤波器组保持在 DEVICE 上，确保在线/预计算梅尔提取稳定
    if hasattr(model, "mel_spec"):
        model.mel_spec = model.mel_spec.to(device=DEVICE, dtype=torch.float32)

    vocos_local: Path | None = VOCOS_DIR if (VOCOS_DIR / "config.yaml").is_file() else None
    if vocos_local is None:
        try:
            from huggingface_hub import hf_hub_download

            cfg_p = Path(hf_hub_download("charactr/vocos-mel-24khz", "config.yaml", local_files_only=True))
            bin_p = Path(hf_hub_download("charactr/vocos-mel-24khz", "pytorch_model.bin", local_files_only=True))
            if cfg_p.is_file() and bin_p.is_file():
                vocos_local = cfg_p.parent
        except Exception:
            vocos_local = None

    if vocos_local is not None:
        print(f"[f5] 加载声码器 vocos（离线直载）@ {vocos_local} ...", flush=True)
        vocoder = load_vocoder(
            vocoder_name="vocos",
            is_local=True,
            local_path=str(vocos_local),
            device=DEVICE,
        )
    else:
        print(f"[f5] 加载声码器 vocos（镜像下载）@ {DEVICE} ...", flush=True)
        vocoder = load_vocoder(
            vocoder_name="vocos",
            is_local=False,
            device=DEVICE,
        )
    vocoder = vocoder.eval().to(device=DEVICE)

    m_param = next(model.parameters())
    v_param = next(vocoder.parameters())
    _engine_meta.update(
        {
            "device": str(m_param.device),
            "model_dtype": str(m_param.dtype).replace("torch.", ""),
            "vocoder_device": str(v_param.device),
            "vocoder_dtype": str(v_param.dtype).replace("torch.", ""),
        }
    )
    print(
        f"[f5] 引擎就绪，耗时 {time.time() - t0:.1f}s "
        f"(model={m_param.device}/{m_param.dtype}, vocoder={v_param.device}/{v_param.dtype})",
        flush=True,
    )
    _engine = (model, vocoder)
    _ENGINE = _engine
    return _engine


_prep_cache: dict[tuple, tuple[str, str]] = {}
_ref_bundle_cache: dict[tuple, dict[str, Any]] = {}


def _ref_cache_key(ref_audio: str, ref_text: str) -> tuple:
    try:
        return (str(Path(ref_audio).resolve()), ref_text, int(os.path.getmtime(ref_audio)))
    except OSError:
        return (str(ref_audio), ref_text)


def _trim(audio, top_db: float = 40.0):
    """裁掉首尾静音（按能量阈值）。"""
    import numpy as np

    if audio is None or len(audio) == 0:
        return audio
    a = np.asarray(audio)
    if a.ndim > 1:
        a = a.mean(axis=1)
    ref = float(np.max(np.abs(a))) + 1e-9
    db = 20.0 * np.log10(np.maximum(np.abs(a), 1e-9) / ref)
    mask = db > -top_db
    idx = np.where(mask)[0]
    if len(idx) == 0:
        return audio
    return audio[idx[0] : idx[-1] + 1]


def _resample_linear_np(wave_1d, src_sr: int, dst_sr: int):
    import numpy as np

    if src_sr == dst_sr or len(wave_1d) == 0:
        return wave_1d.astype(np.float32, copy=False)
    dst_len = max(1, int(round(len(wave_1d) * float(dst_sr) / float(src_sr))))
    x_old = np.linspace(0.0, 1.0, num=len(wave_1d), dtype=np.float64)
    x_new = np.linspace(0.0, 1.0, num=dst_len, dtype=np.float64)
    return np.interp(x_new, x_old, wave_1d).astype(np.float32)


def _build_ref_bundle(
    ref_audio_clean: str,
    ref_text_clean: str,
    model: Any | None = None,
) -> dict[str, Any]:
    """一次性加载参考音频、裁切边缘静音、归一化并预计算 GPU 梅尔特征张量。"""
    import numpy as np
    import soundfile as sf

    data, sr = sf.read(ref_audio_clean, dtype="float32", always_2d=True)
    mono = data.mean(axis=1) if data.shape[1] > 1 else data[:, 0]
    mono = _trim(mono, top_db=38.0)
    # 末尾补 40ms 柔和缓冲，防止参考尾音截断影响克隆衔接
    pad_samples = int(sr * 0.04)
    if pad_samples > 0:
        mono = np.concatenate([mono, np.zeros(pad_samples, dtype=np.float32)])
    if sr != TARGET_SAMPLE_RATE:
        mono = _resample_linear_np(mono, sr, TARGET_SAMPLE_RATE)
        sr = TARGET_SAMPLE_RATE

    audio_t = torch.from_numpy(np.ascontiguousarray(mono, dtype=np.float32)).unsqueeze(0)
    rms = float(torch.sqrt(torch.mean(torch.square(audio_t))).item())
    if rms > 1e-8 and rms < TARGET_RMS:
        audio_t = audio_t * (TARGET_RMS / rms)
    audio_dev = audio_t.to(device=DEVICE, dtype=torch.float32)

    ref_text_norm = ref_text_clean
    if ref_text_norm and len(ref_text_norm[-1].encode("utf-8")) == 1:
        ref_text_norm = ref_text_norm + " "

    ref_mel = None
    ref_audio_len = int(audio_dev.shape[-1] // HOP_LENGTH)
    if model is not None:
        with torch.inference_mode():
            mel = model.mel_spec(audio_dev).permute(0, 2, 1)
            ref_mel = mel.to(device=DEVICE, dtype=next(model.parameters()).dtype).contiguous()
            ref_audio_len = int(ref_mel.shape[1])

    return {
        "ref_audio_clean": ref_audio_clean,
        "ref_text_clean": ref_text_norm,
        "ref_text_bytes": max(1, len(ref_text_norm.encode("utf-8"))),
        "ref_audio_tensor": audio_dev,
        "ref_mel": ref_mel,
        "ref_audio_len": ref_audio_len,
        "ref_rms": rms,
        "ref_seconds": round(float(audio_dev.shape[-1]) / float(TARGET_SAMPLE_RATE), 3),
    }


def _prep_ref(ref_audio: str, ref_text: str, preprocess=None) -> tuple[str, str]:
    """参考音频预处理与 GPU 特征张量一次性缓存（按 路径+文本+修改时间）。"""
    key = _ref_cache_key(ref_audio, ref_text)
    hit = _prep_cache.get(key)
    if hit is None:
        if preprocess is None:
            from f5_tts.infer.utils_infer import preprocess_ref_audio_text

            preprocess = preprocess_ref_audio_text
        hit = preprocess(ref_audio, ref_text, show_info=lambda *a, **k: None)
        _prep_cache.clear()
        _prep_cache[key] = hit
        _ref_bundle_cache.clear()
        print(f"[f5] 参考音频已固化缓存：{Path(ref_audio).name}", flush=True)

    # 若模型已加载，立刻把参考音频张量与梅尔特征一并驻留显存，避免首次 /tts 现算
    if key not in _ref_bundle_cache:
        model = _engine[0] if _engine is not None else None
        bundle = _build_ref_bundle(hit[0], hit[1], model=model)
        _ref_bundle_cache[key] = bundle
        print(
            f"[f5] 参考特征张量已驻留 {DEVICE}：{Path(ref_audio).name} "
            f"({bundle['ref_seconds']:.2f}s, frames={bundle['ref_audio_len']}, mel_cached={bundle['ref_mel'] is not None})",
            flush=True,
        )
    elif _engine is not None and _ref_bundle_cache[key].get("ref_mel") is None:
        model = _engine[0]
        bundle = _ref_bundle_cache[key]
        with torch.inference_mode():
            mel = model.mel_spec(bundle["ref_audio_tensor"]).permute(0, 2, 1)
            bundle["ref_mel"] = mel.to(device=DEVICE, dtype=next(model.parameters()).dtype).contiguous()
            bundle["ref_audio_len"] = int(bundle["ref_mel"].shape[1])

    return hit


def _get_ref_bundle(ref_audio: str, ref_text: str, model: Any) -> dict[str, Any]:
    key = _ref_cache_key(ref_audio, ref_text)
    bundle = _ref_bundle_cache.get(key)
    if bundle is None or bundle.get("ref_mel") is None:
        _prep_ref(ref_audio, ref_text)
        bundle = _ref_bundle_cache[key]
        if bundle.get("ref_mel") is None:
            with torch.inference_mode():
                mel = model.mel_spec(bundle["ref_audio_tensor"]).permute(0, 2, 1)
                bundle["ref_mel"] = mel.to(device=DEVICE, dtype=next(model.parameters()).dtype).contiguous()
                bundle["ref_audio_len"] = int(bundle["ref_mel"].shape[1])
    return bundle


def _encode_wav_bytes(audio_np, sr: int = TARGET_SAMPLE_RATE) -> bytes:
    """直接在内存编码 16-bit PCM WAV，避免磁盘临时文件往返开销。"""
    import numpy as np
    import soundfile as sf

    buf = io.BytesIO()
    arr = np.asarray(audio_np, dtype=np.float32)
    arr = np.clip(arr, -1.0, 1.0)
    sf.write(buf, arr, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _autocast_ctx():
    if DEVICE == "cuda" and DTYPE in (torch.bfloat16, torch.float16):
        return torch.autocast("cuda", dtype=DTYPE)
    return contextlib.nullcontext()


def synth_bytes(
    text: str,
    speed: float = DEFAULT_SPEED,
    nfe: int = DEFAULT_NFE,
    cfg_strength: float = 2.0,
    seed: int = 20261025,
    ref_audio: str | None = None,
    ref_text: str | None = None,
) -> tuple[bytes, float, dict[str, float]]:
    """纯内存极速合成，返回 (wav_bytes, duration_s, timings_ms)。

    全程复用预缓存的 GPU 参考梅尔张量，在 torch.inference_mode() + bf16/fp16 autocast 下推理，
    无磁盘读参考音、无写盘中转。
    """
    from f5_tts.model.utils import convert_char_to_pinyin

    text = (text or "").strip()
    if not text:
        raise ValueError("空文本")

    t_all = time.perf_counter()
    model, vocoder = _load_engine()
    ref_audio = ref_audio or _ref_audio()
    ref_text = ref_text or _ref_text()

    t_ref0 = time.perf_counter()
    bundle = _get_ref_bundle(ref_audio, ref_text, model)
    ref_prep_ms = (time.perf_counter() - t_ref0) * 1000.0

    ref_mel = bundle["ref_mel"]
    ref_audio_len = int(bundle["ref_audio_len"])
    ref_text_clean = str(bundle["ref_text_clean"])
    ref_text_bytes = int(bundle["ref_text_bytes"])
    ref_rms = float(bundle["ref_rms"])

    local_speed = max(0.6, min(2.0, float(speed or DEFAULT_SPEED)))
    nfe_steps = max(2, min(32, int(nfe or DEFAULT_NFE)))

    gen_text_bytes = max(1, len(text.encode("utf-8")))
    final_text_list = convert_char_to_pinyin([ref_text_clean + text])
    duration = ref_audio_len + max(8, int(ref_audio_len / ref_text_bytes * gen_text_bytes / local_speed))

    if seed is not None:
        torch.manual_seed(int(seed))
        if DEVICE == "cuda":
            torch.cuda.manual_seed(int(seed))

    if DEVICE == "cuda":
        torch.cuda.synchronize()
    t_mod0 = time.perf_counter()
    with torch.inference_mode():
        with _autocast_ctx():
            generated, _ = model.sample(
                cond=ref_mel,
                text=final_text_list,
                duration=duration,
                steps=nfe_steps,
                cfg_strength=cfg_strength,
                sway_sampling_coef=-1.0,
            )
        del _
        if DEVICE == "cuda":
            torch.cuda.synchronize()
        model_ms = (time.perf_counter() - t_mod0) * 1000.0

        t_voc0 = time.perf_counter()
        generated_mel = generated[:, ref_audio_len:, :].to(torch.float32).permute(0, 2, 1)
        generated_wave = vocoder.decode(generated_mel)
        if 1e-8 < ref_rms < TARGET_RMS:
            generated_wave = generated_wave * (ref_rms / TARGET_RMS)
        if DEVICE == "cuda":
            torch.cuda.synchronize()
        vocoder_ms = (time.perf_counter() - t_voc0) * 1000.0
        audio_np = generated_wave.squeeze().float().cpu().numpy()

    t_wav0 = time.perf_counter()
    audio_np = _trim(audio_np)
    wav_bytes = _encode_wav_bytes(audio_np, TARGET_SAMPLE_RATE)
    wav_ms = (time.perf_counter() - t_wav0) * 1000.0
    total_ms = (time.perf_counter() - t_all) * 1000.0
    duration_s = float(len(audio_np)) / float(TARGET_SAMPLE_RATE) if len(audio_np) > 0 else 0.0

    timings = {
        "ref_prep_ms": round(ref_prep_ms, 2),
        "model_ms": round(model_ms, 2),
        "vocoder_ms": round(vocoder_ms, 2),
        "wav_ms": round(wav_ms, 2),
        "total_ms": round(total_ms, 2),
    }
    return wav_bytes, duration_s, timings


def warmup_kernels(
    ref_audio: str | None = None,
    ref_text: str | None = None,
    speed: float = DEFAULT_SPEED,
) -> dict[str, float]:
    """启动预热：跑极短 2 步热身句触发 CUDA kernel 预编译，避免首句撞冷启动。"""
    _wav, _dur, timings = synth_bytes(
        "你好。",
        speed=speed,
        nfe=2,
        seed=20261025,
        ref_audio=ref_audio,
        ref_text=ref_text,
    )
    print(
        f"[f5] CUDA kernel 预编译热身完成：total={timings['total_ms']:.0f}ms "
        f"(model={timings['model_ms']:.0f}ms, vocoder={timings['vocoder_ms']:.0f}ms)",
        flush=True,
    )
    return timings


def synth(
    text: str,
    speed: float = DEFAULT_SPEED,
    nfe: int = DEFAULT_NFE,
    cfg_strength: float = 2.0,
    out: str | None = None,
    seed: int = 20261025,
    ref_audio: str | None = None,
    ref_text: str | None = None,
) -> str:
    """合成一句并落盘，返回输出 wav 路径（兼容旧调用方与命令行）。"""
    wav_bytes, dur_s, timings = synth_bytes(
        text,
        speed=speed,
        nfe=nfe,
        cfg_strength=cfg_strength,
        seed=seed,
        ref_audio=ref_audio,
        ref_text=ref_text,
    )
    out_path = out or str(APP_DIR / "试听" / "试.wav")
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_bytes(wav_bytes)
    print(
        f"[f5] 合成「{text[:20]}」→ {out_path}"
        f"（{timings['total_ms']/1000:.2f}s，{dur_s:.2f}s 音频，nfe={nfe}，speed={speed}）",
        flush=True,
    )
    return out_path


def main(argv=None):
    ap = argparse.ArgumentParser(description="F5-TTS 克隆合成一句")
    ap.add_argument("text", help="要合成的文本")
    ap.add_argument("-o", "--out", default=None, help="输出 wav 路径")
    ap.add_argument("--speed", type=float, default=DEFAULT_SPEED)
    ap.add_argument("--nfe", type=int, default=DEFAULT_NFE)
    ap.add_argument("--cfg", type=float, default=2.0)
    ap.add_argument("--seed", type=int, default=20261025)
    args = ap.parse_args(argv)
    print(synth(args.text, args.speed, args.nfe, args.cfg, args.out, args.seed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

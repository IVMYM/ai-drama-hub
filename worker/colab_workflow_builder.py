"""Colab / Pro 内置 ComfyUI 节点图构建器（Flux+PuLID & Wan 2.2 14B/5B I2V）。

在 WORKFLOW_MODE=builtin-auto（或 builtin-wan22）时由 comfy_worker.py 调用：
- 若 workflows/flux_image.json 或 workflows/wan_video.json 存在，优先走用户导出的 JSON；
- 否则直接使用已验证的 ComfyUI 核心节点 API 图，实现开箱即用。
"""

from __future__ import annotations

import os
import struct
from pathlib import Path
from typing import Callable, Optional

UploadFn = Callable[[str, bytes], str]
DownloadFn = Callable[[str], bytes]

DEFAULT_WAN_NEGATIVE = (
    "色调艳丽，过曝，静态，细节模糊不清，字幕，风格，作品，画作，画面，静止，"
    "整体发灰，最差质量，低质量，JPEG压缩残留，丑陋的，残缺的，多余的手指，"
    "画得不好的手部，画得不好的脸部，畸形的，毁容的，形态畸形的肢体，手指融合，"
    "静止不动的画面，杂乱的背景，三条腿，背景人很多，倒着走"
)


def _probe_image_dims(data: bytes) -> Optional[tuple[int, int]]:
    """不依赖第三方库探测 PNG/JPEG 宽高，用于自动匹配横屏/竖屏视频分辨率。"""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        if w > 0 and h > 0:
            return int(w), int(h)
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3):
                h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                if w > 0 and h > 0:
                    return int(w), int(h)
                return None
            if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
                i += 2
                continue
            seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
            if seg_len < 2:
                break
            i += 2 + seg_len
    return None


def pick_wan_resolution(
    img_bytes: bytes,
    *,
    variant: str = "14b",
) -> tuple[int, int]:
    """根据首帧长宽比自动选择对齐 16 像素的 Wan 2.2 推荐分辨率。"""
    override = os.getenv("WAN_VIDEO_SIZE", "").strip().lower()
    if "x" in override:
        w_s, h_s = override.split("x", 1)
        w = max(256, (int(w_s) // 16) * 16)
        h = max(256, (int(h_s) // 16) * 16)
        return w, h

    dims = _probe_image_dims(img_bytes)
    if dims is None:
        return (704, 1280) if variant == "5b" else (480, 832)

    src_w, src_h = dims
    if variant == "5b":
        if src_h > src_w * 1.15:
            return 704, 1280
        if src_w > src_h * 1.15:
            return 1280, 704
        return 896, 896

    # 14B 推荐 480p 档（L4/A100 兼顾速度与画质）或环境变量开启 720p
    use_hd = os.getenv("WAN_HD", "").strip().lower() in {"1", "true", "yes"}
    if src_h > src_w * 1.15:
        return (720, 1280) if use_hd else (480, 832)
    if src_w > src_h * 1.15:
        return (1280, 720) if use_hd else (832, 480)
    return (768, 768) if use_hd else (640, 640)


def wan_frame_count(duration_sec: int | float, fps: int = 16) -> int:
    """Wan 3D VAE 时间步长为 4x+1，严格对齐到 (4*n)+1 避免静默截帧。"""
    raw = max(17, int(round(float(duration_sec) * fps)))
    n = max(4, round((raw - 1) / 4))
    frames = 4 * n + 1
    return min(161, frames)


def detect_wan_variant(models_dir: Optional[Path] = None) -> str:
    env_var = os.getenv("WAN_VARIANT", "auto").strip().lower()
    if env_var in {"14b", "5b"}:
        return env_var
    if models_dir is None:
        models_dir = Path(os.getenv("COMFY_MODELS_DIR", "/tmp/ComfyUI/models"))
    diff = models_dir / "diffusion_models"
    high = diff / os.getenv(
        "WAN_14B_HIGH_MODEL",
        "wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors",
    )
    low = diff / os.getenv(
        "WAN_14B_LOW_MODEL",
        "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors",
    )
    five_b = diff / os.getenv("WAN_5B_MODEL", "wan2.2_ti2v_5B_fp16.safetensors")
    if high.is_file() and low.is_file():
        return "14b"
    if five_b.is_file():
        return "5b"
    return "14b"


def build_wan22_i2v_workflow(
    task: dict,
    upload_image: UploadFn,
    download_bytes: DownloadFn,
    *,
    variant: Optional[str] = None,
) -> dict:
    """构建 ComfyUI 原生节点 Wan 2.2 图生视频 API 图（支持 14B 双专家与 5B TI2V）。"""
    params = task["params"]
    img_bytes = download_bytes(params["image_url"])
    img_name = f"{task['task_id']}_init.png"
    stored_name = upload_image(img_name, img_bytes)

    chosen = variant or detect_wan_variant()
    if chosen not in {"14b", "5b"}:
        chosen = "14b"

    width, height = pick_wan_resolution(img_bytes, variant=chosen)
    duration_sec = int(params.get("duration_sec") or 5)
    prompt = (params.get("prompt") or "").strip() or "smooth cinematic motion, natural movement"
    seed = int(params.get("seed") or 42)
    clip_name = os.getenv("WAN_CLIP_MODEL", "umt5_xxl_fp8_e4m3fn_scaled.safetensors")

    if chosen == "5b":
        fps = 24
        length = wan_frame_count(duration_sec, fps=fps)
        unet_name = os.getenv("WAN_5B_MODEL", "wan2.2_ti2v_5B_fp16.safetensors")
        vae_name = os.getenv("WAN_5B_VAE", "wan2.2_vae.safetensors")
        return {
            "1": {
                "class_type": "UNETLoader",
                "inputs": {"unet_name": unet_name, "weight_dtype": "default"},
            },
            "2": {
                "class_type": "CLIPLoader",
                "inputs": {"clip_name": clip_name, "type": "wan"},
            },
            "3": {
                "class_type": "VAELoader",
                "inputs": {"vae_name": vae_name},
            },
            "4": {
                "class_type": "LoadImage",
                "inputs": {"image": stored_name},
            },
            "5": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": prompt, "clip": ["2", 0]},
            },
            "6": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": DEFAULT_WAN_NEGATIVE, "clip": ["2", 0]},
            },
            "7": {
                "class_type": "Wan22ImageToVideoLatent",
                "inputs": {
                    "vae": ["3", 0],
                    "start_image": ["4", 0],
                    "width": width,
                    "height": height,
                    "length": length,
                    "batch_size": 1,
                },
            },
            "8": {
                "class_type": "ModelSamplingSD3",
                "inputs": {"model": ["1", 0], "shift": 8.0},
            },
            "9": {
                "class_type": "KSampler",
                "inputs": {
                    "model": ["8", 0],
                    "positive": ["5", 0],
                    "negative": ["6", 0],
                    "latent_image": ["7", 0],
                    "seed": seed,
                    "steps": 20,
                    "cfg": 5.0,
                    "sampler_name": "uni_pc",
                    "scheduler": "simple",
                    "denoise": 1.0,
                },
            },
            "10": {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["9", 0], "vae": ["3", 0]},
            },
            "11": {
                "class_type": "CreateVideo",
                "inputs": {"images": ["10", 0], "fps": float(fps)},
            },
            "12": {
                "class_type": "SaveVideo",
                "inputs": {
                    "video": ["11", 0],
                    "filename_prefix": f"video/{task['task_id']}",
                    "format": "mp4",
                },
            },
        }

    # 默认 14B 双专家 FP8 流程
    fps = 16
    length = wan_frame_count(duration_sec, fps=fps)
    high_name = os.getenv(
        "WAN_14B_HIGH_MODEL",
        "wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors",
    )
    low_name = os.getenv(
        "WAN_14B_LOW_MODEL",
        "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors",
    )
    vae_name = os.getenv("WAN_14B_VAE", "wan_2.1_vae.safetensors")

    return {
        "1": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": high_name, "weight_dtype": "fp8_e4m3fn"},
        },
        "2": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": low_name, "weight_dtype": "fp8_e4m3fn"},
        },
        "3": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": clip_name, "type": "wan"},
        },
        "4": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": vae_name},
        },
        "5": {
            "class_type": "LoadImage",
            "inputs": {"image": stored_name},
        },
        "6": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": prompt, "clip": ["3", 0]},
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": DEFAULT_WAN_NEGATIVE, "clip": ["3", 0]},
        },
        "8": {
            "class_type": "WanImageToVideo",
            "inputs": {
                "positive": ["6", 0],
                "negative": ["7", 0],
                "vae": ["4", 0],
                "start_image": ["5", 0],
                "width": width,
                "height": height,
                "length": length,
                "batch_size": 1,
            },
        },
        "9": {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["1", 0],
                "positive": ["8", 0],
                "negative": ["8", 1],
                "latent_image": ["8", 2],
                "add_noise": "enable",
                "noise_seed": seed,
                "steps": 20,
                "cfg": 3.5,
                "sampler_name": "euler",
                "scheduler": "simple",
                "start_at_step": 0,
                "end_at_step": 10,
                "return_with_leftover_noise": "enable",
            },
        },
        "10": {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["2", 0],
                "positive": ["8", 0],
                "negative": ["8", 1],
                "latent_image": ["9", 0],
                "add_noise": "disable",
                "noise_seed": seed,
                "steps": 20,
                "cfg": 3.5,
                "sampler_name": "euler",
                "scheduler": "simple",
                "start_at_step": 10,
                "end_at_step": 20,
                "return_with_leftover_noise": "disable",
            },
        },
        "11": {
            "class_type": "VAEDecodeTiled",
            "inputs": {
                "samples": ["10", 0],
                "vae": ["4", 0],
                "tile_size": 256,
                "overlap": 64,
                "temporal_size": 64,
                "temporal_overlap": 8,
            },
        },
        "12": {
            "class_type": "CreateVideo",
            "inputs": {"images": ["11", 0], "fps": float(fps)},
        },
        "13": {
            "class_type": "SaveVideo",
            "inputs": {
                "video": ["12", 0],
                "filename_prefix": f"video/{task['task_id']}",
                "format": "mp4",
            },
        },
    }

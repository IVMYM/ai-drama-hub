"""Kaggle 内置 Flux.1-dev FP8 + 可选 PuLID 锁脸工作流。

仅在 ``WORKFLOW_MODE=builtin-flux-pulid`` 时由 comfy_worker.py 调用。
这份节点图来自 Gemini 分享里的 Kaggle 一键脚本，对应 Cell 1 安装的
``flux1-dev-fp8.safetensors``、``pulid_flux_v0.9.1.safetensors`` 与
``ComfyUI_PuLID_Flux_ll``。仓库不把它当作通用 JSON 工作流分发：
非 Kaggle 环境请继续从 ComfyUI 导出 ``workflows/flux_image.json``。
"""

from __future__ import annotations

from typing import Callable

UploadFn = Callable[[str, bytes], str]


def build_flux_workflow(task: dict, upload_image: UploadFn, download_bytes: Callable[[str], bytes]) -> dict:
    """按是否传入 ref_image_url 动态组装纯 Flux 或 PuLID 锁脸工作流。"""
    params = task["params"]
    prompt = params["prompt"]
    seed = int(params.get("seed", 42))
    width, height = 1024, 576
    if "x" in str(params.get("size", "")):
        width, height = map(int, params["size"].split("x"))

    wf: dict = {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "flux1-dev-fp8.safetensors"},
        },
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": prompt, "clip": ["1", 1]},
        },
        "3": {
            "class_type": "FluxGuidance",
            "inputs": {"guidance": 3.5, "conditioning": ["2", 0]},
        },
        "4": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "", "clip": ["1", 1]},
        },
        "5": {
            "class_type": "EmptySD3LatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        "6": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 20,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["1", 0],
                "positive": ["3", 0],
                "negative": ["4", 0],
                "latent_image": ["5", 0],
            },
        },
        "7": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["6", 0], "vae": ["1", 2]},
        },
        "8": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": task["task_id"], "images": ["7", 0]},
        },
    }

    ref_url = params.get("ref_image_url")
    if ref_url:
        img_name = f"{task['task_id']}_ref.png"
        img_bytes = download_bytes(ref_url)
        stored_name = upload_image(img_name, img_bytes)
        wf["10"] = {
            "class_type": "LoadImage",
            "inputs": {"image": stored_name},
        }
        wf["11"] = {
            "class_type": "PulidFluxModelLoader",
            "inputs": {"pulid_file": "pulid_flux_v0.9.1.safetensors"},
        }
        wf["12"] = {
            "class_type": "PulidFluxEvaClipLoader",
            "inputs": {},
        }
        wf["13"] = {
            "class_type": "PulidFluxFaceNetLoader",
            "inputs": {"provider": "CUDA"},
        }
        wf["14"] = {
            "class_type": "ApplyPulidFlux",
            "inputs": {
                "model": ["1", 0],
                "pulid_flux": ["11", 0],
                "eva_clip": ["12", 0],
                "face_analysis": ["13", 0],
                "image": ["10", 0],
                "weight": 0.85,
                "start_at": 0.0,
                "end_at": 1.0,
            },
        }
        wf["6"]["inputs"]["model"] = ["14", 0]

    return wf

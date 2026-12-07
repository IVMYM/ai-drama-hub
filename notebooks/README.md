# 算力一键 Notebook

本目录包含两套无公网隧道的主动拉单 Worker Notebook：

- **[colab_studio_worker.ipynb](colab_studio_worker.ipynb)**（推荐 Google One Pro 用户）：挂载 `MyDrive/AI_Studio/` 2TB 模型仓，15~20 秒恢复 `comfyui_snapshot.tar` 预热快照，支持冷热分离加载 **Flux+PuLID**、**Wan 2.2 (14B/5B) I2V**、**Fish Speech (`:18080`)** 以及 `download_worker.py` 离线拉取模型进 Drive。详细教程见 [docs/COLAB_PRO_GUIDE.md](../docs/COLAB_PRO_GUIDE.md)。
- **[kaggle_comfy_worker.ipynb](kaggle_comfy_worker.ipynb)**（Kaggle 免费 T4 x2）：把 ComfyUI 和 Flux.1-dev FP8 + PuLID 装到 `/tmp/ComfyUI`，连接 VPS 批量出图。

---

# Kaggle 一键出图 Notebook

[kaggle_comfy_worker.ipynb](kaggle_comfy_worker.ipynb) 把 Gemini 分享里的三格启动脚本工程化：自动把 ComfyUI 和 Flux.1-dev FP8 + PuLID 装到临时盘，再复用仓库里的 `worker/comfy_worker.py` 连接你的 VPS。

## 使用前

1. 在 Kaggle 右侧面板将 **Accelerator** 设为 `GPU T4 x2`（只有一张也可以，Cell 3 默认只用 GPU 0）。
2. 打开 **Internet: On**。
3. 按顺序运行 3 个 Code Cell。不要跳过 Cell 1。
4. 在 Cell 3 把 `VPS_URL` 和 `WORKER_TOKEN` 改成与网关 `.env` 一致的值。不要使用分享稿里的 `worker-secret-token-123` 或 `api.yourdomain.com`，也不要把真实令牌写回本仓库。

## 三个 Cell 做什么

| Cell | 作用 |
| --- | --- |
| 1 | 安装 `aria2c`，把 ComfyUI 克隆到 `/tmp/ComfyUI`，安装 `ComfyUI_PuLID_Flux_ll` + FaceNet，用 16 线程下载 Flux FP8 整合包和 PuLID 权重 |
| 2 | 克隆（或使用已上传的）本仓库 Worker，安装 `httpx` / `websocket-client` |
| 3 | 以 `--lowvram --force-fp16` 在 `127.0.0.1:8188` 启动 ComfyUI，再前台运行 `comfy_worker.py`（`WORKFLOW_MODE=builtin-flux-pulid`，`CAPABILITIES=image`） |

为什么必须装到 `/tmp`：Kaggle 的 `/kaggle/working` 大约只有 20GB，`flux1-dev-fp8.safetensors`（约 17.2GB）加上 PuLID 和缓存会写爆它；`/tmp` 通常有 50GB 以上。

为什么强制 fp16：Kaggle T4 是 Turing 架构，不支持原生 `bfloat16`，原版 PuLID 节点容易崩溃。

为什么用 `ComfyUI_PuLID_Flux_ll` + FaceNet：避免在 Kaggle 编译 InsightFace 的 C++ 扩展，也避开部分 InsightFace 权重的商用限制。请自行核对 Flux.1-dev 等模型许可证。

## 为何不内嵌第二份 Worker

分享稿的 Cell 2 写了一整份独立的 `comfy_worker.py`。本仓库把它的 **Flux FP8 + 可选 PuLID 动态节点图** 收到 `worker/kaggle_flux_workflow.py`，由已有的 `comfy_worker.py` 在 `WORKFLOW_MODE=builtin-flux-pulid` 时调用。这样 Kaggle 会话无需事先导出 `flux_image.json`（临时环境里本来也没有），同时继续使用网关约定的鉴权头、`X-Worker-Id`、心跳、超时和失败回写。

若 GitHub 克隆失败，可把仓库的 `worker/` 目录做成 Dataset 挂到 Notebook，Cell 2 会优先使用本地副本。

## 双卡 T4 吞吐

Cell 3 默认只用 GPU 0。若加速器选了 `GPU T4 x2`，把 Cell 3 里的 `DUAL_T4 = False` 改成 `True`：

- GPU 0：`CUDA_VISIBLE_DEVICES=0`，ComfyUI 监听 `:8188`，后台跑一个 Worker。
- GPU 1：`CUDA_VISIBLE_DEVICES=1`，ComfyUI 监听 `:8189`，前台再跑一个 Worker（`COMFY_HOST=127.0.0.1:8189`）。

两套实例共用 `/tmp/ComfyUI` 里的同一份模型，无需额外下载。

## 首次锁脸

第一条带 `ref_image_url` 的任务执行时，ComfyUI 会自动把 EVA-CLIP 和 FaceNet 权重下载到缓存，大约 1–2 分钟。心跳线程会续期，任务不会被 VPS 看门狗回收。从第二张起，单张 1024×576 分镜大约 35–50 秒。

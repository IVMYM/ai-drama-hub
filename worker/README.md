# GPU Worker

这些脚本跑在 **Kaggle / Colab / 智算** 机器上。出图 / 出视频先启动本机 ComfyUI API，配音先启动 Fish Speech 或 CosyVoice2，再由 Worker 向 VPS 网关拉任务。

Worker **只访问网关的 FastAPI 端口**，不要把 Redis 或 MinIO 暴露给 GPU 节点。

## 分工建议

| 节点 | 脚本 | `CAPABILITIES` / 后端 | 说明 |
| --- | --- | --- | --- |
| Kaggle | `comfy_worker.py`，可选 `tts_worker.py` | `image`；TTS 为 `fish-speech` 或 `cosyvoice` | 批量分镜图，可选配音。推荐用仓库里的一键 Notebook |
| 智算 | `comfy_worker.py` | `video,image` | 重型 I2V、对口型；显存充足时也可兼出图 |
| Colab | 同上 | `image` 或配音 | 短测试、LoRA 试验、高峰溢出。不要跑长视频 |

## 启动出图 / 出视频 Worker

```bash
cd worker
python3 -m pip install -r requirements.txt
# 先导出 workflows/flux_image.json 与（如需视频）wan_video.json，见 workflows/README.md

export VPS_URL="https://api.example.com"          # 换成你的网关地址
export WORKER_TOKEN="与网关 .env 中相同的令牌"
export COMFY_HOST="127.0.0.1:8188"
export CAPABILITIES="image"                      # 智算改为 video,image
# export WORKFLOW_MODE=json                      # 默认：读取导出的 JSON

python3 comfy_worker.py
```

也可复制 `worker/.env.example` 后用 `set -a; source .env; set +a` 载入。

认证请求头为 `X-Worker-Token`，并额外发送 `X-Worker-Id`，避免看门狗改派后旧节点把别人的任务标记完成。

### Kaggle 内置工作流

在 Kaggle 上请使用 [../notebooks/kaggle_comfy_worker.ipynb](../notebooks/kaggle_comfy_worker.ipynb)，不要再单独粘贴一份分叉 Worker。Notebook 会：

- 把 ComfyUI 和模型装到 `/tmp/ComfyUI`（避免写爆 `/kaggle/working`）；
- 用 `--lowvram --force-fp16` 启动，适配 T4（不支持原生 bf16）；
- 安装 `ComfyUI_PuLID_Flux_ll` + FaceNet，避开 InsightFace 编译；
- 克隆或复用本仓库的 `comfy_worker.py`，并设置 `WORKFLOW_MODE=builtin-flux-pulid`。

内置节点图放在 `kaggle_flux_workflow.py`，只在这种模式下启用：没有 `ref_image_url` 走纯 Flux FP8，有参考图则挂 PuLID 锁脸。这样与常规 JSON 模式共享鉴权、心跳、超时和失败回写，避免维护两套协议。

若选了 `GPU T4 x2`，可按 Notebook 说明再拉起 `:8189` 上的第二套 ComfyUI + Worker，两张卡共用同一份模型文件。

## 启动配音 Worker

先在本机启动官方推理服务：

- Fish Speech：`api_server.py`，默认 `http://127.0.0.1:8080`，接口 `/v1/tts`
- CosyVoice2：官方 FastAPI，默认 `http://127.0.0.1:50000`，接口 `/inference_zero_shot`

然后：

```bash
cd worker
export VPS_URL="https://api.example.com"
export WORKER_TOKEN="与网关 .env 中相同的令牌"
export TTS_BACKEND="fish-speech"     # 或 cosyvoice
# export TTS_API_URL="http://127.0.0.1:8080"   # 可省略；cosyvoice 默认 :50000
# export WORKER_ID="tts-kaggle-a"

python3 tts_worker.py
```

配音 Worker 只声明 `capabilities: ["audio"]`，领取 `queue:audio`。回传 wav 后，网关会用 `ffprobe` 记录精确秒数，供合片按时长锚定。角色参考音频会在内存里做小容量缓存，避免重复下载。

## 心跳与超时

- 领取任务后立即发一次心跳，之后每 30 秒续期。
- 网关若 120 秒（`TASK_HEARTBEAT_TIMEOUT_SEC`）收不到心跳，会把任务重新入队。
- `COMFY_TIMEOUT_SEC`（默认 1800）限制单次 ComfyUI 等待时间；`TTS_TIMEOUT_SEC`（默认 120）限制单次配音。

## 自签证书

仅调试时可设 `WORKER_TLS_VERIFY=false`。生产环境请使用受信任的 HTTPS 证书。

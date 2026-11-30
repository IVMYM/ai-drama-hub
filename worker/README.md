# GPU Worker

这份脚本跑在 **Kaggle / Colab / 智算** 机器上，本机先启动 ComfyUI API，再由 Worker 向 VPS 网关拉任务。

Worker **只访问网关的 FastAPI 端口**，不要把 Redis 或 MinIO 暴露给 GPU 节点。

## 分工建议

| 节点 | `CAPABILITIES` | 说明 |
| --- | --- | --- |
| Kaggle | `image` | 批量分镜图（以及后续路线图中的配音，本仓库尚未实现） |
| 智算 | `video,image` | 重型 I2V、对口型；显存充足时也可兼出图 |
| Colab | `image` | 短测试、LoRA 试验、高峰溢出。不要跑长视频 |

## 启动

```bash
cd worker
python3 -m pip install -r requirements.txt
# 先导出 workflows/flux_image.json 与（如需视频）wan_video.json，见 workflows/README.md

export VPS_URL="https://api.example.com"          # 换成你的网关地址
export WORKER_TOKEN="与网关 .env 中相同的令牌"
export COMFY_HOST="127.0.0.1:8188"
export CAPABILITIES="image"                      # 智算改为 video,image

python3 comfy_worker.py
```

也可复制 `worker/.env.example` 后用 `set -a; source .env; set +a` 载入。

认证请求头为 `X-Worker-Token`，并额外发送 `X-Worker-Id`，避免看门狗改派后旧节点把别人的任务标记完成。

## 心跳与超时

- 领取任务后立即发一次心跳，之后每 30 秒续期。
- 网关若 120 秒（`TASK_HEARTBEAT_TIMEOUT_SEC`）收不到心跳，会把任务重新入队。
- `COMFY_TIMEOUT_SEC`（默认 1800）限制单次 ComfyUI 等待时间，避免 WebSocket 永久卡住。

## 自签证书

仅调试时可设 `WORKER_TLS_VERIFY=false`。生产环境请使用受信任的 HTTPS 证书。

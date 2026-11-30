# AI Drama Hub

自建 AI 短剧控制面：VPS 上的 FastAPI 网关 + Redis 队列 + MinIO 对象存储，对接 Kaggle / 智算 / Colab 上的 ComfyUI 异步 Worker。支持按 `shot_id`（或参数哈希）断点续传，以及 Toonflow 兼容的外部生图 / 生视频接口。

本仓库由 [AI短剧全栈自建工作流方案](https://share.gemini.google/TSH22MPmrENv)（发布于 2026-11-30）中的代码骨架工程化整理而来。VPS **只做调度与存储，不跑推理**。

## 架构

```
Toonflow / curl / 自有脚本
        │  HTTPS（仅 FastAPI）
        ▼
┌──────────────────────────────────────────┐
│  通用 VPS（控制面，24h 在线）              │
│  FastAPI 网关 :8000                      │
│  Redis（内部网络，不对外）                 │
│  MinIO（默认只绑 127.0.0.1，经 HTTPS 反代）│
│  不跑任何 AI 推理                         │
└──────────────┬───────────────────────────┘
               │ Worker 主动 pull / heartbeat / complete
     ┌─────────┼──────────────────┐
     ▼         ▼                  ▼
  智算卡      Kaggle             Colab
  重型 I2V    批量分镜图          短测试 / 溢出
  + 对口型    （后续可加 TTS）    不要跑长视频
```

| 算力节点 | 角色 | 承担任务 | 避坑 |
| --- | --- | --- | --- |
| 通用 VPS | 大脑 + 仓库 | 网关、队列、对象存储、以后的合片 | 不跑推理 |
| 智算 | 重型渲染主力 | Wan I2V、LatentSync / MuseTalk 对口型 | 攒够分镜再集中开机 |
| Kaggle | 免费出图厂 | Flux 分镜图（后续路线图中的 CosyVoice / Fish Speech） | 单镜立刻回传，防 12 小时重置丢文件 |
| Colab | 弹性补位 | 调 LoRA、测工作流、高峰帮出图 | 严禁长耗时视频 |
| 外部 LLM API | 编剧 / 分镜 | DeepSeek、Qwen、Claude 出分镜 JSON | 别用自己的 GPU 跑文本模型 |

## 目录

```
ai-drama-hub/
├── docker-compose.yml
├── .env.example
├── .gitignore
├── README.md
├── vps/
│   ├── Dockerfile
│   ├── requirements.txt
│   └── main.py
└── worker/
    ├── README.md
    ├── requirements.txt
    ├── .env.example
    ├── comfy_worker.py
    └── workflows/
        └── README.md          # flux_image.json / wan_video.json 需自行导出
```

工作流 JSON 不在仓库里。请按 `worker/workflows/README.md` 从 ComfyUI 导出 API Format，不要用手写节点图凑数。

## 配置

1. 复制环境变量模板并填入**你自己的**随机密钥与域名：

   ```bash
   cp .env.example .env
   # 建议：
   #   API_KEY=$(openssl rand -hex 24)
   #   WORKER_TOKEN=$(openssl rand -hex 24)
   #   MINIO_ACCESS_KEY 至少 3 位，MINIO_SECRET_KEY 至少 8 位
   #   PUBLIC_MINIO_URL 指向 Nginx/Caddy 的 HTTPS 地址
   ```

2. 占位符（以 `replace-me` 开头）以及原分享稿里的示例口令会被网关拒绝启动，必须改掉。
3. 将网关端口（默认 `8000`）套上 HTTPS 反代后，供 Toonflow 和 Worker 访问。这是唯一需要打到公网（或 Tailscale / frp）的端口。
4. MinIO 的 `9000` / `9001` **默认绑定 127.0.0.1**。请用 Nginx 或 Caddy 反代到 `PUBLIC_MINIO_URL`，不要把对象存储端口直接暴露在公网上。若 `MINIO_PUBLIC_READ=true`（默认），桶内对象可被持有 URL 的人读取，只放成品，不要放未授权素材。
5. Redis 不映射到宿主机，只出现在 compose 的 `internal` 网络中。

## 启动控制面

在 VPS 上：

```bash
docker compose up -d --build
docker compose ps
curl -s http://127.0.0.1:8000/health
```

健康检查通过后，把 `https://你的网关域名` 配到 Worker 的 `VPS_URL`。Kaggle、Colab、内网智算若访问不到公网 VPS，可用 Tailscale 或 frp，仍然只暴露网关端口。

## 启动 Worker

先在 GPU 机器上启动 ComfyUI API，并导出工作流 JSON，然后：

```bash
cd worker
python3 -m pip install -r requirements.txt

# Kaggle / 批量出图
export VPS_URL="https://api.example.com"
export WORKER_TOKEN="与网关 .env 相同"
export CAPABILITIES="image"
python3 comfy_worker.py

# 智算（图生视频，必要时兼出图）
# export CAPABILITIES="video,image"
```

更完整的说明见 [worker/README.md](worker/README.md)。

## 接入 Toonflow

在 Toonflow 的模型设置中新增一个 OpenAI 兼容图像提供商：

| 项 | 值 |
| --- | --- |
| Base URL | `https://你的网关域名/v1` |
| API Key | `.env` 里的 `API_KEY` |
| Model | `flux-dev-pulid`（或你在请求里自定义的 `model` 字段） |

兼容接口（相对草稿**没有改路径或鉴权方式**）：

- `POST /v1/images/generations`：内部入队，外部长轮询（默认最多 180 秒）后返回同步 JSON。命中缓存时，条目带 `"cached": true`。
- `POST /v1/videos/generations`：立即返回 `task_id`；若直接命中缓存，仍返回草稿约定的 `{"task_id": "cached", "status": "completed", "url": ...}`（额外附带 `result_url` 与 `cached`）。
- `GET /v1/tasks/{task_id}`：查询任务对象。注意缓存命中不会创建真实 `task_id`，用 `"cached"` 去查询会 404，请直接使用返回的 `url`。
- Worker：`POST /worker/pull`、`/worker/heartbeat/{task_id}`、`/worker/complete/{task_id}`、`/worker/fail/{task_id}`。鉴权头为 `X-Worker-Token`。

本地验证断点续传（把地址和密钥换成你的）：

```bash
curl -X POST https://api.example.com/v1/images/generations \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "cyberpunk girl in rain, anime style", "shot_id": "ep01_shot01"}'
```

连续发两次相同请求，第二次应带 `"cached": true` 秒级返回。若要强制重跑，传 `"force_regenerate": true`。

## 缓存键与看门狗

- 若请求带了可用的 `shot_id`（只保留字母、数字、`-`、`_`），对象键为 `images/{shot_id}.png` 或 `videos/{shot_id}.mp4`。
- 否则用 `model + prompt + 其它参数` 的 SHA-256 截断哈希，键为 `images/cache_{digest}.png` 或 `videos/cache_{digest}.mp4`。
- 若 `shot_id` 去掉非法字符后为空，会回退到哈希键（比草稿多了一层保护）。
- Worker 领取任务后立即心跳，之后每 30 秒续期。看门狗同样每 30 秒巡检；超过 120 秒无心跳，任务回到对应队列头部并增加 `retries`。已 `completed` / `failed` 的记录不会被重新入队。

## 分级渲染（方案原文，本仓库尚未自动执行）

不要把 100% 分镜都送去智算跑图生视频：

- 静态 / 过渡 / 心理独白（约 40%）：留给以后的 VPS FFmpeg 做 Ken Burns 推拉摇移。
- 近景对话（约 30%）：只跑 MuseTalk / LatentSync 等对口型，通常比完整 I2V 快。
- 打斗 / 大幅度动作 / 高潮（约 30%）：全量 I2V，且用上一镜尾帧作为下一镜首帧保持连贯。

当前网关只提供出图 / 出视频队列，分级策略要由 Toonflow 侧或你的分镜脚本决定往哪个接口送。

## 合规说明

- **Toonflow** 主仓库为 **AGPL-3.0**。若你修改并对外提供网络服务，开源传染义务可能被触发，发布修改或提供 SaaS 前请自行核对许可证与律师意见。本仓库只是与其对齐的外部 API 适配层，并不能替代你对 Toonflow 源码修改的合规义务。
- **Huobao Drama** 为 **CC BY-NC-SA 4.0**，禁止商用（除非另行取得授权）。适合非商用连载测试或学习二开，不适合直接拿去接商单。
- 生成模型、音色、素材本身还有各自的许可证与肖像权限制，商用前需要单独核查。

## 本轮刻意不做的部分（路线图）

原分享把这些列为「骨架搭好后继续补齐」的实战组件，本仓库**尚未实现**：

1. 适配 Kaggle T4 的一键 Notebook（自动安装 ComfyUI、拉模型、挂 Worker）。
2. CosyVoice / Fish Speech 异步配音队列。
3. FFmpeg 自动合片（按时长对齐、转场、BGM、字幕）以及剪映草稿（如 `pyJianYingDraft`）导出。

此外，ComfyUI 工作流 JSON 需要你自己导出，仓库里只有说明，没有伪造节点图。

## 与分享草稿的差异（修复与消毒，接口契约保持不变）

- 所有密钥、令牌、公网 URL 改为环境变量；`.env.example` 与 compose 中不含真实或「看起来像真的」的口令。启动时拒绝空值、`replace-me*` 占位符，以及草稿里的 `change_me_strong_password` / `sk-toonflow-secret-key` / `worker-secret-token-123`。
- Redis 不发布到公网；compose 使用 `internal` 网络。MinIO 端口默认绑 `127.0.0.1`，文档要求放在 HTTPS 反代后面。
- Redis 开启 AOF；网关 / Redis 带健康检查；增加无鉴权的 `GET /health`。MinIO 启动有重试，避免网关抢跑。
- API Key 使用更严格的 Bearer 解析和 `hmac.compare_digest`；Worker 令牌同样做常量时间比较。
- 请求字段增加长度、URL、分辨率、能力列表等校验。`n > 1` 仍只生成一张图（与草稿实际行为一致），请不要依赖多图。
- 阻塞的 MinIO 调用放到线程里，避免拖死长轮询和看门狗。
- 看门狗忽略已完成 / 失败任务；Worker 增加可选头 `X-Worker-Id`，防止超时改派后旧节点覆盖新结果（不传该头时行为与草稿相同）。
- 完成任务的记录里除 `result_url` 外增加同值的 `url`，方便轮询；视频缓存命中在保留原字段的同时附加 `result_url` 与 `cached`。
- Worker：工作流路径相对脚本目录；能力列表会去掉空白；WebSocket 有总超时；处理 `execution_error`；缺工作流文件或节点编号时给出明确中文错误；回写失败状态时避免二次异常被吞掉却不记录。
- `duration_sec` / `ref_image_url` 不会在未配置节点编号时被写进工作流（原文也没有给出真实节点）。配置方法见 `worker/workflows/README.md`。

## 许可证

本仓库提供的是自行整理的调度骨架，未附带第三方平台源码。集成 Toonflow、Huobao Drama 或各模型权重时，以那些项目自己的许可证为准。

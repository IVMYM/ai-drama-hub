# AI Drama Hub

自建 AI 短剧制作工坊与控制面：**海外 VPS（Web 短剧工坊 + FastAPI 网关 + Redis 队列 + MinIO 存储 + FFmpeg 自动合片 + `google-colab-cli` 多账号调度）** 对接 **Google One Pro（2TB Drive 统一模型仓 + Colab L4/A100/H100 算力）**、Kaggle 与智算节点。支持 LLM 剧本拆解分镜、角色定妆照/音色库、按 `shot_id` 断点续传、Toonflow 兼容接口、异步配音队列、首帧自动接续 Wan 2.2 图生视频，以及整集素材就绪后的 FFmpeg 自动合片。

> 海外 VPS + Google One Pro 完整实战部署教程见 [docs/COLAB_PRO_GUIDE.md](docs/COLAB_PRO_GUIDE.md)。

## 架构

```
浏览器 (Web 短剧工坊 / 油猴入库) & Toonflow
        │  HTTPS（单域名 Caddy 反代 :8000）
        ▼
┌────────────────────────────────────────────────────────┐
│  海外 VPS（控制面，24h 在线，不跑 AI 推理）               │
│  - Web 短剧工坊前端 (/) + /media 流式媒体代理           │
│  - FastAPI 网关 + LLM 剧本拆解 + 自动合片 (FFmpeg)       │
│  - Redis（internal 内网）+ MinIO（回环绑定）             │
│  - google-colab-cli 多账号池调度 (/data/colab_accounts) │
└──────────────┬─────────────────────────────────────────┘
               │ Worker 主动 HTTPS pull（零公网隧道）
     ┌─────────┼───────────────────────┐
     ▼         ▼                       ▼
  Colab Pro   Kaggle / 免费 Colab     免费 Colab / 智算
  L4/A100     Flux+PuLID 出图         离线下载到 Drive
  Wan2.2 I2V  + 可选 Fish Speech      (aria2c 16线程)
     └─────────┴───────────────────────┘
               │ 共享统一模型仓 + 15s 预热快照
               ▼
  Google Drive: MyDrive/AI_Studio/
```

| 算力 / 存储 | 角色 | 承担任务 | 避坑 |
| --- | --- | --- | --- |
| 海外 VPS | 大脑 + Web 工坊 + 合片 | Web 控制台、网关、队列、对象存储、FFmpeg 对齐合片、Colab CLI 调度 | 不跑推理，必须配 HTTPS 反代 |
| Google One Pro | 2TB 模型仓 + 重型算力 | 统一 `MyDrive/AI_Studio/` 存储；L4/A100 跑 Wan 2.2 I2V + 15s 快照秒开 | 不用时及时在控制台停实例省 CCUs |
| 免费 Colab / Kaggle | 免费出图 / 下载厂 | Flux+PuLID 分镜图、Fish Speech 配音、`download_worker` 离线拉模型 | Colab 跑 Fish Speech 避开 `:8080` 改用 `:18080` |
| 外部 LLM API | 编剧 / 分镜 | DeepSeek、Qwen、OpenAI 兼容接口出分镜 JSON | 别用自己的 GPU 跑文本模型 |

## 目录

```
ai-drama-hub/
├── docker-compose.yml
├── Caddyfile.example               # 海外 VPS 单域名自动 HTTPS 反代模板
├── .env.example
├── .gitignore
├── README.md
├── docs/
│   └── COLAB_PRO_GUIDE.md          # 海外 VPS + Google One Pro 整合实战指南
├── notebooks/
│   ├── README.md
│   ├── colab_studio_worker.ipynb   # Google One Pro Colab 一键算力节点（Drive+快照+Wan2.2+Flux）
│   └── kaggle_comfy_worker.ipynb   # Kaggle T4 一键安装 + 挂 Worker
├── scripts/
│   ├── init_drive_structure.py     # 初始化 MyDrive/AI_Studio/ 目录规范
│   ├── colab_snapshot.py           # comfyui_snapshot.tar 15秒秒开与冷热分离装载
│   └── civitai_to_drive.user.js    # Civitai 油猴脚本一键离线入库 Drive
├── vps/
│   ├── Dockerfile                  # Python 3.12 + ffmpeg + 文泉驿黑体 + google-colab-cli
│   ├── requirements.txt
│   ├── main.py                     # 网关 + /media 代理 + Worker 注册表 + 自动接续 I2V
│   ├── runtime.py                  # 共享运行时注册表
│   ├── studio.py                   # Web 短剧工坊 API（LLM 分镜/角色库/批量派单）
│   ├── colab_manager.py            # google-colab-cli 多账号调度 + Drive 离线下载管理
│   ├── assembler.py                # 音画锚定合片引擎（支持 16:9 / 9:16 竖屏）
│   └── static/                     # 内置 Web 短剧制作工坊前端
└── worker/
    ├── README.md
    ├── requirements.txt
    ├── .env.example
    ├── comfy_worker.py             # 支持 json / builtin-flux-pulid / builtin-auto
    ├── colab_workflow_builder.py   # 内置 Wan 2.2 14B/5B I2V 节点图构建器
    ├── download_worker.py          # aria2c 16线程 Drive 离线下载 Worker
    ├── tts_worker.py               # Fish Speech / CosyVoice2
    ├── kaggle_flux_workflow.py     # Kaggle 内置 Flux+PuLID 节点图
    └── workflows/
        └── README.md               # 自定义工作流 JSON 导出说明
```

常规自定义环境的工作流 JSON 可从 ComfyUI 导出 API Format 放入 `worker/workflows/` 或 Google Drive `MyDrive/AI_Studio/workflows/`；而 Kaggle Notebook（`WORKFLOW_MODE=builtin-flux-pulid`）与 Colab Pro Notebook（`WORKFLOW_MODE=builtin-auto`）内置了开箱即用的 Flux+PuLID 与 Wan 2.2 节点图。

## 配置

1. 复制环境变量模板并填入**你自己的**随机密钥与域名：

   ```bash
   cp .env.example .env
   # 建议：
   #   API_KEY=$(openssl rand -hex 24)
   #   WORKER_TOKEN=$(openssl rand -hex 24)
   #   MINIO_ACCESS_KEY 至少 3 位，MINIO_SECRET_KEY 至少 8 位
   #   PUBLIC_MINIO_URL 单域名模式可填 https://你的网关域名/media（或独立 MinIO 反代地址）
   ```

2. 占位符（以 `replace-me` 开头）以及原分享稿里的示例口令会被网关拒绝启动，必须改掉。
3. 将网关端口（默认 `8000`）套上 HTTPS 反代（可用 [Caddyfile.example](Caddyfile.example)），供 Web 工坊、Toonflow 和 Worker 访问。这是唯一需要打到公网（或 Tailscale / frp）的端口。
4. MinIO 的 `9000` / `9001` **默认绑定 127.0.0.1**。你可以单独反代，或直接将 `PUBLIC_MINIO_URL` 指向 `https://你的网关域名/media` 由 FastAPI 安全流式转发（支持 HTTP Range 视频拖动）。若 `MINIO_PUBLIC_READ=true`（默认），桶内对象可被持有 URL 的人读取，只放成品，不要放未授权素材。
5. Redis 不映射到宿主机，只出现在 compose 的 `internal` 网络中。
6. 网关镜像基于 Python 3.12 构建，预装 `ffmpeg`、`ffprobe`、文泉驿黑体（`fonts-wqy-zenhei`）与 `google-colab-cli`。请用仓库中的 `vps/Dockerfile` 构建。可用可选变量 `ASSEMBLY_LOCK_TTL_SEC`、`FFMPEG_TIMEOUT_SEC`、`SUBTITLE_FONT` 微调合片行为。

## 启动控制面

在海外 VPS 上：

```bash
docker compose up -d --build
docker compose ps
curl -s http://127.0.0.1:8000/health
```

健康检查里的 `ffmpeg` 与 `colab_cli` 应为 `true`。浏览器访问 `https://你的网关域名/` 输入 `API_KEY` 即可进入 Web 短剧制作工坊；把 `https://你的网关域名` 配到 Worker 的 `VPS_URL`。Kaggle、Colab、内网智算若访问不到公网 VPS，可用 Tailscale 或 frp，仍然只暴露网关端口。

## 启动 Worker

先在 GPU 机器上启动 ComfyUI API，并导出工作流 JSON，然后：

```bash
cd worker
python3 -m pip install -r requirements.txt

# Kaggle / 批量出图（非 Notebook 的常规用法）
export VPS_URL="https://api.example.com"
export WORKER_TOKEN="与网关 .env 相同"
export CAPABILITIES="image"
python3 comfy_worker.py

# 智算（图生视频，必要时兼出图）
# export CAPABILITIES="video,image"
```

Kaggle 一键启动（自动安装 ComfyUI 到 `/tmp`、拉 Flux FP8 + PuLID、以 `--lowvram --force-fp16` 启动）见 [notebooks/README.md](notebooks/README.md) 和 [notebooks/kaggle_comfy_worker.ipynb](notebooks/kaggle_comfy_worker.ipynb)。Notebook 会复用本仓库的 `comfy_worker.py`，并通过 `WORKFLOW_MODE=builtin-flux-pulid` 启用内置节点图，而不是再写一份分叉 Worker。

### 配音 Worker

先在本机拉起 Fish Speech（默认 `:8080`）或 CosyVoice2（默认 `:50000`）官方推理服务，再：

```bash
cd worker
export VPS_URL="https://api.example.com"
export WORKER_TOKEN="与网关 .env 相同"
export TTS_BACKEND="fish-speech"          # 或 cosyvoice
# 可省略 TTS_API_URL：fish-speech 默认 :8080，cosyvoice 默认 :50000
python3 tts_worker.py
```

配音 Worker 只领取 `queue:audio`，可与出图 Worker 跑在同一台 GPU（显存大约再占 4GB）。更完整的说明见 [worker/README.md](worker/README.md)。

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
- `POST /v1/audio/generations`：立即返回 `task_id`；缓存命中同样带 `cached` / `result_url`。`shot_id` 必填。
- `POST /v1/episodes/register`：注册整集分镜清单与 BGM，建立自动合片屏障。
- `GET /v1/episodes/{episode_id}`：查询注册状态、对象键、以及合片是否完成（`result_url`）。
- `GET /v1/tasks/{task_id}`：查询任务对象。注意缓存命中不会创建真实 `task_id`，用 `"cached"` 去查询会 404，请直接使用返回的 `url`。
- Worker：`POST /worker/pull`、`/worker/heartbeat/{task_id}`、`/worker/complete/{task_id}`、`/worker/fail/{task_id}`。鉴权头为 `X-Worker-Token`。完成配音时会用 `ffprobe` 写入 `duration`。

本地验证断点续传（把地址和密钥换成你的）：

```bash
curl -X POST https://api.example.com/v1/images/generations \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "cyberpunk girl in rain, anime style", "shot_id": "ep01_shot01"}'
```

连续发两次相同请求，第二次应带 `"cached": true` 秒级返回。若要强制重跑，传 `"force_regenerate": true`。

## 对象键约定（合片屏障依赖此约定）

入队、回传、合片就绪检查必须使用**同一套**对象键，否则屏障永远不会触发，或会去错误路径找文件。

- 清洗规则：`shot_id` / `episode_id` 只保留字母、数字、`-`、`_`。注册清单时若含其它字符会直接拒绝。
- 若请求带了可用的 `shot_id`，对象键为：
  - 画面：`images/{shot_id}.png` 或 `videos/{shot_id}.mp4`
  - 配音：`audio/{shot_id}.wav`
  - 成片：`episodes/{episode_id}_final.mp4`
- 若出图 / 出视频时**没有** `shot_id`（或清洗后为空），则回退为 `images/cache_{digest}.png` / `videos/cache_{digest}.mp4`。这类哈希键**不能**参与自动合片。
- 注册整集时，网关会把每个分镜的 `visual_key` / `audio_key` 写进清单（有台词才要求配音键）。就绪检查先读清单里的键；若遇到旧数据缺失，也按上面的 `shot_id` 规则回推，**绝不会**去猜哈希键。
- 因此：凡是要进自动合片的分镜，出图、出视频、配音请求都必须带与清单完全相同的 `shot_id`。`episode_id` 是可选项；即使生成时没传，只要 `shot_id` 已登记到某集，完成回传仍会触发检查。

## 整集注册与自动合片

流程：

1. 按 `shot_id` 把分镜图（或 I2V 视频）和有台词镜头的配音推入对应队列。
2. 调用一次 `POST /v1/episodes/register`，告知网关本集有哪些分镜、台词、运镜和 BGM。
3. 任意 Worker 回传最后一个素材（或注册时发现素材已经齐了）后，网关用 Redis 锁启动一次 FFmpeg 合片。
4. 用 `GET /v1/episodes/{episode_id}` 轮询，`status=completed` 时取 `result_url`。

合片规则：

- 镜头时长锚定在配音秒数 + 0.35s 气口；无台词镜头使用 `fallback_duration`（默认 3 秒）。
- 静态图：先放大再 `zoompan`（Ken Burns）。`motion` 支持 `zoom_in` / `zoom_out` / `pan_left` / `pan_right`。
- I2V 视频：源时长落在目标的 80%–125% 时变速对齐；明显过长则裁剪；明显过短则定格尾帧补齐。
- 按片段累计时间戳烧录中文字幕，并按 `bgm_volume` 循环混入 BGM。

重新注册同一 `episode_id` 会覆盖清单、清掉旧成片标记，并立刻再检查一次是否可合片。

端到端示例（把域名和密钥换成你的占位符，不要使用分享稿里的示例口令）：

```bash
curl -X POST https://api.example.com/v1/episodes/register \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "episode_id": "ep01",
    "bgm_url": "https://assets.example.com/drama-assets/bgm/rain_theme.mp3",
    "bgm_volume": 0.12,
    "shots": [
      {"shot_id": "ep01_s01", "dialogue": "雨夜的霓虹灯下，她停住了脚步。", "visual_type": "image", "motion": "zoom_in"},
      {"shot_id": "ep01_s02", "dialogue": "你迟到了整整四分钟。", "visual_type": "video"}
    ]
  }'
```

对应的配音入队示例：

```bash
curl -X POST https://api.example.com/v1/audio/generations \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "text": "雨夜的霓虹灯下，她停住了脚步。",
    "character": "heroine",
    "ref_audio_url": "https://assets.example.com/drama-assets/voices/heroine_ref.wav",
    "ref_text": "这是角色的参考台词。",
    "engine": "fish-speech",
    "shot_id": "ep01_s01",
    "episode_id": "ep01"
  }'
```

## 缓存键与看门狗

- 对象键规则见上一节。若 `shot_id` 去掉非法字符后为空，出图 / 出视频会回退到哈希键（比草稿多了一层保护）。
- Worker 领取任务后立即心跳，之后每 30 秒续期。看门狗同样每 30 秒巡检；超过 120 秒无心跳，任务回到对应队列头部并增加 `retries`。已 `completed` / `failed` 的记录不会被重新入队。配音队列 `queue:audio` 同样受看门狗保护。

## 分级渲染（方案原文，本仓库尚未自动执行）

不要把 100% 分镜都送去智算跑图生视频：

- 静态 / 过渡 / 心理独白（约 40%）：VPS FFmpeg 做 Ken Burns 推拉摇移（合片引擎已支持）。
- 近景对话（约 30%）：只跑 MuseTalk / LatentSync 等对口型，通常比完整 I2V 快。
- 打斗 / 大幅度动作 / 高潮（约 30%）：全量 I2V，且用上一镜尾帧作为下一镜首帧保持连贯。

当前网关提供出图 / 出视频 / 配音队列与自动合片，分级策略仍要由 Toonflow 侧或你的分镜脚本决定往哪个接口送、以及清单里的 `visual_type`。

## 合规说明

- **Toonflow** 主仓库为 **AGPL-3.0**。若你修改并对外提供网络服务，开源传染义务可能被触发，发布修改或提供 SaaS 前请自行核对许可证与律师意见。本仓库只是与其对齐的外部 API 适配层，并不能替代你对 Toonflow 源码修改的合规义务。
- **Huobao Drama** 为 **CC BY-NC-SA 4.0**，禁止商用（除非另行取得授权）。适合非商用连载测试或学习二开，不适合直接拿去接商单。
- 生成模型（含 Flux.1-dev）、音色、素材本身还有各自的许可证与肖像权限制，商用前需要单独核查。

## 本轮刻意不做的部分（路线图）

分享把下面两项列为闭环之后继续补齐的实战环节，本仓库**尚未实现**：

1. 智算 24GB 显存节点一键跑 Wan 2.1 I2V 与 LatentSync 对口型的 Worker。
2. 剪映草稿（如 `pyJianYingDraft`）导出。

此外，除 Kaggle 内置 Flux+PuLID 图外，ComfyUI 工作流 JSON 需要你自己导出，仓库里没有伪造节点图。

## 与分享草稿的差异（修复与消毒，接口契约保持不变）

- 所有密钥、令牌、公网 URL 改为环境变量；`.env.example` 与 compose 中不含真实或「看起来像真的」的口令。启动时拒绝空值、`replace-me*` 占位符，以及草稿里的 `change_me_strong_password` / `sk-toonflow-secret-key` / `worker-secret-token-123`。
- Redis 不发布到公网；compose 使用 `internal` 网络。MinIO 端口默认绑 `127.0.0.1`，文档要求放在 HTTPS 反代后面。
- Redis 开启 AOF；网关 / Redis 带健康检查；增加无鉴权的 `GET /health`（现含 `ffmpeg` 探测）。MinIO 启动有重试，避免网关抢跑。
- API Key 使用更严格的 Bearer 解析和 `hmac.compare_digest`；Worker 令牌同样做常量时间比较。
- 请求字段增加长度、URL、分辨率、能力列表等校验。`n > 1` 仍只生成一张图（与草稿实际行为一致），请不要依赖多图。
- 阻塞的 MinIO / ffprobe 调用放到线程里，避免拖死长轮询和看门狗。
- 看门狗忽略已完成 / 失败任务；Worker 增加可选头 `X-Worker-Id`，防止超时改派后旧节点覆盖新结果（不传该头时行为与草稿相同）。
- 完成任务的记录里除 `result_url` 外增加同值的 `url`，方便轮询；视频 / 音频缓存命中在保留原字段的同时附加 `result_url` 与 `cached`。
- **对象键对齐**：草稿合片检查写死 `images/{shot_id}.png`，但入队函数在缺少合法 `shot_id` 时会改用哈希键，屏障会对空。本仓库在注册时写入 `visual_key` / `audio_key`，并用与 `make_object_key` 相同的清洗规则推导分镜键。
- 合片草稿里的其它修复：补全缺失的 import 与未定义的 `MINIO_BUCKET` 等全局名；`ffmpeg` / `ffprobe` 使用参数列表 + 超时，避免 `shell=True` 和管道死锁；补上 `pan_right`；SRT 毫秒进位；空字幕时跳过烧录；成功后用 `episodes:completed` 防重复合片（失败才允许重试）；Worker 拉取能力增加 `audio`；CosyVoice 未设置 `TTS_API_URL` 时默认 `:50000` 而不是草稿里的 `:8080`。
- Worker：工作流路径相对脚本目录；能力列表会去掉空白；WebSocket 有总超时；处理 `execution_error`；缺工作流文件或节点编号时给出明确中文错误；回写失败状态时避免二次异常被吞掉却不记录。
- `duration_sec` / `ref_image_url` 在 JSON 工作流模式下不会在未配置节点编号时被写进工作流。配置方法见 `worker/workflows/README.md`。Kaggle 内置模式会按任务是否带 `ref_image_url` 自动挂载 PuLID。

## 许可证

本仓库提供的是自行整理的调度骨架，未附带第三方平台源码。集成 Toonflow、Huobao Drama 或各模型权重时，以那些项目自己的许可证为准。

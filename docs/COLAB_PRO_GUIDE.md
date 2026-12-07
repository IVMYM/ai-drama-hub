# 海外 VPS + Google One Pro（Drive + Colab）整合部署指南

本指南说明如何将 **海外 VPS** 与 **Google One Pro（2TB Drive + Colab 算力）** 整合成完整的 AI 短剧制作工坊，并可叠加免费 Google 账号实现算力与离线下载协同。

## 1. 整体架构（无需暴露 Colab 公网隧道）

```
浏览器访问 Web 短剧工坊 (https://drama.example.com/)
        │  Authorization: Bearer <API_KEY>
        ▼
┌────────────────────────────────────────────────────────┐
│  海外 VPS (Docker Compose)                              │
│  - FastAPI 网关 + Web 短剧工坊前端 (:8000, Caddy HTTPS)  │
│  - 剧本拆解 (LLM) + 角色库 + 分镜调度 + FFmpeg 自动合片   │
│  - /media 媒体流代理 + Redis 队列 + MinIO 对象存储        │
│  - google-colab-cli 多账号隔离调度 (/data/colab_accounts)│
└───────────────┬────────────────────────────────────────┘
                │ Worker 主动 HTTPS pull（零公网暴露）
    ┌───────────┼──────────────────────┐
    ▼           ▼                      ▼
Colab Pro     免费 Colab / Kaggle     免费 Colab CPU/T4
L4/A100/H100  T4 批量生图/配音        download_worker 离线拉模型
    └───────────┴──────────────────────┘
                │ 共用统一模型仓
                ▼
   Google Drive: MyDrive/AI_Studio/
```

优势：
1. **安全**：Colab 端不跑任何公网穿透隧道，全部通过 `HTTPS` + `X-Worker-Token` 主动向海外 VPS 拉单回传。
2. **省额度**：模型永久保存在 Google One Pro 的 2TB Drive，每次开新 Colab 容器通过 `comfyui_snapshot.tar` **15~20 秒秒开**；不跑任务时随时停止 Colab 运行时，不再烧 CCUs。
3. **单域名开箱即用**：海外 VPS 套一层 Caddy HTTPS 后，`PUBLIC_MINIO_URL=https://你的域名/media` 即可让浏览器与 Worker 直接读写素材，无需另配 MinIO 子域名。

---

## 2. 第一步：海外 VPS 部署控制面与 Web 工坊

### 2.1 准备 `.env`

```bash
git clone https://github.com/IVMYM/ai-drama-hub.git
cd ai-drama-hub
cp .env.example .env
```

编辑 `.env`，生成强随机密钥：

```bash
# 生成两条随机令牌填入 API_KEY 和 WORKER_TOKEN：
openssl rand -hex 24
openssl rand -hex 24
```

关键配置建议（单域名反代模式）：
- `API_KEY=...`（用于登录 Web 短剧工坊、Toonflow 与油猴脚本）
- `WORKER_TOKEN=...`（用于 Colab / Kaggle Worker 认证）
- `PUBLIC_MINIO_URL=https://drama.你的域名/media`
- 可选：`LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`（也可以启动后在 Web 工坊「系统设置」页填写）

### 2.2 启动 Docker Compose 并套 HTTPS 反代

```bash
docker compose up -d --build
curl -s http://127.0.0.1:8000/health
```

配置 Caddy HTTPS 反代（把 `drama.example.com` 换成你的域名）：

```bash
sudo apt update && sudo apt install -y caddy
sudo cp Caddyfile.example /etc/caddy/Caddyfile
# 编辑 /etc/caddy/Caddyfile 中的域名后：
sudo systemctl reload caddy
```

浏览器打开 `https://你的域名/`，输入 `API_KEY` 即可进入 **AI Drama Hub 短剧工坊**。

---

## 3. 第二步：配置 Google Drive 统一模型仓（零拷贝共享）

1. 在主存储账号（你的 **Google One Pro** 2TB 账号）的 Google Drive 根目录创建 `AI_Studio` 文件夹（或运行 Colab Notebook Cell 1 自动建好全套标准目录）：

   ```
   MyDrive/AI_Studio/
   ├── models/
   │   ├── checkpoints/         # flux1-dev-fp8.safetensors
   │   ├── diffusion_models/    # wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors 等
   │   ├── text_encoders/       # umt5_xxl_fp8_e4m3fn_scaled.safetensors
   │   ├── clip_vision/
   │   ├── loras/
   │   ├── vae/                 # wan_2.1_vae.safetensors / wan2.2_vae.safetensors
   │   ├── pulid/               # pulid_flux_v0.9.1.safetensors
   │   ├── controlnet/
   │   └── upscale_models/
   ├── workflows/               # 自定义 ComfyUI API JSON（可选）
   ├── wildcards/
   ├── env/                     # comfyui_snapshot.tar（预热快照）
   ├── configs/
   └── output/
   ```

2. **多账号共享技巧（如果有备用免费 Google 账号）**：
   - 主账号右键 `AI_Studio` → **共享** → 给备用 Google 账号授予 **编辑者（Editor）** 权限。
   - 登录备用账号的 Google Drive → 在「与我共享」里找到 `AI_Studio` → 点击 **整理 → 添加快捷方式到云端硬盘（MyDrive）**。
   - 这样所有账号挂载 Drive 后，路径永远统一为 `/content/drive/MyDrive/AI_Studio/`。

---

## 4. 第三步：启动 Colab Pro 算力节点（两种方式任选）

### 方式 A：Colab 一键 Notebook（最稳，原生挂载 2TB Drive）

1. 打开 Google Colab，上传或从 GitHub 导入 [notebooks/colab_studio_worker.ipynb](../notebooks/colab_studio_worker.ipynb)。
2. 菜单栏 **代码执行程序 → 更改运行时类型**：选择 **L4 / A100 / H100**（Pro 跑 Wan2.2 14B + Flux）或 **T4**（免费号跑生图/配音/离线下载）。
3. 顺序执行 **Cell 1 → Cell 2 → Cell 3**：
   - **首次运行 Cell 2**：会自动安装 ComfyUI + `ComfyUI_PuLID_Flux_ll` + `ComfyUI-VideoHelperSuite`，剔除原生 `torch` 打包成 `comfyui_snapshot.tar` 存进 Drive；并用 `aria2c` 拉取所选模型的权重到 Drive。
   - **之后每次重开容器**：Cell 2 约 **15~20 秒** 解压快照并将当前任务所需的权重冷热分离拷贝到 `/tmp/ComfyUI/models`。
   - **Cell 3**：填写你的 `VPS_URL` 与 `WORKER_TOKEN`（推荐存进 Colab 左侧钥匙图标 Secrets），运行后即同时拉起 `comfy_worker.py`（`WORKFLOW_MODE=builtin-auto`）和 `download_worker.py`（监听 Drive 离线下载队列）。

> **Colab 配音避坑**：Google Colab 系统自身占用了 `8080` 端口。若在 Colab 上跑 Fish Speech `api_server.py`，请务必使用 `--listen 127.0.0.1:18080` 并配置 `TTS_API_URL=http://127.0.0.1:18080`（见 Notebook Cell 4）。

### 方式 B：在 VPS Web 工坊通过 `google-colab-cli` 多账号调度

VPS 容器镜像已预装 `google-colab-cli`（Python 3.12）并将多账号配置持久化在 `./data/colab_accounts`：

1. 进入 Web 工坊 → **「Colab 算力池」** → 点击添加账号（例如 `google-one-pro` 与 `backup-free-1`）。
2. 为每个账号配置独立的 **ADC 凭据 JSON**（无头 VPS 推荐）或按控制台提示在 VPS SSH 中执行一次隔离的 OAuth2 登录命令：
   ```bash
   gcloud auth application-default login \
     --scopes=openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory
   ```
   将生成的 `application_default_credentials.json` 粘贴进账号的「ADC/授权」弹窗（以 `0600` 权限独立保存在该账号隔离目录下）。
3. 在控制台点击 **「查额度/会话」** 检查 CCUs 余额，点击 **「启动 GPU」** 分配 `L4` / `A100` / `T4` 实例，再点击 **「拉起 Worker」** 远程唤醒；不用时点击 **「停止释放 CCU」** 防止白扣计算单元。
   - 若需要 CLI 会话挂载 Google Drive，可点击 **「获取 Colab URL」** 在浏览器中打开该运行时并运行 `drive.mount('/content/drive')` 完成一次交互授权。

---

## 5. 第四步：Civitai 模型一键离线入库 Drive（不走本机流量）

1. 在本地浏览器安装 Tampermonkey 插件，新建脚本并粘贴 [scripts/civitai_to_drive.user.js](../scripts/civitai_to_drive.user.js)。
2. 点击油猴图标 → **「配置 AI Drama Hub 网关与密钥」**，填入你的 `https://drama.你的域名` 与 `API_KEY`（可选填 Civitai Token）。
3. 以后浏览任意 Civitai 模型（Checkpoint / LoRA / ControlNet / VAE），点击右下角 **「发送到 AI Drama Drive」**，任务直接进入 VPS `queue:download`，由 Colab 上的 `download_worker.py` 用 `aria2c -x 16` 离线拉进 `MyDrive/AI_Studio/models/...`。

---

## 6. 第五步：AI 短剧制作工坊全流程实战

1. **配置 LLM（系统设置页）**：填写兼容 OpenAI 格式的接口（如 DeepSeek / Qwen / OpenAI），保存。
2. **创建角色与音色（角色与音色页）**：新建角色，上传定妆照（自动作为 PuLID 锁脸参考图），上传 5~10 秒角色干声 `.wav` 并填写 `ref_text`，点击 **「试听配音」** 验证音色克隆效果。
3. **剧本拆解分镜（短剧工坊页）**：点击 **「AI 剧本拆解分镜」**，粘贴小说/台本，选择 `9:16 竖屏` 或 `16:9 横屏`，自动生成分镜（含分级渲染建议：约 60%~70% 静态+运镜、30%~40% Wan2.2 I2V）。
4. **一键生产与合片**：
   - 先点 **「1. 批量生成首帧 + 配音」** 抽卡检查人物和画面；不满意的分镜点单镜 **「重绘首帧(新Seed)」** 或直接上传本地替换图。
   - 确认首帧满意后点 **「一键全量生产」**（或 **「仅下发 Wan 图生视频」**），Colab Pro 节点完成全部镜头的图/视频/音频回传后，VPS 自动触发 FFmpeg **按配音时长锚定镜头 + 烧录中文字幕 + 混入 BGM**，直接在网页端预览与下载成片 MP4！

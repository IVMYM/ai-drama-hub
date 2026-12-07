"""AI Drama Hub 网关：Toonflow 兼容 API + Redis 队列 + MinIO 断点续传 + 心跳看门狗。

VPS 只做控制面，不跑任何模型推理。Kaggle / 智算 / Colab 上的 Worker
通过 HTTPS 访问本服务的 FastAPI 端口领取任务并回传成品，无需直连 Redis 或 MinIO。
整集素材就绪后，由本进程在 CPU 上触发 FFmpeg 合片。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import logging
import os
import shutil
import time
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Optional

import redis.asyncio as aioredis
from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from minio import Minio
from minio.error import S3Error
from pydantic import BaseModel, Field, field_validator, model_validator

from assembler import assemble_episode_task, probe_duration_bytes
from colab_manager import colab_router, models_router
from runtime import runtime
from studio import router as studio_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("ai-drama-hub")

# Gemini 草稿里硬编码的默认值，启动时拒绝使用，避免把公开示例当生产密钥。
_LEAKED_DRAFT_SECRETS = frozenset(
    {
        "change_me_strong_password",
        "sk-toonflow-secret-key",
        "worker-secret-token-123",
    }
)

CONTENT_TYPES = {
    "image": "image/png",
    "video": "video/mp4",
    "audio": "audio/wav",
    "download": "application/json",
}

TASK_PREFIXES = {"image": "img", "video": "vid", "audio": "aud", "download": "dl"}

# 对象键目录与扩展名。合片屏障必须与入队/回传使用同一套约定：
#   传了可用 shot_id  → images/{shot_id}.png / videos/{shot_id}.mp4 / audio/{shot_id}.wav
#   否则              → {folder}/cache_{digest}.{ext}（无法参与自动合片）
ASSET_SPEC = {
    "image": ("images", "png"),
    "video": ("videos", "mp4"),
    "audio": ("audio", "wav"),
}

ALLOWED_MOTIONS = {"zoom_in", "zoom_out", "pan_left", "pan_right"}
ALLOWED_ENGINES = {"fish-speech", "cosyvoice"}
_bg_tasks: set[asyncio.Task] = set()


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise SystemExit(f"环境变量 {name} 必须是整数，当前为：{raw!r}") from exc
    if value < minimum:
        raise SystemExit(f"环境变量 {name} 不能小于 {minimum}")
    return value


def _require_secret(name: str, *, min_len: int) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"必须设置环境变量 {name}（见仓库根目录 .env.example）")
    if value in _LEAKED_DRAFT_SECRETS or value.startswith("replace-me"):
        raise SystemExit(
            f"{name} 仍是占位符，或等于已公开的 Gemini 草稿默认值，请改成随机密钥"
        )
    if len(value) < min_len:
        raise SystemExit(f"{name} 长度至少 {min_len} 个字符")
    return value


def load_settings() -> dict[str, Any]:
    """在进程启动时读取并校验配置。uvicorn --reload 时由 lifespan 调用。"""
    public_minio_url = os.getenv("PUBLIC_MINIO_URL", "").strip().rstrip("/")
    if not public_minio_url:
        raise SystemExit("必须设置 PUBLIC_MINIO_URL，例如 https://assets.example.com")
    if "yourdomain.com" in public_minio_url:
        raise SystemExit("PUBLIC_MINIO_URL 仍是示例域名，请改成你的 HTTPS 反代地址")

    minio_endpoint = os.getenv("MINIO_ENDPOINT", "127.0.0.1:9000").strip()
    if "://" in minio_endpoint:
        raise SystemExit("MINIO_ENDPOINT 只需填写 host:port，不要带 http:// 或 https://")

    return {
        "redis_url": os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0").strip(),
        "minio_endpoint": minio_endpoint,
        "minio_access_key": _require_secret("MINIO_ACCESS_KEY", min_len=3),
        "minio_secret_key": _require_secret("MINIO_SECRET_KEY", min_len=8),
        "minio_bucket": os.getenv("MINIO_BUCKET", "drama-assets").strip() or "drama-assets",
        "minio_secure": _env_bool("MINIO_SECURE", False),
        "minio_public_read": _env_bool("MINIO_PUBLIC_READ", True),
        "public_minio_url": public_minio_url,
        "api_key": _require_secret("API_KEY", min_len=16),
        "worker_token": _require_secret("WORKER_TOKEN", min_len=16),
        "image_wait_timeout_sec": _env_int("IMAGE_WAIT_TIMEOUT_SEC", 180, minimum=5),
        "task_heartbeat_timeout_sec": _env_int("TASK_HEARTBEAT_TIMEOUT_SEC", 120, minimum=30),
        "watchdog_interval_sec": _env_int("WATCHDOG_INTERVAL_SEC", 30, minimum=5),
        "max_upload_bytes": _env_int("MAX_UPLOAD_BYTES", 512 * 1024 * 1024, minimum=1024),
        "assembly_lock_ttl_sec": _env_int("ASSEMBLY_LOCK_TTL_SEC", 7200, minimum=60),
        "cors_origins": [
            origin.strip()
            for origin in os.getenv("CORS_ORIGINS", "").split(",")
            if origin.strip()
        ],
    }


settings: dict[str, Any] = {}
r: Optional[aioredis.Redis] = None
minio_client: Optional[Minio] = None


def init_minio(cfg: dict[str, Any], attempts: int = 15, delay_sec: float = 2.0) -> Minio:
    """同步创建桶；compose 里 MinIO 可能比网关晚几秒就绪，因此带重试。"""
    last_error: Optional[Exception] = None
    client = Minio(
        cfg["minio_endpoint"],
        access_key=cfg["minio_access_key"],
        secret_key=cfg["minio_secret_key"],
        secure=cfg["minio_secure"],
    )
    bucket = cfg["minio_bucket"]
    for attempt in range(1, attempts + 1):
        try:
            if not client.bucket_exists(bucket):
                client.make_bucket(bucket)
                log.info("已创建 MinIO 桶 %s", bucket)
            if cfg["minio_public_read"]:
                policy = {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Principal": {"AWS": "*"},
                            "Action": ["s3:GetObject"],
                            "Resource": [f"arn:aws:s3:::{bucket}/*"],
                        }
                    ],
                }
                client.set_bucket_policy(bucket, json.dumps(policy))
                log.warning(
                    "桶 %s 已设置公开只读。请确保只通过 HTTPS 反代对外提供，且不要放入未授权素材。",
                    bucket,
                )
            return client
        except Exception as exc:  # noqa: BLE001 — 启动期需要吞掉瞬时连接失败并重试
            last_error = exc
            log.warning("连接 MinIO 失败（%s/%s）：%s", attempt, attempts, exc)
            time.sleep(delay_sec)
    raise RuntimeError(f"无法连接 MinIO：{last_error}") from last_error


async def watchdog_loop() -> None:
    """后台看门狗：回收超过心跳超时的僵尸任务，放回对应队列头部优先重跑。"""
    assert r is not None
    timeout = settings["task_heartbeat_timeout_sec"]
    interval = settings["watchdog_interval_sec"]
    while True:
        try:
            processing = await r.hgetall("tasks:processing")
            now = time.time()
            for task_id, raw_meta in processing.items():
                try:
                    meta = json.loads(raw_meta)
                    last_hb = float(meta.get("last_heartbeat") or 0)
                except (TypeError, ValueError, json.JSONDecodeError):
                    log.warning("[Watchdog] 丢弃损坏的处理中记录: %s", task_id)
                    await r.hdel("tasks:processing", task_id)
                    continue
                if now - last_hb <= timeout:
                    continue
                task_raw = await r.hget("tasks:data", task_id)
                if task_raw:
                    try:
                        task = json.loads(task_raw)
                    except json.JSONDecodeError:
                        log.warning("[Watchdog] 任务数据损坏，仅移出处理中集合: %s", task_id)
                    else:
                        if task.get("status") in {"completed", "failed"}:
                            await r.hdel("tasks:processing", task_id)
                            continue
                        task["status"] = "queued"
                        task["retries"] = int(task.get("retries") or 0) + 1
                        task.pop("worker_id", None)
                        await r.hset("tasks:data", task_id, json.dumps(task, ensure_ascii=False))
                        task_type = task.get("task_type") or "image"
                        await r.lpush(f"queue:{task_type}", task_id)
                await r.hdel("tasks:processing", task_id)
                log.warning("[Watchdog] 回收超时任务: %s", task_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("[Watchdog] 异常: %s", exc)
        await asyncio.sleep(interval)


def _spawn(coro, name: Optional[str] = None) -> asyncio.Task:
    task = asyncio.create_task(coro, name=name)
    _bg_tasks.add(task)

    def _done(done: asyncio.Task) -> None:
        _bg_tasks.discard(done)
        if done.cancelled():
            return
        exc = done.exception()
        if exc is not None:
            log.error("后台任务 %s 失败: %s", done.get_name(), exc)

    task.add_done_callback(_done)
    return task


@asynccontextmanager
async def lifespan(app: FastAPI):
    global settings, r, minio_client
    settings = load_settings()
    r = aioredis.from_url(settings["redis_url"], decode_responses=True)
    minio_client = await asyncio.to_thread(init_minio, settings)
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        log.warning("未找到 ffmpeg/ffprobe，配音测时长与自动合片将失败。请使用仓库中的 vps/Dockerfile 构建镜像。")
    wd_task = asyncio.create_task(watchdog_loop(), name="watchdog")
    log.info(
        "网关已启动（桶=%s，生图等待=%ss，心跳超时=%ss，合片锁 TTL=%ss）",
        settings["minio_bucket"],
        settings["image_wait_timeout_sec"],
        settings["task_heartbeat_timeout_sec"],
        settings["assembly_lock_ttl_sec"],
    )
    try:
        yield
    finally:
        wd_task.cancel()
        with suppress(asyncio.CancelledError):
            await wd_task
        pending = [t for t in list(_bg_tasks) if not t.done()]
        for t in pending:
            t.cancel()
        for t in pending:
            with suppress(asyncio.CancelledError):
                await t
        if r is not None:
            await r.aclose()


app = FastAPI(title="AI Drama Hub Gateway", lifespan=lifespan)

_cors = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "").split(",")
    if origin.strip()
]
if _cors:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

app.include_router(studio_router)
app.include_router(colab_router)
app.include_router(models_router)

_STATIC_DIR = Path(__file__).resolve().parent / "static"
if _STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
async def studio_index():
    index_file = _STATIC_DIR / "index.html"
    if index_file.is_file():
        return FileResponse(str(index_file))
    return {"service": "AI Drama Hub Gateway", "docs": "/docs"}


def sanitize_shot_id(shot_id: Optional[str]) -> Optional[str]:
    """只保留字母、数字、``-``、``_``。清洗后为空则视为不可用。"""
    if not shot_id:
        return None
    safe = "".join(c for c in shot_id.strip() if c.isalnum() or c in ("-", "_"))
    return safe or None


def require_safe_id(value: str, field_name: str) -> str:
    safe = sanitize_shot_id(value)
    if not safe or safe != value.strip():
        raise ValueError(
            f"{field_name} 只能包含字母、数字、连字符和下划线，且不能为空"
        )
    return safe


def make_object_key(
    folder: str, ext: str, shot_id: Optional[str], fingerprint: str
) -> str:
    """确定性路径：传了可用的 shot_id 按分镜存，否则按参数哈希存。"""
    safe_id = sanitize_shot_id(shot_id)
    if safe_id:
        return f"{folder}/{safe_id}.{ext}"
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:16]
    return f"{folder}/cache_{digest}.{ext}"


def shot_asset_key(folder: str, ext: str, shot_id: str) -> str:
    """合片屏障使用的分镜键：必须带可用 shot_id，绝不回退到哈希键。"""
    safe = sanitize_shot_id(shot_id)
    if not safe:
        raise ValueError(f"shot_id 不可用，无法推导对象键: {shot_id!r}")
    return f"{folder}/{safe}.{ext}"


def _public_url(object_key: str) -> str:
    return f"{settings['public_minio_url']}/{settings['minio_bucket']}/{object_key}"


def check_minio_exists(object_key: str) -> Optional[str]:
    assert minio_client is not None
    try:
        minio_client.stat_object(settings["minio_bucket"], object_key)
        return _public_url(object_key)
    except S3Error as exc:
        if exc.code in {"NoSuchKey", "NoSuchObject", "NoSuchBucket"}:
            return None
        raise


def _bearer_token(authorization: Optional[str]) -> str:
    if not authorization:
        return ""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        # 兼容只传裸密钥、没有 Bearer 前缀的调用
        return authorization.strip()
    return token.strip()


def verify_api_key(authorization: Optional[str]) -> None:
    token = _bearer_token(authorization)
    expected = settings.get("api_key") or ""
    if not expected or not token or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Invalid API Key")


def verify_worker(x_worker_token: Optional[str]) -> None:
    incoming = (x_worker_token or "").strip()
    expected = settings.get("worker_token") or ""
    if not expected or not incoming or not hmac.compare_digest(incoming, expected):
        raise HTTPException(status_code=401, detail="Invalid Worker Token")


def _optional_http_url(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if not (value.startswith("http://") or value.startswith("https://")):
        raise ValueError("必须是 http 或 https URL")
    return value


class ImageGenRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8000)
    model: str = Field(default="flux-dev-pulid", min_length=1, max_length=128)
    size: str = Field(default="1024x576", pattern=r"^[0-9]{2,5}x[0-9]{2,5}$")
    n: int = Field(default=1, ge=1, le=8)
    shot_id: Optional[str] = Field(default=None, max_length=128)
    episode_id: Optional[str] = Field(default=None, max_length=128)
    ref_image_url: Optional[str] = Field(default=None, max_length=2048)
    seed: int = Field(default=42, ge=0, le=2**63 - 1)
    force_regenerate: bool = False

    @field_validator("prompt")
    @classmethod
    def strip_prompt(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("prompt 不能为空")
        return value

    @field_validator("size")
    @classmethod
    def check_size(cls, value: str) -> str:
        width, height = map(int, value.split("x"))
        if not (16 <= width <= 4096 and 16 <= height <= 4096):
            raise ValueError("size 宽高需在 16–4096 之间")
        return value

    @field_validator("shot_id", "episode_id", "ref_image_url")
    @classmethod
    def empty_to_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("shot_id", "episode_id")
    @classmethod
    def safe_ids_image(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return require_safe_id(value, "shot_id 或 episode_id")

    @field_validator("ref_image_url")
    @classmethod
    def check_ref_url(cls, value: Optional[str]) -> Optional[str]:
        if value and not (value.startswith("http://") or value.startswith("https://")):
            raise ValueError("ref_image_url 必须是 http 或 https URL")
        return value


class VideoGenRequest(BaseModel):
    image_url: str = Field(..., min_length=8, max_length=2048)
    prompt: str = Field(default="", max_length=8000)
    model: str = Field(default="wan2.1-i2v", min_length=1, max_length=128)
    duration_sec: int = Field(default=5, ge=1, le=60)
    shot_id: Optional[str] = Field(default=None, max_length=128)
    episode_id: Optional[str] = Field(default=None, max_length=128)
    force_regenerate: bool = False

    @field_validator("image_url")
    @classmethod
    def check_image_url(cls, value: str) -> str:
        value = value.strip()
        if not (value.startswith("http://") or value.startswith("https://")):
            raise ValueError("image_url 必须是 http 或 https URL")
        return value

    @field_validator("shot_id", "episode_id")
    @classmethod
    def empty_shot_to_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        if not value:
            return None
        return require_safe_id(value, "shot_id 或 episode_id")


class AudioGenRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=8000)
    character: str = Field(..., min_length=1, max_length=128)
    ref_audio_url: str = Field(..., min_length=8, max_length=2048)
    ref_text: str = Field(default="", max_length=8000)
    engine: str = Field(default="fish-speech", min_length=1, max_length=32)
    shot_id: str = Field(..., min_length=1, max_length=128)
    episode_id: Optional[str] = Field(default=None, max_length=128)
    force_regenerate: bool = False

    @field_validator("text", "character", "ref_text", "engine")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return (value or "").strip()

    @field_validator("text")
    @classmethod
    def text_required(cls, value: str) -> str:
        if not value:
            raise ValueError("text 不能为空")
        return value

    @field_validator("engine")
    @classmethod
    def check_engine(cls, value: str) -> str:
        value = value.lower()
        if value not in ALLOWED_ENGINES:
            raise ValueError("engine 只能是 fish-speech 或 cosyvoice")
        return value

    @field_validator("ref_audio_url")
    @classmethod
    def check_ref_audio(cls, value: str) -> str:
        value = value.strip()
        if not (value.startswith("http://") or value.startswith("https://")):
            raise ValueError("ref_audio_url 必须是 http 或 https URL")
        return value

    @field_validator("shot_id")
    @classmethod
    def check_shot_id(cls, value: str) -> str:
        return require_safe_id(value, "shot_id")

    @field_validator("episode_id")
    @classmethod
    def empty_episode(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        return require_safe_id(value, "episode_id")


class ShotSpec(BaseModel):
    shot_id: str = Field(..., min_length=1, max_length=128)
    dialogue: str = Field(default="", max_length=8000)
    visual_type: str = Field(default="image", max_length=16)
    motion: str = Field(default="zoom_in", max_length=32)
    fallback_duration: float = Field(default=3.0, ge=0.2, le=120.0)

    @field_validator("shot_id")
    @classmethod
    def check_shot_id(cls, value: str) -> str:
        return require_safe_id(value, "shot_id")

    @field_validator("dialogue", "visual_type", "motion")
    @classmethod
    def strip_fields(cls, value: str) -> str:
        return (value or "").strip()

    @field_validator("visual_type")
    @classmethod
    def check_visual_type(cls, value: str) -> str:
        value = value.lower()
        if value not in {"image", "video"}:
            raise ValueError("visual_type 只能是 image 或 video")
        return value

    @field_validator("motion")
    @classmethod
    def check_motion(cls, value: str) -> str:
        value = value.lower() or "zoom_in"
        if value not in ALLOWED_MOTIONS:
            raise ValueError("motion 只能是 zoom_in / zoom_out / pan_left / pan_right")
        return value


class EpisodeRegisterRequest(BaseModel):
    episode_id: str = Field(..., min_length=1, max_length=128)
    shots: list[ShotSpec] = Field(..., min_length=1, max_length=200)
    bgm_url: Optional[str] = Field(default=None, max_length=2048)
    bgm_volume: float = Field(default=0.15, ge=0.0, le=1.0)

    @field_validator("episode_id")
    @classmethod
    def check_episode_id(cls, value: str) -> str:
        return require_safe_id(value, "episode_id")

    @field_validator("bgm_url")
    @classmethod
    def check_bgm(cls, value: Optional[str]) -> Optional[str]:
        try:
            return _optional_http_url(value)
        except ValueError as exc:
            raise ValueError("bgm_url 必须是 http 或 https URL") from exc

    @model_validator(mode="after")
    def unique_shots(self) -> "EpisodeRegisterRequest":
        ids = [shot.shot_id for shot in self.shots]
        if len(ids) != len(set(ids)):
            raise ValueError("同一集内 shot_id 不能重复")
        return self


class WorkerPullRequest(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=128)
    capabilities: list[str] = Field(default_factory=lambda: ["image"])
    meta: Optional[dict[str, Any]] = None

    @field_validator("worker_id")
    @classmethod
    def strip_worker_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("worker_id 不能为空")
        return value

    @field_validator("capabilities")
    @classmethod
    def check_capabilities(cls, value: list[str]) -> list[str]:
        allowed = []
        for item in value:
            cap = item.strip().lower()
            if cap in {"image", "video", "audio", "download"} and cap not in allowed:
                allowed.append(cap)
        if not allowed:
            raise ValueError("capabilities 只能是 image、video、audio 和/或 download")
        return allowed


async def _enqueue(task_type: str, object_key: str, params: dict[str, Any]) -> str:
    assert r is not None
    prefix = TASK_PREFIXES.get(task_type, "tsk")
    task_id = f"{prefix}_{uuid.uuid4().hex[:12]}"
    task_payload: dict[str, Any] = {
        "task_id": task_id,
        "task_type": task_type,
        "status": "queued",
        "object_key": object_key,
        "params": params,
        "result_url": None,
        "created_at": time.time(),
        "retries": 0,
    }
    if params.get("episode_id"):
        task_payload["episode_id"] = params["episode_id"]
    if params.get("shot_id"):
        task_payload["shot_id"] = params["shot_id"]
    await r.hset("tasks:data", task_id, json.dumps(task_payload, ensure_ascii=False))
    await r.rpush(f"queue:{task_type}", task_id)
    return task_id


def _reject_stale_worker(task: dict[str, Any], x_worker_id: Optional[str]) -> None:
    """若 Worker 带了 X-Worker-Id，则拒绝已被看门狗改派的旧节点回传。"""
    claimed = (task.get("worker_id") or "").strip()
    incoming = (x_worker_id or "").strip()
    if claimed and incoming and not hmac.compare_digest(claimed, incoming):
        raise HTTPException(
            status_code=409,
            detail="Task has been reassigned to another worker",
        )


def _manifest_shot(shot: ShotSpec) -> dict[str, Any]:
    folder, ext = ASSET_SPEC["video" if shot.visual_type == "video" else "image"]
    item = shot.model_dump()
    item["visual_key"] = shot_asset_key(folder, ext, shot.shot_id)
    item["audio_key"] = (
        shot_asset_key("audio", "wav", shot.shot_id) if shot.dialogue.strip() else None
    )
    return item


async def check_and_trigger_assembly(episode_id: str) -> None:
    """检查整集画面与配音是否全部落盘，就绪后用 Redis 锁触发单次 FFmpeg 合片。"""
    assert r is not None
    if await r.hexists("episodes:completed", episode_id):
        return
    raw_manifest = await r.get(f"episode:{episode_id}:manifest")
    if not raw_manifest:
        return
    try:
        manifest = json.loads(raw_manifest)
    except json.JSONDecodeError:
        log.warning("剧集清单损坏，跳过合片: %s", episode_id)
        return

    ready_shots: list[dict[str, Any]] = []
    for shot in manifest.get("shots") or []:
        sid = shot.get("shot_id") or ""
        visual_type = shot.get("visual_type") or "image"
        # 优先使用注册时写入的键；若旧清单缺失，按同一套 shot_id 约定回推，绝不使用哈希键。
        visual_key = shot.get("visual_key")
        if not visual_key:
            folder, ext = ASSET_SPEC["video" if visual_type == "video" else "image"]
            try:
                visual_key = shot_asset_key(folder, ext, sid)
            except ValueError:
                log.warning("剧集 %s 含非法 shot_id，跳过合片: %s", episode_id, sid)
                return
        if not await asyncio.to_thread(check_minio_exists, visual_key):
            return

        audio_key = shot.get("audio_key")
        if audio_key is None and (shot.get("dialogue") or "").strip():
            try:
                audio_key = shot_asset_key("audio", "wav", sid)
            except ValueError:
                return
        if audio_key and not await asyncio.to_thread(check_minio_exists, audio_key):
            return

        ready_shots.append({**shot, "visual_key": visual_key, "audio_key": audio_key})

    if not ready_shots:
        return

    locked = await r.set(
        f"episode:{episode_id}:assembling",
        "1",
        nx=True,
        ex=settings["assembly_lock_ttl_sec"],
    )
    if not locked:
        return
    if await r.hexists("episodes:completed", episode_id):
        await r.delete(f"episode:{episode_id}:assembling")
        return

    width = int(manifest.get("width") or 1280)
    height = int(manifest.get("height") or 720)
    log.info(
        "[Episode %s] 全部 %s 个分镜素材就绪，启动 FFmpeg 自动合片 (%sx%s)",
        episode_id,
        len(ready_shots),
        width,
        height,
    )
    _spawn(
        asyncio.to_thread(
            assemble_episode_task,
            episode_id,
            ready_shots,
            manifest.get("bgm_url"),
            float(manifest.get("bgm_volume", 0.15)),
            minio_client,
            settings["minio_bucket"],
            settings["public_minio_url"],
            settings["redis_url"],
            width,
            height,
        ),
        name=f"assemble-{episode_id}",
    )


async def _maybe_trigger_assembly(
    episode_id: Optional[str], shot_id: Optional[str]
) -> None:
    assert r is not None
    ids: set[str] = set()
    if episode_id:
        ids.add(episode_id)
    safe = sanitize_shot_id(shot_id)
    if safe:
        members = await r.smembers(f"shot:{safe}:episodes")
        ids.update(members)
    for eid in ids:
        _spawn(check_and_trigger_assembly(eid), name=f"check-assemble-{eid}")


@app.get("/health")
async def health():
    if r is None or minio_client is None:
        raise HTTPException(status_code=503, detail="gateway starting")
    try:
        pong = await r.ping()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"redis unavailable: {exc}") from exc
    return {
        "status": "ok",
        "redis": bool(pong),
        "ffmpeg": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
        "colab_cli": bool(shutil.which(os.getenv("COLAB_CLI_BIN", "colab") or "colab")),
    }


@app.get("/media/{bucket_name}/{object_key:path}")
async def proxy_media(
    bucket_name: str,
    object_key: str,
    request: Request,
    authorization: Optional[str] = Header(None),
):
    """单域名模式下的 MinIO 媒体流转发（支持 Range 拖动），无需单独暴露 MinIO 端口。"""
    if minio_client is None or not settings:
        raise HTTPException(status_code=503, detail="storage not ready")
    if bucket_name != settings["minio_bucket"]:
        raise HTTPException(status_code=404, detail="Bucket not found")
    clean_key = object_key.lstrip("/")
    if not clean_key or ".." in clean_key.split("/"):
        raise HTTPException(status_code=400, detail="Invalid object key")
    if not settings.get("minio_public_read", True):
        verify_api_key(authorization)

    try:
        stat = await asyncio.to_thread(minio_client.stat_object, bucket_name, clean_key)
    except S3Error as exc:
        if exc.code in {"NoSuchKey", "NoSuchObject", "NoSuchBucket"}:
            raise HTTPException(status_code=404, detail="Object not found") from exc
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    size = int(stat.size or 0)
    content_type = stat.content_type or "application/octet-stream"
    range_header = request.headers.get("range")
    offset = 0
    length = size
    status_code = 200
    headers: dict[str, str] = {"Accept-Ranges": "bytes"}

    if range_header and range_header.startswith("bytes=") and size > 0:
        spec = range_header[6:].split(",", 1)[0].strip()
        start_s, _, end_s = spec.partition("-")
        try:
            if start_s == "":
                suffix = int(end_s)
                offset = max(0, size - suffix)
                length = size - offset
            else:
                offset = int(start_s)
                end_pos = int(end_s) if end_s else size - 1
                end_pos = min(end_pos, size - 1)
                if offset < 0 or offset >= size or end_pos < offset:
                    raise HTTPException(status_code=416, detail="Range Not Satisfiable")
                length = end_pos - offset + 1
            status_code = 206
            headers["Content-Range"] = f"bytes {offset}-{offset + length - 1}/{size}"
        except ValueError as exc:
            raise HTTPException(status_code=416, detail="Invalid Range") from exc

    headers["Content-Length"] = str(length)

    def _stream():
        obj = minio_client.get_object(bucket_name, clean_key, offset=offset, length=length)
        try:
            for chunk in obj.stream(64 * 1024):
                yield chunk
        finally:
            obj.close()
            obj.release_conn()

    return StreamingResponse(_stream(), status_code=status_code, media_type=content_type, headers=headers)


@app.post("/v1/images/generations")
async def generate_image(
    req: ImageGenRequest, authorization: Optional[str] = Header(None)
):
    verify_api_key(authorization)
    assert r is not None

    fingerprint = f"{req.model}|{req.prompt}|{req.size}|{req.ref_image_url}|{req.seed}"
    object_key = make_object_key("images", "png", req.shot_id, fingerprint)

    if not req.force_regenerate:
        cached_url = await asyncio.to_thread(check_minio_exists, object_key)
        if cached_url:
            await _maybe_trigger_assembly(req.episode_id, req.shot_id)
            return {"created": int(time.time()), "data": [{"url": cached_url, "cached": True}]}

    # n>1 时仍只生成一张：与草稿行为一致，避免静默改接口。见 README。
    task_id = await _enqueue("image", object_key, req.model_dump())

    deadline = time.time() + settings["image_wait_timeout_sec"]
    while time.time() < deadline:
        raw = await r.hget("tasks:data", task_id)
        if not raw:
            raise HTTPException(status_code=500, detail="Task disappeared from store")
        data = json.loads(raw)
        if data["status"] == "completed":
            return {"created": int(time.time()), "data": [{"url": data["result_url"]}]}
        if data["status"] == "failed":
            raise HTTPException(status_code=500, detail=data.get("error", "Generation failed"))
        await asyncio.sleep(1.5)

    raise HTTPException(
        status_code=504,
        detail=f"Task {task_id} timed out waiting for GPU worker",
    )


@app.post("/v1/videos/generations")
async def generate_video(
    req: VideoGenRequest, authorization: Optional[str] = Header(None)
):
    verify_api_key(authorization)

    fingerprint = f"{req.model}|{req.image_url}|{req.prompt}|{req.duration_sec}"
    object_key = make_object_key("videos", "mp4", req.shot_id, fingerprint)

    if not req.force_regenerate:
        cached_url = await asyncio.to_thread(check_minio_exists, object_key)
        if cached_url:
            await _maybe_trigger_assembly(req.episode_id, req.shot_id)
            return {
                "task_id": "cached",
                "status": "completed",
                "url": cached_url,
                "result_url": cached_url,
                "cached": True,
            }

    task_id = await _enqueue("video", object_key, req.model_dump())
    return {"task_id": task_id, "status": "queued"}


@app.post("/v1/audio/generations")
async def generate_audio(
    req: AudioGenRequest, authorization: Optional[str] = Header(None)
):
    verify_api_key(authorization)

    fingerprint = f"{req.engine}|{req.character}|{req.text}|{req.ref_audio_url}|{req.ref_text}"
    object_key = make_object_key("audio", "wav", req.shot_id, fingerprint)

    if not req.force_regenerate:
        cached_url = await asyncio.to_thread(check_minio_exists, object_key)
        if cached_url:
            await _maybe_trigger_assembly(req.episode_id, req.shot_id)
            return {
                "task_id": "cached",
                "status": "completed",
                "url": cached_url,
                "result_url": cached_url,
                "cached": True,
            }

    task_id = await _enqueue("audio", object_key, req.model_dump())
    return {"task_id": task_id, "status": "queued"}


@app.post("/v1/episodes/register")
async def register_episode(
    req: EpisodeRegisterRequest, authorization: Optional[str] = Header(None)
):
    verify_api_key(authorization)
    assert r is not None

    ep_key = f"episode:{req.episode_id}:manifest"
    old_raw = await r.get(ep_key)
    if old_raw:
        try:
            old = json.loads(old_raw)
        except json.JSONDecodeError:
            old = {}
        for shot in old.get("shots") or []:
            sid = sanitize_shot_id(shot.get("shot_id"))
            if sid:
                await r.srem(f"shot:{sid}:episodes", req.episode_id)

    manifest = {
        "episode_id": req.episode_id,
        "bgm_url": req.bgm_url,
        "bgm_volume": req.bgm_volume,
        "shots": [_manifest_shot(shot) for shot in req.shots],
        "registered_at": time.time(),
    }
    await r.set(ep_key, json.dumps(manifest, ensure_ascii=False))
    for shot in manifest["shots"]:
        await r.sadd(f"shot:{shot['shot_id']}:episodes", req.episode_id)

    # 允许重新触发：清掉组装锁和旧成片标记。
    await r.delete(f"episode:{req.episode_id}:assembling")
    await r.hdel("episodes:completed", req.episode_id)
    await r.hdel("episodes:failed", req.episode_id)

    _spawn(
        check_and_trigger_assembly(req.episode_id),
        name=f"check-assemble-{req.episode_id}",
    )
    return {
        "episode_id": req.episode_id,
        "total_shots": len(req.shots),
        "status": "registered",
        "shots": [
            {
                "shot_id": s["shot_id"],
                "visual_key": s["visual_key"],
                "audio_key": s["audio_key"],
            }
            for s in manifest["shots"]
        ],
    }


@app.get("/v1/episodes/{episode_id}")
async def get_episode_status(
    episode_id: str, authorization: Optional[str] = Header(None)
):
    verify_api_key(authorization)
    assert r is not None
    safe = sanitize_shot_id(episode_id)
    if not safe:
        raise HTTPException(status_code=404, detail="Episode not found")
    raw = await r.get(f"episode:{safe}:manifest")
    if not raw:
        raise HTTPException(status_code=404, detail="Episode not found")
    manifest = json.loads(raw)
    result_url = await r.hget("episodes:completed", safe)
    error = await r.hget("episodes:failed", safe)
    assembling = await r.exists(f"episode:{safe}:assembling")
    if result_url:
        status = "completed"
    elif error:
        status = "failed"
    elif assembling:
        status = "assembling"
    else:
        status = "registered"
    return {
        "episode_id": safe,
        "status": status,
        "total_shots": len(manifest.get("shots") or []),
        "result_url": result_url,
        "error": error,
        "bgm_url": manifest.get("bgm_url"),
        "shots": [
            {
                "shot_id": s.get("shot_id"),
                "visual_type": s.get("visual_type"),
                "visual_key": s.get("visual_key"),
                "audio_key": s.get("audio_key"),
                "dialogue": s.get("dialogue"),
            }
            for s in manifest.get("shots") or []
        ],
    }


@app.get("/v1/tasks/{task_id}")
async def get_task_status(
    task_id: str, authorization: Optional[str] = Header(None)
):
    verify_api_key(authorization)
    assert r is not None
    raw = await r.hget("tasks:data", task_id)
    if not raw:
        raise HTTPException(status_code=404, detail="Task not found")
    return json.loads(raw)


async def _touch_worker(
    worker_id: Optional[str],
    *,
    capabilities: Optional[list[str]] = None,
    status: Optional[str] = None,
    current_task_id: Optional[str] = None,
    clear_task: bool = False,
    meta: Optional[dict[str, Any]] = None,
) -> None:
    if not worker_id or r is None:
        return
    prev: dict[str, Any] = {}
    raw = await r.hget("workers:registry", worker_id)
    if raw:
        try:
            prev = json.loads(raw)
        except json.JSONDecodeError:
            prev = {}
    prev["worker_id"] = worker_id
    prev["last_seen"] = time.time()
    if capabilities is not None:
        prev["capabilities"] = capabilities
    if status is not None:
        prev["status"] = status
    if clear_task:
        prev["current_task_id"] = None
    elif current_task_id is not None:
        prev["current_task_id"] = current_task_id
    if meta:
        prev["meta"] = meta
    await r.hset("workers:registry", worker_id, json.dumps(prev, ensure_ascii=False))


@app.post("/worker/pull")
async def worker_pull(
    req: WorkerPullRequest, x_worker_token: Optional[str] = Header(None)
):
    verify_worker(x_worker_token)
    assert r is not None

    await _touch_worker(
        req.worker_id,
        capabilities=req.capabilities,
        status="idle",
        clear_task=True,
        meta=req.meta,
    )

    queues = [f"queue:{cap}" for cap in req.capabilities]
    popped = await r.blpop(queues, timeout=15)
    if not popped:
        await _touch_worker(req.worker_id, status="idle", clear_task=True)
        return {"task": None}

    _, task_id = popped
    raw = await r.hget("tasks:data", task_id)
    if not raw:
        return {"task": None}

    task = json.loads(raw)
    if task.get("status") in {"completed", "failed"}:
        # 过期重入队后可能已经完成，丢弃这次领取。
        return {"task": None}

    task["status"] = "processing"
    task["worker_id"] = req.worker_id
    await r.hset("tasks:data", task_id, json.dumps(task, ensure_ascii=False))
    await r.hset(
        "tasks:processing",
        task_id,
        json.dumps({"worker_id": req.worker_id, "last_heartbeat": time.time()}),
    )
    await _touch_worker(
        req.worker_id,
        capabilities=req.capabilities,
        status="busy",
        current_task_id=task_id,
        meta=req.meta,
    )
    return {"task": task}


@app.post("/worker/heartbeat/{task_id}")
async def worker_heartbeat(
    task_id: str,
    x_worker_token: Optional[str] = Header(None),
    x_worker_id: Optional[str] = Header(None, alias="X-Worker-Id"),
):
    verify_worker(x_worker_token)
    assert r is not None
    raw = await r.hget("tasks:processing", task_id)
    wid = (x_worker_id or "").strip() or None
    if raw:
        try:
            meta = json.loads(raw)
        except json.JSONDecodeError:
            meta = {}
        meta["last_heartbeat"] = time.time()
        wid = wid or meta.get("worker_id")
        await r.hset("tasks:processing", task_id, json.dumps(meta))
    if wid:
        await _touch_worker(wid, status="busy", current_task_id=task_id)
    return {"ok": True}


async def _maybe_chain_auto_i2v(shot_id: Optional[str], image_url: str) -> Optional[str]:
    if not shot_id or r is None:
        return None
    safe = sanitize_shot_id(shot_id)
    if not safe:
        return None
    trigger_key = f"shot:{safe}:auto_i2v"
    raw = await r.get(trigger_key)
    if not raw:
        return None
    await r.delete(trigger_key)
    try:
        cfg = json.loads(raw)
    except json.JSONDecodeError:
        return None
    vid_key = shot_asset_key("videos", "mp4", safe)
    if not cfg.get("force_regenerate"):
        existing = await asyncio.to_thread(check_minio_exists, vid_key)
        if existing:
            return None
    vid_params = {
        "image_url": image_url,
        "prompt": cfg.get("prompt") or "",
        "model": cfg.get("model") or "wan2.2-i2v",
        "duration_sec": int(cfg.get("duration_sec") or 5),
        "shot_id": safe,
        "episode_id": cfg.get("episode_id"),
        "force_regenerate": bool(cfg.get("force_regenerate", False)),
    }
    vid_task_id = await _enqueue("video", vid_key, vid_params)
    log.info("[Auto-I2V] 首帧 %s 已落盘，自动入队视频任务 %s", safe, vid_task_id)
    return vid_task_id


@app.post("/worker/complete/{task_id}")
async def worker_complete(
    task_id: str,
    file: UploadFile = File(...),
    x_worker_token: Optional[str] = Header(None),
    x_worker_id: Optional[str] = Header(None, alias="X-Worker-Id"),
):
    verify_worker(x_worker_token)
    assert r is not None
    raw = await r.hget("tasks:data", task_id)
    if not raw:
        raise HTTPException(status_code=404, detail="Task not found")

    task = json.loads(raw)
    _reject_stale_worker(task, x_worker_id)

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty upload")
    if len(content) > settings["max_upload_bytes"]:
        raise HTTPException(status_code=413, detail="Upload exceeds MAX_UPLOAD_BYTES")

    content_type = CONTENT_TYPES.get(task["task_type"], "application/octet-stream")

    if task["task_type"] == "audio":
        try:
            task["duration"] = await asyncio.to_thread(
                probe_duration_bytes, content, ".wav"
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("任务 %s 测音频时长失败: %s", task_id, exc)

    def _put() -> None:
        assert minio_client is not None
        minio_client.put_object(
            settings["minio_bucket"],
            task["object_key"],
            io.BytesIO(content),
            length=len(content),
            content_type=content_type,
        )

    await asyncio.to_thread(_put)
    public_url = _public_url(task["object_key"])

    task["status"] = "completed"
    task["result_url"] = public_url
    task["url"] = public_url
    task["completed_at"] = time.time()
    await r.hset("tasks:data", task_id, json.dumps(task, ensure_ascii=False))
    await r.hdel("tasks:processing", task_id)
    await _touch_worker(x_worker_id or task.get("worker_id"), status="idle", clear_task=True)

    ep_id = task.get("episode_id") or (task.get("params") or {}).get("episode_id")
    shot_id = task.get("shot_id") or (task.get("params") or {}).get("shot_id")
    chained_video_task = None
    if task["task_type"] == "image" and shot_id:
        chained_video_task = await _maybe_chain_auto_i2v(shot_id, public_url)
    await _maybe_trigger_assembly(ep_id, shot_id)

    result: dict[str, Any] = {"status": "ok", "url": public_url}
    if "duration" in task:
        result["duration"] = task["duration"]
    if chained_video_task:
        result["chained_video_task_id"] = chained_video_task
    return result


@app.post("/worker/complete_json/{task_id}")
async def worker_complete_json(
    task_id: str,
    payload: dict[str, Any],
    x_worker_token: Optional[str] = Header(None),
    x_worker_id: Optional[str] = Header(None, alias="X-Worker-Id"),
):
    """用于无需上传大文件到 VPS 的任务（例如 Colab 离线拉取模型直存 Google Drive）。"""
    verify_worker(x_worker_token)
    assert r is not None
    raw = await r.hget("tasks:data", task_id)
    if not raw:
        raise HTTPException(status_code=404, detail="Task not found")
    task = json.loads(raw)
    _reject_stale_worker(task, x_worker_id)

    result_path = str(payload.get("drive_path") or task.get("object_key") or "")
    task["status"] = "completed"
    task["result_url"] = result_path
    task["url"] = result_path
    task["meta"] = payload
    task["completed_at"] = time.time()
    await r.hset("tasks:data", task_id, json.dumps(task, ensure_ascii=False))
    await r.hdel("tasks:processing", task_id)
    await _touch_worker(x_worker_id or task.get("worker_id"), status="idle", clear_task=True)
    return {"status": "ok", "drive_path": result_path}


@app.post("/worker/fail/{task_id}")
async def worker_fail(
    task_id: str,
    error: str = "Unknown error",
    x_worker_token: Optional[str] = Header(None),
    x_worker_id: Optional[str] = Header(None, alias="X-Worker-Id"),
):
    verify_worker(x_worker_token)
    assert r is not None
    if len(error) > 4000:
        error = error[:4000]
    raw = await r.hget("tasks:data", task_id)
    wid = x_worker_id
    if raw:
        task = json.loads(raw)
        _reject_stale_worker(task, x_worker_id)
        wid = wid or task.get("worker_id")
        task["status"] = "failed"
        task["error"] = error
        await r.hset("tasks:data", task_id, json.dumps(task, ensure_ascii=False))
    await r.hdel("tasks:processing", task_id)
    await _touch_worker(wid, status="idle", clear_task=True)
    return {"status": "recorded"}


def _register_runtime() -> None:
    runtime.get_redis = lambda: r
    runtime.get_minio = lambda: minio_client
    runtime.get_settings = lambda: settings
    runtime.verify_api_key = verify_api_key
    runtime.verify_worker = verify_worker
    runtime.enqueue = _enqueue
    runtime.check_minio_exists = check_minio_exists
    runtime.public_url = _public_url
    runtime.sanitize_shot_id = sanitize_shot_id
    runtime.require_safe_id = require_safe_id
    runtime.make_object_key = make_object_key
    runtime.shot_asset_key = shot_asset_key
    runtime.check_and_trigger_assembly = check_and_trigger_assembly
    runtime.maybe_trigger_assembly = _maybe_trigger_assembly


_register_runtime()

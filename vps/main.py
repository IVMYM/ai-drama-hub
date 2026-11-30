"""AI Drama Hub 网关：Toonflow 兼容 API + Redis 队列 + MinIO 断点续传 + 心跳看门狗。

VPS 只做控制面，不跑任何模型推理。Kaggle / 智算 / Colab 上的 Worker
通过 HTTPS 访问本服务的 FastAPI 端口领取任务并回传成品，无需直连 Redis 或 MinIO。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager, suppress
from typing import Any, Optional

import redis.asyncio as aioredis
from fastapi import FastAPI, File, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from minio import Minio
from minio.error import S3Error
from pydantic import BaseModel, Field, field_validator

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    global settings, r, minio_client
    settings = load_settings()
    r = aioredis.from_url(settings["redis_url"], decode_responses=True)
    minio_client = await asyncio.to_thread(init_minio, settings)
    wd_task = asyncio.create_task(watchdog_loop(), name="watchdog")
    log.info(
        "网关已启动（桶=%s，生图等待=%ss，心跳超时=%ss）",
        settings["minio_bucket"],
        settings["image_wait_timeout_sec"],
        settings["task_heartbeat_timeout_sec"],
    )
    try:
        yield
    finally:
        wd_task.cancel()
        with suppress(asyncio.CancelledError):
            await wd_task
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


def make_object_key(
    task_type: str, ext: str, shot_id: Optional[str], fingerprint: str
) -> str:
    """确定性路径：传了可用的 shot_id 按分镜存，否则按参数哈希存。"""
    if shot_id:
        safe_id = "".join(c for c in shot_id if c.isalnum() or c in ("-", "_"))
        if safe_id:
            return f"{task_type}/{safe_id}.{ext}"
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:16]
    return f"{task_type}/cache_{digest}.{ext}"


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


class ImageGenRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8000)
    model: str = Field(default="flux-dev-pulid", min_length=1, max_length=128)
    size: str = Field(default="1024x576", pattern=r"^[0-9]{2,5}x[0-9]{2,5}$")
    n: int = Field(default=1, ge=1, le=8)
    shot_id: Optional[str] = Field(default=None, max_length=128)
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

    @field_validator("shot_id", "ref_image_url")
    @classmethod
    def empty_to_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value or None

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
    force_regenerate: bool = False

    @field_validator("image_url")
    @classmethod
    def check_image_url(cls, value: str) -> str:
        value = value.strip()
        if not (value.startswith("http://") or value.startswith("https://")):
            raise ValueError("image_url 必须是 http 或 https URL")
        return value

    @field_validator("shot_id")
    @classmethod
    def empty_shot_to_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value or None


class WorkerPullRequest(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=128)
    capabilities: list[str] = Field(default_factory=lambda: ["image"])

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
            if cap in {"image", "video"} and cap not in allowed:
                allowed.append(cap)
        if not allowed:
            raise ValueError("capabilities 只能是 image 和/或 video")
        return allowed


async def _enqueue(task_type: str, object_key: str, params: dict[str, Any]) -> str:
    assert r is not None
    prefix = "img" if task_type == "image" else "vid"
    task_id = f"{prefix}_{uuid.uuid4().hex[:12]}"
    task_payload = {
        "task_id": task_id,
        "task_type": task_type,
        "status": "queued",
        "object_key": object_key,
        "params": params,
        "result_url": None,
        "created_at": time.time(),
        "retries": 0,
    }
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


@app.get("/health")
async def health():
    if r is None or minio_client is None:
        raise HTTPException(status_code=503, detail="gateway starting")
    try:
        pong = await r.ping()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"redis unavailable: {exc}") from exc
    return {"status": "ok", "redis": bool(pong)}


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
            return {
                "task_id": "cached",
                "status": "completed",
                "url": cached_url,
                "result_url": cached_url,
                "cached": True,
            }

    task_id = await _enqueue("video", object_key, req.model_dump())
    return {"task_id": task_id, "status": "queued"}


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


@app.post("/worker/pull")
async def worker_pull(
    req: WorkerPullRequest, x_worker_token: Optional[str] = Header(None)
):
    verify_worker(x_worker_token)
    assert r is not None

    queues = [f"queue:{cap}" for cap in req.capabilities]
    popped = await r.blpop(queues, timeout=15)
    if not popped:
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
    return {"task": task}


@app.post("/worker/heartbeat/{task_id}")
async def worker_heartbeat(
    task_id: str, x_worker_token: Optional[str] = Header(None)
):
    verify_worker(x_worker_token)
    assert r is not None
    raw = await r.hget("tasks:processing", task_id)
    if raw:
        try:
            meta = json.loads(raw)
        except json.JSONDecodeError:
            meta = {}
        meta["last_heartbeat"] = time.time()
        await r.hset("tasks:processing", task_id, json.dumps(meta))
    return {"ok": True}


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

    content_type = "image/png" if task["task_type"] == "image" else "video/mp4"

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
    return {"status": "ok", "url": public_url}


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
    if raw:
        task = json.loads(raw)
        _reject_stale_worker(task, x_worker_id)
        task["status"] = "failed"
        task["error"] = error
        await r.hset("tasks:data", task_id, json.dumps(task, ensure_ascii=False))
    await r.hdel("tasks:processing", task_id)
    return {"status": "recorded"}

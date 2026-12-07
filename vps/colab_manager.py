"""Colab 账号池（google-colab-cli 隔离调度）与 Google Drive 模型仓 / 离线下载管理。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field, field_validator

from runtime import runtime

log = logging.getLogger("ai-drama-hub.colab")

colab_router = APIRouter(prefix="/api/colab", tags=["colab"])
models_router = APIRouter(prefix="/api", tags=["models"])

SAFE_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")
SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")

ALLOWED_GPUS = {"CPU", "T4", "L4", "A100", "H100"}
ALLOWED_TIERS = {"pro", "free", "storage"}
ALLOWED_AUTH_MODES = {"adc", "oauth2"}
ALLOWED_MODEL_SUBDIRS = {
    "checkpoints",
    "diffusion_models",
    "text_encoders",
    "clip_vision",
    "loras",
    "vae",
    "pulid",
    "controlnet",
    "upscale_models",
    "workflows",
    "wildcards",
}

# 与 Civitai 油猴脚本一致的目录映射
TYPE_TO_SUBDIR = {
    "checkpoint": "checkpoints",
    "checkpoints": "checkpoints",
    "diffusion_model": "diffusion_models",
    "diffusion_models": "diffusion_models",
    "unet": "diffusion_models",
    "text_encoder": "text_encoders",
    "text_encoders": "text_encoders",
    "clip_vision": "clip_vision",
    "lora": "loras",
    "loras": "loras",
    "locon": "loras",
    "dora": "loras",
    "lycoris": "loras",
    "vae": "vae",
    "pulid": "pulid",
    "controlnet": "controlnet",
    "upscaler": "upscale_models",
    "upscale_models": "upscale_models",
    "workflows": "workflows",
    "workflow": "workflows",
    "wildcards": "wildcards",
}

PRESET_BUNDLES: list[dict[str, Any]] = [
    {
        "id": "flux-pulid",
        "name": "Flux.1-dev FP8 + PuLID v0.9.1（分镜生图 + 角色锁脸主力）",
        "vram": "T4 16GB / L4 24GB",
        "files": [
            {
                "subdir": "checkpoints",
                "filename": "flux1-dev-fp8.safetensors",
                "url": "https://huggingface.co/Comfy-Org/flux1-dev/resolve/main/flux1-dev-fp8.safetensors",
                "size_hint": "17.2 GB",
            },
            {
                "subdir": "pulid",
                "filename": "pulid_flux_v0.9.1.safetensors",
                "url": "https://huggingface.co/guozinan/PuLID/resolve/main/pulid_flux_v0.9.1.safetensors",
                "size_hint": "1.1 GB",
            },
        ],
    },
    {
        "id": "wan22-14b",
        "name": "Wan 2.2 A14B FP8 双专家 I2V（Colab Pro L4/A100 高清图生视频）",
        "vram": "L4 24GB / A100 40GB+",
        "files": [
            {
                "subdir": "diffusion_models",
                "filename": "wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors",
                "url": "https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files/diffusion_models/wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors",
                "size_hint": "14.3 GB",
            },
            {
                "subdir": "diffusion_models",
                "filename": "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors",
                "url": "https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files/diffusion_models/wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors",
                "size_hint": "14.3 GB",
            },
            {
                "subdir": "text_encoders",
                "filename": "umt5_xxl_fp8_e4m3fn_scaled.safetensors",
                "url": "https://huggingface.co/Comfy-Org/Wan_2.1_ComfyUI_repackaged/resolve/main/split_files/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors",
                "size_hint": "6.7 GB",
            },
            {
                "subdir": "vae",
                "filename": "wan_2.1_vae.safetensors",
                "url": "https://huggingface.co/Comfy-Org/Wan_2.1_ComfyUI_repackaged/resolve/main/split_files/vae/wan_2.1_vae.safetensors",
                "size_hint": "254 MB",
            },
        ],
    },
    {
        "id": "wan22-5b",
        "name": "Wan 2.2 TI2V-5B 轻量 720p（快速抽卡、低 CCU 消耗）",
        "vram": "L4 24GB / T4 16GB",
        "files": [
            {
                "subdir": "diffusion_models",
                "filename": "wan2.2_ti2v_5B_fp16.safetensors",
                "url": "https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files/diffusion_models/wan2.2_ti2v_5B_fp16.safetensors",
                "size_hint": "10.0 GB",
            },
            {
                "subdir": "text_encoders",
                "filename": "umt5_xxl_fp8_e4m3fn_scaled.safetensors",
                "url": "https://huggingface.co/Comfy-Org/Wan_2.1_ComfyUI_repackaged/resolve/main/split_files/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors",
                "size_hint": "6.7 GB",
            },
            {
                "subdir": "vae",
                "filename": "wan2.2_vae.safetensors",
                "url": "https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files/vae/wan2.2_vae.safetensors",
                "size_hint": "1.4 GB",
            },
        ],
    },
]


def _accounts_root() -> Path:
    raw = os.getenv("COLAB_ACCOUNTS_DIR", "/data/colab_accounts").strip() or "/data/colab_accounts"
    root = Path(raw)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        fallback = Path(tempfile.gettempdir()) / "ai-drama-hub-colab"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback
    return root


def _accounts_index_path() -> Path:
    return _accounts_root() / "accounts.json"


def _load_accounts() -> dict[str, dict[str, Any]]:
    idx = _accounts_index_path()
    if not idx.is_file():
        return {}
    try:
        data = json.loads(idx.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_accounts(data: dict[str, dict[str, Any]]) -> None:
    idx = _accounts_index_path()
    idx.parent.mkdir(parents=True, exist_ok=True)
    idx.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _validate_alias(alias: str) -> str:
    alias = (alias or "").strip()
    if not SAFE_ALIAS_RE.match(alias):
        raise HTTPException(
            status_code=400,
            detail="账号别名只能包含字母、数字、._-，长度 1–48",
        )
    return alias


def _account_dir(alias: str) -> Path:
    alias = _validate_alias(alias)
    d = _accounts_root() / alias
    for sub in ("home", "xdg_config", "xdg_data"):
        p = d / sub
        p.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass
    return d


def _colab_bin() -> Optional[str]:
    custom = os.getenv("COLAB_CLI_BIN", "").strip()
    if custom and Path(custom).is_file():
        return custom
    return shutil.which("colab")


def _build_account_env(alias: str, auth_mode: str) -> tuple[dict[str, str], Path]:
    acc_dir = _account_dir(alias)
    env = os.environ.copy()
    env["HOME"] = str(acc_dir / "home")
    env["XDG_CONFIG_HOME"] = str(acc_dir / "xdg_config")
    env["XDG_DATA_HOME"] = str(acc_dir / "xdg_data")
    env["NO_COLOR"] = "1"
    adc_path = acc_dir / "adc.json"
    if auth_mode == "adc" and adc_path.is_file():
        env["GOOGLE_APPLICATION_CREDENTIALS"] = str(adc_path)
    else:
        env.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
    return env, acc_dir / "sessions.json"


async def _run_colab_cmd(
    alias: str,
    auth_mode: str,
    args: list[str],
    *,
    timeout: float = 45.0,
) -> dict[str, Any]:
    cli = _colab_bin()
    if not cli:
        return {
            "ok": False,
            "returncode": -1,
            "stdout": "",
            "stderr": "未检测到 google-colab-cli（colab 命令）。请使用 Python 3.12+ 镜像重建或执行 pip install google-colab-cli。",
        }
    env, cfg_path = _build_account_env(alias, auth_mode)
    full_cmd = [cli, "--auth", auth_mode, "--config", str(cfg_path), *args]
    try:
        proc = await asyncio.create_subprocess_exec(
            *full_cmd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        stdout = (stdout_b or b"").decode("utf-8", errors="replace").strip()
        stderr = (stderr_b or b"").decode("utf-8", errors="replace").strip()
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
        }
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "returncode": -2,
            "stdout": "",
            "stderr": f"colab 命令超时（>{timeout}s），若首次未授权请改用 ADC 凭据或在 VPS 终端完成 OAuth2 登录。",
        }
    except Exception as exc:
        return {"ok": False, "returncode": -3, "stdout": "", "stderr": str(exc)}


def _scrub_colab_history(acc_dir: Path, session_name: str, secrets: list[str]) -> None:
    """清理 colab-cli 历史记录中可能写入的 WORKER_TOKEN，防止明文落盘。"""
    hist_candidates = [
        acc_dir / "home" / ".config" / "colab-cli" / "history" / f"{session_name}.jsonl",
        acc_dir / "xdg_config" / "colab-cli" / "history" / f"{session_name}.jsonl",
    ]
    for hist in hist_candidates:
        if not hist.is_file():
            continue
        try:
            text = hist.read_text(encoding="utf-8", errors="replace")
            for sec in secrets:
                if sec:
                    text = text.replace(sec, "***REDACTED***")
            hist.write_text(text, encoding="utf-8")
            os.chmod(hist, 0o600)
        except OSError:
            pass


def _auth(authorization: Optional[str]) -> None:
    if runtime.verify_api_key:
        runtime.verify_api_key(authorization)


def _auth_worker(x_worker_token: Optional[str]) -> None:
    if runtime.verify_worker:
        runtime.verify_worker(x_worker_token)


def _redis():
    r = runtime.get_redis() if runtime.get_redis else None
    if r is None:
        raise HTTPException(status_code=503, detail="Redis not initialized")
    return r


class ColabAccountPayload(BaseModel):
    alias: str = Field(..., min_length=1, max_length=48)
    email: str = Field(default="", max_length=128)
    tier: str = Field(default="pro")
    auth_mode: str = Field(default="adc")
    drive_root: str = Field(default="/content/drive/MyDrive/AI_Studio", max_length=256)
    notes: str = Field(default="", max_length=512)

    @field_validator("alias")
    @classmethod
    def check_alias(cls, v: str) -> str:
        v = v.strip()
        if not SAFE_ALIAS_RE.match(v):
            raise ValueError("alias 只能包含字母、数字、._-")
        return v

    @field_validator("tier")
    @classmethod
    def check_tier(cls, v: str) -> str:
        v = (v or "pro").strip().lower()
        if v not in ALLOWED_TIERS:
            raise ValueError("tier 只能是 pro / free / storage")
        return v

    @field_validator("auth_mode")
    @classmethod
    def check_mode(cls, v: str) -> str:
        v = (v or "adc").strip().lower()
        if v not in ALLOWED_AUTH_MODES:
            raise ValueError("auth_mode 只能是 adc 或 oauth2")
        return v


class AdcCredentialsPayload(BaseModel):
    credentials_json: str = Field(..., min_length=20, max_length=32768)


class StartSessionPayload(BaseModel):
    alias: str = Field(..., min_length=1, max_length=48)
    session_name: str = Field(default="drama-pro", min_length=1, max_length=48)
    gpu: str = Field(default="L4")
    high_mem: bool = False

    @field_validator("alias")
    @classmethod
    def check_alias(cls, v: str) -> str:
        v = v.strip()
        if not SAFE_ALIAS_RE.match(v):
            raise ValueError("alias 非法")
        return v

    @field_validator("session_name")
    @classmethod
    def check_session(cls, v: str) -> str:
        v = v.strip()
        if not SAFE_SESSION_RE.match(v):
            raise ValueError("session_name 只能包含字母、数字、_-")
        return v

    @field_validator("gpu")
    @classmethod
    def check_gpu(cls, v: str) -> str:
        v = (v or "L4").strip().upper()
        if v not in ALLOWED_GPUS:
            raise ValueError("gpu 只能是 CPU / T4 / L4 / A100 / H100")
        return v


class StopSessionPayload(BaseModel):
    alias: str = Field(..., min_length=1, max_length=48)
    session_name: str = Field(..., min_length=1, max_length=48)


class BootstrapWorkerPayload(BaseModel):
    alias: str = Field(..., min_length=1, max_length=48)
    session_name: str = Field(..., min_length=1, max_length=48)
    vps_url: str = Field(..., min_length=8, max_length=512)
    capabilities: str = Field(default="image,video")
    workflow_mode: str = Field(default="builtin-auto")
    wan_variant: str = Field(default="14b")
    repo_url: str = Field(default="https://github.com/IVMYM/ai-drama-hub.git", max_length=512)
    start_tts: bool = False
    tts_backend: str = Field(default="fish-speech")

    @field_validator("vps_url")
    @classmethod
    def check_vps(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("vps_url 必须以 http:// 或 https:// 开头")
        return v

    @field_validator("capabilities")
    @classmethod
    def check_caps(cls, v: str) -> str:
        parts = [p.strip().lower() for p in (v or "").split(",") if p.strip() in {"image", "video", "audio", "download"}]
        return ",".join(dict.fromkeys(parts)) or "image,video"

    @field_validator("workflow_mode")
    @classmethod
    def check_wf_mode(cls, v: str) -> str:
        v = (v or "builtin-auto").strip()
        if v not in {"json", "builtin-flux-pulid", "builtin-auto"}:
            raise ValueError("workflow_mode 只能是 json / builtin-flux-pulid / builtin-auto")
        return v

    @field_validator("wan_variant")
    @classmethod
    def check_wan(cls, v: str) -> str:
        v = (v or "14b").strip().lower()
        if v not in {"14b", "5b"}:
            raise ValueError("wan_variant 只能是 14b 或 5b")
        return v

    @field_validator("tts_backend")
    @classmethod
    def check_tts(cls, v: str) -> str:
        v = (v or "fish-speech").strip().lower()
        if v not in {"fish-speech", "cosyvoice"}:
            raise ValueError("tts_backend 只能是 fish-speech 或 cosyvoice")
        return v

    @field_validator("repo_url")
    @classmethod
    def check_repo(cls, v: str) -> str:
        v = v.strip()
        if not (v.startswith("https://") or v.startswith("http://")):
            raise ValueError("repo_url 必须是 http(s) 地址")
        return v


class QueueDownloadRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=4096)
    filename: str = Field(..., min_length=1, max_length=200)
    subdir: str = Field(default="checkpoints", max_length=64)
    model_type: Optional[str] = Field(default=None, max_length=64)
    source: str = Field(default="manual", max_length=64)
    trigger_words: list[str] = Field(default_factory=list, max_length=64)
    preview_url: Optional[str] = Field(default=None, max_length=2048)

    @field_validator("url")
    @classmethod
    def check_url(cls, v: str) -> str:
        v = v.strip()
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("url 必须以 http:// 或 https:// 开头")
        return v

    @field_validator("filename")
    @classmethod
    def check_filename(cls, v: str) -> str:
        v = Path((v or "").strip()).name
        if not SAFE_FILENAME_RE.match(v) or ".." in v:
            raise ValueError("filename 仅允许单级安全文件名（字母、数字、._-）")
        return v


class InventoryReportRequest(BaseModel):
    drive_root: str = Field(default="/content/drive/MyDrive/AI_Studio", max_length=256)
    files: dict[str, list[str]] = Field(default_factory=dict)
    has_snapshot: bool = False


@colab_router.get("/status")
async def get_colab_status(authorization: Optional[str] = Header(None)):
    _auth(authorization)
    cli = _colab_bin()
    accounts = _load_accounts()
    enriched: list[dict[str, Any]] = []
    for alias, meta in accounts.items():
        acc_dir = _accounts_root() / alias
        has_adc = (acc_dir / "adc.json").is_file()
        has_sessions = (acc_dir / "sessions.json").is_file()
        enriched.append(
            {
                **meta,
                "alias": alias,
                "has_adc": has_adc,
                "has_sessions_state": has_sessions,
            }
        )
    enriched.sort(key=lambda x: (0 if x.get("tier") == "pro" else 1, x.get("alias", "")))
    return {
        "cli_installed": bool(cli),
        "cli_path": cli,
        "accounts_dir": str(_accounts_root()),
        "accounts": enriched,
    }


@colab_router.post("/accounts")
async def upsert_colab_account(
    req: ColabAccountPayload,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    _account_dir(req.alias)
    accounts = _load_accounts()
    prev = accounts.get(req.alias) or {}
    accounts[req.alias] = {
        **prev,
        **req.model_dump(),
        "updated_at": time.time(),
    }
    _save_accounts(accounts)
    return {"ok": True, "account": accounts[req.alias]}


@colab_router.delete("/accounts/{alias}")
async def delete_colab_account(
    alias: str,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    alias = _validate_alias(alias)
    accounts = _load_accounts()
    accounts.pop(alias, None)
    _save_accounts(accounts)
    acc_dir = _accounts_root() / alias
    if acc_dir.exists():
        shutil.rmtree(acc_dir, ignore_errors=True)
    return {"ok": True}


@colab_router.post("/accounts/{alias}/credentials")
async def upload_account_adc(
    alias: str,
    req: AdcCredentialsPayload,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    alias = _validate_alias(alias)
    try:
        parsed = json.loads(req.credentials_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"ADC JSON 格式无效: {exc}") from exc
    if not isinstance(parsed, dict) or not parsed.get("refresh_token") or not parsed.get("client_id"):
        raise HTTPException(
            status_code=400,
            detail="ADC JSON 缺少 client_id 或 refresh_token（请粘贴 gcloud application_default_credentials.json）",
        )
    acc_dir = _account_dir(alias)
    adc_path = acc_dir / "adc.json"
    adc_path.write_text(json.dumps(parsed, indent=2), encoding="utf-8")
    try:
        os.chmod(adc_path, 0o600)
    except OSError:
        pass

    accounts = _load_accounts()
    if alias not in accounts:
        accounts[alias] = {"alias": alias, "tier": "pro", "auth_mode": "adc", "drive_root": "/content/drive/MyDrive/AI_Studio"}
    accounts[alias]["auth_mode"] = "adc"
    accounts[alias]["updated_at"] = time.time()
    _save_accounts(accounts)
    return {"ok": True, "alias": alias, "adc_saved": True}


@colab_router.get("/accounts/{alias}/oauth-command")
async def get_oauth_cli_command(
    alias: str,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    alias = _validate_alias(alias)
    acc_dir = _account_dir(alias)
    adc_cmd = (
        f"CLOUDSDK_CONFIG={acc_dir / 'gcloud'} gcloud auth application-default login "
        "--scopes=openid,https://www.googleapis.com/auth/cloud-platform,"
        "https://www.googleapis.com/auth/userinfo.email,"
        "https://www.googleapis.com/auth/colaboratory\n"
        f"# 完成后将 {acc_dir / 'gcloud' / 'application_default_credentials.json'} 粘贴到控制台 ADC 上传框，或复制到 {acc_dir / 'adc.json'}"
    )
    oauth_cmd = (
        f"HOME={acc_dir / 'home'} XDG_CONFIG_HOME={acc_dir / 'xdg_config'} "
        f"XDG_DATA_HOME={acc_dir / 'xdg_data'} "
        f"colab --auth oauth2 --config {acc_dir / 'sessions.json'} whoami"
    )
    return {"alias": alias, "adc_command": adc_cmd, "oauth2_command": oauth_cmd}


@colab_router.post("/accounts/{alias}/check")
async def check_colab_account(
    alias: str,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    alias = _validate_alias(alias)
    accounts = _load_accounts()
    meta = accounts.get(alias)
    if not meta:
        raise HTTPException(status_code=404, detail="未找到该账号")
    auth_mode = meta.get("auth_mode") or "adc"
    whoami_res = await _run_colab_cmd(alias, auth_mode, ["whoami"], timeout=25.0)
    usage_res = await _run_colab_cmd(alias, auth_mode, ["usage"], timeout=25.0)
    sessions_res = await _run_colab_cmd(alias, auth_mode, ["sessions"], timeout=25.0)

    meta["last_checked_at"] = time.time()
    meta["last_whoami"] = whoami_res["stdout"] or whoami_res["stderr"]
    meta["last_usage"] = usage_res["stdout"] or usage_res["stderr"]
    meta["last_sessions"] = sessions_res["stdout"] or sessions_res["stderr"]
    accounts[alias] = meta
    _save_accounts(accounts)
    return {
        "alias": alias,
        "whoami": whoami_res,
        "usage": usage_res,
        "sessions": sessions_res,
    }


@colab_router.post("/sessions/start")
async def start_colab_session(
    req: StartSessionPayload,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    accounts = _load_accounts()
    meta = accounts.get(req.alias)
    if not meta:
        raise HTTPException(status_code=404, detail="账号不存在，请先添加账号")
    auth_mode = meta.get("auth_mode") or "adc"

    args = ["new", "-s", req.session_name]
    if req.gpu != "CPU":
        args += ["--gpu", req.gpu]
    if req.high_mem:
        args.append("--high-mem")

    res = await _run_colab_cmd(req.alias, auth_mode, args, timeout=180.0)
    url_res = (
        await _run_colab_cmd(req.alias, auth_mode, ["url", "-s", req.session_name], timeout=20.0)
        if res["ok"]
        else None
    )
    return {
        "ok": res["ok"],
        "alias": req.alias,
        "session_name": req.session_name,
        "gpu": req.gpu,
        "result": res,
        "colab_url": (url_res or {}).get("stdout") if url_res and url_res.get("ok") else None,
    }


@colab_router.post("/sessions/stop")
async def stop_colab_session(
    req: StopSessionPayload,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    alias = _validate_alias(req.alias)
    if not SAFE_SESSION_RE.match(req.session_name):
        raise HTTPException(status_code=400, detail="session_name 非法")
    accounts = _load_accounts()
    meta = accounts.get(alias)
    if not meta:
        raise HTTPException(status_code=404, detail="账号不存在")
    auth_mode = meta.get("auth_mode") or "adc"
    res = await _run_colab_cmd(alias, auth_mode, ["stop", "-s", req.session_name], timeout=60.0)
    return {"ok": res["ok"], "result": res}


@colab_router.post("/sessions/url")
async def get_colab_session_url(
    req: StopSessionPayload,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    alias = _validate_alias(req.alias)
    if not SAFE_SESSION_RE.match(req.session_name):
        raise HTTPException(status_code=400, detail="session_name 非法")
    accounts = _load_accounts()
    meta = accounts.get(alias)
    if not meta:
        raise HTTPException(status_code=404, detail="账号不存在")
    auth_mode = meta.get("auth_mode") or "adc"
    res = await _run_colab_cmd(alias, auth_mode, ["url", "-s", req.session_name], timeout=20.0)
    return {"ok": res["ok"], "url": res["stdout"], "result": res}


@colab_router.post("/sessions/bootstrap")
async def bootstrap_colab_worker(
    req: BootstrapWorkerPayload,
    authorization: Optional[str] = Header(None),
):
    """通过 colab exec 在远端 Colab VM 上以独立会话进程启动 Worker，避免阻塞 WebSocket。"""
    _auth(authorization)
    alias = _validate_alias(req.alias)
    if not SAFE_SESSION_RE.match(req.session_name):
        raise HTTPException(status_code=400, detail="session_name 非法")
    accounts = _load_accounts()
    meta = accounts.get(alias)
    if not meta:
        raise HTTPException(status_code=404, detail="账号不存在")
    auth_mode = meta.get("auth_mode") or "adc"
    cfg = runtime.get_settings() if runtime.get_settings else {}
    worker_token = cfg.get("worker_token") or ""
    if not worker_token:
        raise HTTPException(status_code=500, detail="网关 WORKER_TOKEN 未就绪")

    drive_root = meta.get("drive_root") or "/content/drive/MyDrive/AI_Studio"
    script = f"""
import os, subprocess, sys
from pathlib import Path

repo_dir = Path("/tmp/ai-drama-hub")
if not repo_dir.exists():
    subprocess.run(["git", "clone", "--depth", "1", {req.repo_url!r}, str(repo_dir)], check=True)
else:
    subprocess.run(["git", "-C", str(repo_dir), "pull", "--ff-only"], check=False)

subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(repo_dir / "worker" / "requirements.txt")], check=True)

drive_root = Path({drive_root!r})
if (drive_root / "env" / "comfyui_snapshot.tar").is_file():
    subprocess.run([sys.executable, str(repo_dir / "scripts" / "colab_snapshot.py"), "restore", "--drive-root", str(drive_root)], check=True)
    subprocess.run([sys.executable, str(repo_dir / "scripts" / "colab_snapshot.py"), "stage", "--drive-root", str(drive_root), "--profile", "all"], check=False)

env = os.environ.copy()
env["VPS_URL"] = {req.vps_url!r}
env["WORKER_TOKEN"] = {worker_token!r}
env["CAPABILITIES"] = {req.capabilities!r}
env["WORKFLOW_MODE"] = {req.workflow_mode!r}
env["WAN_VARIANT"] = {req.wan_variant!r}
env["WORKER_ID"] = {f"colab-{alias}-{req.session_name}"!r}
if (drive_root / "workflows").is_dir():
    env["WORKFLOWS_DIR"] = str(drive_root / "workflows")
if Path("/tmp/ComfyUI/_pydeps").is_dir():
    env["PYTHONPATH"] = "/tmp/ComfyUI/_pydeps:" + env.get("PYTHONPATH", "")

comfy_args = [sys.executable, "/tmp/ComfyUI/main.py", "--listen", "127.0.0.1", "--port", "8188"]
try:
    import torch
    if torch.cuda.is_available() and "T4" in torch.cuda.get_device_name(0).upper():
        comfy_args += ["--lowvram", "--force-fp16"]
except Exception:
    pass

if Path("/tmp/ComfyUI/main.py").is_file() and ("image" in env["CAPABILITIES"] or "video" in env["CAPABILITIES"]):
    subprocess.Popen(
        comfy_args,
        cwd="/tmp/ComfyUI",
        env=env,
        stdout=open("/tmp/comfyui.log", "w"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    subprocess.Popen(
        [sys.executable, str(repo_dir / "worker" / "comfy_worker.py")],
        cwd=str(repo_dir / "worker"),
        env=env,
        stdout=open("/tmp/comfy_worker.log", "w"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
if {req.start_tts!r}:
    t_env = env.copy()
    t_env["TTS_BACKEND"] = {req.tts_backend!r}
    t_env["TTS_API_URL"] = "http://127.0.0.1:18080" if {req.tts_backend!r} == "fish-speech" else "http://127.0.0.1:50000"
    subprocess.Popen(
        [sys.executable, str(repo_dir / "worker" / "tts_worker.py")],
        cwd=str(repo_dir / "worker"),
        env=t_env,
        stdout=open("/tmp/tts_worker.log", "w"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
if "download" in {req.capabilities!r} or drive_root.exists():
    d_env = env.copy()
    d_env["DRIVE_ROOT"] = str(drive_root)
    subprocess.Popen(
        [sys.executable, str(repo_dir / "worker" / "download_worker.py")],
        cwd=str(repo_dir / "worker"),
        env=d_env,
        stdout=open("/tmp/download_worker.log", "w"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
print("BOOTSTRAP_STARTED", str(drive_root), drive_root.exists())
""".strip()

    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as tmp:
        tmp.write(script)
        tmp_path = Path(tmp.name)

    try:
        res = await _run_colab_cmd(
            alias,
            auth_mode,
            ["exec", "-s", req.session_name, "-f", str(tmp_path), "--timeout", "180"],
            timeout=200.0,
        )
    finally:
        tmp_path.unlink(missing_ok=True)
        _scrub_colab_history(_account_dir(alias), req.session_name, [worker_token])

    return {"ok": res["ok"], "result": res}


def _resolve_model_subdir(subdir: str, model_type: Optional[str]) -> str:
    if model_type:
        mapped = TYPE_TO_SUBDIR.get(model_type.strip().lower())
        if mapped:
            return mapped
    clean = (subdir or "checkpoints").strip().lower()
    if clean in TYPE_TO_SUBDIR:
        clean = TYPE_TO_SUBDIR[clean]
    if clean not in ALLOWED_MODEL_SUBDIRS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的模型目录 {subdir!r}，允许: {sorted(ALLOWED_MODEL_SUBDIRS)}",
        )
    return clean


async def _enqueue_download_internal(req: QueueDownloadRequest) -> dict[str, Any]:
    subdir = _resolve_model_subdir(req.subdir, req.model_type)
    folder = subdir if subdir in {"workflows", "wildcards"} else f"models/{subdir}"
    object_key = f"drive/{folder}/{req.filename}"
    params = {
        "url": req.url,
        "subdir": subdir,
        "target_relpath": f"{folder}/{req.filename}",
        "filename": req.filename,
        "source": req.source,
        "trigger_words": req.trigger_words,
        "preview_url": req.preview_url,
    }
    task_id = await runtime.enqueue("download", object_key, params)
    return {
        "task_id": task_id,
        "status": "queued",
        "subdir": subdir,
        "target_relpath": params["target_relpath"],
    }


@models_router.post("/queue_download")
async def queue_download_compat(
    req: QueueDownloadRequest,
    authorization: Optional[str] = Header(None),
):
    """兼容 Civitai 油猴脚本的离线拉取入库接口，直接投递到 queue:download。"""
    _auth(authorization)
    return await _enqueue_download_internal(req)


@models_router.post("/models/download")
async def queue_model_download(
    req: QueueDownloadRequest,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    return await _enqueue_download_internal(req)


@models_router.post("/models/inventory")
async def update_inventory_api(
    req: InventoryReportRequest,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    payload = {**req.model_dump(), "updated_at": time.time()}
    await r.set("models:inventory", json.dumps(payload, ensure_ascii=False))
    return {"ok": True}


@models_router.post("/worker/inventory")
async def update_inventory_worker(
    req: InventoryReportRequest,
    x_worker_token: Optional[str] = Header(None),
):
    _auth_worker(x_worker_token)
    r = _redis()
    payload = {**req.model_dump(), "updated_at": time.time()}
    await r.set("models:inventory", json.dumps(payload, ensure_ascii=False))
    return {"ok": True}


@models_router.get("/models/catalog")
async def get_models_catalog(authorization: Optional[str] = Header(None)):
    _auth(authorization)
    r = _redis()
    raw_inv = await r.get("models:inventory")
    inventory = json.loads(raw_inv) if raw_inv else {"drive_root": "/content/drive/MyDrive/AI_Studio", "files": {}, "has_snapshot": False}

    raw_tasks = await r.hgetall("tasks:data")
    downloads: list[dict[str, Any]] = []
    for raw in raw_tasks.values():
        try:
            t = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if t.get("task_type") == "download":
            downloads.append(t)
    downloads.sort(key=lambda x: float(x.get("created_at") or 0), reverse=True)

    return {
        "presets": PRESET_BUNDLES,
        "subdirs": sorted(ALLOWED_MODEL_SUBDIRS),
        "inventory": inventory,
        "downloads": downloads[:50],
    }

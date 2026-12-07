"""AI 短剧制作工坊路由：剧本拆解分镜、角色音色库、批量派单、单镜重绘与进度监控。"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile
from pydantic import BaseModel, Field, field_validator, model_validator

from runtime import runtime

log = logging.getLogger("ai-drama-hub.studio")

router = APIRouter(prefix="/api/studio", tags=["studio"])

ALLOWED_MOTIONS = {"zoom_in", "zoom_out", "pan_left", "pan_right"}
ALLOWED_ENGINES = {"fish-speech", "cosyvoice"}
ASPECT_IMAGE_SIZES = {
    "16:9": "1024x576",
    "9:16": "576x1024",
    "1:1": "1024x1024",
}
ASPECT_ASSEMBLY_DIMS = {
    "16:9": (1280, 720),
    "9:16": (720, 1280),
    "1:1": (1024, 1024),
}


def _redis():
    r = runtime.get_redis() if runtime.get_redis else None
    if r is None:
        raise HTTPException(status_code=503, detail="Redis not initialized")
    return r


def _minio():
    client = runtime.get_minio() if runtime.get_minio else None
    if client is None:
        raise HTTPException(status_code=503, detail="MinIO not initialized")
    return client


def _settings() -> dict[str, Any]:
    return runtime.get_settings() if runtime.get_settings else {}


def _auth(authorization: Optional[str]) -> None:
    if runtime.verify_api_key:
        runtime.verify_api_key(authorization)


def _mask_secret(secret: str) -> str:
    secret = (secret or "").strip()
    if not secret:
        return ""
    if len(secret) <= 8:
        return "*" * len(secret)
    return f"{secret[:4]}****{secret[-4:]}"


def _aspect_to_image_size(aspect_ratio: str) -> str:
    return ASPECT_IMAGE_SIZES.get(aspect_ratio, "1024x576")


def _aspect_to_dims(aspect_ratio: str) -> tuple[int, int]:
    return ASPECT_ASSEMBLY_DIMS.get(aspect_ratio, (1280, 720))


class LLMConfigRequest(BaseModel):
    base_url: str = Field(default="https://api.deepseek.com/v1", min_length=8, max_length=512)
    api_key: Optional[str] = Field(default=None, max_length=512)
    model: str = Field(default="deepseek-chat", min_length=1, max_length=128)

    @field_validator("base_url")
    @classmethod
    def check_base_url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("base_url 必须以 http:// 或 https:// 开头")
        return v

    @field_validator("model")
    @classmethod
    def strip_model(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("model 不能为空")
        return v


class StoryboardGenRequest(BaseModel):
    script_text: str = Field(..., min_length=10, max_length=40000)
    episode_id: str = Field(default="ep01", min_length=1, max_length=64)
    title: str = Field(default="未命名分集", max_length=128)
    style: str = Field(default="电影质感写实短剧，戏剧光影，8K 影视构图", max_length=512)
    aspect_ratio: str = Field(default="9:16")
    shot_count: int = Field(default=8, ge=1, le=60)
    save_draft: bool = True

    @field_validator("aspect_ratio")
    @classmethod
    def check_aspect(cls, v: str) -> str:
        v = v.strip()
        if v not in ASPECT_IMAGE_SIZES:
            raise ValueError("aspect_ratio 只能是 16:9、9:16 或 1:1")
        return v

    @field_validator("episode_id")
    @classmethod
    def check_ep(cls, v: str) -> str:
        if runtime.require_safe_id:
            return runtime.require_safe_id(v, "episode_id")
        return v.strip()


class PromptEnhanceRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=4000)
    kind: str = Field(default="image")
    style: str = Field(default="电影质感写实短剧", max_length=512)


class CharacterPayload(BaseModel):
    character_id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=64)
    description: str = Field(default="", max_length=1000)
    appearance_prompt: str = Field(default="", max_length=2000)
    portrait_url: Optional[str] = Field(default=None, max_length=2048)
    voice_engine: str = Field(default="fish-speech", max_length=32)
    ref_audio_url: Optional[str] = Field(default=None, max_length=2048)
    ref_text: str = Field(default="", max_length=2000)

    @field_validator("character_id")
    @classmethod
    def check_cid(cls, v: str) -> str:
        if runtime.require_safe_id:
            return runtime.require_safe_id(v, "character_id")
        return v.strip()

    @field_validator("voice_engine")
    @classmethod
    def check_engine(cls, v: str) -> str:
        v = (v or "fish-speech").strip().lower()
        if v not in ALLOWED_ENGINES:
            raise ValueError("voice_engine 只能是 fish-speech 或 cosyvoice")
        return v

    @field_validator("portrait_url", "ref_audio_url")
    @classmethod
    def check_optional_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("URL 必须以 http:// 或 https:// 开头")
        return v


class TestVoiceRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)
    shot_id: Optional[str] = Field(default=None, max_length=64)


class StudioShot(BaseModel):
    shot_id: str = Field(..., min_length=1, max_length=64)
    scene_title: str = Field(default="", max_length=128)
    visual_type: str = Field(default="image")
    motion: str = Field(default="zoom_in")
    camera: str = Field(default="", max_length=128)
    character_id: Optional[str] = Field(default=None, max_length=64)
    character: str = Field(default="", max_length=64)
    dialogue: str = Field(default="", max_length=4000)
    image_prompt: str = Field(default="", max_length=8000)
    video_prompt: str = Field(default="", max_length=8000)
    seed: int = Field(default=42, ge=0, le=2**63 - 1)
    duration_sec: int = Field(default=5, ge=1, le=30)
    fallback_duration: float = Field(default=3.0, ge=0.2, le=120.0)
    visual_model: str = Field(default="flux-dev-pulid", max_length=128)
    video_model: str = Field(default="wan2.2-i2v", max_length=128)

    @field_validator("shot_id")
    @classmethod
    def check_sid(cls, v: str) -> str:
        if runtime.require_safe_id:
            return runtime.require_safe_id(v, "shot_id")
        return v.strip()

    @field_validator("visual_type")
    @classmethod
    def check_vtype(cls, v: str) -> str:
        v = (v or "image").strip().lower()
        if v not in {"image", "video"}:
            raise ValueError("visual_type 只能是 image 或 video")
        return v

    @field_validator("motion")
    @classmethod
    def check_motion(cls, v: str) -> str:
        v = (v or "zoom_in").strip().lower()
        return v if v in ALLOWED_MOTIONS else "zoom_in"


class StudioEpisodePayload(BaseModel):
    episode_id: str = Field(..., min_length=1, max_length=64)
    title: str = Field(default="", max_length=128)
    aspect_ratio: str = Field(default="9:16")
    style: str = Field(default="", max_length=512)
    bgm_url: Optional[str] = Field(default=None, max_length=2048)
    bgm_volume: float = Field(default=0.15, ge=0.0, le=1.0)
    auto_chain_i2v: bool = True
    shots: list[StudioShot] = Field(default_factory=list, max_length=200)

    @field_validator("episode_id")
    @classmethod
    def check_ep(cls, v: str) -> str:
        if runtime.require_safe_id:
            return runtime.require_safe_id(v, "episode_id")
        return v.strip()

    @field_validator("aspect_ratio")
    @classmethod
    def check_aspect(cls, v: str) -> str:
        v = (v or "9:16").strip()
        if v not in ASPECT_IMAGE_SIZES:
            raise ValueError("aspect_ratio 只能是 16:9、9:16 或 1:1")
        return v

    @field_validator("bgm_url")
    @classmethod
    def check_bgm(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("bgm_url 必须以 http:// 或 https:// 开头")
        return v

    @model_validator(mode="after")
    def unique_shots(self) -> "StudioEpisodePayload":
        ids = [s.shot_id for s in self.shots]
        if len(ids) != len(set(ids)):
            raise ValueError("同一集内 shot_id 不能重复")
        return self


class DispatchRequest(BaseModel):
    mode: str = Field(default="all")  # all | keyframes_and_audio | videos | audio
    force_regenerate: bool = False
    shot_ids: Optional[list[str]] = None

    @field_validator("mode")
    @classmethod
    def check_mode(cls, v: str) -> str:
        v = (v or "all").strip().lower()
        if v not in {"all", "keyframes_and_audio", "videos", "audio"}:
            raise ValueError("mode 只能是 all / keyframes_and_audio / videos / audio")
        return v


class RegenerateShotRequest(BaseModel):
    target: str = Field(default="image")  # image | video | audio
    randomize_seed: bool = False
    force_regenerate: bool = True

    @field_validator("target")
    @classmethod
    def check_target(cls, v: str) -> str:
        v = (v or "image").strip().lower()
        if v not in {"image", "video", "audio"}:
            raise ValueError("target 只能是 image / video / audio")
        return v


async def _get_llm_config_raw() -> dict[str, str]:
    r = _redis()
    raw = await r.get("studio:llm_config")
    saved: dict[str, str] = {}
    if raw:
        try:
            saved = json.loads(raw)
        except json.JSONDecodeError:
            saved = {}
    return {
        "base_url": (saved.get("base_url") or os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")).strip().rstrip("/"),
        "api_key": (saved.get("api_key") or os.getenv("LLM_API_KEY", "")).strip(),
        "model": (saved.get("model") or os.getenv("LLM_MODEL", "deepseek-chat")).strip(),
    }


def _extract_json_payload(text: str) -> Any:
    cleaned = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, flags=re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    first_obj = cleaned.find("{")
    first_arr = cleaned.find("[")
    starts = [i for i in (first_obj, first_arr) if i != -1]
    if not starts:
        raise ValueError("LLM 未返回有效 JSON")
    start = min(starts)
    end = max(cleaned.rfind("}"), cleaned.rfind("]"))
    if end <= start:
        raise ValueError("LLM JSON 截断，无法解析")
    return json.loads(cleaned[start : end + 1])


async def _load_characters_map() -> dict[str, dict[str, Any]]:
    r = _redis()
    raw_map = await r.hgetall("studio:characters")
    out: dict[str, dict[str, Any]] = {}
    for cid, raw in raw_map.items():
        try:
            out[cid] = json.loads(raw)
        except json.JSONDecodeError:
            continue
    return out


async def _sync_episode_manifest(episode: dict[str, Any]) -> None:
    """将工坊剧集同步到网关的 episode:{id}:manifest，供 FFmpeg 自动合片使用。"""
    r = _redis()
    ep_id = episode["episode_id"]
    width, height = _aspect_to_dims(episode.get("aspect_ratio") or "9:16")

    old_raw = await r.get(f"episode:{ep_id}:manifest")
    if old_raw:
        try:
            old = json.loads(old_raw)
        except json.JSONDecodeError:
            old = {}
        for old_shot in old.get("shots") or []:
            old_sid = runtime.sanitize_shot_id(old_shot.get("shot_id")) if runtime.sanitize_shot_id else old_shot.get("shot_id")
            if old_sid:
                await r.srem(f"shot:{old_sid}:episodes", ep_id)

    manifest_shots: list[dict[str, Any]] = []
    for shot in episode.get("shots") or []:
        sid = shot["shot_id"]
        vtype = "video" if shot.get("visual_type") == "video" else "image"
        visual_key = runtime.shot_asset_key("videos" if vtype == "video" else "images", "mp4" if vtype == "video" else "png", sid)
        has_dialogue = bool((shot.get("dialogue") or "").strip())
        audio_key = runtime.shot_asset_key("audio", "wav", sid) if has_dialogue else None
        manifest_shots.append(
            {
                "shot_id": sid,
                "dialogue": shot.get("dialogue") or "",
                "visual_type": vtype,
                "motion": shot.get("motion") or "zoom_in",
                "fallback_duration": float(shot.get("fallback_duration") or 3.0),
                "visual_key": visual_key,
                "audio_key": audio_key,
            }
        )

    manifest = {
        "episode_id": ep_id,
        "bgm_url": episode.get("bgm_url"),
        "bgm_volume": float(episode.get("bgm_volume", 0.15)),
        "width": width,
        "height": height,
        "shots": manifest_shots,
        "registered_at": time.time(),
    }
    await r.set(f"episode:{ep_id}:manifest", json.dumps(manifest, ensure_ascii=False))
    for s in manifest_shots:
        await r.sadd(f"shot:{s['shot_id']}:episodes", ep_id)
    await r.delete(f"episode:{ep_id}:assembling")
    await r.hdel("episodes:completed", ep_id)
    await r.hdel("episodes:failed", ep_id)


@router.get("/auth/verify")
async def verify_studio_auth(authorization: Optional[str] = Header(None)):
    _auth(authorization)
    return {"ok": True}


@router.get("/llm/config")
async def get_llm_config(authorization: Optional[str] = Header(None)):
    _auth(authorization)
    cfg = await _get_llm_config_raw()
    return {
        "base_url": cfg["base_url"],
        "model": cfg["model"],
        "has_api_key": bool(cfg["api_key"]),
        "api_key_masked": _mask_secret(cfg["api_key"]),
    }


@router.put("/llm/config")
async def update_llm_config(
    req: LLMConfigRequest,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    current = await _get_llm_config_raw()
    api_key = (req.api_key or "").strip() or current["api_key"]
    saved = {
        "base_url": req.base_url,
        "api_key": api_key,
        "model": req.model,
        "updated_at": time.time(),
    }
    await r.set("studio:llm_config", json.dumps(saved, ensure_ascii=False))
    return {
        "ok": True,
        "base_url": saved["base_url"],
        "model": saved["model"],
        "has_api_key": bool(api_key),
        "api_key_masked": _mask_secret(api_key),
    }


@router.post("/llm/storyboard")
async def llm_generate_storyboard(
    req: StoryboardGenRequest,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    cfg = await _get_llm_config_raw()
    if not cfg["api_key"]:
        raise HTTPException(
            status_code=400,
            detail="未配置 LLM API Key：请先在「系统设置」中填写兼容 OpenAI 的 LLM Key，或在环境变量设置 LLM_API_KEY。",
        )

    chars_map = await _load_characters_map()
    char_briefs = [
        {
            "character_id": c["character_id"],
            "name": c["name"],
            "appearance_prompt": c.get("appearance_prompt", ""),
        }
        for c in chars_map.values()
    ]

    sys_prompt = (
        "你是资深 AI 短剧导演兼分镜师。请将用户提供的剧本或小说段落拆解为可直接用于 Flux+PuLID 生图、Wan2.2 I2V 视频与配音的分镜 JSON。\n"
        "严格输出 JSON 对象，格式为：{\"title\": \"分集标题\", \"shots\": [...] }，不要输出任何额外说明。\n"
        "每个 shot 必须包含字段：\n"
        "- shot_id: 如 " + f"{req.episode_id}_s01\n"
        "- scene_title: 简短中文场次/镜头说明（6~16字）\n"
        "- visual_type: 'image' 或 'video'。遵循分级渲染策略：约 60%-70% 用 'image'（静态/推拉运镜，省算力），仅动作、大幅表情、高潮转场镜头用 'video'\n"
        "- motion: 'zoom_in' | 'zoom_out' | 'pan_left' | 'pan_right'\n"
        "- camera: 中文景别与运镜说明，如 '特写 / 缓慢推镜'\n"
        "- character_id: 优先匹配角色库里的 character_id，无台词或旁白可填 ''\n"
        "- character: 说话角色中文名，无台词留空 ''\n"
        "- dialogue: 角色台词（自然口语，简体中文；纯氛围空镜留空 ''）\n"
        "- image_prompt: 英文电影级生图提示词（包含画面构图、景别、光影、人物神态与服饰动作，风格锚定：" + req.style + "）\n"
        "- video_prompt: 英文动态运镜提示词（描述镜头运动与人物动作，供 Wan2.2 I2V 使用；若 visual_type='image' 也可简短填写备用）\n"
        "- duration_sec: 整数 3~8\n"
        "- fallback_duration: 无台词镜头默认时长（秒，如 2.5 或 3.0）"
    )
    user_prompt = (
        f"画面比例: {req.aspect_ratio}\n"
        f"目标分镜数: 约 {req.shot_count} 镜\n"
        f"已有角色库: {json.dumps(char_briefs, ensure_ascii=False)}\n\n"
        f"剧本内容:\n{req.script_text}"
    )

    endpoint = f"{cfg['base_url']}/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {cfg['api_key']}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": cfg["model"],
                    "temperature": 0.6,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:600]
        raise HTTPException(
            status_code=502,
            detail=f"LLM 接口请求失败 ({exc.response.status_code}): {body}",
        ) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM 请求异常: {exc}") from exc

    content = (
        (((data.get("choices") or [{}])[0]).get("message") or {}).get("content")
        or ""
    )
    try:
        parsed = _extract_json_payload(content)
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"LLM 返回内容无法解析为分镜 JSON: {exc}",
        ) from exc

    raw_shots = parsed.get("shots") if isinstance(parsed, dict) else parsed
    if not isinstance(raw_shots, list) or not raw_shots:
        raise HTTPException(status_code=502, detail="LLM 未生成有效的 shots 数组")

    name_to_cid = {c["name"]: c["character_id"] for c in chars_map.values() if c.get("name")}
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_shots, start=1):
        if not isinstance(item, dict):
            continue
        raw_sid = str(item.get("shot_id") or f"{req.episode_id}_s{idx:02d}")
        safe_sid = runtime.sanitize_shot_id(raw_sid) if runtime.sanitize_shot_id else raw_sid
        if not safe_sid or safe_sid in seen_ids:
            safe_sid = f"{req.episode_id}_s{idx:02d}"
        seen_ids.add(safe_sid)

        char_name = str(item.get("character") or "").strip()
        cid = str(item.get("character_id") or "").strip() or name_to_cid.get(char_name) or None
        if cid and cid not in chars_map:
            cid = name_to_cid.get(char_name) or None

        vtype = str(item.get("visual_type") or "image").strip().lower()
        if vtype not in {"image", "video"}:
            vtype = "image"
        motion = str(item.get("motion") or "zoom_in").strip().lower()
        if motion not in ALLOWED_MOTIONS:
            motion = "zoom_in"

        shot = StudioShot(
            shot_id=safe_sid,
            scene_title=str(item.get("scene_title") or f"镜头 {idx}")[:128],
            visual_type=vtype,
            motion=motion,
            camera=str(item.get("camera") or "")[:128],
            character_id=cid,
            character=char_name[:64],
            dialogue=str(item.get("dialogue") or "")[:4000],
            image_prompt=str(item.get("image_prompt") or "")[:8000],
            video_prompt=str(item.get("video_prompt") or "")[:8000],
            seed=42 + idx * 7,
            duration_sec=max(1, min(30, int(item.get("duration_sec") or 5))),
            fallback_duration=max(0.5, min(60.0, float(item.get("fallback_duration") or 3.0))),
        )
        normalized.append(shot.model_dump())

    ep_title = (
        (parsed.get("title") if isinstance(parsed, dict) else None)
        or req.title
        or req.episode_id
    )
    result = {
        "episode_id": req.episode_id,
        "title": str(ep_title)[:128],
        "aspect_ratio": req.aspect_ratio,
        "style": req.style,
        "shots": normalized,
    }

    if req.save_draft:
        r = _redis()
        ep_payload = StudioEpisodePayload(
            episode_id=req.episode_id,
            title=result["title"],
            aspect_ratio=req.aspect_ratio,
            style=req.style,
            shots=[StudioShot(**s) for s in normalized],
        )
        now = time.time()
        stored = {
            **ep_payload.model_dump(),
            "created_at": now,
            "updated_at": now,
        }
        await r.hset("studio:episodes", req.episode_id, json.dumps(stored, ensure_ascii=False))
        await _sync_episode_manifest(stored)

    return result


@router.post("/llm/enhance")
async def llm_enhance_prompt(
    req: PromptEnhanceRequest,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    cfg = await _get_llm_config_raw()
    if not cfg["api_key"]:
        raise HTTPException(status_code=400, detail="未配置 LLM API Key")
    sys_msg = (
        "You are an expert prompt engineer for Flux and Wan2.2 AI cinema. "
        "Rewrite the user's draft into one crisp, vivid English prompt suitable for "
        f"{'image keyframe generation' if req.kind == 'image' else 'image-to-video motion prompting'}. "
        f"Visual style: {req.style}. Output ONLY the rewritten English prompt."
    )
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(
            f"{cfg['base_url']}/chat/completions",
            headers={
                "Authorization": f"Bearer {cfg['api_key']}",
                "Content-Type": "application/json",
            },
            json={
                "model": cfg["model"],
                "temperature": 0.5,
                "messages": [
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": req.prompt},
                ],
            },
        )
        resp.raise_for_status()
        data = resp.json()
    enhanced = (
        (((data.get("choices") or [{}])[0]).get("message") or {}).get("content")
        or req.prompt
    ).strip()
    return {"prompt": enhanced}


@router.get("/characters")
async def list_characters(authorization: Optional[str] = Header(None)):
    _auth(authorization)
    chars = await _load_characters_map()
    items = sorted(chars.values(), key=lambda x: x.get("updated_at", 0), reverse=True)
    return {"characters": items}


@router.post("/characters")
async def upsert_character(
    req: CharacterPayload,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    data = {**req.model_dump(), "updated_at": time.time()}
    await r.hset("studio:characters", req.character_id, json.dumps(data, ensure_ascii=False))
    return {"ok": True, "character": data}


@router.delete("/characters/{character_id}")
async def delete_character(
    character_id: str,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    removed = await r.hdel("studio:characters", character_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Character not found")
    return {"ok": True}


@router.post("/characters/{character_id}/test-voice")
async def test_character_voice(
    character_id: str,
    req: TestVoiceRequest,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    raw = await r.hget("studio:characters", character_id)
    if not raw:
        raise HTTPException(status_code=404, detail="Character not found")
    char = json.loads(raw)
    if not char.get("ref_audio_url"):
        raise HTTPException(status_code=400, detail="该角色尚未上传/配置参考音频 ref_audio_url")

    safe_cid = runtime.sanitize_shot_id(character_id) or "char"
    sid = runtime.sanitize_shot_id(req.shot_id) if (req.shot_id and runtime.sanitize_shot_id) else f"voicetest_{safe_cid}_{uuid.uuid4().hex[:6]}"
    object_key = f"audio/{sid}.wav"
    params = {
        "text": req.text,
        "character": char.get("name") or character_id,
        "ref_audio_url": char["ref_audio_url"],
        "ref_text": char.get("ref_text") or "",
        "engine": char.get("voice_engine") or "fish-speech",
        "shot_id": sid,
        "episode_id": None,
        "force_regenerate": True,
    }
    task_id = await runtime.enqueue("audio", object_key, params)
    return {"task_id": task_id, "status": "queued", "shot_id": sid}


@router.post("/upload")
async def upload_studio_asset(
    kind: str = Form(...),
    item_id: str = Form(default=""),
    file: UploadFile = File(...),
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    cfg = _settings()
    client = _minio()
    kind = (kind or "").strip().lower()
    if kind not in {"portrait", "voice", "bgm", "shot_image"}:
        raise HTTPException(status_code=400, detail="kind 只能是 portrait / voice / bgm / shot_image")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="上传文件为空")
    max_bytes = min(int(cfg.get("max_upload_bytes", 512 * 1024 * 1024)), 128 * 1024 * 1024)
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail="文件超过 128MiB 上限")

    orig_name = file.filename or "upload.bin"
    ext = Path(orig_name).suffix.lower()
    if kind in {"portrait", "shot_image"}:
        if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            ext = ".png"
        content_type = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
    else:
        if ext not in {".wav", ".mp3", ".flac", ".ogg", ".m4a"}:
            ext = ".wav" if kind == "voice" else ".mp3"
        content_type = "audio/wav" if ext == ".wav" else "audio/mpeg"

    safe_id = (runtime.sanitize_shot_id(item_id) if runtime.sanitize_shot_id else item_id) or uuid.uuid4().hex[:10]
    folder_map = {
        "portrait": f"characters/{safe_id}{ext}",
        "voice": f"voices/{safe_id}{ext}",
        "bgm": f"bgm/{safe_id}{ext}",
        "shot_image": f"images/{safe_id}.png",
    }
    object_key = folder_map[kind]
    if kind == "shot_image":
        content_type = "image/png"

    def _put() -> None:
        client.put_object(
            cfg["minio_bucket"],
            object_key,
            io.BytesIO(content),
            length=len(content),
            content_type=content_type,
        )

    await asyncio.to_thread(_put)
    return {
        "object_key": object_key,
        "url": runtime.public_url(object_key),
    }


@router.get("/episodes")
async def list_episodes(authorization: Optional[str] = Header(None)):
    _auth(authorization)
    r = _redis()
    raw_eps = await r.hgetall("studio:episodes")
    completed = await r.hgetall("episodes:completed")
    failed = await r.hgetall("episodes:failed")

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ep_id, raw in raw_eps.items():
        seen.add(ep_id)
        try:
            ep = json.loads(raw)
        except json.JSONDecodeError:
            continue
        assembling = bool(await r.exists(f"episode:{ep_id}:assembling"))
        if ep_id in completed:
            status = "completed"
        elif ep_id in failed:
            status = "failed"
        elif assembling:
            status = "assembling"
        else:
            status = "draft"
        items.append(
            {
                "episode_id": ep_id,
                "title": ep.get("title") or ep_id,
                "aspect_ratio": ep.get("aspect_ratio") or "9:16",
                "shot_count": len(ep.get("shots") or []),
                "status": status,
                "result_url": completed.get(ep_id),
                "error": failed.get(ep_id),
                "updated_at": ep.get("updated_at") or 0,
            }
        )

    # 也收录直接通过 /v1/episodes/register 创建的剧集
    for ep_id, url in completed.items():
        if ep_id not in seen:
            items.append(
                {
                    "episode_id": ep_id,
                    "title": ep_id,
                    "aspect_ratio": "16:9",
                    "shot_count": 0,
                    "status": "completed",
                    "result_url": url,
                    "error": None,
                    "updated_at": 0,
                }
            )

    items.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
    return {"episodes": items}


@router.post("/episodes")
async def save_episode(
    req: StudioEpisodePayload,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    existing_raw = await r.hget("studio:episodes", req.episode_id)
    created_at = time.time()
    if existing_raw:
        try:
            created_at = float(json.loads(existing_raw).get("created_at") or created_at)
        except Exception:
            pass
    data = {
        **req.model_dump(),
        "created_at": created_at,
        "updated_at": time.time(),
    }
    await r.hset("studio:episodes", req.episode_id, json.dumps(data, ensure_ascii=False))
    if data["shots"]:
        await _sync_episode_manifest(data)
    return {"ok": True, "episode": data}


@router.get("/episodes/{episode_id}")
async def get_episode_detail(
    episode_id: str,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    safe_ep = runtime.sanitize_shot_id(episode_id) if runtime.sanitize_shot_id else episode_id
    if not safe_ep:
        raise HTTPException(status_code=404, detail="Episode not found")

    raw = await r.hget("studio:episodes", safe_ep)
    if raw:
        ep = json.loads(raw)
    else:
        raw_manifest = await r.get(f"episode:{safe_ep}:manifest")
        if not raw_manifest:
            raise HTTPException(status_code=404, detail="Episode not found")
        manifest = json.loads(raw_manifest)
        ep = {
            "episode_id": safe_ep,
            "title": safe_ep,
            "aspect_ratio": "9:16" if (manifest.get("height", 720) > manifest.get("width", 1280)) else "16:9",
            "style": "",
            "bgm_url": manifest.get("bgm_url"),
            "bgm_volume": manifest.get("bgm_volume", 0.15),
            "auto_chain_i2v": True,
            "shots": manifest.get("shots") or [],
        }

    # 汇总本集各分镜的实时资产落盘状态
    enriched_shots: list[dict[str, Any]] = []
    for shot in ep.get("shots") or []:
        sid = shot["shot_id"]
        img_key = runtime.shot_asset_key("images", "png", sid)
        vid_key = runtime.shot_asset_key("videos", "mp4", sid)
        aud_key = runtime.shot_asset_key("audio", "wav", sid)
        img_url = await asyncio.to_thread(runtime.check_minio_exists, img_key)
        vid_url = await asyncio.to_thread(runtime.check_minio_exists, vid_key)
        aud_url = (
            await asyncio.to_thread(runtime.check_minio_exists, aud_key)
            if (shot.get("dialogue") or "").strip()
            else None
        )
        auto_i2v = bool(await r.exists(f"shot:{sid}:auto_i2v"))
        enriched_shots.append(
            {
                **shot,
                "keyframe_url": img_url,
                "video_url": vid_url,
                "audio_url": aud_url,
                "auto_i2v_pending": auto_i2v,
            }
        )

    result_url = await r.hget("episodes:completed", safe_ep)
    error = await r.hget("episodes:failed", safe_ep)
    assembling = bool(await r.exists(f"episode:{safe_ep}:assembling"))
    if result_url:
        status = "completed"
    elif error:
        status = "failed"
    elif assembling:
        status = "assembling"
    else:
        status = "registered"

    return {
        **ep,
        "shots": enriched_shots,
        "assembly_status": status,
        "result_url": result_url,
        "error": error,
    }


@router.delete("/episodes/{episode_id}")
async def delete_episode(
    episode_id: str,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    safe_ep = runtime.sanitize_shot_id(episode_id) if runtime.sanitize_shot_id else episode_id
    if not safe_ep:
        raise HTTPException(status_code=404, detail="Episode not found")
    await r.hdel("studio:episodes", safe_ep)
    await r.delete(f"episode:{safe_ep}:manifest")
    await r.delete(f"episode:{safe_ep}:assembling")
    await r.hdel("episodes:completed", safe_ep)
    await r.hdel("episodes:failed", safe_ep)
    return {"ok": True}


def _build_image_prompt(shot: dict[str, Any], char: Optional[dict[str, Any]], ep_style: str) -> str:
    parts: list[str] = []
    base = (shot.get("image_prompt") or "").strip()
    if char and (char.get("appearance_prompt") or "").strip():
        parts.append(char["appearance_prompt"].strip())
    if base:
        parts.append(base)
    elif shot.get("scene_title"):
        parts.append(str(shot["scene_title"]).strip())
    if ep_style and ep_style not in base:
        parts.append(ep_style.strip())
    return ", ".join(p for p in parts if p) or "cinematic film still"


@router.post("/episodes/{episode_id}/dispatch")
async def dispatch_episode(
    episode_id: str,
    req: DispatchRequest,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    raw = await r.hget("studio:episodes", episode_id)
    if not raw:
        raise HTTPException(status_code=404, detail="Episode not found")
    ep = json.loads(raw)
    shots = ep.get("shots") or []
    if not shots:
        raise HTTPException(status_code=400, detail="本集分镜为空，请先添加或用 AI 拆解分镜")

    await _sync_episode_manifest(ep)
    chars_map = await _load_characters_map()
    image_size = _aspect_to_image_size(ep.get("aspect_ratio") or "9:16")
    ep_style = (ep.get("style") or "").strip()
    target_set = set(req.shot_ids) if req.shot_ids else None

    queued: list[dict[str, str]] = []
    cached: list[dict[str, str]] = []
    chained_pending: list[str] = []

    for shot in shots:
        sid = shot["shot_id"]
        if target_set is not None and sid not in target_set:
            continue

        cid = shot.get("character_id")
        char = chars_map.get(cid) if cid else None
        if not char and shot.get("character"):
            for candidate in chars_map.values():
                if candidate.get("name") == shot.get("character"):
                    char = candidate
                    break

        img_key = runtime.shot_asset_key("images", "png", sid)
        vid_key = runtime.shot_asset_key("videos", "mp4", sid)
        aud_key = runtime.shot_asset_key("audio", "wav", sid)

        if req.mode in {"all", "keyframes_and_audio"}:
            img_exists = None if req.force_regenerate else await asyncio.to_thread(runtime.check_minio_exists, img_key)
            if img_exists:
                cached.append({"shot_id": sid, "type": "image", "url": img_exists})
            else:
                img_params = {
                    "prompt": _build_image_prompt(shot, char, ep_style),
                    "model": shot.get("visual_model") or "flux-dev-pulid",
                    "size": image_size,
                    "n": 1,
                    "shot_id": sid,
                    "episode_id": episode_id,
                    "ref_image_url": char.get("portrait_url") if char else None,
                    "seed": int(shot.get("seed") or 42),
                    "force_regenerate": req.force_regenerate,
                }
                tid = await runtime.enqueue("image", img_key, img_params)
                queued.append({"shot_id": sid, "type": "image", "task_id": tid})

        if req.mode in {"all", "keyframes_and_audio", "audio"} and (shot.get("dialogue") or "").strip():
            if char and char.get("ref_audio_url"):
                aud_exists = None if req.force_regenerate else await asyncio.to_thread(runtime.check_minio_exists, aud_key)
                if aud_exists:
                    cached.append({"shot_id": sid, "type": "audio", "url": aud_exists})
                else:
                    aud_params = {
                        "text": shot["dialogue"].strip(),
                        "character": char.get("name") or shot.get("character") or "speaker",
                        "ref_audio_url": char["ref_audio_url"],
                        "ref_text": char.get("ref_text") or "",
                        "engine": char.get("voice_engine") or "fish-speech",
                        "shot_id": sid,
                        "episode_id": episode_id,
                        "force_regenerate": req.force_regenerate,
                    }
                    tid = await runtime.enqueue("audio", aud_key, aud_params)
                    queued.append({"shot_id": sid, "type": "audio", "task_id": tid})

        if req.mode in {"all", "videos"} and shot.get("visual_type") == "video":
            vid_exists = None if req.force_regenerate else await asyncio.to_thread(runtime.check_minio_exists, vid_key)
            if vid_exists:
                cached.append({"shot_id": sid, "type": "video", "url": vid_exists})
            else:
                img_exists = await asyncio.to_thread(runtime.check_minio_exists, img_key)
                if img_exists and not (req.force_regenerate and req.mode == "all"):
                    vid_params = {
                        "image_url": img_exists,
                        "prompt": (shot.get("video_prompt") or shot.get("image_prompt") or "").strip(),
                        "model": shot.get("video_model") or "wan2.2-i2v",
                        "duration_sec": int(shot.get("duration_sec") or 5),
                        "shot_id": sid,
                        "episode_id": episode_id,
                        "force_regenerate": req.force_regenerate,
                    }
                    tid = await runtime.enqueue("video", vid_key, vid_params)
                    queued.append({"shot_id": sid, "type": "video", "task_id": tid})
                elif req.mode == "all" and ep.get("auto_chain_i2v", True):
                    # 首帧尚未落盘：写入 auto_i2v 链式触发器，首帧完成时自动派发 Wan I2V
                    auto_payload = {
                        "prompt": (shot.get("video_prompt") or shot.get("image_prompt") or "").strip(),
                        "model": shot.get("video_model") or "wan2.2-i2v",
                        "duration_sec": int(shot.get("duration_sec") or 5),
                        "shot_id": sid,
                        "episode_id": episode_id,
                        "force_regenerate": req.force_regenerate,
                    }
                    await r.set(
                        f"shot:{sid}:auto_i2v",
                        json.dumps(auto_payload, ensure_ascii=False),
                        ex=86400,
                    )
                    chained_pending.append(sid)

    if runtime.check_and_trigger_assembly:
        await runtime.check_and_trigger_assembly(episode_id)

    return {
        "episode_id": episode_id,
        "queued": queued,
        "cached": cached,
        "auto_i2v_chained": chained_pending,
    }


@router.post("/episodes/{episode_id}/shots/{shot_id}/regenerate")
async def regenerate_shot(
    episode_id: str,
    shot_id: str,
    req: RegenerateShotRequest,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    raw = await r.hget("studio:episodes", episode_id)
    if not raw:
        raise HTTPException(status_code=404, detail="Episode not found")
    ep = json.loads(raw)
    shots = ep.get("shots") or []
    shot = next((s for s in shots if s.get("shot_id") == shot_id), None)
    if not shot:
        raise HTTPException(status_code=404, detail="Shot not found")

    chars_map = await _load_characters_map()
    cid = shot.get("character_id")
    char = chars_map.get(cid) if cid else None
    if not char and shot.get("character"):
        for candidate in chars_map.values():
            if candidate.get("name") == shot.get("character"):
                char = candidate
                break

    if req.target == "image":
        if req.randomize_seed:
            shot["seed"] = int(time.time() * 1000) % 2_000_000_000
            ep["updated_at"] = time.time()
            await r.hset("studio:episodes", episode_id, json.dumps(ep, ensure_ascii=False))
        img_key = runtime.shot_asset_key("images", "png", shot_id)
        params = {
            "prompt": _build_image_prompt(shot, char, (ep.get("style") or "").strip()),
            "model": shot.get("visual_model") or "flux-dev-pulid",
            "size": _aspect_to_image_size(ep.get("aspect_ratio") or "9:16"),
            "n": 1,
            "shot_id": shot_id,
            "episode_id": episode_id,
            "ref_image_url": char.get("portrait_url") if char else None,
            "seed": int(shot.get("seed") or 42),
            "force_regenerate": req.force_regenerate,
        }
        tid = await runtime.enqueue("image", img_key, params)
        return {"task_id": tid, "target": "image", "seed": shot["seed"]}

    if req.target == "video":
        img_key = runtime.shot_asset_key("images", "png", shot_id)
        img_url = await asyncio.to_thread(runtime.check_minio_exists, img_key)
        if not img_url:
            raise HTTPException(status_code=400, detail="请先生成该分镜的首帧图片，再触发图生视频")
        vid_key = runtime.shot_asset_key("videos", "mp4", shot_id)
        params = {
            "image_url": img_url,
            "prompt": (shot.get("video_prompt") or shot.get("image_prompt") or "").strip(),
            "model": shot.get("video_model") or "wan2.2-i2v",
            "duration_sec": int(shot.get("duration_sec") or 5),
            "shot_id": shot_id,
            "episode_id": episode_id,
            "force_regenerate": req.force_regenerate,
        }
        tid = await runtime.enqueue("video", vid_key, params)
        return {"task_id": tid, "target": "video"}

    if not (shot.get("dialogue") or "").strip():
        raise HTTPException(status_code=400, detail="该分镜没有台词")
    if not char or not char.get("ref_audio_url"):
        raise HTTPException(status_code=400, detail="请先为该角色绑定参考音色音频 ref_audio_url")
    aud_key = runtime.shot_asset_key("audio", "wav", shot_id)
    params = {
        "text": shot["dialogue"].strip(),
        "character": char.get("name") or shot.get("character") or "speaker",
        "ref_audio_url": char["ref_audio_url"],
        "ref_text": char.get("ref_text") or "",
        "engine": char.get("voice_engine") or "fish-speech",
        "shot_id": shot_id,
        "episode_id": episode_id,
        "force_regenerate": req.force_regenerate,
    }
    tid = await runtime.enqueue("audio", aud_key, params)
    return {"task_id": tid, "target": "audio"}


@router.post("/episodes/{episode_id}/assemble")
async def trigger_episode_assembly(
    episode_id: str,
    force: bool = True,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    raw = await r.hget("studio:episodes", episode_id)
    if raw:
        await _sync_episode_manifest(json.loads(raw))
    elif force:
        await r.delete(f"episode:{episode_id}:assembling")
        await r.hdel("episodes:completed", episode_id)
        await r.hdel("episodes:failed", episode_id)

    if runtime.check_and_trigger_assembly:
        await runtime.check_and_trigger_assembly(episode_id)
    return {"ok": True, "episode_id": episode_id}


@router.get("/workers")
async def list_workers(authorization: Optional[str] = Header(None)):
    _auth(authorization)
    r = _redis()
    raw_workers = await r.hgetall("workers:registry")
    now = time.time()
    workers: list[dict[str, Any]] = []
    for wid, raw in raw_workers.items():
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        last_seen = float(item.get("last_seen") or 0)
        age = max(0.0, now - last_seen)
        online = age < 90.0
        workers.append(
            {
                **item,
                "worker_id": wid,
                "age_sec": round(age, 1),
                "online": online,
            }
        )
    workers.sort(key=lambda w: w.get("last_seen", 0), reverse=True)
    return {"workers": workers}


@router.get("/tasks")
async def list_tasks(
    limit: int = 100,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    limit = max(1, min(500, int(limit)))
    queues = {
        q: await r.llen(f"queue:{q}")
        for q in ("image", "video", "audio", "download")
    }
    raw_tasks = await r.hgetall("tasks:data")
    tasks: list[dict[str, Any]] = []
    for raw in raw_tasks.values():
        try:
            tasks.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    tasks.sort(key=lambda t: float(t.get("created_at") or 0), reverse=True)
    return {"queues": queues, "tasks": tasks[:limit]}


@router.post("/tasks/{task_id}/retry")
async def retry_task(
    task_id: str,
    authorization: Optional[str] = Header(None),
):
    _auth(authorization)
    r = _redis()
    raw = await r.hget("tasks:data", task_id)
    if not raw:
        raise HTTPException(status_code=404, detail="Task not found")
    task = json.loads(raw)
    task["status"] = "queued"
    task["retries"] = int(task.get("retries") or 0) + 1
    task.pop("error", None)
    task.pop("worker_id", None)
    await r.hset("tasks:data", task_id, json.dumps(task, ensure_ascii=False))
    await r.hdel("tasks:processing", task_id)
    task_type = task.get("task_type") or "image"
    await r.lpush(f"queue:{task_type}", task_id)
    return {"ok": True, "task_id": task_id, "status": "queued"}

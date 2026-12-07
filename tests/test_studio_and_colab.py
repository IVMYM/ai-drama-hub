"""AI Drama Hub 集成测试：Web 短剧工坊、Colab 多账号调度、Drive 离线下载与 Wan 2.2 工作流。"""

from __future__ import annotations

import io
import json
import os
import struct
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "vps"))
sys.path.insert(0, str(ROOT / "worker"))
sys.path.insert(0, str(ROOT / "scripts"))


class FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.lists: dict[str, list[str]] = {}
        self.sets: dict[str, set[str]] = {}

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        cnt = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                cnt += 1
        return cnt

    async def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    async def hget(self, name: str, key: str) -> str | None:
        return self.hashes.get(name, {}).get(key)

    async def hset(self, name: str, key: str, value: str) -> int:
        bucket = self.hashes.setdefault(name, {})
        is_new = key not in bucket
        bucket[key] = value
        return 1 if is_new else 0

    async def hdel(self, name: str, *keys: str) -> int:
        bucket = self.hashes.get(name, {})
        cnt = 0
        for k in keys:
            if k in bucket:
                del bucket[k]
                cnt += 1
        return cnt

    async def hgetall(self, name: str) -> dict[str, str]:
        return dict(self.hashes.get(name, {}))

    async def hexists(self, name: str, key: str) -> bool:
        return key in self.hashes.get(name, {})

    async def rpush(self, name: str, *values: str) -> int:
        lst = self.lists.setdefault(name, [])
        lst.extend(values)
        return len(lst)

    async def lpush(self, name: str, *values: str) -> int:
        lst = self.lists.setdefault(name, [])
        for v in values:
            lst.insert(0, v)
        return len(lst)

    async def llen(self, name: str) -> int:
        return len(self.lists.get(name, []))

    async def blpop(self, names: list[str], timeout: int = 0) -> tuple[str, str] | None:
        for n in names:
            lst = self.lists.get(n)
            if lst:
                return (n, lst.pop(0))
        return None

    async def sadd(self, name: str, *values: str) -> int:
        s = self.sets.setdefault(name, set())
        before = len(s)
        s.update(values)
        return len(s) - before

    async def srem(self, name: str, *values: str) -> int:
        s = self.sets.get(name, set())
        before = len(s)
        s.difference_update(values)
        return before - len(s)

    async def smembers(self, name: str) -> set[str]:
        return set(self.sets.get(name, set()))


class FakeMinioObj:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def stream(self, chunk_size: int = 65536):
        for i in range(0, len(self._data), chunk_size):
            yield self._data[i : i + chunk_size]

    def close(self) -> None:
        pass

    def release_conn(self) -> None:
        pass


class FakeMinio:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}

    def bucket_exists(self, bucket: str) -> bool:
        return True

    def make_bucket(self, bucket: str) -> None:
        pass

    def set_bucket_policy(self, bucket: str, policy: str) -> None:
        pass

    def put_object(self, bucket: str, key: str, data: io.BytesIO, length: int, content_type: str = "application/octet-stream"):
        self.objects[(bucket, key)] = (data.read(length), content_type)

    def stat_object(self, bucket: str, key: str):
        from minio.error import S3Error

        if (bucket, key) not in self.objects:
            raise S3Error(None, "NoSuchKey", "not found", key, "", "")
        body, ctype = self.objects[(bucket, key)]
        return types.SimpleNamespace(size=len(body), content_type=ctype)

    def get_object(self, bucket: str, key: str, offset: int = 0, length: int = 0):
        body, _ = self.objects[(bucket, key)]
        sliced = body[offset : offset + length] if length else body[offset:]
        return FakeMinioObj(sliced)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "test-api-key-1234567890")
    monkeypatch.setenv("WORKER_TOKEN", "test-worker-token-123456")
    monkeypatch.setenv("MINIO_ACCESS_KEY", "minioadmin")
    monkeypatch.setenv("MINIO_SECRET_KEY", "miniosecret123")
    monkeypatch.setenv("PUBLIC_MINIO_URL", "https://drama.example.com/media")
    monkeypatch.setenv("COLAB_ACCOUNTS_DIR", str(tmp_path / "colab_accounts"))

    import main as gateway_main

    fake_r = FakeRedis()
    fake_m = FakeMinio()

    monkeypatch.setattr(gateway_main, "init_minio", lambda cfg: fake_m)
    monkeypatch.setattr(gateway_main.aioredis, "from_url", lambda *a, **kw: fake_r)

    with TestClient(gateway_main.app) as tc:
        gateway_main.r = fake_r
        gateway_main.minio_client = fake_m
        yield tc, fake_r, fake_m, gateway_main


def _auth_hdr():
    return {"Authorization": "Bearer test-api-key-1234567890"}


def _worker_hdr(wid: str = "w-test"):
    return {"X-Worker-Token": "test-worker-token-123456", "X-Worker-Id": wid}


def test_auth_and_health(client):
    tc, *_ = client
    assert tc.get("/").status_code == 200
    assert tc.get("/api/studio/auth/verify").status_code == 401
    assert tc.get("/api/studio/auth/verify", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert tc.get("/api/studio/auth/verify", headers=_auth_hdr()).status_code == 200
    h = tc.get("/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"


def test_upload_and_media_range_proxy(client):
    tc, _, fake_m, _ = client
    payload = b"\x89PNG\r\n\x1a\n" + b"0123456789abcdef" * 4
    up = tc.post(
        "/api/studio/upload",
        headers=_auth_hdr(),
        data={"kind": "portrait", "item_id": "heroine"},
        files={"file": ("heroine.png", payload, "image/png")},
    )
    assert up.status_code == 200
    body = up.json()
    assert body["object_key"] == "characters/heroine.png"
    assert body["url"] == "https://drama.example.com/media/drama-assets/characters/heroine.png"

    # 测试全量读取与 Range 断点拖动
    full = tc.get("/media/drama-assets/characters/heroine.png")
    assert full.status_code == 200
    assert full.content == payload

    part = tc.get("/media/drama-assets/characters/heroine.png", headers={"Range": "bytes=0-7"})
    assert part.status_code == 206
    assert part.content == payload[:8]
    assert part.headers["content-range"] == f"bytes 0-7/{len(payload)}"

    # 拒绝路径穿越
    assert tc.get("/media/drama-assets/../../etc/passwd").status_code in (400, 404)


def test_llm_storyboard_dispatch_and_auto_i2v_chain(client):
    tc, fake_r, fake_m, _ = client

    # 1. 创建绑定定妆照和参考音频的角色
    char_res = tc.post(
        "/api/studio/characters",
        headers=_auth_hdr(),
        json={
            "character_id": "lin_wan",
            "name": "林晚",
            "appearance_prompt": "silver hair woman in trench coat",
            "portrait_url": "https://drama.example.com/media/drama-assets/characters/lin_wan.png",
            "voice_engine": "fish-speech",
            "ref_audio_url": "https://drama.example.com/media/drama-assets/voices/lin_wan.wav",
            "ref_text": "参考台词",
        },
    )
    assert char_res.status_code == 200

    # 2. 保存 LLM 配置并验证密钥脱敏
    cfg_put = tc.put(
        "/api/studio/llm/config",
        headers=_auth_hdr(),
        json={"base_url": "https://api.deepseek.com/v1", "api_key": "sk-secret-key-987654", "model": "deepseek-chat"},
    )
    assert cfg_put.status_code == 200
    assert "987654" not in cfg_put.json()["api_key_masked"] or cfg_put.json()["api_key_masked"].startswith("sk-s****")
    cfg_get = tc.get("/api/studio/llm/config", headers=_auth_hdr()).json()
    assert cfg_get["has_api_key"] is True
    assert "sk-secret-key-987654" not in json.dumps(cfg_get)

    # 3. 模拟 LLM 拆解分镜
    llm_fake_json = {
        "choices": [
            {
                "message": {
                    "content": "```json\n"
                    + json.dumps(
                        {
                            "title": "第一集：雨夜重逢",
                            "shots": [
                                {
                                    "shot_id": "ep01_s01",
                                    "scene_title": "雨夜街头",
                                    "visual_type": "video",
                                    "motion": "zoom_in",
                                    "character": "林晚",
                                    "dialogue": "你迟到了四分钟。",
                                    "image_prompt": "standing under neon rain",
                                    "video_prompt": "camera slowly pushes in as rain falls",
                                    "duration_sec": 5,
                                },
                                {
                                    "shot_id": "ep01_s02",
                                    "scene_title": "远景空镜",
                                    "visual_type": "image",
                                    "motion": "pan_left",
                                    "character": "",
                                    "dialogue": "",
                                    "image_prompt": "cyberpunk alley neon reflections",
                                    "video_prompt": "",
                                    "fallback_duration": 2.5,
                                },
                            ],
                        },
                        ensure_ascii=False,
                    )
                    + "\n```"
                }
            }
        ]
    }

    fake_resp = types.SimpleNamespace(
        status_code=200,
        json=lambda: llm_fake_json,
        raise_for_status=lambda: None,
    )
    with patch("studio.httpx.AsyncClient.post", new=AsyncMock(return_value=fake_resp)):
        sb = tc.post(
            "/api/studio/llm/storyboard",
            headers=_auth_hdr(),
            json={
                "script_text": "雨夜的霓虹灯下，林晚站在巷口说道：你迟到了四分钟。",
                "episode_id": "ep01",
                "aspect_ratio": "9:16",
                "shot_count": 2,
                "save_draft": True,
            },
        )
    assert sb.status_code == 200
    shots = sb.json()["shots"]
    assert len(shots) == 2
    assert shots[0]["character_id"] == "lin_wan"

    # 4. 派发整集生产 (mode=all)：ep01_s01 应进入 image + audio 并登记 auto_i2v
    disp = tc.post(
        "/api/studio/episodes/ep01/dispatch",
        headers=_auth_hdr(),
        json={"mode": "all", "force_regenerate": False},
    )
    assert disp.status_code == 200
    disp_data = disp.json()
    assert "ep01_s01" in disp_data["auto_i2v_chained"]
    assert len(disp_data["queued"]) == 3  # 2 image + 1 audio

    # 5. Worker 拉取 ep01_s01 的首帧任务并回传，应自动链式入队 video 任务！
    pull1 = tc.post(
        "/worker/pull",
        headers=_worker_hdr("colab-pro-1"),
        json={"worker_id": "colab-pro-1", "capabilities": ["image"], "meta": {"gpu": "L4"}},
    )
    t1 = pull1.json()["task"]
    assert t1["shot_id"] == "ep01_s01"
    assert t1["params"]["ref_image_url"] == "https://drama.example.com/media/drama-assets/characters/lin_wan.png"
    assert "silver hair woman in trench coat" in t1["params"]["prompt"]
    assert t1["params"]["size"] == "576x1024"

    comp1 = tc.post(
        f"/worker/complete/{t1['task_id']}",
        headers=_worker_hdr("colab-pro-1"),
        files={"file": ("ep01_s01.png", b"\x89PNG\r\n\x1a\nfake", "image/png")},
    )
    assert comp1.status_code == 200
    assert comp1.json().get("chained_video_task_id")

    # 拉取自动链式生成的视频任务
    pull_vid = tc.post(
        "/worker/pull",
        headers=_worker_hdr("colab-pro-1"),
        json={"worker_id": "colab-pro-1", "capabilities": ["video"]},
    )
    tv = pull_vid.json()["task"]
    assert tv["task_type"] == "video"
    assert tv["shot_id"] == "ep01_s01"
    assert tv["params"]["image_url"].endswith("/images/ep01_s01.png")

    # 检查在线 Worker 监控
    workers = tc.get("/api/studio/workers", headers=_auth_hdr()).json()["workers"]
    assert any(w["worker_id"] == "colab-pro-1" and w["online"] for w in workers)


def test_colab_account_pool_and_drive_downloads(client, tmp_path):
    tc, *_ = client

    # 添加两个隔离账号
    r1 = tc.post(
        "/api/colab/accounts",
        headers=_auth_hdr(),
        json={"alias": "google-one-pro", "email": "pro@example.com", "tier": "pro", "auth_mode": "adc"},
    )
    assert r1.status_code == 200
    r2 = tc.post(
        "/api/colab/accounts",
        headers=_auth_hdr(),
        json={"alias": "free-helper", "email": "free@example.com", "tier": "free", "auth_mode": "adc"},
    )
    assert r2.status_code == 200

    # 导入 ADC JSON
    adc = tc.post(
        "/api/colab/accounts/google-one-pro/credentials",
        headers=_auth_hdr(),
        json={
            "credentials_json": json.dumps(
                {
                    "client_id": "123.apps.googleusercontent.com",
                    "client_secret": "super-secret",
                    "refresh_token": "1//refresh",
                    "type": "authorized_user",
                }
            )
        },
    )
    assert adc.status_code == 200

    status = tc.get("/api/colab/status", headers=_auth_hdr()).json()
    pro_acc = next(a for a in status["accounts"] if a["alias"] == "google-one-pro")
    assert pro_acc["has_adc"] is True
    assert "super-secret" not in json.dumps(status)

    # 模拟 colab CLI 调用并验证隔离参数 --auth adc --config .../sessions.json
    captured_cmds = []

    class FakeProc:
        returncode = 0

        async def communicate(self):
            return b"CCU balance: 100.0", b""

    async def fake_exec(*cmd, **kwargs):
        captured_cmds.append((cmd, kwargs.get("env", {})))
        return FakeProc()

    with patch("colab_manager._colab_bin", return_value="/usr/local/bin/colab"), patch(
        "colab_manager.asyncio.create_subprocess_exec", side_effect=fake_exec
    ):
        chk = tc.post("/api/colab/accounts/google-one-pro/check", headers=_auth_hdr())
        assert chk.status_code == 200
        assert chk.json()["usage"]["ok"] is True

        start = tc.post(
            "/api/colab/sessions/start",
            headers=_auth_hdr(),
            json={"alias": "google-one-pro", "session_name": "wan-l4", "gpu": "L4", "high_mem": True},
        )
        assert start.status_code == 200
        assert start.json()["ok"] is True

    assert any("--gpu" in cmd and "L4" in cmd and "--high-mem" in cmd for cmd, _ in captured_cmds)
    assert all(
        "google-one-pro/adc.json" in env.get("GOOGLE_APPLICATION_CREDENTIALS", "")
        for _, env in captured_cmds
    )

    # 测试 Civitai 油猴兼容入库接口 + download_worker 完成回写 + 库存上报
    dl = tc.post(
        "/api/queue_download",
        headers=_auth_hdr(),
        json={
            "url": "https://huggingface.co/Comfy-Org/flux1-dev/resolve/main/flux1-dev-fp8.safetensors",
            "filename": "flux1-dev-fp8.safetensors",
            "model_type": "Checkpoint",
            "source": "civitai",
        },
    )
    assert dl.status_code == 200
    assert dl.json()["subdir"] == "checkpoints"

    pull_dl = tc.post(
        "/worker/pull",
        headers=_worker_hdr("dl-free-1"),
        json={"worker_id": "dl-free-1", "capabilities": ["download"]},
    )
    dl_task = pull_dl.json()["task"]
    assert dl_task["task_type"] == "download"

    comp_dl = tc.post(
        f"/worker/complete_json/{dl_task['task_id']}",
        headers=_worker_hdr("dl-free-1"),
        json={"drive_path": "/content/drive/MyDrive/AI_Studio/models/checkpoints/flux1-dev-fp8.safetensors", "size_bytes": 1234},
    )
    assert comp_dl.status_code == 200

    inv = tc.post(
        "/api/worker/inventory",
        headers=_worker_hdr("dl-free-1"),
        json={"drive_root": "/content/drive/MyDrive/AI_Studio", "files": {"checkpoints": ["flux1-dev-fp8.safetensors"]}, "has_snapshot": True},
    )
    assert inv.status_code == 200
    cat = tc.get("/api/models/catalog", headers=_auth_hdr()).json()
    assert cat["inventory"]["has_snapshot"] is True
    assert "flux1-dev-fp8.safetensors" in cat["inventory"]["files"]["checkpoints"]


def test_wan22_workflow_builder_and_drive_scripts(tmp_path):
    import colab_workflow_builder as wb
    import download_worker as dw
    import init_drive_structure as ids

    # (4*n)+1 帧数对齐
    for dur in (2, 3, 5, 7):
        frames = wb.wan_frame_count(dur, fps=16)
        assert (frames - 1) % 4 == 0

    # 竖屏 PNG 头探测 -> 自动选 480x832 (14B) 或 704x1280 (5B)
    portrait_png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 576, 1024) + b"\x00" * 16
    assert wb.pick_wan_resolution(portrait_png, variant="14b") == (480, 832)
    assert wb.pick_wan_resolution(portrait_png, variant="5b") == (704, 1280)

    wf14 = wb.build_wan22_i2v_workflow(
        {"task_id": "vid_01", "params": {"image_url": "https://x/a.png", "prompt": "pan", "duration_sec": 5}},
        lambda n, b: n,
        lambda u: portrait_png,
        variant="14b",
    )
    assert wf14["8"]["class_type"] == "WanImageToVideo"
    assert wf14["8"]["inputs"]["width"] == 480
    assert wf14["8"]["inputs"]["height"] == 832
    assert wf14["13"]["class_type"] == "SaveVideo"
    assert wf14["13"]["inputs"]["format"] == "mp4"
    assert "codec" not in wf14["13"]["inputs"]

    wf5 = wb.build_wan22_i2v_workflow(
        {"task_id": "vid_02", "params": {"image_url": "https://x/a.png", "prompt": "pan", "duration_sec": 5}},
        lambda n, b: n,
        lambda u: portrait_png,
        variant="5b",
    )
    assert wf5["7"]["class_type"] == "Wan22ImageToVideoLatent"

    # Drive 目录初始化 & download_worker 安全路径校验
    drive_root = tmp_path / "AI_Studio"
    created = ids.init_drive_structure(drive_root)
    assert len(created) == 14
    assert (drive_root / "configs" / "model_meta.json").is_file()

    safe_dst = dw.resolve_safe_target(drive_root, "loras", "my_lora.safetensors")
    assert safe_dst == (drive_root / "models" / "loras" / "my_lora.safetensors").resolve()
    with pytest.raises(ValueError):
        dw.resolve_safe_target(drive_root, "../etc", "passwd")
    with pytest.raises(ValueError):
        dw.resolve_safe_target(drive_root, "loras", "..")

    # Notebook JSON 校验
    nb = json.loads((ROOT / "notebooks" / "colab_studio_worker.ipynb").read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4
    assert len(nb["cells"]) >= 4


def test_v1_toonflow_compat_and_task_retry(client):
    tc, _, fake_m, _ = client

    # 预先写入对象验证 /v1 缓存命中
    fake_m.objects[("drama-assets", "images/legacy_s01.png")] = (b"\x89PNG\r\n\x1a\ncached", "image/png")
    img_res = tc.post(
        "/v1/images/generations",
        headers=_auth_hdr(),
        json={"prompt": "test shot", "shot_id": "legacy_s01"},
    )
    assert img_res.status_code == 200
    assert img_res.json()["data"][0]["cached"] is True

    vid_res = tc.post(
        "/v1/videos/generations",
        headers=_auth_hdr(),
        json={"image_url": "https://drama.example.com/media/drama-assets/images/legacy_s01.png", "shot_id": "legacy_s01"},
    )
    assert vid_res.status_code == 200
    vid_task_id = vid_res.json()["task_id"]

    # Worker 领取后标记失败，再从 Studio 任务监控重试
    pulled = tc.post(
        "/worker/pull",
        headers=_worker_hdr("w-fail"),
        json={"worker_id": "w-fail", "capabilities": ["video"]},
    )
    assert pulled.json()["task"]["task_id"] == vid_task_id
    tc.post(
        f"/worker/fail/{vid_task_id}",
        headers=_worker_hdr("w-fail"),
        params={"error": "OOM"},
    )
    t_status = tc.get(f"/v1/tasks/{vid_task_id}", headers=_auth_hdr()).json()
    assert t_status["status"] == "failed"

    retried = tc.post(f"/api/studio/tasks/{vid_task_id}/retry", headers=_auth_hdr())
    assert retried.status_code == 200
    assert retried.json()["status"] == "queued"

    # Studio 分集单镜重绘（randomize_seed）
    tc.post(
        "/api/studio/episodes",
        headers=_auth_hdr(),
        json={
            "episode_id": "ep_retry",
            "title": "重绘测试",
            "aspect_ratio": "16:9",
            "shots": [{"shot_id": "ep_retry_s01", "visual_type": "image", "image_prompt": "city night", "seed": 100}],
        },
    )
    regen = tc.post(
        "/api/studio/episodes/ep_retry/shots/ep_retry_s01/regenerate",
        headers=_auth_hdr(),
        json={"target": "image", "randomize_seed": True},
    )
    assert regen.status_code == 200
    assert regen.json()["seed"] != 100


def test_colab_snapshot_restore_and_stage(tmp_path, monkeypatch):
    import tarfile
    import colab_snapshot as cs

    drive_root = tmp_path / "AI_Studio"
    (drive_root / "env").mkdir(parents=True)
    (drive_root / "models" / "checkpoints").mkdir(parents=True)
    (drive_root / "models" / "loras").mkdir(parents=True)
    (drive_root / "models" / "checkpoints" / "flux1-dev-fp8.safetensors").write_bytes(b"flux-weights")
    (drive_root / "models" / "loras" / "style.safetensors").write_bytes(b"lora-weights")

    # 生成模拟预热快照 tar
    src_comfy = tmp_path / "src_tar" / "ComfyUI"
    src_comfy.mkdir(parents=True)
    (src_comfy / "main.py").write_text("print('comfy')\n", encoding="utf-8")
    tar_path = drive_root / "env" / "comfyui_snapshot.tar"
    with tarfile.open(tar_path, "w") as tar:
        tar.add(src_comfy, arcname="ComfyUI")

    fake_comfy = tmp_path / "runtime" / "ComfyUI"
    fake_comfy.parent.mkdir(parents=True)
    monkeypatch.setattr(cs, "COMFY_DIR", fake_comfy)

    # 通过 monkeypatch tarfile extract 目标到 tmp_path/runtime
    orig_open = tarfile.open

    class WrappedTar:
        def __init__(self, *a, **kw):
            self._t = orig_open(*a, **kw)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self._t.__exit__(*a)

        def extractall(self, path="/tmp", **kw):
            return self._t.extractall(str(fake_comfy.parent), **kw)

    monkeypatch.setattr(cs.tarfile, "open", WrappedTar)
    assert cs.restore_snapshot(drive_root) is True
    assert (fake_comfy / "main.py").is_file()

    cs.stage_models(drive_root, profile="flux-pulid")
    assert (fake_comfy / "models" / "checkpoints" / "flux1-dev-fp8.safetensors").read_bytes() == b"flux-weights"
    assert (fake_comfy / "models" / "loras").is_symlink()


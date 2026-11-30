"""跑在 Kaggle / Colab / 智算上的异步配音 Worker。

只通过 VPS 网关的 HTTPS 端口拉 queue:audio 任务、发心跳、回传 wav，
不直连 Redis 或 MinIO。默认对接本机 Fish Speech（:8080），也可改 CosyVoice2（:50000）。
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
import uuid

import httpx

_LEAKED_DRAFT_SECRETS = frozenset(
    {
        "change_me_strong_password",
        "sk-toonflow-secret-key",
        "worker-secret-token-123",
    }
)

_DEFAULT_TTS_URL = {
    "fish-speech": "http://127.0.0.1:8080",
    "cosyvoice": "http://127.0.0.1:50000",
}


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _require(name: str, *, min_len: int = 1, reject_placeholders: bool = False) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        print(f"必须设置环境变量 {name}（见 worker/.env.example）", file=sys.stderr)
        sys.exit(1)
    if reject_placeholders and (
        value in _LEAKED_DRAFT_SECRETS or value.startswith("replace-me")
    ):
        print(
            f"{name} 仍是占位符或公开草稿默认值，请改成与 VPS 网关一致的随机令牌",
            file=sys.stderr,
        )
        sys.exit(1)
    if len(value) < min_len:
        print(f"{name} 长度至少 {min_len} 个字符", file=sys.stderr)
        sys.exit(1)
    return value


def _validate_vps_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not url:
        print("必须设置环境变量 VPS_URL（见 worker/.env.example）", file=sys.stderr)
        sys.exit(1)
    if not (url.startswith("http://") or url.startswith("https://")):
        print("VPS_URL 必须以 http:// 或 https:// 开头", file=sys.stderr)
        sys.exit(1)
    if url.endswith("/v1"):
        url = url[:-3].rstrip("/")
    host = url.split("://", 1)[1].split("/", 1)[0]
    if "yourdomain.com" in host or host == "api.example.com":
        print("VPS_URL 仍是示例域名，请改成你的网关地址", file=sys.stderr)
        sys.exit(1)
    return url


VPS_URL = _validate_vps_url(os.getenv("VPS_URL", ""))
WORKER_TOKEN = _require("WORKER_TOKEN", min_len=16, reject_placeholders=True)
TTS_BACKEND = os.getenv("TTS_BACKEND", "fish-speech").strip().lower() or "fish-speech"
if TTS_BACKEND not in _DEFAULT_TTS_URL:
    print("TTS_BACKEND 只能是 fish-speech 或 cosyvoice", file=sys.stderr)
    sys.exit(1)
TTS_API_URL = (
    os.getenv("TTS_API_URL", "").strip().rstrip("/")
    or _DEFAULT_TTS_URL[TTS_BACKEND]
)
WORKER_ID = os.getenv("WORKER_ID", "").strip() or f"tts-{uuid.uuid4().hex[:6]}"
TLS_VERIFY = _env_bool("WORKER_TLS_VERIFY", True)
TTS_TIMEOUT_SEC = int(os.getenv("TTS_TIMEOUT_SEC", "120"))

HEADERS = {"X-Worker-Token": WORKER_TOKEN, "X-Worker-Id": WORKER_ID}
REF_CACHE: dict[str, bytes] = {}
REF_CACHE_MAX = 16
REF_CACHE_MAX_BYTES = 16 * 1024 * 1024


def get_ref_audio(url: str) -> bytes:
    if url in REF_CACHE:
        return REF_CACHE[url]
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("ref_audio_url 必须是 http 或 https URL")
    resp = httpx.get(url, timeout=60, follow_redirects=True, verify=TLS_VERIFY)
    resp.raise_for_status()
    if not resp.content:
        raise RuntimeError("参考音频下载结果为空")
    if len(resp.content) > REF_CACHE_MAX_BYTES:
        raise RuntimeError("参考音频过大，超过 16MiB")
    if len(REF_CACHE) >= REF_CACHE_MAX:
        REF_CACHE.pop(next(iter(REF_CACHE)))
    REF_CACHE[url] = resp.content
    return resp.content


def _as_wav_bytes(resp: httpx.Response) -> bytes:
    content_type = (resp.headers.get("content-type") or "").lower()
    body = resp.content
    if not body:
        raise RuntimeError("TTS 服务返回空响应")
    if "application/json" in content_type or body[:1] in {b"{", b"["}:
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return body
        audio = payload.get("audio") or payload.get("data") or payload.get("wav")
        if isinstance(audio, str):
            return base64.b64decode(audio)
        raise RuntimeError(f"TTS JSON 响应里没有可解码的音频字段: {list(payload)[:8]}")
    return body


def synthesize_audio(params: dict) -> bytes:
    ref_bytes = get_ref_audio(params["ref_audio_url"])
    text = params["text"]
    ref_text = params.get("ref_text") or ""

    if TTS_BACKEND == "fish-speech":
        # 对接 Fish Speech 官方 api_server.py (/v1/tts)
        payload = {
            "text": text,
            "format": "wav",
            "references": [
                {
                    "audio": base64.b64encode(ref_bytes).decode("utf-8"),
                    "text": ref_text,
                }
            ],
        }
        resp = httpx.post(
            f"{TTS_API_URL}/v1/tts",
            json=payload,
            timeout=TTS_TIMEOUT_SEC,
        )
        resp.raise_for_status()
        return _as_wav_bytes(resp)

    if TTS_BACKEND == "cosyvoice":
        # 对接 CosyVoice2 官方 FastAPI Server (/inference_zero_shot)
        resp = httpx.post(
            f"{TTS_API_URL}/inference_zero_shot",
            data={"tts_text": text, "prompt_text": ref_text},
            files={"prompt_wav": ("ref.wav", ref_bytes, "audio/wav")},
            timeout=TTS_TIMEOUT_SEC,
        )
        resp.raise_for_status()
        return _as_wav_bytes(resp)

    raise ValueError(f"不支持的 TTS_BACKEND: {TTS_BACKEND}")


def start_heartbeat(task_id: str, stop_event: threading.Event) -> None:
    """立即续期一次，之后每 30 秒续期，避免长句被看门狗回收。"""
    while not stop_event.is_set():
        try:
            httpx.post(
                f"{VPS_URL}/worker/heartbeat/{task_id}",
                headers=HEADERS,
                timeout=10,
                verify=TLS_VERIFY,
            )
        except Exception:
            pass
        stop_event.wait(30)


def main() -> None:
    print(
        f"[TTS {WORKER_ID}] 启动配音节点 ({TTS_BACKEND} @ {TTS_API_URL})，网关: {VPS_URL}",
        flush=True,
    )
    while True:
        try:
            resp = httpx.post(
                f"{VPS_URL}/worker/pull",
                headers=HEADERS,
                json={"worker_id": WORKER_ID, "capabilities": ["audio"]},
                timeout=25,
                verify=TLS_VERIFY,
            )
            if resp.status_code == 401:
                print("[TTS] 认证失败：检查 WORKER_TOKEN 是否与网关一致", flush=True)
                time.sleep(15)
                continue
            resp.raise_for_status()
            task = resp.json().get("task")
            if not task:
                continue

            task_id = task["task_id"]
            character = (task.get("params") or {}).get("character") or "?"
            print(f"[TTS] 领取任务 {task_id}（角色 {character}）", flush=True)

            stop_hb = threading.Event()
            threading.Thread(
                target=start_heartbeat, args=(task_id, stop_hb), daemon=True
            ).start()

            try:
                wav_bytes = synthesize_audio(task["params"])
                up = httpx.post(
                    f"{VPS_URL}/worker/complete/{task_id}",
                    headers=HEADERS,
                    files={"file": (f"{task_id}.wav", wav_bytes, "audio/wav")},
                    timeout=120,
                    verify=TLS_VERIFY,
                )
                up.raise_for_status()
                body = up.json()
                duration = body.get("duration")
                extra = f" duration={duration}s" if duration is not None else ""
                print(f"[TTS] 完成 {task_id}{extra} -> {body.get('url')}", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[TTS] 任务 {task_id} 失败: {exc}", flush=True)
                try:
                    httpx.post(
                        f"{VPS_URL}/worker/fail/{task_id}",
                        headers=HEADERS,
                        params={"error": str(exc)},
                        timeout=10,
                        verify=TLS_VERIFY,
                    )
                except Exception as fail_exc:  # noqa: BLE001
                    print(f"[TTS] 回写失败状态也出错: {fail_exc}", flush=True)
            finally:
                stop_hb.set()
        except Exception as exc:  # noqa: BLE001
            print(f"[TTS] 轮询异常，5秒后重试: {exc}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()

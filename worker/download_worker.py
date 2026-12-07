"""跑在 Colab 上的 Google Drive 离线下载 Worker。

向 VPS 网关拉取 queue:download 任务，用 aria2c 16 线程直接把模型 / 工作流拉进
Google Drive 统一模型仓（MyDrive/AI_Studio），全程不走本地带宽，也不占用付费 Pro 主力算力。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx

_LEAKED_DRAFT_SECRETS = frozenset(
    {
        "change_me_strong_password",
        "sk-toonflow-secret-key",
        "worker-secret-token-123",
    }
)

ALLOWED_SUBDIRS = frozenset(
    {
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
)
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")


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
        print(f"{name} 仍是占位符，请改成与 VPS 网关一致的随机令牌", file=sys.stderr)
        sys.exit(1)
    if len(value) < min_len:
        print(f"{name} 长度至少 {min_len} 个字符", file=sys.stderr)
        sys.exit(1)
    return value


def _validate_vps_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not (url.startswith("http://") or url.startswith("https://")):
        print("VPS_URL 必须以 http:// 或 https:// 开头", file=sys.stderr)
        sys.exit(1)
    if url.endswith("/v1"):
        url = url[:-3].rstrip("/")
    return url


def resolve_safe_target(drive_root: Path, subdir: str, filename: str) -> Path:
    sub = (subdir or "checkpoints").strip().lower()
    if sub not in ALLOWED_SUBDIRS:
        raise ValueError(f"不允许的目录: {subdir!r}")
    name = Path((filename or "").strip()).name
    if not SAFE_FILENAME_RE.match(name) or ".." in name:
        raise ValueError(f"非法文件名: {filename!r}")
    folder = drive_root / (sub if sub in {"workflows", "wildcards"} else f"models/{sub}")
    folder.mkdir(parents=True, exist_ok=True)
    target = (folder / name).resolve()
    if not str(target).startswith(str(drive_root.resolve())):
        raise ValueError("目标路径越界")
    return target


def scan_inventory(drive_root: Path) -> dict:
    files: dict[str, list[str]] = {}
    for sub in sorted(ALLOWED_SUBDIRS):
        folder = drive_root / (sub if sub in {"workflows", "wildcards"} else f"models/{sub}")
        if folder.is_dir():
            names = sorted(
                p.name
                for p in folder.iterdir()
                if p.is_file() and not p.name.endswith(".aria2") and not p.name.startswith(".")
            )
            if names:
                files[sub] = names
    has_snapshot = (drive_root / "env" / "comfyui_snapshot.tar").is_file()
    return {
        "drive_root": str(drive_root),
        "files": files,
        "has_snapshot": has_snapshot,
    }


def _auth_headers_for_url(url: str) -> dict[str, str]:
    host = (urlparse(url).hostname or "").lower()
    civitai_tok = os.getenv("CIVITAI_API_TOKEN", "").strip()
    hf_tok = os.getenv("HF_TOKEN", "").strip()
    if civitai_tok and ("civitai.com" in host):
        return {"Authorization": f"Bearer {civitai_tok}"}
    if hf_tok and ("huggingface.co" in host or "hf.co" in host):
        return {"Authorization": f"Bearer {hf_tok}"}
    return {}


def download_to_drive(url: str, dest: Path) -> int:
    if dest.is_file() and dest.stat().st_size > 0 and not (dest.with_suffix(dest.suffix + ".aria2")).exists():
        print(f"[DL] Drive 已存在文件，跳过重复下载: {dest.name}", flush=True)
        return dest.stat().st_size

    headers = _auth_headers_for_url(url)
    aria2 = shutil.which("aria2c")
    if aria2:
        cmd = [
            aria2,
            "-x",
            "16",
            "-s",
            "16",
            "-k",
            "1M",
            "-c",
            "--auto-file-renaming=false",
            "--allow-overwrite=true",
            "--console-log-level=warn",
            "-d",
            str(dest.parent),
            "-o",
            dest.name,
        ]
        for k, v in headers.items():
            cmd += ["--header", f"{k}: {v}"]
        cmd.append(url)
        proc = subprocess.run(cmd, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"aria2c 下载失败 (exit {proc.returncode})")
        return dest.stat().st_size

    tmp = dest.with_suffix(dest.suffix + ".part")
    with httpx.stream("GET", url, headers=headers, follow_redirects=True, timeout=600) as resp:
        resp.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                f.write(chunk)
    tmp.replace(dest)
    return dest.stat().st_size


def main() -> None:
    vps_url = _validate_vps_url(os.getenv("VPS_URL", ""))
    worker_token = _require("WORKER_TOKEN", min_len=16, reject_placeholders=True)
    worker_id = os.getenv("WORKER_ID", "").strip() or f"dl-{uuid.uuid4().hex[:6]}"
    tls_verify = _env_bool("WORKER_TLS_VERIFY", True)
    drive_root = Path(os.getenv("DRIVE_ROOT", "/content/drive/MyDrive/AI_Studio")).resolve()
    headers = {"X-Worker-Token": worker_token, "X-Worker-Id": worker_id}

    def report_inventory() -> None:
        try:
            inv = scan_inventory(drive_root)
            httpx.post(
                f"{vps_url}/api/worker/inventory",
                headers=headers,
                json=inv,
                timeout=15,
                verify=tls_verify,
            )
        except Exception as exc:
            print(f"[DL] 上报 Drive 库存失败（可忽略）: {exc}", flush=True)

    def heartbeat(task_id: str, stop_ev: threading.Event) -> None:
        while not stop_ev.is_set():
            try:
                httpx.post(
                    f"{vps_url}/worker/heartbeat/{task_id}",
                    headers=headers,
                    timeout=10,
                    verify=tls_verify,
                )
            except Exception:
                pass
            stop_ev.wait(30)

    print(f"[DL {worker_id}] 启动 Drive 离线下载节点 -> {drive_root}，网关: {vps_url}", flush=True)
    report_inventory()

    while True:
        try:
            resp = httpx.post(
                f"{vps_url}/worker/pull",
                headers=headers,
                json={
                    "worker_id": worker_id,
                    "capabilities": ["download"],
                    "meta": {"drive_root": str(drive_root)},
                },
                timeout=25,
                verify=tls_verify,
            )
            if resp.status_code == 401:
                print("[DL] 认证失败：检查 WORKER_TOKEN", flush=True)
                time.sleep(15)
                continue
            resp.raise_for_status()
            task = resp.json().get("task")
            if not task:
                continue

            task_id = task["task_id"]
            params = task.get("params") or {}
            print(f"[DL] 领取下载任务 {task_id}: {params.get('subdir')}/{params.get('filename')}", flush=True)

            stop_hb = threading.Event()
            threading.Thread(target=heartbeat, args=(task_id, stop_hb), daemon=True).start()
            try:
                dest = resolve_safe_target(
                    drive_root,
                    params.get("subdir", "checkpoints"),
                    params.get("filename", ""),
                )
                size_bytes = download_to_drive(params["url"], dest)
                up = httpx.post(
                    f"{vps_url}/worker/complete_json/{task_id}",
                    headers=headers,
                    json={"drive_path": str(dest), "size_bytes": size_bytes},
                    timeout=30,
                    verify=tls_verify,
                )
                up.raise_for_status()
                print(f"[DL] 下载完成: {dest} ({size_bytes / (1024 * 1024):.1f} MiB)", flush=True)
                report_inventory()
            except Exception as exc:
                print(f"[DL] 任务 {task_id} 失败: {exc}", flush=True)
                try:
                    httpx.post(
                        f"{vps_url}/worker/fail/{task_id}",
                        headers=headers,
                        params={"error": str(exc)},
                        timeout=10,
                        verify=tls_verify,
                    )
                except Exception:
                    pass
            finally:
                stop_hb.set()
        except Exception as exc:
            print(f"[DL] 轮询异常，5s 后重试: {exc}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()

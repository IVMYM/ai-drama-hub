"""跑在 Kaggle / Colab / 智算节点上的异步 ComfyUI Worker。

只通过 VPS 网关的 HTTPS 端口拉任务、发心跳、回传成品，不直连 Redis 或 MinIO。
启动前请先在本机拉起 ComfyUI API（默认 127.0.0.1:8188），并把 API Format 工作流
放到 workflows/flux_image.json 与 workflows/wan_video.json。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import websocket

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


def _require(name: str, *, min_len: int = 1, reject_placeholders: bool = False) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        print(f"必须设置环境变量 {name}（见 worker/.env.example）", file=sys.stderr)
        sys.exit(1)
    if reject_placeholders and (
        value in _LEAKED_DRAFT_SECRETS or value.startswith("replace-me")
    ):
        print(f"{name} 仍是占位符或公开草稿默认值，请改成与 VPS 网关一致的随机令牌", file=sys.stderr)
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
    # 若误把 Toonflow 的 Base URL（.../v1）填成 VPS_URL，自动回到网关根路径
    if url.endswith("/v1"):
        url = url[:-3].rstrip("/")
    host = url.split("://", 1)[1].split("/", 1)[0]
    if "yourdomain.com" in host or host == "api.example.com":
        print("VPS_URL 仍是示例域名，请改成你的网关地址", file=sys.stderr)
        sys.exit(1)
    return url


VPS_URL = _validate_vps_url(os.getenv("VPS_URL", ""))
WORKER_TOKEN = _require("WORKER_TOKEN", min_len=16, reject_placeholders=True)
COMFY_HOST = os.getenv("COMFY_HOST", "127.0.0.1:8188").strip()
WORKER_ID = os.getenv("WORKER_ID", "").strip() or f"gpu-{uuid.uuid4().hex[:6]}"
CAPABILITIES = [
    item.strip()
    for item in os.getenv("CAPABILITIES", "image").split(",")
    if item.strip() in {"image", "video"}
]
if not CAPABILITIES:
    print("CAPABILITIES 只能包含 image 和/或 video，例如：image 或 video,image", file=sys.stderr)
    sys.exit(1)

# json（默认）：加载 workflows/flux_image.json / wan_video.json。
# builtin-flux-pulid：Kaggle 内置 Flux FP8 + 可选 PuLID 节点图。
# builtin-auto：Colab Pro / 通用一键模式——优先使用导出的 JSON，缺失时自动回退到内置 Flux+PuLID / Wan2.2 节点图。
WORKFLOW_MODE = os.getenv("WORKFLOW_MODE", "json").strip() or "json"
if WORKFLOW_MODE not in {"json", "builtin-flux-pulid", "builtin-auto"}:
    print("WORKFLOW_MODE 只能是 json、builtin-flux-pulid 或 builtin-auto", file=sys.stderr)
    sys.exit(1)

TLS_VERIFY = _env_bool("WORKER_TLS_VERIFY", True)
COMFY_TIMEOUT_SEC = int(os.getenv("COMFY_TIMEOUT_SEC", "1800"))
WORKFLOWS_DIR = Path(
    os.getenv("WORKFLOWS_DIR") or Path(__file__).resolve().parent / "workflows"
)

# 默认节点编号来自方案草稿，必须与你导出的 API JSON 对齐，可用环境变量覆盖。
FLUX_PROMPT_NODE = os.getenv("FLUX_PROMPT_NODE", "6")
FLUX_SEED_NODE = os.getenv("FLUX_SEED_NODE", "25")
FLUX_SEED_INPUT = os.getenv("FLUX_SEED_INPUT", "noise_seed")
FLUX_SIZE_NODE = os.getenv("FLUX_SIZE_NODE", "27")
FLUX_REF_IMAGE_NODE = os.getenv("FLUX_REF_IMAGE_NODE", "").strip()
WAN_IMAGE_NODE = os.getenv("WAN_IMAGE_NODE", "10")
WAN_PROMPT_NODE = os.getenv("WAN_PROMPT_NODE", "6")
WAN_DURATION_NODE = os.getenv("WAN_DURATION_NODE", "").strip()
WAN_DURATION_INPUT = os.getenv("WAN_DURATION_INPUT", "length")

HEADERS = {"X-Worker-Token": WORKER_TOKEN, "X-Worker-Id": WORKER_ID}
CLIENT_ID = uuid.uuid4().hex


def _set_input(workflow: dict, node_id: str, key: str, value, workflow_name: str) -> None:
    if node_id not in workflow:
        raise KeyError(
            f"工作流 {workflow_name} 中找不到节点 {node_id}。"
            "请对照 worker/workflows/README.md，导出 API Format 后更新节点编号或相应环境变量。"
        )
    workflow[node_id].setdefault("inputs", {})
    workflow[node_id]["inputs"][key] = value


def _load_workflow(name: str) -> dict:
    path = WORKFLOWS_DIR / name
    if not path.is_file():
        raise FileNotFoundError(
            f"未找到 {path}。请在 ComfyUI 中勾选 Enable Dev mode Options，"
            f"使用 Save (API Format) 导出并保存到该路径。详见 worker/workflows/README.md"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def _upload_image_to_comfy(name: str, image_bytes: bytes) -> str:
    resp = httpx.post(
        f"http://{COMFY_HOST}/upload/image",
        files={"image": (name, image_bytes, "image/png")},
        data={"overwrite": "true"},
        timeout=60,
    )
    resp.raise_for_status()
    try:
        stored = (resp.json() or {}).get("name")
    except Exception:
        stored = None
    return stored or name


def _download_bytes(url: str) -> bytes:
    resp = httpx.get(url, timeout=60, follow_redirects=True, verify=TLS_VERIFY)
    resp.raise_for_status()
    if not resp.content:
        raise RuntimeError(f"下载为空: {url}")
    return resp.content


def inject_workflow(task: dict) -> dict:
    """根据任务类型加载 ComfyUI API 格式工作流，并替换关键节点参数。"""
    params = task["params"]
    if task["task_type"] == "image":
        use_builtin = WORKFLOW_MODE == "builtin-flux-pulid" or (
            WORKFLOW_MODE == "builtin-auto" and not (WORKFLOWS_DIR / "flux_image.json").is_file()
        )
        if use_builtin:
            from kaggle_flux_workflow import build_flux_workflow

            return build_flux_workflow(task, _upload_image_to_comfy, _download_bytes)

        wf = _load_workflow("flux_image.json")
        _set_input(wf, FLUX_PROMPT_NODE, "text", params["prompt"], "flux_image.json")
        _set_input(
            wf,
            FLUX_SEED_NODE,
            FLUX_SEED_INPUT,
            params.get("seed", 42),
            "flux_image.json",
        )
        if "x" in str(params.get("size", "")):
            width, height = map(int, params["size"].split("x"))
            _set_input(wf, FLUX_SIZE_NODE, "width", width, "flux_image.json")
            _set_input(wf, FLUX_SIZE_NODE, "height", height, "flux_image.json")
        ref_url = params.get("ref_image_url")
        if ref_url and FLUX_REF_IMAGE_NODE:
            img_name = f"{task['task_id']}_ref.png"
            img_bytes = _download_bytes(ref_url)
            stored = _upload_image_to_comfy(img_name, img_bytes)
            _set_input(wf, FLUX_REF_IMAGE_NODE, "image", stored, "flux_image.json")
        elif ref_url and not FLUX_REF_IMAGE_NODE:
            print(
                f"[Worker] 任务带 ref_image_url，但未设置 FLUX_REF_IMAGE_NODE，锁脸图未注入",
                flush=True,
            )
        return wf

    if task["task_type"] == "video":
        use_builtin = WORKFLOW_MODE == "builtin-auto" and not (WORKFLOWS_DIR / "wan_video.json").is_file()
        if use_builtin:
            from colab_workflow_builder import build_wan22_i2v_workflow

            return build_wan22_i2v_workflow(task, _upload_image_to_comfy, _download_bytes)

        wf = _load_workflow("wan_video.json")
        img_name = f"{task['task_id']}_init.png"
        stored = _upload_image_to_comfy(img_name, _download_bytes(params["image_url"]))
        _set_input(wf, WAN_IMAGE_NODE, "image", stored, "wan_video.json")
        _set_input(wf, WAN_PROMPT_NODE, "text", params.get("prompt", ""), "wan_video.json")
        if WAN_DURATION_NODE:
            _set_input(
                wf,
                WAN_DURATION_NODE,
                WAN_DURATION_INPUT,
                params.get("duration_sec", 5),
                "wan_video.json",
            )
        return wf

    raise ValueError(f"不支持的 task_type: {task['task_type']}")


def run_comfyui(workflow: dict) -> tuple[str, bytes]:
    """提交任务到本机 ComfyUI，通过 WebSocket 等待完成并拉取结果文件。"""
    deadline = time.time() + COMFY_TIMEOUT_SEC
    ws = websocket.create_connection(
        f"ws://{COMFY_HOST}/ws?clientId={CLIENT_ID}",
        timeout=30,
    )
    ws.settimeout(30)
    try:
        resp = httpx.post(
            f"http://{COMFY_HOST}/prompt",
            json={"prompt": workflow, "client_id": CLIENT_ID},
            timeout=30,
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("error"):
            raise RuntimeError(f"ComfyUI 拒绝工作流：{body['error']}")
        prompt_id = body["prompt_id"]

        while True:
            if time.time() > deadline:
                raise TimeoutError(f"ComfyUI 超过 {COMFY_TIMEOUT_SEC}s 仍未完成")
            try:
                msg = ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            if not isinstance(msg, str):
                continue
            event = json.loads(msg)
            ev_type = event.get("type")
            data = event.get("data") or {}
            if ev_type == "execution_error" and data.get("prompt_id") == prompt_id:
                raise RuntimeError(f"ComfyUI 执行失败：{data}")
            if ev_type == "execution_interrupted" and data.get("prompt_id") == prompt_id:
                raise RuntimeError("ComfyUI 执行被中断")
            if ev_type == "executing":
                if data.get("node") is None and data.get("prompt_id") == prompt_id:
                    break
    finally:
        ws.close()

    history = httpx.get(f"http://{COMFY_HOST}/history/{prompt_id}", timeout=30).json()
    outputs = history.get(prompt_id, {}).get("outputs") or {}
    for node_output in outputs.values():
        for key in ("images", "gifs", "videos"):
            if key in node_output and node_output[key]:
                item = node_output[key][0]
                file_resp = httpx.get(
                    f"http://{COMFY_HOST}/view",
                    params={
                        "filename": item["filename"],
                        "subfolder": item.get("subfolder", ""),
                        "type": item.get("type", "output"),
                    },
                    timeout=120,
                )
                file_resp.raise_for_status()
                return item["filename"], file_resp.content

    raise RuntimeError("ComfyUI 已结束但没有输出文件，请检查工作流的 Save 节点")


def start_heartbeat(task_id: str, stop_event: threading.Event) -> None:
    """独立心跳线程：立即续期一次，之后每 30 秒续期，避免长视频被看门狗回收。"""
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


def wait_for_comfyui(attempts: int = 60) -> None:
    for idx in range(attempts):
        try:
            resp = httpx.get(f"http://{COMFY_HOST}/system_stats", timeout=2)
            if resp.status_code == 200:
                print(f"[Worker] 本机 ComfyUI ({COMFY_HOST}) 已就绪", flush=True)
                return
        except Exception:
            pass
        if idx == 0:
            print(f"[Worker] 等待 ComfyUI ({COMFY_HOST}) 就绪...", flush=True)
        time.sleep(2)
    print(f"[Worker] 警告: ComfyUI ({COMFY_HOST}) 暂未响应，仍继续轮询等待", flush=True)


def main_loop() -> None:
    print(f"[Worker {WORKER_ID}] 启动，监听能力: {CAPABILITIES}，网关: {VPS_URL}", flush=True)
    print(f"[Worker] 工作流模式: {WORKFLOW_MODE}，目录: {WORKFLOWS_DIR}", flush=True)
    wait_for_comfyui()
    pull_meta = {"comfy_host": COMFY_HOST, "workflow_mode": WORKFLOW_MODE}
    while True:
        try:
            resp = httpx.post(
                f"{VPS_URL}/worker/pull",
                headers=HEADERS,
                json={"worker_id": WORKER_ID, "capabilities": CAPABILITIES, "meta": pull_meta},
                timeout=25,
                verify=TLS_VERIFY,
            )
            if resp.status_code == 401:
                print("[Worker] 认证失败：检查 WORKER_TOKEN 是否与网关一致", flush=True)
                time.sleep(15)
                continue
            resp.raise_for_status()
            task = resp.json().get("task")
            if not task:
                continue

            task_id = task["task_id"]
            print(f"[Worker] 领取任务: {task_id} ({task['task_type']})", flush=True)

            stop_hb = threading.Event()
            hb_thread = threading.Thread(
                target=start_heartbeat, args=(task_id, stop_hb), daemon=True
            )
            hb_thread.start()

            try:
                wf = inject_workflow(task)
                filename, file_bytes = run_comfyui(wf)
                up_resp = httpx.post(
                    f"{VPS_URL}/worker/complete/{task_id}",
                    headers=HEADERS,
                    files={"file": (filename, file_bytes)},
                    timeout=120,
                    verify=TLS_VERIFY,
                )
                up_resp.raise_for_status()
                print(f"[Worker] 完成并落盘: {up_resp.json()['url']}", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[Worker] 任务 {task_id} 失败: {exc}", flush=True)
                try:
                    httpx.post(
                        f"{VPS_URL}/worker/fail/{task_id}",
                        headers=HEADERS,
                        params={"error": str(exc)},
                        timeout=10,
                        verify=TLS_VERIFY,
                    )
                except Exception as fail_exc:  # noqa: BLE001
                    print(f"[Worker] 回写失败状态也出错: {fail_exc}", flush=True)
            finally:
                stop_hb.set()

        except Exception as exc:  # noqa: BLE001
            print(f"[Worker] 轮询异常，5秒后重试: {exc}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main_loop()

"""Colab 预热快照打包、15 秒极速恢复与冷热分离模型调度工具。

用法：
  # 1. 在免费 CPU/GPU Colab 容器打包一次预热快照到 Google Drive：
  python3 colab_snapshot.py build --drive-root /content/drive/MyDrive/AI_Studio

  # 2. 新容器启动时 15~20 秒极速恢复 ComfyUI 本体与增量依赖：
  python3 colab_snapshot.py restore --drive-root /content/drive/MyDrive/AI_Studio

  # 3. 按需将当前任务所需的底模从 Drive 拷贝到本地高速 SSD（冷热分离）：
  python3 colab_snapshot.py stage --drive-root /content/drive/MyDrive/AI_Studio --profile all
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

COMFY_DIR = Path("/tmp/ComfyUI")
PYDEPS_DIR = COMFY_DIR / "_pydeps"

# 剔除 Colab 已预装的 PyTorch / CUDA 大体积包，确保快照轻巧（通常 < 500MB）
SKIP_PKG_RE = re.compile(
    r"^(torch|torchvision|torchaudio|triton|nvidia[-_]|cuda[-_]|xformers)\b",
    flags=re.IGNORECASE,
)

PROFILE_MODELS = {
    "flux-pulid": [
        ("checkpoints", "flux1-dev-fp8.safetensors"),
        ("pulid", "pulid_flux_v0.9.1.safetensors"),
    ],
    "wan22-14b": [
        ("diffusion_models", "wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors"),
        ("diffusion_models", "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors"),
        ("text_encoders", "umt5_xxl_fp8_e4m3fn_scaled.safetensors"),
        ("vae", "wan_2.1_vae.safetensors"),
    ],
    "wan22-5b": [
        ("diffusion_models", "wan2.2_ti2v_5B_fp16.safetensors"),
        ("text_encoders", "umt5_xxl_fp8_e4m3fn_scaled.safetensors"),
        ("vae", "wan2.2_vae.safetensors"),
    ],
}

SYMLINK_DIRS = ["loras", "controlnet", "upscale_models", "clip_vision"]


def _filter_requirements(src: Path, dest: Path) -> None:
    lines: list[str] = []
    if src.is_file():
        for raw in src.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith("-"):
                continue
            if SKIP_PKG_RE.match(line):
                continue
            lines.append(line)
    dest.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def build_snapshot(drive_root: Path) -> Path:
    t0 = time.time()
    if not COMFY_DIR.is_dir():
        subprocess.run(
            ["git", "clone", "--depth", "1", "https://github.com/comfyanonymous/ComfyUI.git", str(COMFY_DIR)],
            check=True,
        )

    custom_nodes = COMFY_DIR / "custom_nodes"
    custom_nodes.mkdir(parents=True, exist_ok=True)
    repos = {
        "ComfyUI_PuLID_Flux_ll": "https://github.com/lldacing/ComfyUI_PuLID_Flux_ll.git",
        "ComfyUI-VideoHelperSuite": "https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git",
    }
    for name, url in repos.items():
        target = custom_nodes / name
        if not target.is_dir():
            subprocess.run(["git", "clone", "--depth", "1", url, str(target)], check=True)

    venv_dir = Path("/tmp/_comfy_build_venv")
    if venv_dir.exists():
        shutil.rmtree(venv_dir, ignore_errors=True)
    subprocess.run(["python3", "-m", "venv", "--system-site-packages", str(venv_dir)], check=True)
    venv_pip = str(venv_dir / "bin" / "pip")

    req_merged = Path("/tmp/comfy_filtered_reqs.txt")
    combined: list[str] = []
    for req_file in [
        COMFY_DIR / "requirements.txt",
        custom_nodes / "ComfyUI_PuLID_Flux_ll" / "requirements.txt",
        custom_nodes / "ComfyUI-VideoHelperSuite" / "requirements.txt",
    ]:
        if req_file.is_file():
            tmp_f = Path("/tmp/_req_tmp.txt")
            _filter_requirements(req_file, tmp_f)
            combined.extend(tmp_f.read_text(encoding="utf-8").splitlines())

    extra_pkgs = ["httpx", "websocket-client", "timm", "einops", "ftfy", "av"]
    combined.extend(extra_pkgs)
    req_merged.write_text("\n".join(dict.fromkeys(l for l in combined if l.strip())) + "\n", encoding="utf-8")

    # 借助 --system-site-packages 复用 Colab 原生 torch/cuda，仅安装增量包
    subprocess.run([venv_pip, "install", "-q", "-r", str(req_merged)], check=True)
    subprocess.run([venv_pip, "install", "-q", "facenet-pytorch", "--no-deps"], check=True)

    if PYDEPS_DIR.exists():
        shutil.rmtree(PYDEPS_DIR, ignore_errors=True)
    site_pkgs = list(venv_dir.glob("lib/python*/site-packages"))
    if site_pkgs:
        shutil.copytree(site_pkgs[0], PYDEPS_DIR)
    shutil.rmtree(venv_dir, ignore_errors=True)

    # 清理冗余 __pycache__ / .git 减小快照体积
    for git_dir in COMFY_DIR.glob("**/.git"):
        if git_dir.is_dir():
            shutil.rmtree(git_dir, ignore_errors=True)

    env_dir = drive_root / "env"
    env_dir.mkdir(parents=True, exist_ok=True)
    local_tar = Path("/tmp/comfyui_snapshot.tar")
    with tarfile.open(local_tar, "w") as tar:
        tar.add(COMFY_DIR, arcname="ComfyUI")

    dest_tar = env_dir / "comfyui_snapshot.tar"
    shutil.copy2(local_tar, dest_tar)
    elapsed = time.time() - t0
    size_mb = dest_tar.stat().st_size / (1024 * 1024)
    print(f"[Snapshot] 打包完成: {dest_tar} ({size_mb:.1f} MiB, 耗时 {elapsed:.1f}s)")
    return dest_tar


def restore_snapshot(drive_root: Path) -> bool:
    tar_path = drive_root / "env" / "comfyui_snapshot.tar"
    if not tar_path.is_file():
        print(f"[Snapshot] 未找到 {tar_path}，跳过快照恢复")
        return False
    t0 = time.time()
    if COMFY_DIR.exists():
        shutil.rmtree(COMFY_DIR, ignore_errors=True)
    with tarfile.open(tar_path, "r") as tar:
        tar.extractall("/tmp", filter="data")
    print(f"[Snapshot] 恢复完成 -> {COMFY_DIR} (耗时 {time.time() - t0:.1f}s)")
    return True


def _copy_if_needed(src: Path, dst: Path) -> None:
    if not src.is_file():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink():
        dst.unlink()
    if dst.is_file() and dst.stat().st_size == src.stat().st_size:
        print(f"[Stage] SSD 已存在: {dst.name}")
        return
    t0 = time.time()
    shutil.copy2(src, dst)
    mb = dst.stat().st_size / (1024 * 1024)
    print(f"[Stage] 已拷贝到本地 SSD: {dst.name} ({mb:.1f} MiB, {time.time() - t0:.1f}s)")


def stage_models(drive_root: Path, profile: str = "all") -> None:
    models_drive = drive_root / "models"
    models_ssd = COMFY_DIR / "models"
    models_ssd.mkdir(parents=True, exist_ok=True)

    profiles = list(PROFILE_MODELS.keys()) if profile == "all" else [profile]
    targets: list[tuple[str, str]] = []
    for p in profiles:
        targets.extend(PROFILE_MODELS.get(p, []))

    # 若 SSD 剩余空间充足，将热模型拷入 SSD；否则直接回退到符号链接
    free_gb = shutil.disk_usage("/tmp").free / (1024**3)
    use_copy = free_gb >= 12.0
    if not use_copy:
        print(f"[Stage] /tmp 剩余空间不足 ({free_gb:.1f} GB)，将改用符号链接挂载模型")

    seen: set[tuple[str, str]] = set()
    for subdir, filename in targets:
        if (subdir, filename) in seen:
            continue
        seen.add((subdir, filename))
        src = models_drive / subdir / filename
        dst = models_ssd / subdir / filename
        if not src.is_file():
            continue
        if use_copy:
            _copy_if_needed(src, dst)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not dst.exists():
                os.symlink(src, dst)

    # 低频扩展目录（LoRA / ControlNet / Upscaler / CLIP Vision）直接软链 Drive，零拷贝
    for sub in SYMLINK_DIRS:
        src_dir = models_drive / sub
        dst_dir = models_ssd / sub
        if src_dir.is_dir():
            if dst_dir.is_dir() and not dst_dir.is_symlink():
                if not any(dst_dir.iterdir()):
                    dst_dir.rmdir()
            if not dst_dir.exists():
                os.symlink(src_dir, dst_dir)


def main() -> None:
    parser = argparse.ArgumentParser(description="Colab ComfyUI Snapshot & Model Staging")
    parser.add_argument("action", choices=["build", "restore", "stage"])
    parser.add_argument("--drive-root", default="/content/drive/MyDrive/AI_Studio")
    parser.add_argument("--profile", default="all", choices=["flux-pulid", "wan22-14b", "wan22-5b", "all"])
    args = parser.parse_args()

    root = Path(args.drive_root)
    if args.action == "build":
        build_snapshot(root)
    elif args.action == "restore":
        restore_snapshot(root)
    elif args.action == "stage":
        stage_models(root, profile=args.profile)


if __name__ == "__main__":
    main()

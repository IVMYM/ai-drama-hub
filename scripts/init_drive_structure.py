"""初始化 Google Drive 统一模型仓目录规范 (MyDrive/AI_Studio/)。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

STANDARD_DIRS = [
    "models/checkpoints",
    "models/diffusion_models",
    "models/text_encoders",
    "models/clip_vision",
    "models/loras",
    "models/vae",
    "models/pulid",
    "models/controlnet",
    "models/upscale_models",
    "workflows",
    "wildcards",
    "env",
    "configs",
    "output",
]


def init_drive_structure(drive_root: Path) -> list[Path]:
    created: list[Path] = []
    drive_root.mkdir(parents=True, exist_ok=True)
    for rel in STANDARD_DIRS:
        p = drive_root / rel
        p.mkdir(parents=True, exist_ok=True)
        created.append(p)

    meta_file = drive_root / "configs" / "model_meta.json"
    if not meta_file.exists():
        meta_file.write_text(json.dumps({"models": {}}, indent=2), encoding="utf-8")

    queue_file = drive_root / "configs" / "download_queue.json"
    if not queue_file.exists():
        queue_file.write_text(json.dumps({"queue": []}, indent=2), encoding="utf-8")
    return created


def main() -> None:
    parser = argparse.ArgumentParser(description="Initialize AI_Studio Drive directory layout")
    parser.add_argument(
        "--drive-root",
        default="/content/drive/MyDrive/AI_Studio",
        help="Root directory in mounted Google Drive",
    )
    args = parser.parse_args()
    root = Path(args.drive_root)
    dirs = init_drive_structure(root)
    print(f"已初始化 {len(dirs)} 个目录于 {root}")


if __name__ == "__main__":
    main()

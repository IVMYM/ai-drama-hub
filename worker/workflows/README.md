# 工作流 JSON 需要你从 ComfyUI 自行导出

本目录**故意不包含** `flux_image.json` 和 `wan_video.json`。这两份文件必须是你在自己的 ComfyUI 里调通后，用官方 API 格式导出的真实工作流，不能用臆造的节点图代替。

## 导出步骤

1. 启动 ComfyUI，加载并跑通你的生图（Flux + 锁脸）或图生视频（Wan I2V）工作流。
2. 打开设置，勾选 **Enable Dev mode Options**。
3. 菜单选择 **Save (API Format)**（不要只用普通 Save，普通格式 Worker 无法直接提交）。
4. 分别保存为：
   - 本目录下的 `flux_image.json`（出图）
   - 本目录下的 `wan_video.json`（图生视频）
5. 对照下方默认节点编号，或用环境变量覆盖 `inject_workflow()` 里的编号。

## `comfy_worker.py` 当前默认映射

这些编号来自原方案草稿，**只是占位约定**，必须改成与你导出的 JSON 一致：

| 用途 | 默认节点 ID | 写入的字段 | 覆盖用环境变量 |
| --- | --- | --- | --- |
| Flux 正向提示词 | `6` | `inputs.text` | `FLUX_PROMPT_NODE` |
| Flux 随机种子 | `25` | `inputs.noise_seed` | `FLUX_SEED_NODE`、`FLUX_SEED_INPUT` |
| Flux 宽高 | `27` | `inputs.width` / `inputs.height` | `FLUX_SIZE_NODE` |
| Flux 参考图（可选） | 未默认 | `inputs.image` | `FLUX_REF_IMAGE_NODE`（设置后才会上传 `ref_image_url`） |
| Wan 首帧图 | `10` | `inputs.image` | `WAN_IMAGE_NODE` |
| Wan 提示词 | `6` | `inputs.text` | `WAN_PROMPT_NODE` |
| Wan 时长（可选） | 未默认 | 由 `WAN_DURATION_INPUT` 决定，默认 `length` | `WAN_DURATION_NODE`、`WAN_DURATION_INPUT` |

若节点对不上，Worker 会抛出明确的 `KeyError`，而不会静默写错图。

任务里的 `duration_sec`、`ref_image_url` 只有在你设置了对应可选环境变量后才会被注入；方案原文没有给出这两个字段的真实节点号，因此没有编造默认值。

"""整集合片引擎：按配音时长锚定画面，烧录中文字幕并混入 BGM。

由网关在 Redis 分布式锁保护下于线程中调用。所有对象键必须与网关
``make_object_key`` / 清单里预存的 ``visual_key`` / ``audio_key`` 一致。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from minio import Minio

log = logging.getLogger("ai-drama-hub.assembler")

FPS = 25
WIDTH, HEIGHT = 1280, 720
BREATH_PADDING = 0.35  # 每句台词后留 0.35 秒气口停顿
DEFAULT_FONT = "WenQuanYi Zen Hei"
MAX_BGM_BYTES = 64 * 1024 * 1024
SPEED_RATIO_MIN = 0.80
SPEED_RATIO_MAX = 1.25


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _ffmpeg_timeout() -> int:
    return max(30, _env_int("FFMPEG_TIMEOUT_SEC", 600))


def run_ffmpeg(cmd: list[str], timeout: Optional[int] = None) -> None:
    """以参数列表调用 ffmpeg/ffprobe，带超时，失败时带上 stderr 片段。"""
    if timeout is None:
        timeout = _ffmpeg_timeout()
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"找不到命令 {cmd[0]}，请确认镜像已安装 ffmpeg") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{cmd[0]} 超过 {timeout}s 仍未结束") from exc
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace")[-4000:]
        raise RuntimeError(f"{cmd[0]} 失败 (exit {proc.returncode}): {err}")


def ffprobe_duration(path: Path) -> float:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        err = (proc.stderr or "")[-2000:]
        raise RuntimeError(f"ffprobe 读取时长失败: {err}")
    out = (proc.stdout or "").strip()
    if not out or out.upper() == "N/A":
        raise RuntimeError(f"ffprobe 未返回时长: {path}")
    return float(out)


def probe_duration_bytes(file_bytes: bytes, suffix: str = ".wav") -> float:
    """把内存中的音视频写成临时文件后用 ffprobe 测时长。"""
    if not file_bytes:
        raise ValueError("空文件无法测时长")
    with tempfile.NamedTemporaryFile(suffix=suffix) as tmp:
        tmp.write(file_bytes)
        tmp.flush()
        return round(ffprobe_duration(Path(tmp.name)), 3)


def fmt_srt_time(seconds: float) -> str:
    """将秒数格式化为 SRT 时间戳；对满 1000ms 进位，避免 00:00:01,1000。"""
    if seconds < 0:
        seconds = 0.0
    total_ms = int(round(seconds * 1000))
    hours, rem = divmod(total_ms, 3600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def _escape_concat_path(path: Path) -> str:
    # concat demuxer: file '...' ，单引号按 ffmpeg 规则转义。
    posix = path.resolve().as_posix()
    return "file '" + posix.replace("'", "'\\''") + "'"


def _escape_subtitles_path(path: Path) -> str:
    # subtitles 滤镜把 : 和 \ 视为特殊字符。
    posix = path.resolve().as_posix()
    return posix.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _escape_force_style(style: str) -> str:
    return style.replace("\\", "\\\\").replace("'", "\\'")


def _ken_burns_zoompan(
    motion: str, frames: int, width: int = WIDTH, height: int = HEIGHT
) -> str:
    frames = max(1, frames)
    if motion == "zoom_out":
        zp = (
            "zoompan=z='max(1.2-0.0012*on,1.0)'"
            ":x='iw/2-(iw/zoom/2)'"
            ":y='ih/2-(ih/zoom/2)'"
            f":d={frames}:s={width}x{height}:fps={FPS}"
        )
    elif motion == "pan_left":
        zp = (
            "zoompan=z='1.15'"
            f":x='(iw-iw/zoom)*(1-on/{frames})'"
            ":y='(ih-ih/zoom)/2'"
            f":d={frames}:s={width}x{height}:fps={FPS}"
        )
    elif motion == "pan_right":
        zp = (
            "zoompan=z='1.15'"
            f":x='(iw-iw/zoom)*(on/{frames})'"
            ":y='(ih-ih/zoom)/2'"
            f":d={frames}:s={width}x{height}:fps={FPS}"
        )
    else:
        # 默认 zoom_in（未知 motion 也回退到此，与草稿一致）
        zp = (
            "zoompan=z='min(zoom+0.0012,1.2)'"
            ":x='iw/2-(iw/zoom/2)'"
            ":y='ih/2-(ih/zoom/2)'"
            f":d={frames}:s={width}x{height}:fps={FPS}"
        )
    # 先轻度放大再 zoompan，减轻像素抖动
    pre_scale = 2048 if width >= height else 1280
    return f"scale={pre_scale}:-1,{zp},format=yuv420p"


def build_ken_burns_clip(
    img_path: Path,
    audio_path: Optional[Path],
    duration: float,
    motion: str,
    out_path: Path,
    width: int = WIDTH,
    height: int = HEIGHT,
) -> None:
    """静态分镜图 -> 推拉运镜视频，严格对齐音频时长。"""
    duration = max(0.04, float(duration))
    frames = max(1, int(round(duration * FPS)))
    vf = _ken_burns_zoompan(motion, frames, width=width, height=height)

    cmd = ["ffmpeg", "-y", "-i", str(img_path)]
    if audio_path is not None:
        cmd += ["-i", str(audio_path), "-af", f"apad=pad_dur={BREATH_PADDING}"]
    else:
        cmd += [
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=44100",
        ]
    cmd += [
        "-vf",
        vf,
        "-t",
        f"{duration:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        "192k",
        "-pix_fmt",
        "yuv420p",
        str(out_path),
    ]
    run_ffmpeg(cmd)


def build_video_clip(
    vid_path: Path,
    audio_path: Optional[Path],
    target_dur: float,
    out_path: Path,
    width: int = WIDTH,
    height: int = HEIGHT,
) -> None:
    """I2V 视频分镜：接近目标时长时变速，过长裁剪，过短则定格尾帧补齐。"""
    target_dur = max(0.04, float(target_dur))
    src_dur = ffprobe_duration(vid_path)
    if src_dur <= 0:
        raise RuntimeError(f"源视频时长无效: {vid_path}")

    ratio = src_dur / target_dur
    vf_parts = [
        f"scale={width}:{height}:force_original_aspect_ratio=decrease",
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2",
    ]

    if SPEED_RATIO_MIN <= ratio <= SPEED_RATIO_MAX:
        # setpts 只改画面速度；配音来自 TTS，不跟视频音轨。
        vf_parts.append(f"setpts=PTS*{target_dur / src_dur:.6f}")
        vf_parts.append(f"fps={FPS}")
    elif ratio > SPEED_RATIO_MAX:
        # 明显长于台词：裁到目标时长（由后面的 -t 完成）
        vf_parts.append(f"fps={FPS}")
    else:
        # 明显短于台词：原速播放后定格尾帧
        pad_sec = max(0.0, target_dur - src_dur)
        vf_parts.append(f"fps={FPS}")
        if pad_sec > 0.05:
            vf_parts.append(f"tpad=stop_mode=clone:stop_duration={pad_sec:.3f}")

    vf_parts.append("format=yuv420p")

    cmd = ["ffmpeg", "-y", "-i", str(vid_path)]
    if audio_path is not None:
        cmd += [
            "-i",
            str(audio_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-af",
            f"apad=pad_dur={BREATH_PADDING}",
        ]
    else:
        cmd += [
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
        ]
    cmd += [
        "-vf",
        ",".join(vf_parts),
        "-t",
        f"{target_dur:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        "192k",
        str(out_path),
    ]
    run_ffmpeg(cmd)


def _is_public_http_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    # 粗过滤明显的本地/环回地址，降低误把内网当 BGM 源拉取的风险。
    if host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}:
        return False
    if host.endswith(".local") or host.endswith(".internal"):
        return False
    return True


def _download_bgm(url: str, dest: Path) -> None:
    if not _is_public_http_url(url):
        raise ValueError("bgm_url 必须是可访问的 http(s) 公网地址")
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "ai-drama-hub-assembler"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        final = resp.geturl()
        if not _is_public_http_url(final):
            raise ValueError("bgm_url 重定向到了非 http(s) 地址")
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = resp.read(64 * 1024)
            if not buf:
                break
            total += len(buf)
            if total > MAX_BGM_BYTES:
                raise ValueError(f"BGM 超过 {MAX_BGM_BYTES} 字节上限")
            chunks.append(buf)
    if total == 0:
        raise ValueError("BGM 下载结果为空")
    dest.write_bytes(b"".join(chunks))


def assemble_episode_task(
    episode_id: str,
    shots: list[dict],
    bgm_url: Optional[str],
    bgm_volume: float,
    minio_client: Minio,
    bucket: str,
    public_url: str,
    redis_url: str,
    width: int = WIDTH,
    height: int = HEIGHT,
) -> None:
    """下载整集素材、对齐、拼接、烧字幕、混 BGM，并上传 episodes/{id}_final.mp4。"""
    import redis as redis_sync

    safe_ep = "".join(c for c in episode_id if c.isalnum() or c in ("-", "_"))
    if not safe_ep or safe_ep != episode_id:
        raise ValueError(f"非法 episode_id: {episode_id!r}")

    width = max(16, int(width))
    height = max(16, int(height))

    r_sync = redis_sync.from_url(redis_url, decode_responses=True)
    try:
        with tempfile.TemporaryDirectory(prefix=f"ep_{safe_ep}_") as tmpdir:
            work = Path(tmpdir)
            clip_paths: list[Path] = []
            srt_lines: list[str] = []
            cursor = 0.0

            for idx, shot in enumerate(shots, start=1):
                sid = shot["shot_id"]
                visual_key = shot["visual_key"]
                visual_local = work / f"{idx:03d}_{Path(visual_key).name}"
                minio_client.fget_object(bucket, visual_key, str(visual_local))

                audio_local: Optional[Path] = None
                audio_key = shot.get("audio_key")
                if audio_key:
                    audio_local = work / f"{idx:03d}_{Path(audio_key).name}"
                    minio_client.fget_object(bucket, audio_key, str(audio_local))
                    audio_dur = ffprobe_duration(audio_local)
                    target_dur = audio_dur + BREATH_PADDING
                else:
                    target_dur = float(shot.get("fallback_duration", 3.0))

                clip_out = work / f"clip_{idx:03d}.mp4"
                if shot.get("visual_type") == "video":
                    build_video_clip(
                        visual_local,
                        audio_local,
                        target_dur,
                        clip_out,
                        width=width,
                        height=height,
                    )
                else:
                    build_ken_burns_clip(
                        visual_local,
                        audio_local,
                        target_dur,
                        shot.get("motion") or "zoom_in",
                        clip_out,
                        width=width,
                        height=height,
                    )
                clip_paths.append(clip_out)

                dialogue = (shot.get("dialogue") or "").strip()
                if dialogue:
                    # 字幕略早于气口结束，避免贴到下一镜。
                    end = max(cursor + 0.05, cursor + target_dur - 0.15)
                    srt_lines.append(
                        f"{len(srt_lines) + 1}\n"
                        f"{fmt_srt_time(cursor)} --> {fmt_srt_time(end)}\n"
                        f"{dialogue}\n"
                    )
                cursor += target_dur

            concat_file = work / "concat.txt"
            concat_file.write_text(
                "\n".join(_escape_concat_path(p) for p in clip_paths) + "\n",
                encoding="utf-8",
            )
            merged_mp4 = work / "merged.mp4"
            run_ffmpeg(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(concat_file),
                    "-c",
                    "copy",
                    str(merged_mp4),
                ]
            )

            final_mp4 = work / f"{safe_ep}_final.mp4"
            font_name = os.getenv("SUBTITLE_FONT", "").strip() or DEFAULT_FONT
            font_size = 18 if height > width else 22
            margin_v = 75 if height > width else 35
            sub_style = (
                f"FontName={font_name},FontSize={font_size},"
                "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
                f"Outline=2,Alignment=2,MarginV={margin_v}"
            )

            if srt_lines:
                srt_path = work / "subs.srt"
                srt_path.write_text("\n".join(srt_lines) + "\n", encoding="utf-8")
                vf_sub = (
                    f"subtitles={_escape_subtitles_path(srt_path)}"
                    f":force_style='{_escape_force_style(sub_style)}'"
                )
            else:
                vf_sub = "null"

            bgm = (bgm_url or "").strip() or None
            volume = min(1.0, max(0.0, float(bgm_volume)))
            if bgm:
                suffix = Path(urlparse(bgm).path).suffix or ".mp3"
                if not re.match(r"^\.[A-Za-z0-9]{1,8}$", suffix):
                    suffix = ".mp3"
                bgm_local = work / f"bgm{suffix}"
                local_prefix = f"{public_url.rstrip('/')}/{bucket}/"
                if bgm.startswith(local_prefix):
                    bgm_key = bgm[len(local_prefix):].lstrip("/")
                    minio_client.fget_object(bucket, bgm_key, str(bgm_local))
                else:
                    _download_bgm(bgm, bgm_local)
                filter_complex = (
                    f"[0:v]{vf_sub}[v];"
                    f"[1:a]volume={volume}[bgm];"
                    "[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=2[a]"
                )
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(merged_mp4),
                    "-stream_loop",
                    "-1",
                    "-i",
                    str(bgm_local),
                    "-filter_complex",
                    filter_complex,
                    "-map",
                    "[v]",
                    "-map",
                    "[a]",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "fast",
                    "-crf",
                    "20",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-movflags",
                    "+faststart",
                    "-t",
                    f"{cursor:.3f}",
                    str(final_mp4),
                ]
            else:
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(merged_mp4),
                    "-vf",
                    vf_sub,
                    "-c:v",
                    "libx264",
                    "-preset",
                    "fast",
                    "-crf",
                    "20",
                    "-c:a",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(final_mp4),
                ]
            run_ffmpeg(cmd)

            final_key = f"episodes/{safe_ep}_final.mp4"
            minio_client.fput_object(
                bucket, final_key, str(final_mp4), content_type="video/mp4"
            )
            final_url = f"{public_url.rstrip('/')}/{bucket}/{final_key}"
            r_sync.hset("episodes:completed", episode_id, final_url)
            r_sync.hdel("episodes:failed", episode_id)
            log.info("[Episode %s] 自动合片完成 -> %s", episode_id, final_url)
    except Exception as exc:  # noqa: BLE001
        try:
            r_sync.hset("episodes:failed", episode_id, str(exc)[:4000])
        except Exception:
            log.exception("写入合片失败状态时再次出错")
        log.exception("[Episode %s] 合片失败: %s", episode_id, exc)
    finally:
        # 成功后也释放组装锁，重复触发由 episodes:completed 拦截；
        # 失败后释放锁，以便后续素材回调或重新注册时重试。
        try:
            r_sync.delete(f"episode:{episode_id}:assembling")
        finally:
            r_sync.close()

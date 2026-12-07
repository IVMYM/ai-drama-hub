"""网关共享运行时注册表，避免路由模块与 main.py 循环引用。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional


@dataclass
class GatewayRuntime:
    get_redis: Optional[Callable[[], Any]] = None
    get_minio: Optional[Callable[[], Any]] = None
    get_settings: Optional[Callable[[], dict[str, Any]]] = None
    verify_api_key: Optional[Callable[[Optional[str]], None]] = None
    verify_worker: Optional[Callable[[Optional[str]], None]] = None
    enqueue: Optional[Callable[[str, str, dict[str, Any]], Awaitable[str]]] = None
    check_minio_exists: Optional[Callable[[str], Optional[str]]] = None
    public_url: Optional[Callable[[str], str]] = None
    sanitize_shot_id: Optional[Callable[[Optional[str]], Optional[str]]] = None
    require_safe_id: Optional[Callable[[str, str], str]] = None
    make_object_key: Optional[Callable[[str, str, Optional[str], str], str]] = None
    shot_asset_key: Optional[Callable[[str, str, str], str]] = None
    check_and_trigger_assembly: Optional[Callable[[str], Awaitable[None]]] = None
    maybe_trigger_assembly: Optional[Callable[[Optional[str], Optional[str]], Awaitable[None]]] = None


runtime = GatewayRuntime()

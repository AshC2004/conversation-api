"""In-memory sliding window rate limiter keyed by user_id."""

import hashlib
import time
from collections import defaultdict
from datetime import datetime, timezone
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from src.auth.jwt import verify_token
from src.config.settings import get_settings
from src.db.client import get_supabase

class RateLimiterMiddleware(BaseHTTPMiddleware):
    def __init__(self, app):
        super().__init__(app)
        # user_id -> list of request timestamps
        self._standard_windows: dict[str, list[float]] = defaultdict(list)
        self._ai_windows: dict[str, list[float]] = defaultdict(list)

    def _is_ai_path(self, path: str) -> bool:
        parts = path.rstrip("/").split("/")
        # Match /api/v1/conversations/<uuid>/messages[/stream]
        if len(parts) >= 6 and parts[1] == "api" and parts[2] == "v1" and parts[3] == "conversations" and parts[5] == "messages":
            return True
        return False


    def _resolve_user_id(self, request: Request) -> str | None:
        auth = request.headers.get("Authorization")
        if auth and auth.startswith("Bearer "):
            try:
                payload = verify_token(auth[7:])
                if payload.get("type") == "access" and payload.get("sub"):
                    return str(payload["sub"])
            except Exception:
                return None

        api_key = request.headers.get("X-API-Key")
        if api_key:
            try:
                key_hash = hashlib.sha256(api_key.encode()).hexdigest()
                db = get_supabase()
                result = db.table("api_keys").select("user_id, is_active, expires_at").eq("key_hash", key_hash).execute()
                if not result.data:
                    return None
                key_row = result.data[0]
                if not key_row.get("is_active"):
                    return None
                if key_row.get("expires_at"):
                    if datetime.fromisoformat(key_row["expires_at"]) < datetime.now(timezone.utc):
                        return None
                return str(key_row["user_id"])
            except Exception:
                return None

        return None
    def _check_limit(self, window: list[float], limit: int, now: float) -> tuple[bool, int]:
        """Remove expired entries, check if under limit. Returns (allowed, retry_after_seconds)."""
        cutoff = now - 60.0
        while window and window[0] < cutoff:
            window.pop(0)

        if len(window) >= limit:
            retry_after = int(window[0] - cutoff) + 1
            return False, retry_after

        window.append(now)
        return True, 0

    async def dispatch(self, request: Request, call_next) -> Response:
        # Skip rate limiting for non-authed routes and health checks
        if request.url.path in ("/health", "/docs", "/redoc", "/openapi.json"):
            return await call_next(request)

        # Extract or resolve user_id from request state or auth headers
        user_id = getattr(request.state, "user_id", None) or self._resolve_user_id(request)
        if not user_id:
            # If no user_id yet, let the request through—auth will reject if needed
            return await call_next(request)
        request.state.user_id = user_id
        settings = get_settings()
        now = time.time()

        # Check AI-specific rate limit
        if self._is_ai_path(request.url.path) and request.method == "POST":
            allowed, retry_after = self._check_limit(self._ai_windows[user_id], settings.RATE_LIMIT_AI, now)
            if not allowed:
                return Response(
                    content='{"status":"error","error":{"type":"rate_limit","message":"AI generation rate limit exceeded"}}',
                    status_code=429,
                    headers={"Retry-After": str(retry_after), "Content-Type": "application/json"},
                )

        # Check standard rate limit
        allowed, retry_after = self._check_limit(self._standard_windows[user_id], settings.RATE_LIMIT_STANDARD, now)
        if not allowed:
            return Response(
                content='{"status":"error","error":{"type":"rate_limit","message":"Rate limit exceeded"}}',
                status_code=429,
                headers={"Retry-After": str(retry_after), "Content-Type": "application/json"},
            )

        return await call_next(request)

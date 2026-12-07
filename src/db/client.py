"""Supabase client singleton."""

from functools import lru_cache

from typing import Any

from src.config.settings import get_settings


@lru_cache()
def get_supabase() -> Any:
    from supabase import create_client
    settings = get_settings()
    return create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY)

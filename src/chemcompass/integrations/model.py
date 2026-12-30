"""Build models from user profiles or complete explicit settings, without key fallback."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .provider import ProviderConfig, ProviderStore, validate_settings


def model_available(*, runtime: str | Path | None = None, profile: str = 'default') -> bool:
    from ..services import DEFAULT_RUNTIME
    store = ProviderStore(runtime or DEFAULT_RUNTIME)
    ref = store.current_ref(profile)
    if ref is None:
        return False
    store.load(ref)
    return True


def build_chat_model(provider: ProviderConfig | None = None, *, runtime: str | Path | None = None,
                     profile: str = 'default', **overrides: Any):
    """Missing profiles return None; incomplete explicit settings never borrow another key."""
    names = ('base_url', 'model', 'api_key')
    if any(name in overrides for name in names):
        values = validate_settings(*(overrides.get(name) for name in names))
    else:
        if provider is None:
            from ..services import DEFAULT_RUNTIME
            store = ProviderStore(runtime or DEFAULT_RUNTIME)
            ref = store.current_ref(profile)
            if ref is None:
                return None
            provider = store.load(ref)
        values = (provider.base_url, provider.model, provider.api_key)
    from langchain_openai import ChatOpenAI
    base_url, model, key = values
    return ChatOpenAI(model=model, api_key=key, base_url=base_url,
                      temperature=0, timeout=120, max_retries=0)

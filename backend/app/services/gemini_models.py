"""Conservative model selection from ListModels, never from guessed model IDs."""
import re
from datetime import datetime, timedelta, timezone

CACHE_LIFETIME = timedelta(hours=24)
MAX_DISCOVERY_PAGES = 3
MAX_FALLBACK_MODELS = 2


def model_name(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.removeprefix('models/')
    if len(name) <= 150 and re.fullmatch(r'gemini-[a-z0-9]+(?:[.-][a-z0-9]+)*', name):
        return name
    return None


def flash_candidates(models, excluded: set[str]) -> list[str]:
    """Only listed generateContent Flash/Flash-Lite, not Pro/audio/image-output/live.

    Stable general-purpose Flash is preferred; previews are considered last.
    Availability is not an assurance of a particular price or quota.
    """
    names = set()
    for model in models:
        if isinstance(model, dict):
            name = model_name(model.get('name'))
            actions = model.get('supported_actions') or model.get('supportedGenerationMethods') or []
        else:
            name = model_name(getattr(model, 'name', None))
            actions = getattr(model, 'supported_actions', None) or []
        if not name or name in excluded or not any(action in {'generateContent', 'generate_content'} for action in actions):
            continue
        if not re.fullmatch(r'gemini-(?:\d+(?:\.\d+)?-)?flash(?:-[a-z0-9]+)*', name):
            continue
        if any(part in name.split('-') for part in ('pro', 'image', 'audio', 'tts', 'live', 'native', 'embedding', 'robotics', 'exp')):
            continue
        names.add(name)

    def rank(name):
        version = re.match(r'gemini-(\d+)(?:\.(\d+))?-', name)
        major, minor = (int(version[1]), int(version[2] or 0)) if version else (0, 0)
        return ('preview' in name, 'lite' in name, -major, -minor, name)

    return sorted(names, key=rank)


def cached_model(row, requested_fingerprint: str) -> str | None:
    if not row or row.model_preference != requested_fingerprint or not row.model_verified_at:
        return None
    if row.model_verified_at < datetime.now(timezone.utc) - CACHE_LIFETIME:
        return None
    return model_name(row.resolved_model)

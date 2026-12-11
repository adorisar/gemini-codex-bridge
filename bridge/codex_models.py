"""Model identifiers and reasoning levels shared by Codex settings and dispatch."""

import json
import os
import re
import stat
from pathlib import Path

from .domain import require

DEFAULT_MODEL = "gpt-6.2-sol"
DEFAULT_EFFORT = "high"
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
FALLBACK_MODELS = (DEFAULT_MODEL, "gpt-6.2-astra")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")
GPT_ALIAS = re.compile(r"gpt-?(\d+(?:\.\d+)*)-?(sol|astra|terra|luna)", re.I)
CACHE_LIMIT = 8 * 1024 * 1024


def normalize_codex_model(raw: str) -> str:
    require(isinstance(raw, str), "invalid", "Codex 模型须为字符串")
    slug = raw.strip()
    require(
        not slug or MODEL_ID.fullmatch(slug), "invalid", "请输入有效的 Codex 模型标识"
    )
    if match := GPT_ALIAS.fullmatch(slug):
        return f"gpt-{match[1]}-{match[2].lower()}"
    return slug


def normalize_reasoning_effort(raw: str) -> str:
    require(isinstance(raw, str), "invalid", "推理强度须为字符串")
    effort = raw.strip().lower()
    require(not effort or effort in EFFORTS, "invalid", "请选择有效的 Codex 推理强度")
    return effort


def list_codex_models(codex_home: Path) -> list[str]:
    """Read only bounded, regular cache files. Codex can replace its cache mid-read."""
    try:
        with open(
            Path(codex_home) / "models_cache.json",
            "rb",
            opener=lambda path, flags: os.open(path, flags | os.O_NONBLOCK),
        ) as cache:
            info = os.fstat(cache.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > CACHE_LIMIT:
                return list(FALLBACK_MODELS)
            raw = cache.read(CACHE_LIMIT + 1)
        if len(raw) > CACHE_LIMIT:
            return list(FALLBACK_MODELS)
        data = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return list(FALLBACK_MODELS)
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return list(FALLBACK_MODELS)
    slugs = dict.fromkeys(
        entry["slug"]
        for entry in data["models"]
        if isinstance(entry, dict)
        and entry.get("visibility") != "hide"
        and isinstance(entry.get("slug"), str)
        and MODEL_ID.fullmatch(entry["slug"])
    )
    return list(slugs or FALLBACK_MODELS)

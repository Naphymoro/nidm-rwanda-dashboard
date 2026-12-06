from __future__ import annotations

import hmac
import os
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

from fastapi import HTTPException, UploadFile


# ---------------------------------------------------------------- hosted access lock
# A hosted engine (NDIM_DEPLOYMENT_MODE other than "local") with an access token set admits only requests that carry it,
# on every route that reads or changes workspaces, journeys, records, exports or backups. Health, the static pages and
# their assets stay open so the Studio can load and ask for the token. Local and desktop mode never lock. The public
# demo on Cloudflare sets no token and stays open (and synthetic-only, see hosted_real_data_allowed).
OPEN_PATHS = {"/", "/health", "/api/status", "/api/health", "/workbench", "/classic-studio", "/classic-workbench",
              "/favicon.ico", "/manual", "/manual.html", "/academy", "/academy.html", "/academy/reference", "/publication",
              "/publication.html", "/index.html", "/demo-video", "/function-coverage", "/stress-test-corpus",
              "/engine/samples", "/engine/math", "/engine/journey/stages", "/engine/capabilities", "/research/capabilities",
              "/agent/status", "/engine/transcribe/status"}
OPEN_PREFIXES = ("/engine/assets/", "/static/", "/assets/", "/demo-video/", "/__mirror/")  # /__mirror/ has its own token


def hosted_mode() -> bool:
    return os.getenv("NDIM_DEPLOYMENT_MODE", "local") != "local"


def access_token() -> str | None:
    """NDIM_ACCESS_TOKEN, or the research assistant's NDIM_AGENT_ACCESS_TOKEN when only that is set: an operator who
    protected the assistant meant the engine to be private too."""
    return os.getenv("NDIM_ACCESS_TOKEN") or os.getenv("NDIM_AGENT_ACCESS_TOKEN") or None


def lock_active() -> bool:
    """Hosted and a token configured, or NDIM_HOSTED_LOCK=1 (then a missing token refuses everything)."""
    return hosted_mode() and (bool(access_token()) or os.getenv("NDIM_HOSTED_LOCK") == "1")


def is_open_path(path: str) -> bool:
    return path in OPEN_PATHS or path.startswith(OPEN_PREFIXES)


def presented_token(headers) -> str | None:
    for name in ("x-ndim-access-token", "x-ndim-agent-token"):
        if headers.get(name):
            return headers[name].strip()
    auth = headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def access_refusal(method: str, path: str, headers) -> tuple[int, str] | None:
    """(status, detail) when the hosted lock refuses this request; None when it may go on."""
    if not lock_active() or method == "OPTIONS" or is_open_path(path):
        return None
    expected = access_token()
    if not expected:
        return 503, "This hosted engine is locked (NDIM_HOSTED_LOCK=1) but no NDIM_ACCESS_TOKEN is set."
    given = presented_token(headers)
    if not given or not hmac.compare_digest(given.encode(), expected.encode()):
        return 401, ("This hosted engine needs an access token: send it as X-NDIM-Access-Token or Authorization: Bearer "
                     "(in the Studio, AI settings > access token).")
    return None


def hosted_real_data_allowed() -> bool:
    """A hosted engine holds only synthetic records until the operator sets NDIM_HOSTED_REAL_DATA=1 (after data-protection
    registration and a transfer basis are in place). Local and desktop mode are unaffected."""
    return not hosted_mode() or os.getenv("NDIM_HOSTED_REAL_DATA") == "1"


LOCAL_ORIGIN_REGEX = r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:[0-9]+)?$"
DEFAULT_MAX_UPLOAD_MB = 50


def allowed_origins() -> list[str]:
    """Extra browser origins allowed to call this engine, from NDIM_ALLOWED_ORIGINS (comma-separated).

    Outside hosted lock mode (see access_refusal) the API has no authentication, so each entry must be an exact https origin such as
    https://ndim.example.pages.dev. Wildcards, paths and plain http are rejected. Local origins
    are always allowed separately and need no entry.
    """
    origins: list[str] = []
    for raw in os.getenv("NDIM_ALLOWED_ORIGINS", "").split(","):
        value = raw.strip().rstrip("/")
        if not value:
            continue
        parts = urlsplit(value)
        if parts.scheme != "https" or not parts.hostname or "*" in value or parts.path or parts.query or parts.fragment or parts.username:
            raise RuntimeError(
                f"NDIM_ALLOWED_ORIGINS entry {raw.strip()!r} is not allowed: use exact https origins "
                "such as https://your-project.pages.dev (no wildcards, paths or http)."
            )
        origin = f"https://{parts.hostname}" + (f":{parts.port}" if parts.port else "")
        if origin not in origins:
            origins.append(origin)
    return origins


def cors_options() -> dict:
    return {
        "allow_origins": allowed_origins(),
        "allow_origin_regex": LOCAL_ORIGIN_REGEX,
        "allow_credentials": True,
        "allow_methods": ["*"],
        "allow_headers": ["*"],
    }


def max_upload_bytes() -> int:
    raw = os.getenv("NDIM_MAX_UPLOAD_MB", str(DEFAULT_MAX_UPLOAD_MB))
    try:
        mb = max(1, min(int(raw), 250))
    except ValueError:
        mb = DEFAULT_MAX_UPLOAD_MB
    return mb * 1024 * 1024


def clean_filename(filename: str | None) -> str:
    name = Path(filename or "upload").name.strip()
    return name or "upload"


def validate_upload_file(file: UploadFile, allowed_extensions: Iterable[str], purpose: str) -> None:
    filename = clean_filename(file.filename)
    suffix = Path(filename).suffix.lower()
    allowed = {ext.lower() if ext.startswith(".") else f".{ext.lower()}" for ext in allowed_extensions}
    if suffix not in allowed:
        raise HTTPException(
            status_code=415,
            detail=f"{purpose} must be one of: {', '.join(sorted(allowed))}. Received {suffix or 'no extension'}.",
        )

    stream = file.file
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(0)
    limit = max_upload_bytes()
    if size <= 0:
        raise HTTPException(status_code=400, detail=f"{purpose} appears to be empty.")
    if size > limit:
        raise HTTPException(
            status_code=413,
            detail=f"{purpose} is too large. Maximum upload size is {limit // (1024 * 1024)} MB.",
        )


def validate_zip_member(member_name: str) -> Path:
    member = Path(member_name)
    if member.is_absolute() or ".." in member.parts:
        raise ValueError(f"Unsafe archive member path: {member_name}")
    return member

"""FastAPI dependencies: settings, per-request DB session, optional API key."""

import hmac
from collections.abc import Iterator
from datetime import UTC, datetime

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.errors import UnauthorizedError, ValidationError


def settings_dep() -> Settings:
    return get_settings()


def get_db(request: Request) -> Iterator[Session]:
    """Yield a session bound to the app's engine, one per request."""
    factory = request.app.state.session_factory
    session = factory()
    try:
        yield session
    finally:
        session.close()


def require_api_key(request: Request, settings: Settings = Depends(settings_dep)) -> None:
    """Enforce the optional API key. No-op when API_KEY is unset."""
    expected = settings.api_key
    if not expected:
        return
    provided = request.headers.get("X-API-Key", "")
    # Compare as bytes: header values decode to arbitrary text, and
    # hmac.compare_digest rejects str inputs containing non-ASCII characters.
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise UnauthorizedError("A valid X-API-Key header is required.")


def parse_since(since: str | None) -> datetime | None:
    """Parse a ``since`` query value to a timezone-aware UTC datetime.

    A value without an offset is taken to be UTC, like every stored timestamp.
    The result is always aware: Postgres returns ``timestamptz`` columns as
    aware datetimes, and binding a naive value there is interpreted in the
    session time zone rather than UTC. Raises 422 on a malformed value.
    """
    if since is None:
        return None
    try:
        parsed = datetime.fromisoformat(since)
    except ValueError as exc:
        raise ValidationError("since must be an ISO-8601 timestamp.") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    try:
        return parsed.astimezone(UTC)
    except OverflowError as exc:
        # An offset can push the UTC instant past year 1 or year 9999.
        raise ValidationError("since is outside the supported date range.") from exc

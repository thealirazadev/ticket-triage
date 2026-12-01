"""GET /stats: operational totals for ticket flow and provider spend."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.deps import get_db, parse_since, require_api_key
from app.schemas.stats import StatsOut
from app.services.stats import compute_stats

router = APIRouter(dependencies=[Depends(require_api_key)])


@router.get("/stats")
def get_stats(
    db: Session = Depends(get_db),
    since: str | None = Query(default=None),
) -> StatsOut:
    since_dt = parse_since(since)
    return compute_stats(db, since_dt, since_raw=since)

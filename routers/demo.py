"""Demo-only endpoints for instant, zero-quota sample extractions."""
from fastapi import APIRouter, Depends

from core.dependencies import get_duplicate_checker, get_entry_defaults
from core.security import require_demo_session
from schemas.demo import DemoSamplesResponse
from schemas.expense import ExtractResponse
from services.demo.samples import extract_sample, list_samples
from services.demo.store import DemoSession
from services.entries.entry_defaults import EntryDefaults

router = APIRouter(prefix="/api/v1/demo", tags=["demo"])


@router.get("/samples", response_model=DemoSamplesResponse)
async def get_demo_samples():
    """Catalog of curated text, slip, and voice samples visitors can try at zero AI cost."""
    return DemoSamplesResponse(samples=list_samples())


@router.post("/samples/{sample_id}/extract", response_model=ExtractResponse)
async def extract_demo_sample(
    sample_id: str,
    _session: DemoSession = Depends(require_demo_session),
    defaults: EntryDefaults = Depends(get_entry_defaults),
    dedup=Depends(get_duplicate_checker),
):
    """Run one canned sample and return an ExtractResponse for the review screen (0 quota)."""
    return await extract_sample(sample_id, defaults, dedup=dedup)

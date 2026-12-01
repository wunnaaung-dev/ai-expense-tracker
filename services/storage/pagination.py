import math
from dataclasses import dataclass
from typing import Generic, List, Sequence, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class Page(Generic[T]):
    """One 1-based page of a listing: the window plus its totals."""

    content: List[T]
    page: int
    page_size: int
    total_elements: int
    total_pages: int
    first: bool
    last: bool


def paginate(records: Sequence[T], page: int, page_size: int) -> Page[T]:
    """Slice one 1-based page; a page past the end is empty but keeps the totals.

    `page_size` must be at least 1 (the listing endpoints enforce it via Query).
    """
    total = len(records)
    total_pages = math.ceil(total / page_size)
    start = (page - 1) * page_size
    return Page(
        content=records[start:start + page_size],
        page=page,
        page_size=page_size,
        total_elements=total,
        total_pages=total_pages,
        first=page == 1,
        last=page >= total_pages,
    )

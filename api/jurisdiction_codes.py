"""A jurisdiction id as the lower-case abbreviation the DDP routes answer with (OPEN-1483, OPEN-1846)."""
from .ddp_search import _abbr


def jurisdiction_code(jurisdiction_id: str) -> str:
    try:
        return _abbr(jurisdiction_id).lower()
    except KeyError:  # a jurisdiction the metadata does not know: its id stands in
        return jurisdiction_id

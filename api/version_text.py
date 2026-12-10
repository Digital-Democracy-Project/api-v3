"""OPEN-1498: which states read a version's stage from its page text, and how much of it.

South Carolina names almost every stored version by its printing date ("04/16/2025"), so its note cannot place the
version; core's `document_rank(note, text)` (openstates/ddp_states/sc.py, OPEN-1361) reads the stage from the opening of
the page text. `version_stage()` and `version_sort_key()` use the text only for a state that has such a rule and ignore
it for every other, so the bill page and the search projection hand it over only for those states: no other state's
documents are looked up or read for it.
"""

from typing import List, Optional

from openstates.ddp_states import state_values_by_name

_TEXT_STATES = frozenset(state_values_by_name("document_rank"))

# The search projection reads this many characters of each such document. SC's rule reads the first 1,500
# (`_OPENING` in sc.py), a few more for any other state added later.
TEXT_HEAD_CHARS = 2000


def reads_text(jurisdiction_name: Optional[str]) -> bool:
    """True for a state whose stage comes from the page text (core's `document_rank`)."""
    return jurisdiction_name in _TEXT_STATES


def text_states() -> List[str]:
    return sorted(_TEXT_STATES)

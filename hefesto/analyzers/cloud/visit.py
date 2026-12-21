"""Walk a parsed YAML or JSON document without following an alias twice.

A YAML alias is the same Python object as its anchor. A recursive check that
walks every reference visits an aliased mapping once per path that refers to
it, so nine levels of nine aliases are 9**9 visits. Checks call
:func:`first_visit` before walking a mapping or list and skip it when it was
already walked.
"""

from typing import Any, Set


def first_visit(data: Any, seen: Set[int]) -> bool:
    """True the first time ``data`` is seen; scalars are always new.

    Only mappings and lists are recorded: they are the objects an alias
    shares, and the only ones a walk descends into.
    """
    if not isinstance(data, (dict, list)):
        return True
    key = id(data)
    if key in seen:
        return False
    seen.add(key)
    return True

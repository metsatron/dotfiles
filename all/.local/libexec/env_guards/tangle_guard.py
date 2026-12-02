"""Tangle/sync guard (gap-ledger row 34).

A tangle must not emit a template that drops a stanza its org source declares, and a sync must not copy
a template missing an entry the running profile carries. Measured on 2026-11-30: agents-bots.org carried
`helmcortex-skills-index`, the generated template was rewritten without it at 11:37:18, a sync copied it
to a seat, and the seat booted clean with no catalogue and no error.

"Declared" is the hard part, and it is why this takes a predicate rather than a list: an org block may be
legitimately conditional (`#+begin_src` guarded by a host or a mode). A guard that fires on correct
tangles gets switched off within a week, taking the check for the dangerous case with it. So the caller
supplies which blocks it considers unconditional, and the default is "the whole file", which is the safe
reading for the two files this targets.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, Iterable

ID_PATTERN = re.compile(r"^- id: ([A-Za-z0-9._-]+)\s*$", re.MULTILINE)


class TangleDrift(SystemExit):
    """Raised as SystemExit: a landing step must stop, not warn."""


def declared_ids(text: str, ids: Iterable[str] | None = None) -> set[str]:
    """Identifiers this text contains. `ids` narrows the check to the ones a caller cares about."""
    found = set(ID_PATTERN.findall(text))
    return found if ids is None else found & set(ids)


def missing_ids(
    source_text: str,
    generated_text: str,
    *,
    ids: Iterable[str] | None = None,
    unconditional: Callable[[str], bool] | None = None,
) -> list[str]:
    """Identifiers present in the source and absent from the generated output.

    `unconditional(name)` lets a caller exclude a block that is legitimately conditional; the default
    treats everything the source declares as required.
    """
    source_ids = declared_ids(source_text, ids)
    generated = declared_ids(generated_text)
    required = [i for i in sorted(source_ids) if unconditional is None or unconditional(i)]
    return [i for i in required if i not in generated]


def check_tangle(source: Path, generated: Path, **kwargs) -> None:
    lost = missing_ids(source.read_text(encoding="utf-8"), generated.read_text(encoding="utf-8"), **kwargs)
    if lost:
        raise TangleDrift(
            "tangle would drop stanzas the source declares: " + ", ".join(lost)
            + "\n  source:    " + str(source)
            + "\n  generated: " + str(generated)
        )


def check_sync(template: Path, profile: Path) -> None:
    """A sync must not copy a template that lacks an entry the live profile already carries."""
    # The profile is what the running seat carries; the template is what would replace it.
    lost = missing_ids(profile.read_text(encoding="utf-8"), template.read_text(encoding="utf-8"))
    if lost:
        raise TangleDrift(
            "sync would drop entries the running profile carries: " + ", ".join(lost)
            + "\n  template: " + str(template)
            + "\n  profile:  " + str(profile)
        )

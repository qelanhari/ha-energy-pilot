"""Tempo colours, read one way for the whole integration.

Pure — no `homeassistant` import.

The RTE sensor says "Bleu", "Blanc", "Rouge" — and "inconnu" before the
colour is published or when RTE does not answer. An unread colour is *not*
Bleu: taking it for the cheapest day once unlocked the Rouge peak.
"""

from __future__ import annotations

BLEU = "Bleu"
BLANC = "Blanc"
ROUGE = "Rouge"
COLOURS: tuple[str, ...] = (BLEU, BLANC, ROUGE)


def normalise(text: str | None) -> str | None:
    """The colour in its canonical spelling, or None if it is not one."""
    wanted = (text or "").strip().lower()
    return next((c for c in COLOURS if c.lower() == wanted), None)


def is_rouge(colour: str | None) -> bool:
    """A Rouge day, *known* to be one."""
    return normalise(colour) == ROUGE


def maybe_rouge(colour: str | None) -> bool:
    """Rouge, or unknown: what a rule that spends peak hours must assume."""
    return normalise(colour) in (None, ROUGE)

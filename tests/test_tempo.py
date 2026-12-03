"""Tempo colours: one reading for the whole integration."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.tempo import BLANC, BLEU, ROUGE, is_rouge, maybe_rouge, normalise  # noqa: E402


@pytest.mark.parametrize("text, expected", [
    ("Rouge", ROUGE), ("rouge", ROUGE), (" ROUGE ", ROUGE),
    ("Bleu", BLEU), ("blanc", BLANC),
])
def test_a_colour_is_spelled_one_way(text, expected):
    assert normalise(text) == expected


@pytest.mark.parametrize("text", [None, "", "inconnu", "unavailable", "unknown"])
def test_anything_else_is_unread(text):
    assert normalise(text) is None


def test_rouge_is_known_rouge_only():
    assert is_rouge("inconnu") is False


def test_an_unread_colour_may_be_rouge():
    assert maybe_rouge("inconnu") is True


def test_a_known_blue_day_is_not_rouge():
    assert maybe_rouge("Bleu") is False

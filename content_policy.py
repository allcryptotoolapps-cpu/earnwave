"""Shared content screening for EarnWave's advertiser-funded surfaces."""
import re

_BLOCKED = (
    ("adult or sexual content", re.compile(
        r"(?:\b(?:adult|porn(?:ography)?|xxx|nude|naked|sex(?:ual)?|escort|dating|hookup|prostitut(?:e|ion))\b|18\+)",
        re.IGNORECASE,
    )),
    ("gambling or betting", re.compile(
        r"\b(?:casino|gambling|bets?|betting|sportsbook|lottery|wager|roulette|slots?|poker|bingo)\b",
        re.IGNORECASE,
    )),
)


def disallowed_reason(*values):
    """Return a policy reason for obvious prohibited text, otherwise None.

    This is a conservative text filter only. It cannot inspect linked pages or
    campaign images, so manual admin approval remains mandatory.
    """
    text = " ".join(str(value or "") for value in values)
    for label, pattern in _BLOCKED:
        if pattern.search(text):
            return label
    return None

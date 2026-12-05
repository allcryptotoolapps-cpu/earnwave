"""Shared content screening for EarnWave's advertiser-funded surfaces.

This is a conservative text-only first pass. It is not a substitute for checking
campaign destination pages, creatives, or the actual third-party ad inventory.
"""
import re

_BLOCKED = (
    ("adult or sexual content", re.compile(
        r"(?:\b(?:adult|porn(?:ography)?|xxx|nude|naked|sex(?:ual)?|escort|dating|hookup|prostitut(?:e|ion)|onlyfans|webcam)\b|18\s*\+)",
        re.IGNORECASE,
    )),
    ("gambling or betting", re.compile(
        r"\b(?:casino|gambling|bets?|betting|sportsbook|lottery|wager|roulette|slots?|poker|bingo|jackpot)\b",
        re.IGNORECASE,
    )),
    ("alcohol", re.compile(
        r"\b(?:alcohol|beer|wine|vodka|whisky|whiskey|rum|gin|tequila|liquor|cocktail|brewery)\b",
        re.IGNORECASE,
    )),
    ("tobacco or nicotine", re.compile(
        r"\b(?:tobacco|cigarette|cigar|vape|vaping|e-cig(?:arette)?|nicotine|shisha|hookah)\b",
        re.IGNORECASE,
    )),
    ("recreational drugs", re.compile(
        r"\b(?:cannabis|marijuana|weed|thc|cocaine|heroin|methamphetamine|mdma|ecstasy|psychedelic mushrooms)\b",
        re.IGNORECASE,
    )),
    ("weapons or explosives", re.compile(
        r"\b(?:firearms?|guns?|ammunition|explosives?|grenades?|bomb-making|silencers?)\b",
        re.IGNORECASE,
    )),
    ("deceptive financial or scam claims", re.compile(
        r"\b(?:ponzi|pyramid scheme|guaranteed (?:profit|returns?)|double your money|risk[- ]free (?:profit|investment)|get rich quick)\b",
        re.IGNORECASE,
    )),
)


def disallowed_reason(*values):
    """Return a reason for an obvious prohibited category, otherwise None.

    The filter intentionally errs on the side of review. It cannot inspect linked
    pages or images. Every paid campaign still requires manual admin approval.
    """
    text = " ".join(str(value or "") for value in values)
    for label, pattern in _BLOCKED:
        if pattern.search(text):
            return label
    return None

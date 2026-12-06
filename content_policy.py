"""Shared content screening for EarnWave's advertiser-funded surfaces.

This is a conservative text-only first pass. It is not a substitute for checking
campaign destination pages, creatives, or actual third-party ad inventory.
"""
import re

_BLOCKED = (
    ("adult or sexual content", re.compile(
        r"(?:\\b(?:adult|porn(?:ography)?|xxx|nude|naked|sex(?:ual)?|escort|dating|hookup|prostitut(?:e|ion)|onlyfans|webcam|sexual services)\\b|18\\s*\\+)",
        re.IGNORECASE,
    )),
    ("gambling or betting", re.compile(
        r"\\b(?:casino|gambling|bets?|betting|sportsbook|lottery|wager|roulette|slots?|poker|bingo|jackpot|binary options betting)\\b",
        re.IGNORECASE,
    )),
    ("alcohol", re.compile(
        r"\\b(?:alcohol|beer|wine|vodka|whisky|whiskey|rum|gin|tequila|liquor|cocktail|brewery|hard seltzer)\\b",
        re.IGNORECASE,
    )),
    ("tobacco or nicotine", re.compile(
        r"\\b(?:tobacco|cigarette|cigar|vape|vaping|e-cig(?:arette)?|nicotine|shisha|hookah|pouch nicotine)\\b",
        re.IGNORECASE,
    )),
    ("recreational drugs", re.compile(
        r"\\b(?:cannabis|marijuana|weed|thc|cocaine|heroin|methamphetamine|mdma|ecstasy|psychedelic mushrooms|ketamine for recreation)\\b",
        re.IGNORECASE,
    )),
    ("weapons or explosives", re.compile(
        r"\\b(?:firearms?|guns?|ammunition|explosives?|grenades?|bomb-making|silencers?|switchblades?|tasers?)\\b",
        re.IGNORECASE,
    )),
    ("deceptive financial or scam claims", re.compile(
        r"\\b(?:ponzi|pyramid scheme|guaranteed (?:profit|returns?)|double your money|risk[- ]free (?:profit|investment)|get rich quick|investment scam|fake giveaway|advance fee scam|rug pull)\\b",
        re.IGNORECASE,
    )),
    ("extremist or hateful content", re.compile(
        r"\\b(?:terrorist recruitment|terrorism financing|white supremac(?:y|ist)|neo[- ]nazi|hate group propaganda|ethnic cleansing)\\b",
        re.IGNORECASE,
    )),
    ("self-harm promotion", re.compile(
        r"\\b(?:suicide methods?|self[- ]harm challenge|encourag(?:e|ing) self[- ]harm|pro[- ]ana|pro[- ]bulimia)\\b",
        re.IGNORECASE,
    )),
    ("counterfeit or stolen goods", re.compile(
        r"\\b(?:counterfeit (?:goods?|designer)|replica (?:designer|luxury) (?:bags?|watches?|goods?)|stolen goods|fake designer)\\b",
        re.IGNORECASE,
    )),
    ("unsafe supplements or performance drugs", re.compile(
        r"\\b(?:anabolic steroids?|dnp diet pills?|dinitrophenol|unregulated hormones?|illegal growth hormone)\\b",
        re.IGNORECASE,
    )),
    ("predatory or illegal services", re.compile(
        r"\\b(?:payday loan trap|loan shark|human trafficking|fake documents?|forged passport|identity theft service|money mule)\\b",
        re.IGNORECASE,
    )),
)


def disallowed_reason(*values):
    """Return a reason for an obvious prohibited category, otherwise None.

    The filter intentionally errs on the side of review. It cannot inspect linked
    pages or images. Every paid campaign must still receive manual admin approval.
    """
    text = " ".join(str(value or "") for value in values)
    for label, pattern in _BLOCKED:
        if pattern.search(text):
            return label
    return None

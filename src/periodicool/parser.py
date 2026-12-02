"""Release and file name parser.

Pulls the magazine title and issue identity out of a release or file name
without knowing which magazine it belongs to. Matching a parsed name to a
magazine happens in `periodicool.matching`.

The parser never guesses. Anything ambiguous or left over adds a reason, and
any reason makes the result low confidence.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import date

HIGH = "high"
LOW = "low"

_MONTH_NAMES = {
    1: ("january", "januar", "jan"),
    2: ("february", "februar", "feb"),
    3: ("march", "märz", "maerz", "mar"),
    4: ("april", "apr"),
    5: ("may", "mai"),
    6: ("june", "juni", "jun"),
    7: ("july", "juli", "jul"),
    8: ("august", "aug"),
    9: ("september", "sept", "sep"),
    10: ("october", "oktober", "oct", "okt"),
    11: ("november", "nov"),
    12: ("december", "dezember", "dec", "dez"),
}
MONTHS = {name: num for num, names in _MONTH_NAMES.items() for name in names}
SEASONS = {
    "spring": "spring",
    "summer": "summer",
    "autumn": "autumn",
    "fall": "autumn",
    "winter": "winter",
}
LANGUAGES = {
    "english": "english",
    "german": "german",
    "deutsch": "german",
    "italian": "italian",
    "dutch": "dutch",
    "french": "french",
    "spanish": "spanish",
    "polish": "polish",
    "russian": "russian",
}
# Region phrases recognized inside a title (never as its first word).
REGIONS = {
    "south africa": "South Africa",
    "new zealand": "New Zealand",
    "australia": "Australia",
    "usa": "USA",
    "uk": "UK",
    "canada": "Canada",
    "india": "India",
    "ireland": "Ireland",
    "singapore": "Singapore",
    "malaysia": "Malaysia",
    "philippines": "Philippines",
    "international": "International",
}
FORMATS = ("pdf", "epub", "cbz", "cbr")

_I = re.IGNORECASE
_MASK = "\x00"
_MONTH = "(?:" + "|".join(sorted(MONTHS, key=len, reverse=True)) + ")"
_SEASON = "(?:" + "|".join(SEASONS) + ")"
_YEAR = r"(?:19|20)\d{2}"

# Junk around the real name: post subjects, sizes, file parts, spam tags.
_QUOTED = re.compile(r'"([^"]+)"?')
_DOUBLE_BRACKET = re.compile(r"^\[\[\s*(.+?)\s*\]\]")
_LEAD_DASH = re.compile(r"^[\s\-]+")
_LEAD_COUNTER = re.compile(r"^\d{1,4}\s*-\s*(?=[A-Za-z\[])")
_LEAD_TAG = re.compile(r"^\[?MAGAZINE[\])]?[\s.]*")
_SIZE_TAIL = re.compile(r"\s+-\s+\d+(?:[.,]\d+)?\s*(?:KB|MB|GB)\b.*$", _I)
_PART_TAIL = re.compile(r"\s+\d+\s+of\s+\d+\s.*$", _I)
_COUNTER_TAIL = re.compile(r"\s*-?\s*\(\d+/\d+\)\s*$")
_NUMBER_TAIL = re.compile(r"\s+-\s+\d+\s*$")
_FILE_EXT = (
    r"(?:pdf|epub|cbz|cbr|par2|rar|r\d\d|sfv|nfo|jpe?g|png|zip|nzb"
    r"|vol\d+(?:\+\d+)?|part\d+)"
)
_EXT_CHAIN = re.compile(r"(?:\." + _FILE_EXT + r")+(?:\s*-?\s*yEnc)?\s*$", _I)
_YENC = re.compile(r"[\s\-]*yEnc\s*$", _I)
_SPAM_TAG = re.compile(r"[\s.]*-[\s_]*[A-Z0-9]+(?:\.[A-Z0-9]+)+[\s_]*-\s*$")
_FIRST_TOKEN = re.compile(r"[\s._]+")

# Markers. They end the title but carry no issue identity.
_TRUE_PDF = re.compile(r"\btrue\s*pdf\b", _I)
_GROUP = re.compile(r"\b(?:e-?book|magazine|read|retail)-([A-Za-z0-9]+)\s*$", _I)
_QUALITY = re.compile(r"\b(hybrid|retail|proper|hq|scan(?:ned)?|e-?book)\b", _I)
_FORMAT = re.compile(r"\b(" + "|".join(FORMATS) + r")\b", _I)
_LANGUAGE = re.compile(r"\b(" + "|".join(LANGUAGES) + r")\b", _I)
_PACK = re.compile(
    r"\b(mega\s*pack|pack|complete(?=\W.*\bcollection\b)|collection|full\s+year|bundle)\b", _I
)
_SPECIAL = re.compile(
    r"\b(specials?(?:\s+editions?)?|yearbook|annual|handbook|bookazines?"
    r"|collector'?s\s+edition)\b",
    _I,
)

# Dates and numbers, in the order they are tried.
_SEASON_YEAR = re.compile(rf"\b({_SEASON})[\s\-,]+({_YEAR})\b", _I)
# Year first, as PeriodiCool names seasonal issues: 2026-Autumn.
_YEAR_SEASON = re.compile(rf"\b({_YEAR})[\s\-]+({_SEASON})\b", _I)
_DAY_MONTH_YEAR = re.compile(
    rf"\b(0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?[\s\-]+({_MONTH})\b\.?[\s\-,]+({_YEAR})\b", _I
)
_MONTH_DAY_YEAR = re.compile(
    rf"\b({_MONTH})\b\.?[\s\-]+(0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?[\s\-,]+({_YEAR})\b", _I
)
_MONTH_RANGE_YEAR = re.compile(
    rf"\b({_MONTH})\b\.?\s*[\-/&]?\s*({_MONTH})\b\.?[\s\-,]+({_YEAR})\b", _I
)
# One issue dated by a range, each end month first or day first: "October 5th-October
# 18th 2026", "14-27 August 2023", "August 21 TruePDF-3 September 2017". A tag taken
# earlier may sit in the middle, as masked text. The end always carries the year.
_ORDINAL = r"(?:st|nd|rd|th)?"
_DAY_NUM = r"0?[1-9]|[12]\d|3[01]"
_NOT_A_NUMBER = (
    r"(?<!\bno\s)(?<!\bnr\s)(?<!\bissue\s)(?<!\bnumber\s)"
    r"(?<!\bvol\s)(?<!\bvolume\s)(?<!#)(?<!#\s)"
)
_DATE_RANGE = re.compile(
    rf"\b(?:(?P<sm>{_MONTH})\b\.?[\s\-]+(?P<sd>{_DAY_NUM}){_ORDINAL}"
    rf"|{_NOT_A_NUMBER}(?P<sd2>{_DAY_NUM}){_ORDINAL}(?:[\s\-]+(?P<sm2>{_MONTH})\b\.?)?)"
    rf"(?:[\s,]+(?P<sy>{_YEAR}))?"
    rf"[\s{_MASK}]*[\-\u2013\u2014][\s{_MASK}]*"
    rf"(?:(?P<em>{_MONTH})\b\.?[\s\-]+(?P<ed>{_DAY_NUM}){_ORDINAL}"
    rf"|(?P<ed2>{_DAY_NUM}){_ORDINAL}(?:[\s\-]+(?P<em2>{_MONTH})\b\.?)?)"
    rf"[\s\-,]+(?P<ey>{_YEAR})\b",
    _I,
)
# The longest range still read as one issue; longer ones are collections.
MAX_RANGE_DAYS = 35
# A double issue across New Year, with a year on each month: "December 2025-January
# 2026", "December.2023.January.2024", or both years last: "December-January 2022-2023".
_MONTH_YEAR_RANGE = re.compile(
    rf"\b(?P<m1>{_MONTH})\b\.?[\s\-,]+(?P<y1>{_YEAR})[\s\-,/&]+"
    rf"(?P<m2>{_MONTH})\b\.?[\s\-,]+(?P<y2>{_YEAR})\b"
    rf"|\b(?P<m1b>{_MONTH})\b\.?\s*[\-/&]\s*(?P<m2b>{_MONTH})\b\.?[\s\-,]+"
    rf"(?P<y1b>{_YEAR})\s*[\-/]\s*(?P<y2b>{_YEAR})\b",
    _I,
)
# Months from the first to the last month of one double or triple issue.
MAX_RANGE_MONTHS = 2
_MONTH_YEAR = re.compile(rf"\b({_MONTH})\b\.?[\s\-,]+({_YEAR})\b", _I)
_ISO_YMD = re.compile(rf"\b({_YEAR})[\s\-](0[1-9]|1[0-2])[\s\-](0[1-9]|[12]\d|3[01])\b")
_ISO_YM = re.compile(rf"\b({_YEAR})[\s\-](0[1-9]|1[0-2])\b(?![\s\-]\d)")
_ISSUE = re.compile(
    r"(?:\b(?:issue|no|nr|number)\b\.?\s*|#\s*)(\d{1,5})\b"
    r"(?:\s*(?:&|-|/|and)\s*(\d{1,3})\b)?",
    _I,
)
_VOLUME = re.compile(r"\bvol(?:ume)?s?\b\.?\s*(\d{1,4})\b(?:\s*-\s*(\d{1,4})\b)?", _I)
_VOLUME_GLUED = re.compile(r"\bvol(?:ume)?(\d{1,4})\b", _I)
_WEEK = re.compile(r"\b(?:week|wk)\s*(\d{1,2})\b", _I)
_NUMERIC_DMY = re.compile(rf"\b(\d{{1,2}})[\s\-](\d{{1,2}})[\s\-]({_YEAR})\b")
_NUMERIC_MY = re.compile(rf"\b(0?[1-9]|1[0-2])[\s\-/]({_YEAR})\b")
_RANGE = re.compile(r"\b(\d{1,3})\s*-\s*(\d{1,3})\b")
_LONE_MONTH = re.compile(rf"\b({_MONTH})\b", _I)
_LONE_SEASON = re.compile(rf"\b({_SEASON})\b", _I)
_ANY_YEAR = re.compile(rf"\b({_YEAR})\b")
_DIGITS = re.compile(r"\d+")
_DANGLING = re.compile(r"(?:\s+(?:vol(?:ume)?|issue|no|nr|number))+$", _I)
_EDGE_JUNK = re.compile(r"^[\W_]+|[\W_]+$")


@dataclass(frozen=True)
class ParsedRelease:
    raw: str
    title: str
    region: str | None = None
    language: str | None = None
    year: int | None = None
    month: int | None = None
    month_end: int | None = None
    day: int | None = None
    season: str | None = None
    week: int | None = None
    issue: int | None = None
    issue_end: int | None = None
    volume: int | None = None
    volume_end: int | None = None
    special: bool = False
    pack: bool = False
    true_pdf: bool = False
    formats: tuple[str, ...] = ()
    quality: tuple[str, ...] = ()
    group: str | None = None
    reasons: tuple[str, ...] = ()

    @property
    def confidence(self) -> str:
        return LOW if self.reasons else HIGH


def _first_token(s: str) -> str:
    return _FIRST_TOKEN.split(s.strip(), maxsplit=1)[0].lower()


def _drop_repeated_tail(s: str) -> str:
    """Drop a ' - <same name again>' tail, as in 'X Vol 01 - X vol 01.par2'."""
    first = _first_token(s)
    for m in re.finditer(r"\s+-\s+", s):
        if first and _first_token(s[m.end() :]) == first:
            return s[: m.start()]
    return s


def clean_name(raw: str, strip_counter: bool = True) -> tuple[str, tuple[str, ...]]:
    """Strip post-subject junk. Returns the cleaned name and file formats seen.

    With strip_counter=False a leading "07 - " stays, for titles that start with
    a number ("2600 - The Hacker Quarterly").
    """
    s = html.unescape(raw).strip()
    if m := _QUOTED.search(s):
        s = m.group(1)
    if m := _DOUBLE_BRACKET.match(s):
        s = m.group(1)
    s = _LEAD_DASH.sub("", s)
    if strip_counter:
        s = _LEAD_COUNTER.sub("", s)
    s = _LEAD_TAG.sub("", s)
    s = _LEAD_DASH.sub("", s)
    for pattern in (_SIZE_TAIL, _PART_TAIL, _COUNTER_TAIL, _NUMBER_TAIL):
        s = pattern.sub("", s)
    s = _drop_repeated_tail(s)
    formats: list[str] = []
    if m := _EXT_CHAIN.search(s):
        formats = [e for e in re.findall(r"\.(\w+)", m.group(0).lower()) if e in FORMATS]
        s = s[: m.start()]
    s = _YENC.sub("", s)
    s = _SPAM_TAG.sub("", s)
    s = s.replace("_", " ").replace(".", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s, tuple(dict.fromkeys(formats))


class _Scanner:
    """Finds patterns in a string and masks each match so it is used only once."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.starts: list[int] = []

    def take(self, pattern: re.Pattern[str]) -> re.Match[str] | None:
        m = pattern.search(self.text)
        if m:
            self.mask(m)
        return m

    def mask(self, m: re.Match[str]) -> None:
        self.starts.append(m.start())
        masked = _MASK * (m.end() - m.start())
        self.text = self.text[: m.start()] + masked + self.text[m.end() :]

    def take_all(self, pattern: re.Pattern[str]) -> list[re.Match[str]]:
        found = []
        while m := self.take(pattern):
            found.append(m)
        return found


def _take_date_range(sc: _Scanner) -> tuple[date | None, str | None] | None:
    """The start of a date range in the name and what is wrong with it, or None
    when there is no range. A range that makes no sense gives no date: never guess."""
    for m in _DATE_RANGE.finditer(sc.text):
        start_name, end_name = m["sm"] or m["sm2"], m["em"] or m["em2"]
        start_day, end_day = int(m["sd"] or m["sd2"]), int(m["ed"] or m["ed2"])
        if not (start_name or end_name):
            continue
        # With one month named, both days are in it, so they must go up.
        if not (start_name and end_name) and end_day <= start_day:
            continue
        sc.mask(m)
        start_month = MONTHS[(start_name or end_name).lower()]
        end_month = MONTHS[(end_name or start_name).lower()]
        end_year = int(m["ey"])
        start_year = int(m["sy"]) if m["sy"] else end_year - (start_month > end_month)
        text = m.group(0).replace(_MASK, "")
        try:
            start = date(start_year, start_month, start_day)
            end = date(end_year, end_month, end_day)
        except ValueError:
            return None, f"impossible date {text!r}"
        if not 0 < (end - start).days <= MAX_RANGE_DAYS:
            return None, f"date range is not one issue {text!r}"
        return start, None
    return None


def _take_month_year_range(sc: _Scanner):
    """(year, month, month_end) for one issue named by two months with a year each,
    (None, reason) when the months are too far apart for one issue, or None."""
    m = sc.take(_MONTH_YEAR_RANGE)
    if m is None:
        return None
    m1, m2 = MONTHS[(m["m1"] or m["m1b"]).lower()], MONTHS[(m["m2"] or m["m2b"]).lower()]
    y1, y2 = int(m["y1"] or m["y1b"]), int(m["y2"] or m["y2b"])
    if not 0 < (y2 * 12 + m2) - (y1 * 12 + m1) <= MAX_RANGE_MONTHS:
        return None, f"month range is not one issue {m.group(0)!r}"
    return y1, m1, m2


def _take_issue_name(sc: _Scanner, lead_end: int, names) -> tuple[int, int] | None:
    """(month, year) when the magazine's own issue name and a year follow its title
    ("Food Monthly Thanksgiving 2026"), else None. Names come only from the user."""
    if not names:
        return None
    alternatives = "|".join(
        r"[\s._\-]+".join(re.escape(w) for w in name.split())
        for name, _ in sorted(names, key=lambda n: -len(n[0]))
    )
    pattern = re.compile(rf"[\s{_MASK}\-,:]*({alternatives})\b[\s\-,]+({_YEAR})\b", re.IGNORECASE)
    m = pattern.match(sc.text, lead_end)
    if m is None:
        return None
    sc.mask(m)
    months = dict(names)
    return months[" ".join(m.group(1).lower().replace("-", " ").replace("_", " ").split())], int(
        m.group(2)
    )


def _split_region(title: str, protect: int = 1) -> tuple[str, str | None]:
    """Pull a region phrase out of a title, but not from its first `protect` words
    (the first word, or the whole of a known title)."""
    words = title.split(" ")
    lowered = [w.lower() for w in words]
    protect = max(protect, 1)
    for phrase, name in sorted(REGIONS.items(), key=lambda kv: -len(kv[0])):
        parts = phrase.split(" ")
        for i in range(protect, len(words) - len(parts) + 1):
            if lowered[i : i + len(parts)] == parts:
                return " ".join(words[:i] + words[i + len(parts) :]), name
    for i in range(protect, len(words)):
        if words[i] == "US":  # case-sensitive: "us" is an English word
            return " ".join(words[:i] + words[i + 1 :]), "USA"
    return title, None


def _lead_title(raw: str, titles) -> tuple[str, tuple[str, ...], list[tuple[int, int]]]:
    """Clean the name, keeping a leading number when a tracked title starts with it.

    Returns the text, file formats, and the spans of tracked titles in the text.
    The first span starts at 0 when the name leads with a tracked title.
    """
    if titles is not None:
        text, formats = clean_name(raw, strip_counter=False)
        spans = titles.spans(text)
        if spans and spans[0][0] == 0:
            return text, formats, spans
    text, formats = clean_name(raw)
    spans = titles.spans(text) if titles is not None else []
    return text, formats, spans


def parse_release(raw: str, titles=None) -> ParsedRelease:
    """Parse a release or file name.

    `titles` (a `matching.TitleIndex`) lets the parser read a tracked title first:
    its words are never taken as issue numbers, dates or regions, and a title that
    starts with a number keeps it. The title's end is still found from the rest,
    so matching stays strict.
    """
    text, file_formats, spans = _lead_title(raw, titles)
    sc = _Scanner(text)
    for start, stop in spans:
        sc.text = sc.text[:start] + _MASK * (stop - start) + sc.text[stop:]
    lead_end = spans[0][1] if spans and spans[0][0] == 0 else 0
    found: dict = {}
    formats = list(file_formats)
    reasons: list[str] = []

    true_pdf = bool(sc.take_all(_TRUE_PDF))
    if true_pdf:
        formats.append("pdf")
    if m := sc.take(_GROUP):
        found["group"] = m.group(1)
    quality = [m.group(1).lower().replace("-", "") for m in sc.take_all(_QUALITY)]
    quality = ["scan" if q.startswith("scan") else q for q in quality if q != "ebook"]
    formats += [m.group(1).lower() for m in sc.take_all(_FORMAT)]
    languages = [LANGUAGES[m.group(1).lower()] for m in sc.take_all(_LANGUAGE)]
    pack = bool(sc.take_all(_PACK))
    special = bool(sc.take_all(_SPECIAL))

    year: int | None = None
    names = titles.lead_issue_names(text) if lead_end and titles is not None else ()
    if named := _take_issue_name(sc, lead_end, names):
        found["month"], year = named
    elif m := sc.take(_SEASON_YEAR):
        found["season"] = SEASONS[m.group(1).lower()]
        year = int(m.group(2))
    elif m := sc.take(_YEAR_SEASON):
        year, found["season"] = int(m.group(1)), SEASONS[m.group(2).lower()]
    elif taken := _take_date_range(sc):
        start, problem = taken
        if start:
            year, found["month"], found["day"] = start.year, start.month, start.day
        else:
            reasons.append(problem)
    elif taken := _take_month_year_range(sc):
        if taken[0] is None:
            reasons.append(taken[1])
        else:
            year, found["month"], found["month_end"] = taken
    elif m := sc.take(_DAY_MONTH_YEAR):
        found["day"], found["month"] = int(m.group(1)), MONTHS[m.group(2).lower()]
        year = int(m.group(3))
    elif m := sc.take(_MONTH_DAY_YEAR):
        found["month"], found["day"] = MONTHS[m.group(1).lower()], int(m.group(2))
        year = int(m.group(3))
    elif m := sc.take(_MONTH_RANGE_YEAR):
        found["month"] = MONTHS[m.group(1).lower()]
        found["month_end"] = MONTHS[m.group(2).lower()]
        year = int(m.group(3))
    elif m := sc.take(_MONTH_YEAR):
        found["month"], year = MONTHS[m.group(1).lower()], int(m.group(2))
    elif m := sc.take(_ISO_YMD):
        year, found["month"], found["day"] = int(m.group(1)), int(m.group(2)), int(m.group(3))
    elif m := sc.take(_ISO_YM):
        year, found["month"] = int(m.group(1)), int(m.group(2))

    if m := sc.take(_ISSUE):
        found["issue"] = int(m.group(1))
        if m.group(2) and 0 < int(m.group(2)) - int(m.group(1)) <= 60:
            found["issue_end"] = int(m.group(2))
    if m := sc.take(_VOLUME):
        found["volume"] = int(m.group(1))
        if m.group(2) and int(m.group(2)) > int(m.group(1)):
            found["volume_end"] = int(m.group(2))
    elif m := sc.take(_VOLUME_GLUED):
        found["volume"] = int(m.group(1))
    if m := sc.take(_WEEK):
        found["week"] = int(m.group(1))

    if year is None and (m := sc.take(_NUMERIC_DMY)):
        a, b, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if a > 12 and 1 <= b <= 12:
            found["day"], found["month"] = a, b
        elif b > 12 and 1 <= a <= 12:
            found["month"], found["day"] = a, b
        else:
            reasons.append(f"ambiguous numeric date {m.group(0)!r}")
    if year is None and (m := sc.take(_NUMERIC_MY)):
        found["month"], year = int(m.group(1)), int(m.group(2))
    if "issue" not in found and (m := sc.take(_RANGE)):
        start, end = int(m.group(1)), int(m.group(2))
        if end > start:
            found["issue"], found["issue_end"] = start, end

    if "month" not in found and (m := sc.take(_LONE_MONTH)) and year is None:
        reasons.append(f"month without year {m.group(1)!r}")
    if "season" not in found and (m := sc.take(_LONE_SEASON)) and year is None:
        reasons.append(f"season without year {m.group(1)!r}")

    years = {int(m.group(1)) for m in sc.take_all(_ANY_YEAR)}
    if year is not None:
        years.add(year)
    if len(years) == 1:
        year = next(iter(years))
    elif len(years) > 1:
        reasons.append("conflicting years " + ", ".join(str(y) for y in sorted(years)))

    if year and "month" in found and "day" in found:
        try:
            date(year, found["month"], found["day"])
        except ValueError:
            reasons.append(f"impossible date {year}-{found['month']}-{found['day']}")
            del found["day"]

    # The title runs up to the first marker, date or bracket, or the first
    # number after the first word.
    end = min(sc.starts, default=len(text))
    first_word_end = text.find(" ") if " " in text else len(text)
    for m in _DIGITS.finditer(sc.text):
        if m.start() >= first_word_end:
            end = min(end, m.start())
            break
    for bracket in ("[", "("):
        pos = text.find(bracket, 1)
        if pos != -1:
            end = min(end, pos)
    end = max(end, lead_end)
    title = _EDGE_JUNK.sub("", text[:end])
    title = _EDGE_JUNK.sub("", _DANGLING.sub("", title))
    protect = len(text[:lead_end].split()) if lead_end else 1
    title, region = _split_region(re.sub(r"\s+", " ", title), protect)

    leftovers = [m.group(0) for m in _DIGITS.finditer(sc.text) if m.start() >= end]
    if leftovers:
        reasons.append("unrecognized numbers " + " ".join(leftovers))

    issue_end, volume_end = found.get("issue_end"), found.get("volume_end")
    if (issue_end and issue_end - found["issue"] > 1) or (
        volume_end and volume_end - found["volume"] > 1
    ):
        pack = True
    if pack:
        reasons.append("multi-issue pack")
    if not title:
        reasons.append("no title")
    has_date = year is not None and any(k in found for k in ("month", "season", "week"))
    if not (has_date or "issue" in found or "volume" in found):
        reasons.append("no issue identity")
    if len(set(languages)) > 1:
        reasons.append("conflicting languages")

    return ParsedRelease(
        raw=raw,
        title=title,
        region=region,
        language=languages[0] if languages else None,
        year=year,
        month=found.get("month"),
        month_end=found.get("month_end"),
        day=found.get("day"),
        season=found.get("season"),
        week=found.get("week"),
        issue=found.get("issue"),
        issue_end=issue_end,
        volume=found.get("volume"),
        volume_end=volume_end,
        special=special,
        pack=pack,
        true_pdf=true_pdf,
        formats=tuple(dict.fromkeys(formats)),
        quality=tuple(dict.fromkeys(quality)),
        group=found.get("group"),
        reasons=tuple(dict.fromkeys(reasons)),
    )


def text_clues(text: str) -> dict:
    """Issue clues in free text (a PDF's first pages): the first cover date, issue
    number and volume found, using the same patterns as release names."""
    out: dict = {}
    if m := _SEASON_YEAR.search(text):
        out |= {"season": SEASONS[m.group(1).lower()], "year": int(m.group(2))}
    elif m := _YEAR_SEASON.search(text):
        out |= {"year": int(m.group(1)), "season": SEASONS[m.group(2).lower()]}
    elif m := _MONTH_RANGE_YEAR.search(text):
        out |= {
            "month": MONTHS[m.group(1).lower()],
            "month_end": MONTHS[m.group(2).lower()],
            "year": int(m.group(3)),
        }
    elif m := _MONTH_YEAR.search(text):
        out |= {"month": MONTHS[m.group(1).lower()], "year": int(m.group(2))}
    if m := _ISSUE.search(text):
        out["issue"] = int(m.group(1))
    if m := _VOLUME.search(text):
        out["volume"] = int(m.group(1))
    return out

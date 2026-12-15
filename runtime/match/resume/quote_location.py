"""Locate source quotes without changing their original character offsets."""

import re

from .source_layout import _normalize, _normalized_span


QUOTE_LOCATOR_VERSION = "quote-locate/2"


class QuoteMatchError(ValueError):
    def __init__(self, reason: str, matches: tuple[tuple[int, int], ...] = ()) -> None:
        messages = {
            "invalid_source_quote": "引文必须是非空原文",
            "source_quote_not_found": "引文与段落原文不符",
            "source_quote_ambiguous": "引文在段落中不唯一",
        }
        super().__init__(messages[reason])
        self.reason = reason
        self.matches = matches


def normalize_source_text(text: str) -> str:
    """Produce a model-facing view while leaving the source text intact."""
    normalized, _ = _normalize(text)
    return normalized


def _locate_normalized_quote(
    text: str, quote: str, lower: int, upper: int, *, tolerant: bool,
) -> tuple[int, int, str]:
    normalized, offsets = _normalize(text[lower:upper])
    normalized_quote = normalize_source_text(quote)
    if not normalized_quote.strip():
        raise QuoteMatchError("invalid_source_quote")

    def original_span(start: int, end: int) -> tuple[int, int]:
        try:
            left, right = _normalized_span(offsets, start, end)
        except ValueError as exc:
            raise QuoteMatchError("source_quote_not_found") from exc
        return lower + left, lower + right

    try:
        start, end, tier = _locate_in_view(
            normalized, normalized_quote, 0, len(normalized),
            tolerant=tolerant, preserve_ascii_boundaries=True,
        )
    except QuoteMatchError as exc:
        if exc.reason != "source_quote_ambiguous":
            raise
        matches = tuple(original_span(left, right) for left, right in exc.matches)
        raise QuoteMatchError(exc.reason, matches) from None
    left, right = original_span(start, end)
    if text[left:right] == quote:
        return left, right, "exact"
    if normalized == text[lower:upper] and normalized_quote == quote:
        return left, right, tier
    return left, right, "normalized"


def locate_quote(text: str, quote: object, lower: int = 0, upper: int | None = None,
                 *, tolerant: bool = True, normalize: bool = False) -> tuple[int, int, str]:
    if not isinstance(quote, str) or not quote.strip():
        raise QuoteMatchError("invalid_source_quote")
    upper = len(text) if upper is None else upper
    if normalize:
        return _locate_normalized_quote(text, quote, lower, upper, tolerant=tolerant)
    return _locate_in_view(text, quote, lower, upper, tolerant=tolerant, preserve_ascii_boundaries=False)


def _whitespace_pattern(quote: str, *, preserve_ascii_boundaries: bool) -> str:
    characters = list(re.finditer(r"\S", quote))
    parts = [re.escape(characters[0].group())]
    for previous, current in zip(characters, characters[1:]):
        left, right = previous.group(), current.group()
        if preserve_ascii_boundaries and left.isascii() and left.isalnum() and right.isascii() and right.isalnum():
            gap = r"\s+" if previous.end() < current.start() else ""
        else:
            gap = r"\s*"
        parts.extend((gap, re.escape(right)))
    return "".join(parts)


def _locate_in_view(
    text: str, quote: str, lower: int, upper: int, *, tolerant: bool, preserve_ascii_boundaries: bool,
) -> tuple[int, int, str]:
    if not quote.strip():
        raise QuoteMatchError("invalid_source_quote")
    first = text.find(quote, lower, upper)
    if first >= 0:
        second = text.find(quote, first + 1, upper)
        if second >= 0:
            raise QuoteMatchError("source_quote_ambiguous", ((first, first + len(quote)), (second, second + len(quote))))
        return first, first + len(quote), "exact"
    if tolerant:
        compact = _whitespace_pattern(quote, preserve_ascii_boundaries=preserve_ascii_boundaries)
        for pattern, tier in ((re.escape(quote), "casefold"), (compact, "whitespace")):
            # A lookahead detects overlaps as well as disjoint occurrences.
            matches = re.compile(f"(?=({pattern}))", re.IGNORECASE).finditer(text, lower, upper)
            match = next(matches, None)
            if match is None:
                continue
            left, right = match.span(1)
            second = next(matches, None)
            if second is not None:
                raise QuoteMatchError("source_quote_ambiguous", ((left, right), second.span(1)))
            return left, right, tier
    raise QuoteMatchError("source_quote_not_found")

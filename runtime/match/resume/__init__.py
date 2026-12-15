"""简历文本解析、分段与逐字引文定位。"""

from __future__ import annotations

from .quote_location import QuoteMatchError, locate_quote, normalize_source_text
from .segments import SCHEMA_VERSION, build_resume_segments, resolve_segment_quote
from .text_parsing import (
    find_date_ranges,
    is_date_range,
    parse_chinese_integer,
    parse_month_interval,
)

__all__ = [
    "QuoteMatchError",
    "SCHEMA_VERSION",
    "build_resume_segments",
    "find_date_ranges",
    "is_date_range",
    "locate_quote",
    "normalize_source_text",
    "parse_chinese_integer",
    "parse_month_interval",
    "resolve_segment_quote",
]

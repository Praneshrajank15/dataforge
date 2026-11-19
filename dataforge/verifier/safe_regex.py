"""Bounded, ReDoS-resistant regex validation and matching for DataForge verifiers.

User-supplied or schema-imported regex patterns (and agent ``PATTERN_MATCH`` queries)
are executed by Python's backtracking ``re`` engine, where nested quantifiers such as
``^(a+)+$`` or overlapping quantified alternations like ``^(a|aa)+$`` exhibit
exponential worst-case runtime (2^N backtracking).

This module performs a static AST check over Python's ``re._parser`` syntax tree before
compilation, rejecting catastrophic backtracking constructs, backreferences, oversized
patterns, excessive explicit repetition bounds, and oversized subjects. Callers treat
:class:`UnsafeRegexError` fail-closed (``VerificationVerdict.UNKNOWN`` in verifiers).
"""

from __future__ import annotations

import functools
import re
import re._parser as _re_parser  # type: ignore[import-not-found]
from typing import Any

MAX_REGEX_PATTERN_LENGTH = 512
MAX_REGEX_SUBJECT_LENGTH = 4096
MAX_REGEX_REPEAT_BOUND = 1000

_REPEAT_OPS = frozenset(
    op
    for name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT")
    if (op := getattr(_re_parser, name, None)) is not None
)
_GROUPREF_OPS = frozenset(
    op
    for name in ("GROUPREF", "GROUPREF_IGNORE", "GROUPREF_EXISTS")
    if (op := getattr(_re_parser, name, None)) is not None
)
_SUBPATTERN = _re_parser.SUBPATTERN
_BRANCH = _re_parser.BRANCH
_LITERAL = _re_parser.LITERAL
_MAXREPEAT = _re_parser.MAXREPEAT


class UnsafeRegexError(ValueError):
    """Raised when a regex pattern or input exceeds safe linear-time matching bounds."""


def _branch_starts_disjoint_literals(branches: list[Any]) -> bool:
    """Return True if every alternation branch begins with a distinct fixed literal character."""
    seen: set[int] = set()
    for branch in branches:
        if not branch:
            return False
        first_op, first_val = branch[0]
        if first_op != _LITERAL or not isinstance(first_val, int):
            return False
        if first_val in seen:
            return False
        seen.add(first_val)
    return True


def _subpattern_can_match_empty(sub: Any) -> bool:
    """Conservatively check whether a parsed subpattern sequence can match the empty string."""
    for op, av in sub:
        if op in _REPEAT_OPS:
            min_rep, _max_rep, _body = av
            if min_rep > 0:
                return False
        elif op == _SUBPATTERN:
            _gid, _add, _del, inner = av
            if not _subpattern_can_match_empty(inner):
                return False
        elif op == _BRANCH:
            _none, branches = av
            if all(not _subpattern_can_match_empty(b) for b in branches):
                return False
        else:
            return False
    return True


def _inspect_nodes(nodes: Any, *, inside_multi_repeat: bool) -> None:
    """Walk a parsed regex AST and raise ``UnsafeRegexError`` on ReDoS constructs."""
    for op, av in nodes:
        if op in _GROUPREF_OPS:
            raise UnsafeRegexError(
                "Backreferences in regex constraints are disallowed (exponential backtracking risk)."
            )
        if op in _REPEAT_OPS:
            min_rep, max_rep, body = av
            if min_rep > MAX_REGEX_REPEAT_BOUND or (
                max_rep != _MAXREPEAT and max_rep > MAX_REGEX_REPEAT_BOUND
            ):
                raise UnsafeRegexError(
                    f"Regex repetition bound {{{min_rep},{max_rep}}} exceeds safe maximum "
                    f"({MAX_REGEX_REPEAT_BOUND})."
                )
            is_multi = max_rep == _MAXREPEAT or max_rep > 1
            if inside_multi_repeat and is_multi:
                raise UnsafeRegexError(
                    "Nested quantifiers detected in regex pattern (catastrophic backtracking risk)."
                )
            if is_multi and _subpattern_can_match_empty(body):
                raise UnsafeRegexError(
                    "Quantifier wrapping an empty-matching subexpression detected (ReDoS risk)."
                )
            _inspect_nodes(body, inside_multi_repeat=inside_multi_repeat or is_multi)
            continue
        if op == _SUBPATTERN:
            _gid, _add, _del, inner = av
            _inspect_nodes(inner, inside_multi_repeat=inside_multi_repeat)
            continue
        if op == _BRANCH:
            _none, branches = av
            if (
                inside_multi_repeat
                and len(branches) > 1
                and not _branch_starts_disjoint_literals(branches)
            ):
                raise UnsafeRegexError(
                    "Quantified alternation without disjoint literal prefixes detected (ReDoS risk)."
                )
            for branch in branches:
                _inspect_nodes(branch, inside_multi_repeat=inside_multi_repeat)
            continue
        if op in {
            getattr(_re_parser, "ASSERT", None),
            getattr(_re_parser, "ASSERT_NOT", None),
        }:
            _direction, inner = av
            _inspect_nodes(inner, inside_multi_repeat=inside_multi_repeat)


@functools.lru_cache(maxsize=512)
def compile_safe_regex(pattern: str) -> re.Pattern[str]:
    """Validate a regex pattern against static ReDoS hazards and compile it."""
    if len(pattern) > MAX_REGEX_PATTERN_LENGTH:
        raise UnsafeRegexError(
            f"Regex pattern length {len(pattern)} exceeds maximum {MAX_REGEX_PATTERN_LENGTH}."
        )
    parsed = _re_parser.parse(pattern)
    _inspect_nodes(parsed, inside_multi_repeat=False)
    return re.compile(pattern)


def safe_fullmatch(pattern: str, value: str) -> bool:
    """Evaluate ``re.fullmatch`` after rejecting ReDoS patterns and oversized subjects."""
    if len(value) > MAX_REGEX_SUBJECT_LENGTH:
        raise UnsafeRegexError(
            f"Regex subject length {len(value)} exceeds maximum {MAX_REGEX_SUBJECT_LENGTH}."
        )
    compiled = compile_safe_regex(pattern)
    return compiled.fullmatch(value) is not None

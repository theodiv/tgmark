"""Formatted text split into messages that fit, with the edges trimmed."""

import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass, replace

from tgmark.fit.graphemes import boundaries
from tgmark.model.diagnostics import BLANK_TEXT, CLUSTER_TOO_LONG, TRUNCATED, Notice
from tgmark.model.formatted import FormattedText
from tgmark.model.server import BLANK, TRIMMED

# A run of the characters the server trims from the edges of a text.
_TRIMMED_RUN = re.compile(f"[{TRIMMED}]+")


def _char_class(chars: frozenset[str]) -> str:
    """Return a regular expression class that matches each of `chars`.

    Each run of consecutive code points becomes one range, since the engine checks each
    character above U+FFFF that a class lists one by one.
    """
    runs: list[list[int]] = []
    for code in sorted(map(ord, chars)):
        if runs and code == runs[-1][1] + 1:
            runs[-1][1] = code
        else:
            runs.append([code, code])
    ranges = (
        re.escape(chr(low)) + (f"-{re.escape(chr(high))}" if high > low else "")
        for low, high in runs
    )
    return f"[{''.join(ranges)}]"


# A character the server counts as blank but does not trim.
_UNTRIMMED_BLANK = re.compile(_char_class(BLANK.difference(TRIMMED)))

# The marks that end a sentence before a space, and the ideographic and fullwidth ones
# that end a sentence with no space after them.
_SENTENCE_ENDS = frozenset(
    ".!?"
    "\N{GREEK QUESTION MARK}\N{ARMENIAN FULL STOP}\N{ARABIC QUESTION MARK}"
    "\N{ARABIC FULL STOP}\N{DEVANAGARI DANDA}\N{DEVANAGARI DOUBLE DANDA}"
    "\N{MYANMAR SIGN SECTION}\N{ETHIOPIC FULL STOP}\N{HORIZONTAL ELLIPSIS}"
    "\N{DOUBLE EXCLAMATION MARK}\N{INTERROBANG}\N{DOUBLE QUESTION MARK}"
    "\N{QUESTION EXCLAMATION MARK}\N{EXCLAMATION QUESTION MARK}"
    "\N{IDEOGRAPHIC FULL STOP}\N{FULLWIDTH EXCLAMATION MARK}"
    "\N{FULLWIDTH FULL STOP}\N{FULLWIDTH QUESTION MARK}"
    "\N{HALFWIDTH IDEOGRAPHIC FULL STOP}"
)
_SPACELESS_END = re.compile(
    "[\N{IDEOGRAPHIC FULL STOP}\N{FULLWIDTH EXCLAMATION MARK}"
    "\N{FULLWIDTH QUESTION MARK}\N{HALFWIDTH IDEOGRAPHIC FULL STOP}]"
)

# The quotation marks that may close a sentence after its last mark, besides closing
# brackets and final quotation marks.
_QUOTES = frozenset("\"'")

# The kinds of places a cut may fall, in order of preference.
_PARAGRAPH, _LINE, _SENTENCE, _WORD = range(4)


@dataclass(frozen=True)
class _Cuts:
    """The places a cut may fall in a text, found once for all of its messages."""

    flags: bytes
    ends: tuple[tuple[int, ...], ...]
    starts: tuple[tuple[int, ...], ...]
    # The places of any kind whose cut splits only text too long for one message.
    free_ends: tuple[int, ...]
    free_starts: tuple[int, ...]


def fit_text(
    formatted: FormattedText, *, max_length: int, max_parts: int | None
) -> tuple[tuple[FormattedText, ...], tuple[Notice, ...]]:
    """Return the text of each message `formatted` makes, and the notices of changes.

    Each message's text holds at most `max_length` code points, never ends before its
    first character that is not blank, and ends at the best cut that fits. A cut drops
    the spaces and line feeds at it, which the server would trim from the edges of both
    messages anyway. A grapheme cluster longer than `max_length` is cut at the limit,
    with a notice at each such cut. Blank characters share a message with other text,
    which the server requires, so only a run of them longer than `max_length`, or one
    with no other text after it, is dropped. Text past `max_parts` messages is
    dropped too.

    Returns:
        The texts of the messages, and a notice for each cut inside a cluster and for
        each stretch of text dropped.
    """
    text = formatted.text
    cuts = (
        _find_cuts(text, max_length) if len(text.strip(TRIMMED)) > max_length else None
    )
    if cuts is not None and cuts.free_ends:
        # A cut at a free place can leave the next message too little room for a
        # grapheme cluster that the most preferred places keep whole, so text that a
        # split with free places cuts inside a cluster is split without them. The check
        # splits with no cap on the messages, so that a cap only ever shortens a split.
        parts, notices = _split(formatted, cuts, max_length=max_length, max_parts=None)
        if any(notice.condition is CLUSTER_TOO_LONG for notice in notices):
            cuts = replace(cuts, free_ends=(), free_starts=())
        elif max_parts is None:
            return parts, notices

    return _split(formatted, cuts, max_length=max_length, max_parts=max_parts)


def _split(
    formatted: FormattedText,
    cuts: _Cuts | None,
    *,
    max_length: int,
    max_parts: int | None,
) -> tuple[tuple[FormattedText, ...], tuple[Notice, ...]]:
    """Return the text of each message `formatted` makes at `cuts`, and the notices."""
    text = formatted.text
    end = len(text.rstrip(TRIMMED))
    start = len(text) - len(text.lstrip(TRIMMED))
    parts: list[FormattedText] = []
    notices: list[Notice] = []
    while start < end:
        if max_parts is not None and len(parts) == max_parts:
            notices.append(Notice(TRUNCATED, formatted.position(start)))
            break

        kept = _first_kept(text, start, end)
        if kept == end:
            notices.append(Notice(BLANK_TEXT, formatted.position(start)))
            break

        limit = start + max_length
        if cuts is None or end <= limit:
            parts.append(formatted.slice(start, end))
            break

        if kept >= limit:
            dropped = _blank_run_end(text, cuts, start, kept, max_length)
            notices.append(Notice(BLANK_TEXT, formatted.position(start)))
            if not cuts.flags[dropped]:
                notices.append(Notice(CLUSTER_TOO_LONG, formatted.position(dropped)))
            start = _skip_trimmed(text, dropped)
            continue

        part_end, next_start, inside = _cut(text, cuts, start, kept, limit)
        if inside:
            notices.append(Notice(CLUSTER_TOO_LONG, formatted.position(limit)))
        elif cuts.free_ends:
            # A moved cut can shift the messages after it and leave one too little room
            # for a cluster further on, so only a split with free places moves cuts:
            # `fit_text` falls back from it to the split without them wherever a cut
            # falls inside a cluster.
            moved = _cut_past_blanks(
                text, cuts.flags, end, limit, max_length, next_start
            )
            if moved is not None:
                part_end, next_start = moved
        parts.append(formatted.slice(start, part_end))
        start = _skip_trimmed(text, next_start)

    return tuple(parts), tuple(notices)


def _find_cuts(text: str, max_length: int) -> _Cuts:
    """Return every place a cut may fall in `text`.

    A run of spaces and line feeds is a place to cut only where the cluster rule allows
    a cut at both its ends, since the cut drops the run: a space that carries a mark
    stays with the text after it.
    """
    flags = boundaries(text)
    places: list[tuple[int, int, int]] = []
    for match in _TRIMMED_RUN.finditer(text):
        run_start, run_end = match.span()
        if run_start == 0 or run_end == len(text):
            continue
        if not (flags[run_start] and flags[run_end]):
            continue

        feeds = match.group().count("\n")
        if feeds >= 2:
            kind = _PARAGRAPH
        elif feeds == 1:
            kind = _LINE
        elif _ends_sentence(text, run_start):
            kind = _SENTENCE
        else:
            kind = _WORD
        places.append((run_start, run_end, kind))

    # A sentence end with no space after it makes a cut that drops nothing.
    places.extend(
        (offset, offset, _SENTENCE) for offset in _spaceless_ends(text) if flags[offset]
    )
    places.sort()

    ends: tuple[list[int], ...] = ([], [], [], [])
    starts: tuple[list[int], ...] = ([], [], [], [])
    for end, start, kind in places:
        ends[kind].append(end)
        starts[kind].append(start)

    free = _free_places(text, places, max_length)
    return _Cuts(
        flags,
        tuple(map(tuple, ends)),
        tuple(map(tuple, starts)),
        tuple(end for end, _, _ in free),
        tuple(start for _, start, _ in free),
    )


def _free_places(
    text: str, places: list[tuple[int, int, int]], max_length: int
) -> list[tuple[int, int, int]]:
    """Return the places whose cut splits only text too long for one message.

    A paragraph break splits no text, a line break splits its paragraph, a sentence end
    its line, and a run of spaces its sentence. Text holding a long or final run of
    blank characters has no such place. Whether such a run is dropped or sent depends on
    where the cut before it falls, so a cut past the most preferred break could make the
    text take one more message, losing the text past `max_parts`, or drop blank
    characters that the most preferred break sends.
    """
    if _holds_long_or_final_blank_run(text, max_length):
        return []

    first = len(text) - len(text.lstrip(TRIMMED))
    last = len(text.rstrip(TRIMMED))
    free = [kind == _PARAGRAPH for _, _, kind in places]
    for level in (_PARAGRAPH, _LINE, _SENTENCE):
        stretch_start = first
        inside: list[int] = []
        # A place of this kind added at the end closes the last stretch of the text.
        for index, (end, start, kind) in enumerate([*places, (last, last, level)]):
            if kind == level + 1:
                inside.append(index)
            elif kind <= level:
                if end - stretch_start > max_length:
                    for each in inside:
                        free[each] = True
                stretch_start, inside = start, []

    return [place for place, is_free in zip(places, free, strict=True) if is_free]


def _holds_long_or_final_blank_run(text: str, max_length: int) -> bool:
    """Return whether `text` holds a long or final run of blank characters.

    A run counts when it holds a blank character other than a space or a line feed and
    is at least `max_length` long or ends the text. The search starts from those
    characters, which ordinary text seldom holds, so it costs little where the runs of
    spaces are many.
    """
    run_end = 0
    for match in _UNTRIMMED_BLANK.finditer(text):
        if match.start() < run_end:
            continue

        run_start = match.start()
        while run_start > 0 and text[run_start - 1] in BLANK:
            run_start -= 1
        run_end = match.end()
        while run_end < len(text) and text[run_end] in BLANK:
            run_end += 1
        if run_end - run_start >= max_length or run_end == len(text):
            return True
    return False


def _ends_sentence(text: str, offset: int) -> bool:
    """Return whether a sentence ends just before `offset`.

    The last mark of a sentence may be followed by closing brackets and quotation
    marks, as in `(It works!)`.
    """
    index = offset - 1
    while index > 0 and _closes(text[index]):
        index -= 1
    return text[index] in _SENTENCE_ENDS


def _spaceless_ends(text: str) -> list[int]:
    """Return the offset past each ideographic or fullwidth sentence end.

    The offsets leave out a sentence end with a space or a line feed after it, which
    a run already marks, and one at the end of the text.
    """
    offsets = []
    for match in _SPACELESS_END.finditer(text):
        offset = match.end()
        while offset < len(text) and _closes(text[offset]):
            offset += 1
        if offset < len(text) and text[offset] not in TRIMMED:
            offsets.append(offset)
    return offsets


def _closes(char: str) -> bool:
    """Return whether `char` may close a sentence after its last mark."""
    return char in _QUOTES or unicodedata.category(char) in ("Pe", "Pf")


def _cut(
    text: str, cuts: _Cuts, start: int, kept: int, limit: int
) -> tuple[int, int, bool]:
    """Return where the message from `start` ends and where the text after it starts.

    The message takes the last place that ends past `kept` and at or before `limit`
    among those whose cut splits only text too long for one message, even past a break
    of a more preferred kind, since such a cut splits nothing a message could hold
    whole. Without one, it takes the last place of the most preferred kind in that span;
    without one of those, the last offset there where the cluster rule allows a cut that
    no space or line feed adjoins; and failing that, `limit`, inside a cluster.

    Returns:
        The end of the message, the start of the text after it, and whether the cut
        falls inside a cluster.
    """
    index = bisect_right(cuts.free_ends, limit) - 1
    if index >= 0 and cuts.free_ends[index] > kept:
        return cuts.free_ends[index], cuts.free_starts[index], False

    for ends, starts in zip(cuts.ends, cuts.starts, strict=True):
        index = bisect_right(ends, limit) - 1
        if index >= 0 and ends[index] > kept:
            return ends[index], starts[index], False

    for offset in range(limit, kept, -1):
        if (
            cuts.flags[offset]
            and text[offset - 1] not in TRIMMED
            and text[offset] not in TRIMMED
        ):
            return offset, offset, False

    end = limit
    while end > start and text[end - 1] in TRIMMED:
        end -= 1
    return end, limit, True


def _cut_past_blanks(
    text: str, flags: bytes, end: int, limit: int, max_length: int, next_start: int
) -> tuple[int, int] | None:
    """Return the cut moved past blank characters that would crowd out a cluster.

    The server keeps blank characters other than spaces and line feeds at the start of a
    message, where they can leave too little room for the grapheme cluster after them.
    The cut then moves past them, or past as many as the message before it has room for,
    if that leaves the next message room for the cluster.

    Returns:
        The end of the message and the start of the text after it, or `None` where the
        cut stays.
    """
    opening = _skip_trimmed(text, next_start)
    kept = _first_kept(text, opening, end)
    if kept in (opening, end):
        return None

    cluster = kept
    while not flags[cluster]:
        cluster -= 1

    # The spaces and line feeds that end the text are trimmed, even those a cluster
    # holds, so the room the cluster needs stops at `end`.
    cluster_end = kept + 1
    while cluster_end < end and not flags[cluster_end]:
        cluster_end += 1
    if cluster_end - opening <= max_length or cluster_end - cluster > max_length:
        return None

    for offset in range(cluster, cluster_end - max_length - 1, -1):
        # The server trims a space or line feed that opens a message.
        if not flags[offset] or text[offset] in TRIMMED:
            continue
        part_end = offset
        while text[part_end - 1] in TRIMMED:
            part_end -= 1
        if part_end <= limit and flags[part_end]:
            return part_end, offset
    return None


def _blank_run_end(
    text: str, cuts: _Cuts, start: int, kept: int, max_length: int
) -> int:
    """Return where to end a run of blank characters too long for one message.

    The run from `start` ends at the last offset up to `kept` where the cluster rule
    allows a cut both there and past the spaces and line feeds after it, so the blank
    characters that share a cluster with `kept` start the next message with it. When
    there is no such offset, or the next message could still not reach `kept`, the run
    ends at `kept`, inside its cluster.
    """
    next_start = kept
    for offset in range(kept, start, -1):
        if text[offset] not in TRIMMED:
            next_start = offset
        if kept - next_start >= max_length:
            break
        if cuts.flags[offset] and cuts.flags[next_start]:
            return offset
    return kept


def _first_kept(text: str, start: int, end: int) -> int:
    """Return the offset of the first character from `start` that is not blank.

    Returns:
        The offset, or `end` when every character before it is blank.
    """
    for offset in range(start, end):
        if text[offset] not in BLANK:
            return offset
    return end


def _skip_trimmed(text: str, offset: int) -> int:
    """Return the offset of the first character from `offset` the server keeps."""
    match = _TRIMMED_RUN.match(text, offset)
    return match.end() if match else offset

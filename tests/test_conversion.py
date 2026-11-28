import codecs
import re
from typing import Any, TypedDict

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.oracle.telegram import check_message
from tgmark import Conversion, ConversionError, Diagnostic, Message, convert
from tgmark.model.server import BLANK, MESSAGE_LENGTH, REMOVED, SPACED, TRIMMED


class _Limits(TypedDict, total=False):
    """The limits a test passes to `convert`, each left at its default when absent."""

    max_length: int
    max_parts: int


def _convert(
    text: str | bytes,
    *,
    max_length: int | None = None,
    max_parts: int | None = None,
    strict: bool = False,
) -> Conversion:
    """Convert plain `text`, passing each message through the checker."""
    conversion = convert(
        text,
        source="plain",
        target="entities",
        max_length=max_length,
        max_parts=max_parts,
        strict=strict,
    )
    for message in conversion.messages:
        check_message(message.params(), max_length=max_length)
    return conversion


def _sent(text: str) -> Conversion:
    """Return the conversion that sends `text` as one message and reports nothing."""
    return Conversion((Message(text),), ())


def _kept_chunks() -> list[object]:
    """Return each code point the rules leave alone, in chunks that fit a message."""
    changed = SPACED | REMOVED
    characters = [
        chr(code)
        for code in range(0x10000)
        if not 0xD800 <= code <= 0xDFFF and chr(code) not in changed
    ]
    # Every 997th astral code point, and the tag characters, which count as blank.
    characters += map(chr, range(0x10000, 0x110000, 997))
    characters += map(chr, range(0xE0000, 0xE0080))

    # A letter goes before and after each code point, so a chunk takes twice its length
    # and one more.
    size = MESSAGE_LENGTH // 2 - 1
    return [
        pytest.param(
            "".join(characters[i : i + size]), id=f"U+{ord(characters[i]):04X}"
        )
        for i in range(0, len(characters), size)
    ]


def test_converts_plain_text_into_one_message() -> None:
    text = "Build #42 passed\n\nAll 1,024 tests ran in 3.2 s."
    assert _convert(f"{text}\n") == _sent(text)


@pytest.mark.parametrize(
    ("mark", "encoding"),
    [
        pytest.param(b"", "utf-8", id="unmarked"),
        pytest.param(codecs.BOM_UTF8, "utf-8", id="utf-8"),
        pytest.param(codecs.BOM_UTF16_BE, "utf-16-be", id="utf-16-be"),
        pytest.param(codecs.BOM_UTF16_LE, "utf-16-le", id="utf-16-le"),
    ],
)
def test_converts_bytes_in_the_encoding_their_mark_names(
    mark: bytes, encoding: str
) -> None:
    text = "Build #42 passed \N{WHITE HEAVY CHECK MARK}\n\nAll 1,024 tests ran."
    assert _convert(mark + f"{text}\r\n".encode(encoding)) == _sent(text)


def test_replaces_each_byte_sequence_the_encoding_refuses() -> None:
    # Windows-1252 writes each accented letter as one byte, which UTF-8 refuses.
    diagnostics = tuple(
        Diagnostic(
            "undecodable-bytes", "undecodable bytes replaced with U+FFFD", 1, column
        )
        for column in (4, 8)
    )
    assert _convert("Café crème".encode("cp1252")) == Conversion(
        (Message("Caf\ufffd cr\ufffdme"),), diagnostics
    )


def test_params_returns_a_new_dict_on_each_call() -> None:
    message = _convert("Total: 42").messages[0]
    params = message.params()
    params["chat_id"] = 1
    assert message.params() == {"text": "Total: 42"}


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        pytest.param("a\r\nb\rc\nd", "a\nb\nc\nd", id="line-endings"),
        pytest.param("\n\n  a  b \n\n", "a  b", id="ends"),
    ],
)
def test_changes_only_line_endings_and_the_ends(text: str, kept: str) -> None:
    assert _convert(text) == _sent(kept)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("if a < b && c > d: print('&amp; <b>')", id="markup"),
        pytest.param(
            "e\u0301 \N{WOMAN}\u200d\N{PERSONAL COMPUTER} \U0001f1ec\U0001f1f7"
            " \N{THUMBS UP SIGN}\U0001f3fd",
            id="clusters",
        ),
        pytest.param("\u200e\u202fa\u200b\u00a0", id="blank-at-the-ends"),
    ],
)
def test_keeps_text_the_rules_leave_alone(text: str) -> None:
    assert _convert(text) == _sent(text)


@pytest.mark.parametrize("characters", _kept_chunks())
def test_keeps_every_code_point_the_rules_leave_alone(characters: str) -> None:
    # The letters keep two direction marks from meeting and a space or a line feed from
    # reaching an end.
    text = "a" + "a".join(characters) + "a"
    assert _convert(text) == _sent(text)


@pytest.mark.parametrize("character", sorted(SPACED))
def test_turns_each_control_character_into_a_space(character: str) -> None:
    diagnostic = Diagnostic(
        "control-character", "control character replaced with a space", 1, 2
    )
    assert _convert(f"a{character}b") == Conversion((Message("a b"),), (diagnostic,))


@pytest.mark.parametrize("character", sorted(REMOVED - {"\r"}))
def test_removes_each_unsupported_character(character: str) -> None:
    diagnostic = Diagnostic(
        "unsupported-character", "unsupported character removed", 1, 2
    )
    assert _convert(f"a{character}b") == Conversion((Message("ab"),), (diagnostic,))


@pytest.mark.parametrize("character", sorted(SPACED | (REMOVED - {"\r"})))
def test_reports_a_changed_character_at_either_end(character: str) -> None:
    conversion = _convert(f"{character}a{character}")
    assert conversion.messages == (Message("a"),)
    assert [(d.line, d.column) for d in conversion.diagnostics] == [(1, 1), (1, 3)]


def test_turns_a_direction_mark_before_another_into_zwnj() -> None:
    diagnostic = Diagnostic(
        "direction-mark", "direction mark before another replaced with U+200C", 1, 2
    )
    assert _convert("a\u200e\u200fb") == Conversion(
        (Message("a\u200c\u200fb"),), (diagnostic,)
    )


def test_replaces_a_lone_surrogate() -> None:
    diagnostic = Diagnostic(
        "lone-surrogate", "lone surrogate replaced with U+FFFD", 2, 1
    )
    assert _convert(f"a\n{chr(0xDC00)}b") == Conversion(
        (Message("a\n\ufffdb"),), (diagnostic,)
    )


@pytest.mark.parametrize("character", sorted(BLANK - set(TRIMMED)))
def test_sends_no_message_of_blank_text(character: str) -> None:
    diagnostic = Diagnostic("blank-text", "blank text not sent", 2, 2)
    assert _convert(f"\n {character} \n") == Conversion((), (diagnostic,))


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("", id="empty"),
        pytest.param(" ", id="space"),
        pytest.param("\r", id="carriage-return"),
        pytest.param("\n\r\n \n", id="line-endings"),
        pytest.param(b"", id="empty-bytes"),
        pytest.param(codecs.BOM_UTF8, id="mark"),
        pytest.param(
            codecs.BOM_UTF16_LE + " \r\n".encode("utf-16-le"), id="mark-and-blanks"
        ),
    ],
)
def test_sends_and_reports_nothing_of_spaces_and_line_endings(
    text: str | bytes,
) -> None:
    assert _convert(text) == Conversion((), ())


def test_sends_no_message_of_text_whose_characters_all_go() -> None:
    conversion = _convert("\u2028\t")
    assert conversion.messages == ()
    assert [diagnostic.code for diagnostic in conversion.diagnostics] == [
        "unsupported-character",
        "control-character",
    ]


@pytest.mark.parametrize(
    ("unit", "count"),
    [
        pytest.param("a", MESSAGE_LENGTH, id="ascii"),
        pytest.param("\N{GRINNING FACE}", MESSAGE_LENGTH, id="astral"),
        pytest.param("e\u0301", MESSAGE_LENGTH // 2, id="combining"),
    ],
)
def test_sends_text_at_the_limit_in_one_message(unit: str, count: int) -> None:
    text = unit * count
    assert _convert(f"\n {text} \n") == _sent(text)


def test_counts_the_length_after_removals() -> None:
    text = "a" * MESSAGE_LENGTH
    conversion = _convert(f"{text[:10]}\u2028{text[10:]}")
    assert conversion.messages == (Message(text),)


@pytest.mark.parametrize(
    "count",
    [
        pytest.param(MESSAGE_LENGTH + 1, id="one-past"),
        pytest.param(3 * MESSAGE_LENGTH + 1, id="far-past"),
    ],
)
def test_counts_the_length_of_bytes_in_code_points_of_their_text(count: int) -> None:
    # Each emoji takes four bytes of UTF-16, and one code point of the limit.
    text = "\N{GRINNING FACE}" * count
    conversion = _convert(codecs.BOM_UTF16_LE + text.encode("utf-16-le"))
    lengths = [MESSAGE_LENGTH] * (count // MESSAGE_LENGTH) + [1]
    assert [len(message.text) for message in conversion.messages] == lengths
    assert "".join(message.text for message in conversion.messages) == text
    assert conversion.diagnostics == ()


@pytest.mark.parametrize(
    ("length", "messages"),
    [
        # Lines of 99 letters: 40 of them and their line feeds take 4,000 code points.
        pytest.param(MESSAGE_LENGTH + 1, [40, 1], id="one-past"),
        pytest.param(25 * MESSAGE_LENGTH, [40] * 25 + [24], id="far-past"),
    ],
)
def test_splits_text_past_the_limit_at_line_breaks(
    length: int, messages: list[int]
) -> None:
    lines, rest = divmod(length, 100)
    text = ("a" * 99 + "\n") * lines + "a" * rest
    conversion = _convert(text)
    assert [message.text.count("\n") + 1 for message in conversion.messages] == messages
    assert "\n".join(message.text for message in conversion.messages) == text.rstrip()
    assert conversion.diagnostics == ()


@pytest.mark.parametrize(
    ("text", "max_length", "messages"),
    [
        pytest.param(
            "First line.\nSecond line.",
            12,
            ["First line.", "Second line."],
            id="line",
        ),
        pytest.param(
            "Build passed. All tests ran.",
            20,
            ["Build passed.", "All tests ran."],
            id="sentence",
        ),
        pytest.param(
            "\N{WOMAN}\u200d\N{PERSONAL COMPUTER}\N{WOMAN}\u200d\N{PERSONAL COMPUTER}",
            4,
            ["\N{WOMAN}\u200d\N{PERSONAL COMPUTER}"] * 2,
            id="zwj-sequences",
        ),
    ],
)
def test_holds_each_message_to_max_length(
    text: str, max_length: int, messages: list[str]
) -> None:
    sent = tuple(Message(message) for message in messages)
    assert _convert(text, max_length=max_length) == Conversion(sent, ())


@pytest.mark.parametrize(
    ("text", "max_length", "messages"),
    [
        pytest.param(
            "| one | two |\n| three | four |",
            11,
            ["| one | two", "|\n| three |", "four |"],
            id="table-rows",
        ),
        pytest.param(
            "Hi.\n\none two three four five",
            12,
            ["Hi.\n\none two", "three four", "five"],
            id="paragraph",
        ),
        pytest.param(
            "One. Two three four five six",
            10,
            ["One. Two", "three four", "five six"],
            id="sentence",
        ),
        # The run of blank characters, with its line feeds, holds one code point less
        # than a message.
        pytest.param(
            "| one | two |\n| three | four |\n" + "\u3000" * 8 + "\nx",
            11,
            ["| one | two", "|\n| three |", "four |", "\u3000" * 8 + "\nx"],
            id="blank-run-shorter-than-a-message",
        ),
    ],
)
def test_fills_a_message_past_a_break_before_text_too_long_for_one(
    text: str, max_length: int, messages: list[str]
) -> None:
    sent = tuple(Message(message) for message in messages)
    assert _convert(text, max_length=max_length) == Conversion(sent, ())


def test_keeps_a_line_that_fits_whole_after_the_end_of_a_longer_one() -> None:
    sent = (Message("one two"), Message("three"), Message("four five"))
    assert _convert("one two three\nfour five", max_length=10) == Conversion(sent, ())


@pytest.mark.parametrize(
    ("text", "messages"),
    [
        pytest.param(
            "| one | two |\n| three | four |\u00a0",
            ["| one | two", "|", "| three |", "four |\u00a0"],
            id="blank-run-at-the-end",
        ),
        # The run of blank characters, with its line feeds, holds as many code points as
        # a message.
        pytest.param(
            "| one | two |\n| three | four |\n" + "\u3000" * 9 + "\nx",
            ["| one | two", "|", "| three |", "four |", "\u3000" * 9 + "\nx"],
            id="blank-run-as-long-as-a-message",
        ),
    ],
)
def test_cuts_at_the_most_preferred_break_in_text_with_a_long_or_final_blank_run(
    text: str, messages: list[str]
) -> None:
    sent = tuple(Message(message) for message in messages)
    assert _convert(text, max_length=11) == Conversion(sent, ())


@pytest.mark.parametrize(
    ("max_parts", "messages", "diagnostics"),
    [
        pytest.param(None, ["a", "a   \u3000", "a" + "\u0301" * 4], (), id="uncapped"),
        # A cap that stops before the cluster only shortens the same split.
        pytest.param(
            1,
            ["a"],
            (Diagnostic("truncated", "text past the message cap not sent", 2, 1),),
            id="capped",
        ),
    ],
)
def test_keeps_a_cluster_whole_that_a_cut_past_a_break_would_split(
    max_parts: int | None, messages: list[str], diagnostics: tuple[Diagnostic, ...]
) -> None:
    # A cut at the spaces after the second letter would open the next message with the
    # ideographic space, leaving too little room for the letter and its four marks.
    text = "a\na   \u3000 a" + "\u0301" * 4
    sent = tuple(Message(message) for message in messages)
    conversion = _convert(text, max_length=6, max_parts=max_parts)
    assert conversion == Conversion(sent, diagnostics)


@pytest.mark.parametrize(
    ("text", "max_length", "messages"),
    [
        pytest.param(
            "aaaa \u3000b" + "\u0301" * 5,
            6,
            ["aaaa \u3000", "b" + "\u0301" * 5],
            id="combining-marks",
        ),
        # The message before has room for one of the ideographic spaces, which leaves
        # the next one room for the letter and its marks.
        pytest.param(
            "aaaa \u3000\u3000b" + "\u0301" * 4,
            6,
            ["aaaa \u3000", "\u3000b" + "\u0301" * 4],
            id="as-many-as-fit",
        ),
        # The marks attach to the second ideographic space, which starts their cluster.
        pytest.param(
            "aaaa \u3000\u3000" + "\u0301" * 5,
            6,
            ["aaaa \u3000", "\u3000" + "\u0301" * 5],
            id="marks-on-a-blank-character",
        ),
        pytest.param(
            "aaa\n\u3000b" + "\u0301" * 5,
            6,
            ["aaa\n\u3000", "b" + "\u0301" * 5],
            id="after-a-line-break",
        ),
        pytest.param(
            "a \u3000\N{WOMAN}\u200d\N{PERSONAL COMPUTER}",
            3,
            ["a \u3000", "\N{WOMAN}\u200d\N{PERSONAL COMPUTER}"],
            id="zwj-sequence",
        ),
        pytest.param(
            "\u3002\u3000\U0001f1ec\U0001f1f7",
            2,
            ["\u3002\u3000", "\U0001f1ec\U0001f1f7"],
            id="flag",
        ),
    ],
)
def test_ends_a_message_after_blank_characters_that_would_crowd_out_a_cluster(
    text: str, max_length: int, messages: list[str]
) -> None:
    sent = tuple(Message(message) for message in messages)
    assert _convert(text, max_length=max_length) == Conversion(sent, ())


@pytest.mark.parametrize(
    ("text", "messages", "column"),
    [
        # The letter and its six marks hold one code point more than a message.
        pytest.param(
            "aaaa \u3000b" + "\u0301" * 6,
            ["aaaa", "\u3000b" + "\u0301" * 4, "\u0301" * 2],
            12,
            id="cluster-over-the-limit",
        ),
        pytest.param(
            "aaaaa \u3000b" + "\u0301" * 5,
            ["aaaaa", "\u3000b" + "\u0301" * 4, "\u0301"],
            13,
            id="no-room-before",
        ),
    ],
)
def test_cuts_a_cluster_after_blank_characters_where_no_cut_leaves_it_room(
    text: str, messages: list[str], column: int
) -> None:
    diagnostic = Diagnostic(
        "cluster-too-long",
        "grapheme cluster over the length limit split between messages",
        1,
        column,
    )
    sent = tuple(Message(message) for message in messages)
    assert _convert(text, max_length=6) == Conversion(sent, (diagnostic,))


def test_keeps_the_cut_when_the_next_message_holds_the_rest_of_the_text() -> None:
    # The prepended characters join the final space, which is trimmed, so the message
    # after the cut holds the rest of the text at the limit.
    text = "aaaa \u3000" + "\u0600" * 5 + " "
    sent = (Message("aaaa"), Message("\u3000" + "\u0600" * 5))
    assert _convert(text, max_length=6) == Conversion(sent, ())


def test_splits_a_grapheme_cluster_longer_than_max_length() -> None:
    diagnostic = Diagnostic(
        "cluster-too-long",
        "grapheme cluster over the length limit split between messages",
        1,
        2,
    )
    assert _convert("\U0001f1ec\U0001f1f7", max_length=1) == Conversion(
        (Message("\U0001f1ec"), Message("\U0001f1f7")), (diagnostic,)
    )


def test_drops_the_text_past_max_parts() -> None:
    diagnostic = Diagnostic("truncated", "text past the message cap not sent", 3, 1)
    assert _convert("First\n\nSecond\n\nThird", max_length=6, max_parts=1) == (
        Conversion((Message("First"),), (diagnostic,))
    )


def test_sends_every_message_when_max_parts_leaves_room() -> None:
    assert _convert("First\n\nSecond", max_length=6, max_parts=2) == Conversion(
        (Message("First"), Message("Second")), ()
    )


def test_strict_mode_returns_the_conversion_when_nothing_changes() -> None:
    assert _convert("Total: 42\n", strict=True) == _sent("Total: 42")


def test_strict_mode_raises_for_the_earliest_condition() -> None:
    # Decoding finds the surrogate first, but the control character stands earlier in
    # the input.
    text = f"ab\tc\n{chr(0xD800)}"
    match = r"^control character at line 1, column 3$"
    with pytest.raises(ConversionError, match=match) as caught:
        _convert(text, strict=True)
    error = caught.value
    assert (error.code, error.line, error.column) == ("control-character", 1, 3)


def test_strict_mode_raises_for_undecodable_bytes() -> None:
    match = r"^undecodable bytes at line 2, column 4$"
    with pytest.raises(ConversionError, match=match) as caught:
        _convert(b"Total\nCaf\xe9", strict=True)
    assert caught.value.code == "undecodable-bytes"


@pytest.mark.parametrize(
    ("text", "options", "code", "message"),
    [
        pytest.param("\u3000", {}, "blank-text", "blank text", id="blank-text"),
        pytest.param(
            "First\n\nSecond",
            {"max_length": 6, "max_parts": 1},
            "truncated",
            "text past the message cap",
            id="truncated",
        ),
        pytest.param(
            "\U0001f1ec\U0001f1f7",
            {"max_length": 1},
            "cluster-too-long",
            "grapheme cluster over the length limit",
            id="cluster-too-long",
        ),
    ],
)
def test_strict_mode_raises_for_text_lenient_mode_drops_or_splits(
    text: str, options: _Limits, code: str, message: str
) -> None:
    with pytest.raises(ConversionError, match=rf"^{message} at line \d+, column \d+$"):
        convert(text, source="plain", target="entities", strict=True, **options)
    assert _convert(text, **options).diagnostics[0].code == code


@pytest.mark.parametrize(
    ("arguments", "error", "message"),
    [
        pytest.param(
            {"text": bytearray(b"a")},
            TypeError,
            "text must be str or bytes, not bytearray",
            id="text-type",
        ),
        pytest.param(
            {"source": None},
            TypeError,
            "source must be str, not NoneType",
            id="source-type",
        ),
        pytest.param(
            {"source": "html"}, ValueError, "source must be 'plain'", id="source-value"
        ),
        pytest.param(
            {"target": 1}, TypeError, "target must be str, not int", id="target-type"
        ),
        pytest.param(
            {"target": "html"},
            ValueError,
            "target must be 'entities'",
            id="target-value",
        ),
        pytest.param(
            {"strict": 1}, TypeError, "strict must be bool, not int", id="strict-type"
        ),
        pytest.param(
            {"max_length": "1"},
            TypeError,
            "max_length must be int or None, not str",
            id="max-length-type",
        ),
        pytest.param(
            {"max_length": True},
            TypeError,
            "max_length must be int or None, not bool",
            id="max-length-bool",
        ),
        pytest.param(
            {"max_length": 0},
            ValueError,
            "max_length must be from 1 to 4096",
            id="max-length-zero",
        ),
        pytest.param(
            {"max_length": MESSAGE_LENGTH + 1},
            ValueError,
            "max_length must be from 1 to 4096",
            id="max-length-past-the-limit",
        ),
        pytest.param(
            {"max_parts": 1.0},
            TypeError,
            "max_parts must be int or None, not float",
            id="max-parts-type",
        ),
        pytest.param(
            {"max_parts": 0},
            ValueError,
            "max_parts must be at least 1",
            id="max-parts-zero",
        ),
    ],
)
def test_refuses_an_argument_of_the_wrong_type_or_value(
    arguments: dict[str, object], error: type[Exception], message: str
) -> None:
    # Any lets the call pass each value the signature refuses.
    call: dict[str, Any] = {
        "text": "a",
        "source": "plain",
        "target": "entities",
        **arguments,
    }
    with pytest.raises(error, match=f"^{re.escape(message)}$"):
        convert(**call)


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({"max_length": 1, "max_parts": 1}, id="lowest"),
        pytest.param({"max_length": MESSAGE_LENGTH, "max_parts": 10**9}, id="highest"),
    ],
)
def test_accepts_max_length_and_max_parts_at_the_ends_of_their_ranges(
    options: _Limits,
) -> None:
    assert _convert("a", **options) == _sent("a")


# The pieces generated texts are made of: characters the server keeps, removes, or
# replaces, a lone surrogate, every kind of place to cut, and clusters of every kind.
_PIECES = (
    "Total 42",
    " ",
    "\n",
    "\r\n",
    "\n\n",
    "\t",
    "\x00",
    "\u2028",
    "\u030a",
    "\u200e\u200f",
    "\ud800",
    ". ",
    "\u3002",
    "e\u0301",
    "\N{WOMAN}\u200d\N{PERSONAL COMPUTER}",
    "\U0001f1ec\U0001f1f7",
    "\u0915\u094d\u0937",
    "\u3000",
    "\u200b",
)


@settings(max_examples=300, deadline=None, database=None)
@given(
    text=st.lists(st.sampled_from(_PIECES) | st.characters(), max_size=60).map("".join),
    max_length=st.none() | st.integers(1, 40),
    max_parts=st.none() | st.integers(1, 5),
)
def test_sends_only_messages_the_server_keeps_whatever_the_text(
    text: str, max_length: int | None, max_parts: int | None
) -> None:
    conversion = _convert(text, max_length=max_length, max_parts=max_parts)
    assert max_parts is None or len(conversion.messages) <= max_parts


# The pieces generated bytes are made of: the pieces of generated texts in each
# encoding, a lone surrogate among them, and sequences no encoding allows.
_BYTE_PIECES = (
    *(
        piece.encode(encoding, "surrogatepass")
        for piece in _PIECES
        for encoding in ("utf-8", "utf-16-be", "utf-16-le")
    ),
    b"\xff",
    b"\xf0\x9f\x98",
    b"\xc0\xaf",
)


@settings(max_examples=150, deadline=None, database=None)
@given(
    mark=st.sampled_from(
        [b"", codecs.BOM_UTF8, codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE]
    ),
    body=st.binary(max_size=60)
    | st.lists(st.sampled_from(_BYTE_PIECES), max_size=40).map(b"".join),
    max_length=st.none() | st.integers(1, 40),
    max_parts=st.none() | st.integers(1, 5),
)
def test_sends_only_messages_the_server_keeps_whatever_the_bytes(
    mark: bytes, body: bytes, max_length: int | None, max_parts: int | None
) -> None:
    conversion = _convert(mark + body, max_length=max_length, max_parts=max_parts)
    assert max_parts is None or len(conversion.messages) <= max_parts

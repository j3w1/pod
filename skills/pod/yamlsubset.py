"""The small part of YAML that Pod's two preference files use, read with the standard library.

A file is top-level `key: value` lines. A key with no value owns the lines that follow it,
which are either `name: value` pairs or `- value` items. Anything else under a key is kept as
raw lines and never interpreted, so a file can carry keys this version does not use. Reading
never rewrites, and `Block.start`/`Block.end` let an editor change one line and leave every
other byte alone.
"""

from dataclasses import dataclass, field
import re

_KEY = re.compile(r"""^(?P<key>"[^"]*"|'[^']*'|[^\s#:'"\-\[\]{},&*!|>%@`][^:#]*?)\s*:(?:\s+(?P<value>.*))?$""")
_PLAIN_UNSAFE_WORDS = frozenset({"", "null", "~", "Null", "NULL", "true", "True", "false", "False"})


@dataclass
class Block:
    key: str
    value: str | None          # text after the colon, comments removed; None when the key owns lines
    start: int                 # index of the key line
    end: int                   # index one past the block's last line
    lines: list[tuple[int, str]] = field(default_factory=list)  # (index, text) of owned lines


def strip_comment(text: str) -> str:
    """Return the line content before trailing whitespace or an unquoted comment."""
    quote = None
    for position, char in enumerate(text):
        if quote:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "#" and (position == 0 or text[position - 1] in " \t"):
            return text[:position].rstrip()
    return text.rstrip()


def _unquote(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return text


def format_scalar(value: str, *, always_quote: bool = False) -> str:
    """Serialize one string so `strip_comment` + `scalar` reads back the exact same `str`."""
    if "\n" in value or "\r" in value or not value.isprintable():
        raise ValueError("value must be single-line printable text")
    if "'" in value and '"' in value:
        raise ValueError("value cannot contain both single and double quotes")
    needs_quote = (
        always_quote
        or not value
        or value in _PLAIN_UNSAFE_WORDS
        or bool(re.fullmatch(r"-?\d+", value))
        or value != value.strip()
        or value[0] in "[{&*!|>%@`'\"-?"
        or any(c in value for c in "#'\"")
        or ": " in value
        or value.endswith(":")
    )
    if needs_quote:
        return f"'{value}'" if '"' in value else f'"{value}"'
    return value


def scalar(text: str | None):
    """One plain or quoted value. Structures written inline are refused, not guessed."""
    if text is None:
        return None
    text = text.strip()
    if text in ("", "null", "~", "Null", "NULL"):
        return None
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    if text[0] in "[{&*!|>%@`":
        raise ValueError(f"unsupported value {text!r}")
    if text in ("true", "True"):
        return True
    if text in ("false", "False"):
        return False
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return text


def parse(text: str) -> dict[str, Block]:
    """Top-level blocks by key. Raises ValueError naming the line for anything outside the subset."""
    blocks: dict[str, Block] = {}
    current: Block | None = None
    lines = text.split("\n")
    for index, raw in enumerate(lines):
        if "\t" in raw[:len(raw) - len(raw.lstrip())]:
            raise ValueError(f"line {index + 1}: tabs cannot indent")
        content = strip_comment(raw)
        if not content.strip():
            continue
        if index == 0 and content.strip() == "---":
            continue
        owned = raw[0] in " " or content.startswith("- ") or content == "-"
        if owned:
            if current is None or current.value is not None:
                raise ValueError(f"line {index + 1}: unexpected indented line")
            current.lines.append((index, content))
            current.end = index + 1
            continue
        match = _KEY.match(content)
        if not match:
            raise ValueError(f"line {index + 1}: expected `key: value`")
        key = _unquote(match["key"].strip())
        if key in blocks:
            raise ValueError(f"line {index + 1}: {key} appears twice")
        value = match["value"]
        current = Block(key, value if value not in (None, "") else None, index, index + 1)
        blocks[key] = current
    return blocks


def mapping(block: Block) -> dict:
    """The block's `name: value` pairs, one level deep."""
    if block.value is not None:
        if block.value.strip() in ("{}", "null", "~"):
            return {}
        raise ValueError(f"line {block.start + 1}: {block.key} must own indented `name: value` lines")
    result: dict = {}
    for index, content in block.lines:
        match = _KEY.match(content.strip())
        if not match or content.lstrip().startswith("- "):
            raise ValueError(f"line {index + 1}: expected `name: value` under {block.key}")
        name = _unquote(match["key"].strip())
        if name in result:
            raise ValueError(f"line {index + 1}: {name} appears twice")
        result[name] = scalar(match["value"])
    return result


def sequence(block: Block) -> list:
    """The block's `- value` items."""
    if block.value is not None:
        if block.value.strip() in ("[]", "null", "~"):
            return []
        raise ValueError(f"line {block.start + 1}: {block.key} must own `- value` lines")
    result = []
    for index, content in block.lines:
        item = content.strip()
        if not item.startswith("- "):
            raise ValueError(f"line {index + 1}: expected `- value` under {block.key}")
        result.append(scalar(item[2:]))
    return result


def _parse_nested(key: str, lines: list[tuple[int, str]]):
    """Parse one nested mapping or sequence under a record field."""
    if not lines:
        return None
    first = lines[0][1].lstrip(" ")
    base_indent = len(lines[0][1]) - len(first)
    if first.startswith("- "):
        items = []
        for index, content in lines:
            indent = len(content) - len(content.lstrip(" "))
            text = content[indent:]
            if indent != base_indent or not text.startswith("- "):
                raise ValueError(f"line {index + 1}: expected `- value` under {key}")
            items.append(scalar(text[2:]))
        return items
    mapping_out: dict = {}
    for index, content in lines:
        indent = len(content) - len(content.lstrip(" "))
        text = content[indent:]
        match = _KEY.match(text)
        if indent != base_indent or not match or text.startswith("- "):
            raise ValueError(f"line {index + 1}: expected `name: value` under {key}")
        name = _unquote(match["key"].strip())
        if name in mapping_out:
            raise ValueError(f"line {index + 1}: {name} appears twice under {key}")
        mapping_out[name] = scalar(match["value"])
    return mapping_out


def _parse_records_with_lines(block: Block) -> list[tuple[list[int], dict]]:
    """Parse `- key: value` mapping records together with the exact line indices owned by each record."""
    if block.value is not None:
        if block.value.strip() in ("[]", "null", "~"):
            return []
        raise ValueError(f"line {block.start + 1}: {block.key} must be a list of records")
    if not block.lines:
        return []
    first_index, first_content = block.lines[0]
    item_indent = len(first_content) - len(first_content.lstrip(" "))
    if not (first_content[item_indent:].startswith("- ") or first_content[item_indent:] == "-"):
        raise ValueError(f"line {first_index + 1}: expected `- ...` under {block.key}")

    result: list[tuple[list[int], dict]] = []
    current: dict | None = None
    current_lines: list[int] | None = None
    field_indent: int | None = None
    sub_key: str | None = None
    sub_lines: list[tuple[int, str]] = []

    def _close_sub() -> None:
        nonlocal sub_key, sub_lines
        if sub_key is not None and current is not None:
            current[sub_key] = _parse_nested(sub_key, sub_lines)
        sub_key = None
        sub_lines = []

    def _assign_field(index: int, text: str) -> None:
        nonlocal sub_key
        match = _KEY.match(text)
        if not match or text.startswith("- "):
            raise ValueError(f"line {index + 1}: expected `key: value` under {block.key}")
        name = _unquote(match["key"].strip())
        if name in current:
            raise ValueError(f"line {index + 1}: {name} appears twice in {block.key} entry")
        raw_val = match["value"]
        if raw_val in (None, ""):
            sub_key = name
            return
        stripped_val = raw_val.strip()
        if stripped_val == "{}":
            current[name] = {}
        elif stripped_val == "[]":
            current[name] = []
        else:
            current[name] = scalar(raw_val)

    for index, content in block.lines:
        indent = len(content) - len(content.lstrip(" "))
        stripped = content[indent:]
        if indent == item_indent and (stripped.startswith("- ") or stripped == "-"):
            _close_sub()
            current = {}
            current_lines = [index]
            result.append((current_lines, current))
            if stripped == "-":
                field_indent = None
            else:
                after_dash = stripped[2:]
                lead = len(after_dash) - len(after_dash.lstrip(" "))
                field_indent = item_indent + 2 + lead
                _assign_field(index, after_dash[lead:])
            continue
        if current is None or current_lines is None or indent <= item_indent:
            raise ValueError(f"line {index + 1}: unexpected indentation under {block.key}")
        current_lines.append(index)
        if field_indent is None:
            field_indent = indent
        if indent == field_indent:
            _close_sub()
            _assign_field(index, stripped)
        elif indent > field_indent:
            if sub_key is None:
                raise ValueError(f"line {index + 1}: unexpected nested line under {block.key}")
            sub_lines.append((index, content))
        else:
            raise ValueError(f"line {index + 1}: unexpected indentation under {block.key}")
    _close_sub()
    return result


def records(block: Block) -> list[dict]:
    """The block's `- key: value` mapping records, each allowing one nested mapping or sequence field."""
    return [record for _indices, record in _parse_records_with_lines(block)]


def record_line_indices(block: Block) -> list[list[int]]:
    """Return the exact `block.lines` line indices belonging to each record in `block`."""
    return [indices for indices, _record in _parse_records_with_lines(block)]

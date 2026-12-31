"""Reads the safe part of YAML that a configuration needs, with the standard library only.

It knows block and flow collections, quoted and plain text, numbers, true, false, null and
comments. It refuses tags, anchors, merge keys, block text, several documents and repeated keys.
It also refuses plain words that YAML versions read differently, such as yes, 010 or 1:30.
Everything it accepts means the same to a full YAML 1.2 reader. Errors name a line, never a value.
"""

import json
import math
import re

MAX_BYTES = 65536
MAX_DEPTH = 16

_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(\.[0-9]+)?([eE][-+]?[0-9]+)?")
_UNCLEAR = re.compile(
    r"(?i:y|n|yes|no|on|off|true|false|null|[-+]?\.inf|\.nan)|<<|=|[-+]?0[xXbBoO][0-9A-Fa-f_]+"
    r"|[-+]?(?=[0-9._]*[0-9])[0-9_]*\.?[0-9_]*(?:[eE][-+]?[0-9]+)?"
    r"|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?|[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}.*")
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"|' r"'(?:[^']|'')*'")
_WORDS = {"": None, "~": None, "null": None, "true": True, "false": False}
_PLAIN_KEY = re.compile(r"([^\s'\"\[\]{},#&*!|>%@`?:-](?:[^:#]|:(?! |$)|(?<! )#)*?) *:(?: +|$)")
_FLOW = re.compile(r"(?:[^,\[\]{}:]|:(?![ ,\[\]{}]|$))*")


class Unreadable(ValueError):
    """The file is not in the safe part of YAML."""


def read(raw):
    """Return the one mapping that the text holds."""
    if type(raw) not in (bytes, str) or len(raw) > MAX_BYTES:
        raise Unreadable("oversized file")
    try:
        text = raw.decode() if type(raw) is bytes else raw
    except UnicodeDecodeError:
        raise Unreadable("the file is not UTF-8 text") from None
    return _Reader(text.replace("\r\n", "\n").split("\n")).document()


class _Reader:
    def __init__(self, lines):
        self._lines, self._at = [], 0    # (indentation, content, line number)
        for number, line in enumerate(lines, 1):
            if any(not char.isprintable() for char in line):
                raise Unreadable(f"line {number}: tab or control character")
            content = _uncommented(line).rstrip(" ")
            if content.startswith(("---", "...")) and not (content == "---" and not self._lines):
                raise Unreadable(f"line {number}: only one document is allowed")
            if content.strip(" ") and content != "---":
                body = content.lstrip(" ")
                self._lines.append((len(content) - len(body), body, number))

    def document(self):
        if not self._lines:
            raise Unreadable("the file is empty")
        found = self._block(self._lines[0][0], 1)
        if self._at < len(self._lines):
            self._fail("unexpected indentation")
        if type(found) is not dict:
            raise Unreadable("line 1: expected names with values")
        return found

    def _fail(self, message):
        number = self._lines[min(self._at, len(self._lines) - 1)][2]
        raise Unreadable(f"line {number}: {message}")

    def _here(self, indent):
        """Whether the next line belongs to the collection with this indentation."""
        if self._at == len(self._lines) or self._lines[self._at][0] < indent:
            return False
        if self._lines[self._at][0] > indent:
            self._fail("unexpected indentation")
        return True

    def _block(self, indent, depth):
        if depth > MAX_DEPTH:
            self._fail("too many levels")
        return (self._list if _is_item(self._lines[self._at][1]) else self._map)(indent, depth)

    def _nested(self, indent, depth):
        """Return the value on the lines below, or None if there is none."""
        if self._at < len(self._lines) and self._lines[self._at][0] > indent:
            return self._block(self._lines[self._at][0], depth + 1)
        return None

    def _list(self, indent, depth):
        found = []
        while self._here(indent) and _is_item(self._lines[self._at][1]):
            _, body, number = self._lines[self._at]
            rest = body[1:].lstrip(" ")
            if not rest:
                self._at += 1
                found.append(self._nested(indent, depth))
            elif _is_item(rest) or self._key(rest):
                # The rest of the line starts a collection of its own.
                inner = indent + len(body) - len(rest)
                self._lines[self._at] = inner, rest, number
                found.append(self._block(inner, depth + 1))
            else:
                found.append(self._value(rest, indent, depth))
        return found

    def _map(self, indent, depth):
        found = {}
        while self._here(indent):
            body = self._lines[self._at][1]
            split = None if _is_item(body) else self._key(body)
            if split is None:
                self._fail("expected a name with a colon and a space")
            key, rest = split
            if key in found:
                self._fail("repeated name")
            if rest:
                found[key] = self._value(rest, indent, depth)
                continue
            self._at += 1
            follows = self._at < len(self._lines) and self._lines[self._at]
            if follows and follows[0] == indent and _is_item(follows[1]):
                found[key] = self._block(indent, depth + 1)
            else:
                found[key] = self._nested(indent, depth)
        return found

    def _key(self, body):
        """Split 'name: rest'. Return None if the text does not start with a name."""
        quoted = _QUOTED.match(body)
        if quoted:
            rest = re.fullmatch(r" *:(?: +(.*))?", body[quoted.end():])
            return rest and (self._unquote(quoted[0]), rest[1] or "")
        plain = _PLAIN_KEY.match(body)
        return plain and (self._name(plain[1]), body[plain.end():])

    def _name(self, text):
        key = self._plain(text)
        if type(key) is not str:
            self._fail("a name that is not text needs quotes")
        return key

    def _value(self, text, indent, depth):
        """Read a value that starts on the current line, and move behind it."""
        if text[0] in "[{":
            found, end = self._flow(text, 0, indent, depth + 1)
            while type(end) is str:    # the collection continues on the next line
                if self._at + 1 == len(self._lines) or self._lines[self._at + 1][0] <= indent:
                    self._fail("a bracket is not closed")
                self._at += 1
                text = f"{text} {self._lines[self._at][1]}"
                found, end = self._flow(text, 0, indent, depth + 1)
            if text[end:].strip(" "):
                self._fail("unexpected text after a bracket")
        elif text[0] in "'\"":
            quoted = _QUOTED.fullmatch(text)
            if not quoted:
                self._fail("unexpected text after or missing quote")
            found = self._unquote(text)
        else:
            found = self._plain(text)
        self._at += 1
        return found

    def _flow(self, text, at, indent, depth):
        """Read [..] or {..} at this position. The end is "more" if the text is too short."""
        if depth > MAX_DEPTH:
            self._fail("too many levels")
        named, close = text[at] == "{", "]}"[text[at] == "{"]
        found, at = ({} if named else []), _skip(text, at + 1)
        while at < len(text) and text[at] != close:
            key = None
            if named:
                key, at = self._scalar(text, at)
                if type(key) is not str:
                    self._fail("a name that is not text needs quotes")
                if key in found:
                    self._fail("repeated name")
                at = _skip(text, at)
                if at == len(text):
                    break
                if text[at] != ":" or text[at + 1:at + 2] not in ("", " "):
                    self._fail("expected a name with a colon and a space")
                at = _skip(text, at + 1)
                if at == len(text):
                    break
            if text[at] in "[{":
                value, at = self._flow(text, at, indent, depth + 1)
                if type(at) is str:
                    return None, at
            else:
                value, at = self._scalar(text, at, empty=named)
            if named:
                found[key] = value
            else:
                found.append(value)
            at = _skip(text, at)
            if at < len(text) and text[at] == ",":
                at = _skip(text, at + 1)
            elif at < len(text) and text[at] != close:
                self._fail("expected a comma or a closing bracket")
        return (found, at + 1) if at < len(text) else (None, "more")

    def _scalar(self, text, at, empty=False):
        quoted = _QUOTED.match(text, at)
        if quoted:
            return self._unquote(quoted[0]), quoted.end()
        plain = _FLOW.match(text, at)
        if not plain[0] and not empty:
            self._fail("a value is missing")
        return self._plain(plain[0].rstrip(" ")), plain.end()

    def _unquote(self, text):
        if text[0] == "'":
            return text[1:-1].replace("''", "'")
        try:
            found = json.loads(text)
            found.encode()
        except ValueError:
            self._fail("unknown escape in quotes")
        return found

    def _plain(self, text):
        if text in _WORDS:
            return _WORDS[text]
        number = _NUMBER.fullmatch(text)
        if number and len(text) <= 32:
            found = float(text) if number[1] or number[2] else int(text)
            if math.isfinite(found):
                return found
        if _UNCLEAR.fullmatch(text):
            self._fail("this word needs quotes")
        if (text[0] in "&*!|>%@`'\"#?,[]{}:" or text[0] == "-" and text[1:2] in ("", " ")
                or ": " in text or " #" in text or text[-1] == ":"):
            self._fail("this kind of value is not supported, or the text needs quotes")
        return text


def _is_item(body):
    return body == "-" or body.startswith("- ")


def _skip(text, at):
    while at < len(text) and text[at] == " ":
        at += 1
    return at


def _uncommented(line):
    """Remove a comment. A quote counts only where a value can start."""
    at, before = 0, ""
    while at < len(line):
        if line[at] == "#" and line[at - 1:at] in ("", " "):
            return line[:at]
        quoted = _QUOTED.match(line, at) if before in ("", ":", ",", "[", "{", "-") else None
        if quoted:
            at, before = quoted.end(), "'"
            continue
        if line[at] != " ":
            before = line[at]
        at += 1
    return line

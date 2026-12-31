"""Recursive-descent parser for MQL DATA_TEST REMP queries."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Literal

from .ast import (
    Alt,
    AttrRef,
    BinOp,
    BoolLit,
    Cmp,
    EdgeAtom,
    Endpoint,
    Expr,
    FloatLit,
    IntLit,
    Inverse,
    LogicOp,
    NodeAtom,
    ParamRef,
    Pattern,
    RegAssign,
    RegRef,
    RempQuery,
    Repeat,
    ReturnItem,
    Seq,
    StrLit,
    UnaryOp,
)


class RempParseError(ValueError):
    """Raised when an MQL REMP query or expression cannot be parsed."""


# ---------------------------------------------------------------------------
# Formula Lexer & Parser (inside `{ ... }`)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Tok:
    kind: str
    value: str
    pos: int


_FORMULA_TOKEN_SPEC = re.compile(
    r"""
    (?P<WS>\s+)
  | (?P<OP>==|!=|<=|>=)
  | (?P<REG>\?\?[A-Za-z_][A-Za-z0-9_]*)
  | (?P<PARAM>\?[A-Za-z_][A-Za-z0-9_]*)
  | (?P<STR>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')
  | (?P<NUM>(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?|\d+[eE][+-]?\d+|\d+)
  | (?P<IDENT>[A-Za-z_][A-Za-z0-9_-]*)
  | (?P<SYM>[()=<>+\-*/%,])
    """,
    re.VERBOSE,
)

_KEYWORDS = {"and", "or", "not", "true", "false", "in"}


def _tokenize_formula(text: str) -> list[_Tok]:
    tokens: list[_Tok] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _FORMULA_TOKEN_SPEC.match(text, pos)
        if not m:
            raise RempParseError(f"Unexpected character in formula at {pos}: {text[pos:pos + 20]!r}")
        kind = m.lastgroup
        val = m.group()
        if kind != "WS":
            assert kind is not None
            if kind == "IDENT" and val.lower() in _KEYWORDS:
                tokens.append(_Tok(val.lower().upper(), val.lower(), pos))
            else:
                tokens.append(_Tok(kind, val, pos))
        pos = m.end()
    tokens.append(_Tok("EOF", "", n))
    return tokens


class _FormulaParser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.tokens = _tokenize_formula(text)
        self.pos = 0

    def peek(self, offset: int = 0) -> _Tok:
        idx = self.pos + offset
        if idx >= len(self.tokens):
            return self.tokens[-1]
        return self.tokens[idx]

    def advance(self) -> _Tok:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def expect(self, kind: str, value: str | None = None) -> _Tok:
        tok = self.peek()
        if tok.kind != kind or (value is not None and tok.value != value):
            raise RempParseError(
                f"Expected {kind}{f'({value!r})' if value else ''} at pos {tok.pos}, "
                f"got {tok.kind}({tok.value!r}) in formula {self.text!r}"
            )
        return self.advance()

    def parse_formula(self) -> tuple[tuple[RegAssign, ...], Expr]:
        if self.peek().kind == "EOF":
            return (), BoolLit(True)

        updates: list[RegAssign] = []
        # Check for leading register assignment list: `??r = expr (, ??r2 = expr2)* [in guard]`
        if self.peek().kind == "REG" and self.peek(1).kind == "SYM" and self.peek(1).value == "=":
            while True:
                reg_tok = self.expect("REG")
                self.expect("SYM", "=")
                rhs = self.parse_add()
                updates.append(RegAssign(reg=reg_tok.value[2:], expr=rhs))
                if self.peek().kind == "SYM" and self.peek().value == ",":
                    self.advance()
                    continue
                break
            if self.peek().kind == "EOF":
                return tuple(updates), BoolLit(True)
            if self.peek().kind == "IN":
                self.advance()
            else:
                raise RempParseError(
                    f"Expected 'in' or end-of-formula after register assignments at pos {self.peek().pos} "
                    f"in {self.text!r}"
                )

        guard = self.parse_or()
        if self.peek().kind != "EOF":
            tok = self.peek()
            raise RempParseError(
                f"Unexpected trailing token {tok.kind}({tok.value!r}) at pos {tok.pos} in formula {self.text!r}"
            )
        return tuple(updates), guard

    def parse_expr(self) -> Expr:
        if self.peek().kind == "EOF":
            raise RempParseError("Empty expression in WHERE clause")
        expr = self.parse_or()
        if self.peek().kind != "EOF":
            tok = self.peek()
            raise RempParseError(
                f"Unexpected trailing token {tok.kind}({tok.value!r}) at pos {tok.pos} in WHERE expression {self.text!r}"
            )
        return expr

    def parse_or(self) -> Expr:
        items = [self.parse_and()]
        while self.peek().kind == "OR":
            self.advance()
            items.append(self.parse_and())
        return items[0] if len(items) == 1 else LogicOp("or", tuple(items))

    def parse_and(self) -> Expr:
        items = [self.parse_not()]
        while self.peek().kind == "AND":
            self.advance()
            items.append(self.parse_not())
        return items[0] if len(items) == 1 else LogicOp("and", tuple(items))

    def parse_not(self) -> Expr:
        if self.peek().kind == "NOT":
            self.advance()
            return UnaryOp("not", self.parse_not())
        return self.parse_cmp()

    def parse_cmp(self) -> Expr:
        left = self.parse_add()
        tok = self.peek()
        if (tok.kind == "OP" and tok.value in ("==", "!=", "<=", ">=")) or (
            tok.kind == "SYM" and tok.value in ("<", ">")
        ):
            op = self.advance().value
            right = self.parse_add()
            return Cmp(op, left, right)  # type: ignore[arg-type]
        return left

    def parse_add(self) -> Expr:
        node = self.parse_mul()
        while self.peek().kind == "SYM" and self.peek().value in ("+", "-"):
            op = self.advance().value
            right = self.parse_mul()
            node = BinOp(op, node, right)  # type: ignore[arg-type]
        return node

    def parse_mul(self) -> Expr:
        node = self.parse_unary()
        while self.peek().kind == "SYM" and self.peek().value in ("*", "/", "%"):
            op = self.advance().value
            right = self.parse_unary()
            node = BinOp(op, node, right)  # type: ignore[arg-type]
        return node

    def parse_unary(self) -> Expr:
        if self.peek().kind == "SYM" and self.peek().value in ("+", "-"):
            op = self.advance().value
            operand = self.parse_unary()
            if op == "-" and isinstance(operand, IntLit):
                return IntLit(-operand.value)
            if op == "-" and isinstance(operand, FloatLit):
                lexeme = operand.lexeme
                if lexeme is not None:
                    lexeme = lexeme[1:] if lexeme.startswith("-") else "-" + lexeme
                return FloatLit(-operand.value, lexeme)
            return UnaryOp(op, operand)  # type: ignore[arg-type]
        return self.parse_primary()

    def parse_primary(self) -> Expr:
        tok = self.peek()
        if tok.kind == "TRUE":
            self.advance()
            return BoolLit(True)
        if tok.kind == "FALSE":
            self.advance()
            return BoolLit(False)
        if tok.kind == "NUM":
            self.advance()
            if any(c in tok.value for c in ".eE"):
                return FloatLit(float(tok.value), tok.value)
            return IntLit(int(tok.value))
        if tok.kind == "STR":
            self.advance()
            q = tok.value[0]
            inner = tok.value[1:-1].replace(f"\\{q}", q).replace("\\\\", "\\")
            return StrLit(inner)
        if tok.kind == "REG":
            self.advance()
            return RegRef(tok.value[2:])
        if tok.kind == "PARAM":
            self.advance()
            return ParamRef(tok.value[1:])
        if tok.kind == "IDENT":
            self.advance()
            return AttrRef(tok.value)
        if tok.kind == "SYM" and tok.value == "(":
            self.advance()
            inner = self.parse_or()
            self.expect("SYM", ")")
            return inner
        raise RempParseError(
            f"Unexpected token {tok.kind}({tok.value!r}) at pos {tok.pos} in formula {self.text!r}"
        )


def parse_formula(text: str) -> tuple[tuple[RegAssign, ...], Expr]:
    """Parse the inside of `{ ... }` into `(updates, guard)`."""
    return _FormulaParser(text.strip()).parse_formula()


# ---------------------------------------------------------------------------
# Pattern Recursive-Descent Parser
# ---------------------------------------------------------------------------

class _PatternParser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.n = len(text)
        self._next_slot_id = 1

    def _alloc_slot(self) -> int:
        sid = self._next_slot_id
        self._next_slot_id += 1
        return sid

    def _skip_ws(self) -> None:
        while self.pos < self.n and self.text[self.pos].isspace():
            self.pos += 1

    def _peek_char(self) -> str:
        self._skip_ws()
        return self.text[self.pos] if self.pos < self.n else ""

    def parse(self) -> Pattern:
        pat = self.parse_alt()
        self._skip_ws()
        if self.pos != self.n:
            raise RempParseError(
                f"Unexpected trailing pattern text at pos {self.pos}: {self.text[self.pos:]!r}"
            )
        return pat

    def parse_alt(self) -> Pattern:
        branches = [self.parse_seq()]
        while self._peek_char() == "|":
            self.pos += 1
            branches.append(self.parse_seq())
        return branches[0] if len(branches) == 1 else Alt(tuple(branches))

    def parse_seq(self) -> Pattern:
        items = [self.parse_factor()]
        while self._peek_char() == "/":
            self.pos += 1
            items.append(self.parse_factor())
        return items[0] if len(items) == 1 else Seq(tuple(items))

    def parse_factor(self) -> Pattern:
        self._skip_ws()
        inverted = False
        while self._peek_char() == "^":
            self.pos += 1
            inverted = not inverted
        atom = self.parse_primary(inverted=inverted)
        return self.parse_suffix(atom)

    def parse_primary(self, *, inverted: bool) -> Pattern:
        self._skip_ws()
        if self.pos >= self.n:
            raise RempParseError(f"Unexpected end of pattern in {self.text!r}")
        ch = self.text[self.pos]

        # Bare edge label `:friend` without parens/braces
        if ch == ":":
            self.pos += 1
            label = self._read_ident()
            return EdgeAtom(label=label, guard=BoolLit(True), updates=(), inverse=inverted, slot_id=self._alloc_slot())

        if ch != "(":
            raise RempParseError(f"Expected '(' or ':' at pos {self.pos} in pattern {self.text!r}")

        # Look ahead inside `(` to distinguish `( [':'] ident '{' ... '}' )` vs parenthesized sub-pattern
        if self._looks_like_smt_atom(self.pos):
            self.pos += 1  # consume '('
            self._skip_ws()
            inner_inv = False
            if self.pos < self.n and self.text[self.pos] == "^":
                self.pos += 1
                inner_inv = True
                self._skip_ws()
            is_edge = False
            if self.pos < self.n and self.text[self.pos] == ":":
                is_edge = True
                self.pos += 1
            label = self._read_ident()
            self._skip_ws()
            if self.pos >= self.n or self.text[self.pos] != "{":
                raise RempParseError(f"Expected '{{' after atom label {label!r} at pos {self.pos}")
            formula_text = self._read_braced()
            self._skip_ws()
            if self.pos >= self.n or self.text[self.pos] != ")":
                raise RempParseError(f"Expected ')' after atom formula at pos {self.pos}")
            self.pos += 1
            updates, guard = parse_formula(formula_text)
            total_inv = inverted ^ inner_inv
            sid = self._alloc_slot()
            if is_edge:
                return EdgeAtom(label=label, guard=guard, updates=updates, inverse=total_inv, slot_id=sid)
            return NodeAtom(label=label, guard=guard, updates=updates, slot_id=sid, inverse=total_inv)

        # Parenthesized pattern group
        self.pos += 1  # consume '('
        inner = self.parse_alt()
        self._skip_ws()
        if self.pos >= self.n or self.text[self.pos] != ")":
            raise RempParseError(f"Unclosed '(' at pos {self.pos} in pattern {self.text!r}")
        self.pos += 1
        if inverted:
            return Inverse(inner)
        return inner

    def _looks_like_smt_atom(self, open_paren_pos: int) -> bool:
        i = open_paren_pos + 1
        while i < self.n and self.text[i].isspace():
            i += 1
        if i < self.n and self.text[i] == "^":
            i += 1
            while i < self.n and self.text[i].isspace():
                i += 1
        if i < self.n and self.text[i] == ":":
            i += 1
        m = re.match(r"[A-Za-z_][A-Za-z0-9_-]*", self.text[i:])
        if not m:
            return False
        i += m.end()
        while i < self.n and self.text[i].isspace():
            i += 1
        return i < self.n and self.text[i] == "{"

    def _read_ident(self) -> str:
        self._skip_ws()
        m = re.match(r"[A-Za-z_][A-Za-z0-9_-]*", self.text[self.pos:])
        if not m:
            raise RempParseError(f"Expected identifier at pos {self.pos} in {self.text!r}")
        self.pos += m.end()
        return m.group(0)

    def _read_braced(self) -> str:
        assert self.text[self.pos] == "{"
        start = self.pos + 1
        self.pos += 1
        depth = 1
        quote: str | None = None
        while self.pos < self.n:
            c = self.text[self.pos]
            if quote is not None:
                if c == "\\" and self.pos + 1 < self.n:
                    self.pos += 2
                    continue
                if c == quote:
                    quote = None
            elif c in ("'", '"'):
                quote = c
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    body = self.text[start:self.pos]
                    self.pos += 1
                    return body
            self.pos += 1
        raise RempParseError(f"Unclosed '{{' in pattern {self.text!r}")

    def parse_suffix(self, body: Pattern) -> Pattern:
        while True:
            ch = self._peek_char()
            if ch == "+":
                self.pos += 1
                body = Repeat(body, 1, None)
            elif ch == "*":
                self.pos += 1
                body = Repeat(body, 0, None)
            elif ch == "?":
                self.pos += 1
                body = Repeat(body, 0, 1)
            elif ch == "{":
                self.pos += 1
                self._skip_ws()
                m = re.match(r"(\d+)\s*(?:,\s*(\d*))?\s*\}", self.text[self.pos:])
                if not m:
                    raise RempParseError(f"Malformed repetition quantifier at pos {self.pos}")
                min_reps = int(m.group(1))
                if m.group(2) is None:
                    # Check whether there was a comma or exact `{k}`
                    if "," in m.group(0):
                        max_reps = None
                    else:
                        max_reps = min_reps
                elif m.group(2) == "":
                    max_reps = None
                else:
                    max_reps = int(m.group(2))
                self.pos += m.end()
                body = Repeat(body, min_reps, max_reps)
            else:
                break
        return body


def parse_pattern(text: str) -> Pattern:
    """Parse a REMP regular path pattern string into a typed `Pattern` AST."""
    return _PatternParser(text.strip()).parse()


# ---------------------------------------------------------------------------
# Full Query Parser (`MATCH ... =[DATA_TEST ...]=> ... RETURN ... [LIMIT ...]`)
# ---------------------------------------------------------------------------

def _strip_comments(source: str) -> str:
    """Strip `//` line comments outside string literals."""
    out_lines: list[str] = []
    for line in source.splitlines():
        quote: str | None = None
        i = 0
        cut = len(line)
        while i < len(line):
            c = line[i]
            if quote is not None:
                if c == "\\" and i + 1 < len(line):
                    i += 2
                    continue
                if c == quote:
                    quote = None
            elif c in ("'", '"'):
                quote = c
            elif c == "/" and i + 1 < len(line) and line[i + 1] == "/":
                cut = i
                break
            i += 1
        out_lines.append(line[:cut])
    return "\n".join(out_lines)


def _find_matching_bracket(text: str, open_pos: int) -> int:
    assert text[open_pos] == "["
    depth = 0
    quote: str | None = None
    i = open_pos
    while i < len(text):
        c = text[i]
        if quote is not None:
            if c == "\\" and i + 1 < len(text):
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in ("'", '"'):
            quote = c
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise RempParseError("Unclosed '[' in DATA_TEST path clause")


def _parse_endpoint(raw: str) -> Endpoint:
    s = raw.strip()
    if not s:
        raise RempParseError("Empty endpoint in MATCH clause")
    if s.startswith("?"):
        name = s[1:].strip()
        if not name or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise RempParseError(f"Invalid endpoint variable: {raw!r}")
        return Endpoint("var", name)
    return Endpoint("const", s)


_RETURN_VAR_RE = re.compile(r"^\?([A-Za-z_][A-Za-z0-9_]*)$")
_RETURN_LIT_RE = re.compile(
    r"""^(?:
        [+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?
      | (?:true|false)
      | "(?:\\.|[^"\\])*"
      | '(?:\\.|[^'\\])*'
    )$""",
    re.IGNORECASE | re.VERBOSE,
)


def _find_keyword_outside_strings(text: str, keyword: str) -> tuple[int, int] | None:
    """Find the first whole-word occurrence of `keyword` (case-insensitive) outside quotes."""
    kw_len = len(keyword)
    kw_upper = keyword.upper()
    n = len(text)
    quote: str | None = None
    i = 0
    while i < n:
        c = text[i]
        if quote is not None:
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in ("'", '"'):
            quote = c
            i += 1
            continue
        if text[i:i + kw_len].upper() == kw_upper:
            before_ok = (i == 0) or not (text[i - 1].isalnum() or text[i - 1] == "_")
            after_pos = i + kw_len
            after_ok = (after_pos == n) or not (text[after_pos].isalnum() or text[after_pos] == "_")
            if before_ok and after_ok:
                return i, after_pos
        i += 1
    return None


def _split_outside_strings(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    start = 0
    quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if quote is not None:
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in ("'", '"'):
            quote = c
        elif c == sep:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts


def _parse_return_clause(return_text: str) -> tuple[tuple[ReturnItem, ...], int | None]:
    text = return_text.strip()
    if text.endswith(";"):
        text = text[:-1].strip()
    if not text:
        raise RempParseError("Empty RETURN clause")

    limit: int | None = None
    body = text
    lim_span = _find_keyword_outside_strings(text, "LIMIT")
    if lim_span is not None:
        lim_start, lim_end = lim_span
        body = text[:lim_start].strip()
        lim_tail = text[lim_end:].strip()
        m_lim = re.fullmatch(r"(\d+)", lim_tail)
        if not m_lim:
            raise RempParseError(f"Malformed or unsupported clause after LIMIT: {lim_tail!r}")
        limit = int(m_lim.group(1))

    if not body:
        raise RempParseError("Empty RETURN clause")

    items: list[ReturnItem] = []
    for raw_item in _split_outside_strings(body, ","):
        part = raw_item.strip()
        if not part:
            raise RempParseError(f"Empty item in RETURN clause: {return_text!r}")
        m_as = re.match(r"^(.+?)\s+AS\s+\??([A-Za-z_][A-Za-z0-9_]*)$", part, re.IGNORECASE)
        if m_as:
            lhs = m_as.group(1).strip()
            alias = m_as.group(2).strip()
            m_var = _RETURN_VAR_RE.fullmatch(lhs)
            if m_var:
                items.append(ReturnItem(var_name=m_var.group(1), alias=alias, is_literal=False))
            elif _RETURN_LIT_RE.fullmatch(lhs):
                items.append(ReturnItem(var_name=lhs, alias=alias, is_literal=True))
            else:
                raise RempParseError(f"Unsupported or malformed RETURN item: {part!r}")
        else:
            m_var = _RETURN_VAR_RE.fullmatch(part)
            if m_var:
                v = m_var.group(1)
                items.append(ReturnItem(var_name=v, alias=v, is_literal=False))
            elif _RETURN_LIT_RE.fullmatch(part):
                items.append(ReturnItem(var_name=part, alias=part, is_literal=True))
            else:
                raise RempParseError(f"Unsupported or malformed RETURN item/clause: {part!r}")

    if not items:
        raise RempParseError(f"No valid items in RETURN clause: {return_text!r}")
    return tuple(items), limit


def parse_remp(source: str) -> RempQuery:
    """Parse a full MQL `DATA_TEST` REMP query into a `RempQuery` AST."""
    cleaned = _strip_comments(source)
    m_match = re.search(r"\bMATCH\s*\(([^)]+)\)\s*(<=|=)\[", cleaned, re.IGNORECASE)
    if not m_match:
        raise RempParseError("Could not find `MATCH (...) =[...]` clause")
    prefix = cleaned[:m_match.start()].strip()
    if prefix:
        raise RempParseError(f"Unexpected tokens before MATCH clause: {prefix!r}")

    start_raw = m_match.group(1)
    arrow_left = m_match.group(2)
    open_bracket = m_match.end() - 1
    close_bracket = _find_matching_bracket(cleaned, open_bracket)
    inside_bracket = cleaned[open_bracket + 1:close_bracket].strip()

    after_bracket = cleaned[close_bracket + 1:]
    m_end = re.match(r"\s*(=>|=)\s*\(([^)]+)\)\s*(.*)$", after_bracket, re.DOTALL)
    if not m_end:
        raise RempParseError(f"Malformed right endpoint after ']': {after_bracket[:60]!r}")

    arrow_right = m_end.group(1)
    end_raw = m_end.group(2)
    tail = m_end.group(3).strip()

    if (arrow_left, arrow_right) == ("=", "=>"):
        reverse_arrow = False
    elif (arrow_left, arrow_right) == ("<=", "="):
        reverse_arrow = True
    else:
        raise RempParseError(f"Invalid path arrow direction: {arrow_left}[...]{arrow_right}")

    # Parse `DATA_TEST <INT|REAL> <MID|HEAVY|LIGHT> [?path_var] <pattern>`
    m_hdr = re.match(
        r"^DATA_TEST\s+(INT|REAL)\s+(MID|HEAVY|LIGHT)\s+(.*)$",
        inside_bracket,
        re.IGNORECASE | re.DOTALL,
    )
    if not m_hdr:
        raise RempParseError(f"Malformed DATA_TEST header: {inside_bracket[:80]!r}")

    theory: Literal["INT", "REAL"] = m_hdr.group(1).upper()  # type: ignore[assignment]
    solver_mode: Literal["MID", "HEAVY", "LIGHT"] = m_hdr.group(2).upper()  # type: ignore[assignment]
    rest = m_hdr.group(3).strip()

    path_var: str | None = None
    m_pvar = re.match(r"^\?([A-Za-z_][A-Za-z0-9_]*)\s+(.*)$", rest, re.DOTALL)
    if m_pvar:
        path_var = m_pvar.group(1)
        rest = m_pvar.group(2).strip()

    pattern = parse_pattern(rest)
    start_ep = _parse_endpoint(start_raw)
    end_ep = _parse_endpoint(end_raw)

    # Match MillenniumDB `QueryVisitor` (query_visitor.cc:1176-1197):
    # `<=[...]=` swaps `(start, end)` to `(end, start)` and keeps `pattern` UN-INVERTED.
    if reverse_arrow:
        start_ep, end_ep = end_ep, start_ep

    ret_span = _find_keyword_outside_strings(tail, "RETURN")
    if ret_span is None:
        raise RempParseError(f"Missing RETURN clause in tail: {tail[:80]!r}")
    ret_start, ret_end = ret_span
    pre_return = tail[:ret_start].strip()
    post_return = tail[ret_end:].strip()

    outer_where: Expr | None = None
    if pre_return:
        m_where = re.match(r"^WHERE\b(.*)$", pre_return, re.IGNORECASE | re.DOTALL)
        if not m_where:
            raise RempParseError(f"Unsupported clause between MATCH and RETURN: {pre_return!r}")
        where_body = m_where.group(1).strip()
        outer_where = _FormulaParser(where_body).parse_expr()

    return_items, limit = _parse_return_clause(post_return)

    return RempQuery(
        start=start_ep,
        end=end_ep,
        theory=theory,
        solver_mode=solver_mode,
        path_var=path_var,
        pattern=pattern,
        return_items=return_items,
        limit=limit,
        raw_source=source,
        outer_where=outer_where,
    )


def parse_remp_file(path: str | Path) -> RempQuery:
    """Read and parse an `.mql` REMP query file from disk."""
    p = Path(path)
    return parse_remp(p.read_text(encoding="utf-8"))


__all__ = [
    "RempParseError",
    "parse_formula",
    "parse_pattern",
    "parse_remp",
    "parse_remp_file",
]

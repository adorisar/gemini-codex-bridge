"""Locate Python definitions and brace-delimited JavaScript/TypeScript declarations."""

import ast
import re
from pathlib import Path

from .domain import Fault


def python_symbols(source):
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise Fault("edit_mismatch", "Cannot locate symbols in invalid Python") from exc
    starts = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", source)), len(source)]
    pending = [(module, "")]
    while pending:
        node, scope = pending.pop()
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope += node.name
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            # A parenthesized decorator expression can start below its @ line.
            if node.decorator_list:
                while first > 1 and not source[
                    starts[first - 1] : starts[first]
                ].lstrip().startswith("@"):
                    first -= 1
            yield scope, starts[first - 1], starts[node.end_lineno]
            scope += "."
        pending.extend(
            (child, scope) for child in reversed(list(ast.iter_child_nodes(node)))
        )


# Quoted literals are single opaque tokens. Comments and whitespace are trivia.
TOKEN = re.compile(
    r"""\s+|//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)|"""
    r""""(?:\\[\s\S]|[^"\\])*(?:"|\Z)|'(?:\\[\s\S]|[^'\\])*(?:'|\Z)|"""
    r"""`(?:\\[\s\S]|[^`\\])*(?:`|\Z)|[$\w]+|=>|."""
)
IDENT = re.compile(r"[$A-Za-z_][$\w]*")
REGEX_LITERAL = re.compile(
    r"/(?:\\[^\r\n]|\[(?:\\[^\r\n]|[^\]\\\r\n])*\]|[^/\[\\\r\n])+/[a-z]*"
)
REGEX_AFTER = {"=", "(", "[", "{", ":", ",", "!", "=>", "return", "throw", "case"}
DECLARATIONS = {
    "function",
    "class",
    "const",
    "let",
    "var",
    "export",
    "declare",
    "import",
}
LINE_END = re.compile(r"[ \t]*(?:\r\n?|\n)")
PREFIX = {"export", "default", "async", "abstract", "declare"}
MODIFIERS = {
    "public",
    "private",
    "protected",
    "static",
    "async",
    "abstract",
    "override",
    "readonly",
    "get",
    "set",
    "*",
}


def js_tokens(source):
    previous, pos = "", 0
    while pos < len(source):
        token = TOKEN.match(source, pos)
        if token[0] == "/" and previous in REGEX_AFTER:
            token = REGEX_LITERAL.match(source, pos) or token
        pos = token.end()
        if not token[0].isspace() and not token[0].startswith(("//", "/*")):
            yield token
            previous = token[0]


def js_symbols(source):
    tokens = list(js_tokens(source))
    words = [m[0] for m in tokens] + [""]
    ends, stack = {}, []
    closing = {")": "(", "]": "[", "}": "{"}
    for i, word in enumerate(words):
        if word in ("(", "[", "{"):
            stack.append(i)
        elif word in closing:
            if not stack or words[stack[-1]] != closing[word]:
                raise Fault("edit_mismatch", "Unbalanced JS/TS declaration")
            ends[stack.pop()] = i
    if stack:
        raise Fault("edit_mismatch", "Unbalanced JS/TS declaration")

    def after_generics(i):
        if words[i] != "<":
            return i
        depth = 1
        i += 1
        while words[i] and depth:
            depth += (words[i] == "<") - (words[i] == ">")
            i = ends.get(i, i) + 1
        return i

    def return_type(i, stop):
        if words[i] != ":":
            return i
        i += 1
        while words[i] and words[i] not in (";", "}") and words[i] not in DECLARATIONS:
            if IDENT.fullmatch(words[i]) and words[i + 1] == "(":
                # A semicolonless TypeScript method signature can be followed
                # immediately by the next method's declaration.
                break
            if words[i] == stop and not (
                stop == "{" and words[i - 1] in (":", "|", "&")
            ):
                break
            if words[i] == "<":
                i = after_generics(i)
            else:
                i = ends.get(i, i) + 1
        return i

    def method_body(i):
        i = after_generics(i)
        if words[i] == "(":
            i = return_type(ends[i] + 1, "{")
            if words[i] == "{":
                return i
        return None

    def arrow_end(i):
        # An optional type annotation belongs to the const binding.
        if words[i] == ":":
            i = return_type(i, "=")
        if words[i] != "=":
            return None
        i += 1
        if words[i] == "async" and words[i + 1] != "=>":
            i += 1
        i = after_generics(i)
        if words[i] != "(" and not IDENT.fullmatch(words[i]):
            return None
        i = return_type(ends.get(i, i) + 1, "=>")
        if words[i] != "=>" or not words[i + 1]:
            return None
        i += 1
        if words[i] == "{":
            return ends[i] if words[ends[i] + 1] != "," else None
        # For a concise arrow, skip grouped subexpressions. Stop at a statement
        # boundary. A comma-delimited const binding has no standalone edit span.
        while words[i] and words[i] not in (";", "}", ","):
            last = ends.get(i, i)
            i = last + 1
            if words[i] in ("", ";", "}"):
                return last
            gap = source[tokens[last].end() : tokens[i].start()]
            if "\n" in gap or "\r" in gap:
                # A following declaration is unambiguous even without a
                # semicolon. Otherwise decline an uncertain multiline span.
                return last if words[i] in DECLARATIONS else None
        return None

    def span(name, first, last):
        start = tokens[first].start()
        line = start
        while line and source[line - 1] in " \t":
            line -= 1
        if not line or source[line - 1] in "\r\n":
            start = line
        if words[last + 1] == ";" and not source[
            tokens[last].end() : tokens[last + 1].start()
        ].strip(" \t"):
            last += 1
        end = tokens[last].end()
        newline = LINE_END.match(source, end)
        return name, start, newline.end() if newline else end

    def next_member(i, limit):
        # Skip a whole field initializer, including any named function in it.
        while i < limit:
            last = ends.get(i, i)
            i = last + 1
            if words[last] == ";" or i >= limit:
                break
            gap = source[tokens[last].end() : tokens[i].start()]
            if ("\n" in gap or "\r" in gap) and words[last] not in ("=", "=>", ":"):
                break
        return i

    for i, kind in enumerate(words[:-1]):
        if kind not in ("function", "class", "const"):
            continue
        first = i
        while first and words[first - 1] in PREFIX:
            first -= 1
        if first and words[first - 1] in ("=", "(", ",", ":", "return", "=>", "."):
            continue
        j = i + 1
        if kind == "function" and words[j] == "*":
            j += 1
        name = words[j]
        if not IDENT.fullmatch(name):
            continue
        if kind == "class":
            j = after_generics(j + 1)
            while words[j] not in ("", ";", "{", "}"):
                j = after_generics(j) if words[j] == "<" else ends.get(j, j) + 1
            if words[j] != "{":
                continue
            yield span(name, first, ends[j])
            member = j + 1
            while member < ends[j]:
                k = member
                while words[k] in MODIFIERS and words[k + 1] != "(":
                    k += 1
                if IDENT.fullmatch(words[k]):
                    body = method_body(k + 1)
                    if body is not None:
                        yield span(name + "." + words[k], member, ends[body])
                        member = ends[body] + 1
                        continue
                member = next_member(member, ends[j])
        elif kind == "function":
            body = method_body(j + 1)
            if body is not None:
                yield span(name, first, ends[body])
        else:
            last = arrow_end(j + 1)
            if last is not None:
                yield span(name, first, last)


def symbol_index(source, path):
    suffix = Path(path).suffix.lower()
    if suffix == ".py":
        return list(python_symbols(source))
    if suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        return list(js_symbols(source))
    raise Fault("edit_mismatch", "Symbol edits require a Python or JS/TS file")

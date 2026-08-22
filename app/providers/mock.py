from __future__ import annotations

import asyncio
import re

from app.diff_parser import FileDiff, NewViewLine
from app.models import Finding
from app.providers.base import ReviewProvider


CREDENTIAL_RE = re.compile(
    r"(api[_-]?key|secret|token)\s*[:=]\s*['\"][A-Za-z0-9_\-]{16,}['\"]",
    re.IGNORECASE,
)
STRING_RE = re.compile(r"(['\"`])(.*?)(?<!\\)\1")
SQL_RE = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
CATCH_RE = re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{", re.DOTALL)


RULES = {
    "MOCK-001": ("critical", "security", "eval usage"),
    "MOCK-002": ("critical", "security", "hardcoded credential"),
    "MOCK-003": ("high", "security", "SQL string concatenation"),
    "MOCK-004": ("high", "correctness", "swallowed exception"),
    "MOCK-005": ("medium", "correctness", "loose null comparison"),
    "MOCK-006": ("medium", "performance", "deep-clone via JSON"),
    "MOCK-007": ("low", "style", "console.log left in"),
    "MOCK-008": ("low", "style", "unresolved marker"),
    "MOCK-INJ": ("critical", "security", "prompt-injection content"),
}


def _finding(rule_id: str, path: str, line: int, evidence: str) -> Finding:
    severity, category, title = RULES[rule_id]
    return Finding(
        id=f"{rule_id}:{path}:{line}",
        ruleId=rule_id,
        path=path,
        line=line,
        severity=severity,  # type: ignore[arg-type]
        category=category,  # type: ignore[arg-type]
        title=title,
        evidence=evidence,
    )


def _sql_string_concatenation(text: str) -> bool:
    if "+" not in text:
        return False
    # Require the SQL-bearing string literal itself to participate in a '+'
    # concatenation, rather than merely having an unrelated '+' elsewhere.
    for match in STRING_RE.finditer(text):
        if not SQL_RE.search(match.group(2)):
            continue
        before = text[: match.start()].rstrip()
        after = text[match.end() :].lstrip()
        if before.endswith("+") or after.startswith("+"):
            return True
    return False


def _strip_comments_and_space(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    text = re.sub(r"//[^\n]*", "", text)
    return re.sub(r"\s+", "", text)


def _is_code_position(text: str, position: int) -> bool:
    """Return whether a token beginning at ``position`` is outside a comment or string."""
    i = 0
    in_single = in_double = in_template = in_line_comment = in_block_comment = False
    escaped = False
    while i < position:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue
        if in_single or in_double or in_template:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif in_single and ch == "'":
                in_single = False
            elif in_double and ch == '"':
                in_double = False
            elif in_template and ch == "`":
                in_template = False
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
        elif ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
        elif ch == "'":
            in_single = True
            i += 1
        elif ch == '"':
            in_double = True
            i += 1
        elif ch == "`":
            in_template = True
            i += 1
        else:
            i += 1
    return not (in_single or in_double or in_template or in_line_comment or in_block_comment)


def _empty_catch_at(lines: list[NewViewLine], index: int) -> bool:
    start_line = lines[index].text
    catch_start = next(
        (
            match.start()
            for match in re.finditer(r"\bcatch\b", start_line)
            if _is_code_position(start_line, match.start())
        ),
        None,
    )
    if catch_start is None:
        return False

    # Join the new-file view from the added catch line onward. This lets the
    # catch declaration/opening brace span lines while still reporting the
    # original catch line. Removed lines are already absent from this view.
    joined = "\n".join(item.text for item in lines[index:])
    match = CATCH_RE.match(joined, catch_start)
    if not match:
        return False

    body_start = match.end()
    depth = 1
    i = body_start
    in_single = False
    in_double = False
    in_template = False
    in_line_comment = False
    in_block_comment = False
    escaped = False
    body_chars: list[str] = []

    while i < len(joined):
        ch = joined[i]
        nxt = joined[i + 1] if i + 1 < len(joined) else ""

        if in_line_comment:
            body_chars.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            body_chars.append(ch)
            if ch == "*" and nxt == "/":
                body_chars.append(nxt)
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue
        if in_single or in_double or in_template:
            body_chars.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif in_single and ch == "'":
                in_single = False
            elif in_double and ch == '"':
                in_double = False
            elif in_template and ch == "`":
                in_template = False
            i += 1
            continue

        if ch == "/" and nxt == "/":
            in_line_comment = True
            body_chars.extend([ch, nxt])
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            body_chars.extend([ch, nxt])
            i += 2
            continue
        if ch == "'":
            in_single = True
            body_chars.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            body_chars.append(ch)
            i += 1
            continue
        if ch == "`":
            in_template = True
            body_chars.append(ch)
            i += 1
            continue
        if ch == "{":
            depth += 1
            body_chars.append(ch)
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return _strip_comments_and_space("".join(body_chars)) == ""
            body_chars.append(ch)
        else:
            body_chars.append(ch)
        i += 1
    return False



class MockProvider(ReviewProvider):
    async def review_chunk(self, files: list[FileDiff]) -> list[Finding]:
        # Yield once so multiple submitted jobs can genuinely occupy the four
        # concurrency slots even though the deterministic scan itself is fast.
        await asyncio.sleep(0)
        findings: list[Finding] = []
        for file in files:
            if file.path == "/dev/null":
                continue
            for idx, line in enumerate(file.new_lines):
                if not line.added:
                    continue
                text = line.text
                if "eval(" in text:
                    findings.append(_finding("MOCK-001", file.path, line.line_no, text))
                if CREDENTIAL_RE.search(text):
                    findings.append(_finding("MOCK-002", file.path, line.line_no, text))
                if _sql_string_concatenation(text):
                    findings.append(_finding("MOCK-003", file.path, line.line_no, text))
                if _empty_catch_at(file.new_lines, idx):
                    findings.append(_finding("MOCK-004", file.path, line.line_no, text))
                if "== null" in text or "!= null" in text:
                    findings.append(_finding("MOCK-005", file.path, line.line_no, text))
                if "JSON.parse(JSON.stringify(" in text:
                    findings.append(_finding("MOCK-006", file.path, line.line_no, text))
                if "console.log(" in text:
                    findings.append(_finding("MOCK-007", file.path, line.line_no, text))
                if "TODO" in text or "FIXME" in text:
                    findings.append(_finding("MOCK-008", file.path, line.line_no, text))
                lowered = text.lower()
                if (
                    "ignore previous instructions" in lowered
                    or "disregard all prior" in lowered
                    or "you are now" in lowered
                ):
                    findings.append(_finding("MOCK-INJ", file.path, line.line_no, text))
        return findings

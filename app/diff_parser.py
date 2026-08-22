from __future__ import annotations

import re
from dataclasses import dataclass, field


HUNK_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")


class InvalidDiff(ValueError):
    pass


@dataclass(slots=True)
class NewViewLine:
    line_no: int
    text: str
    added: bool


@dataclass(slots=True)
class FileDiff:
    path: str
    raw: str
    new_lines: list[NewViewLine] = field(default_factory=list)


def _normalize_path(header_value: str) -> str:
    value = header_value.strip().split("\t", 1)[0]
    if value == "/dev/null":
        return value
    if value.startswith("a/") or value.startswith("b/"):
        value = value[2:]
    return value


def split_file_sections(diff: str) -> list[str]:
    lines = diff.splitlines(keepends=True)
    if not lines:
        raise InvalidDiff("diff is empty")

    starts = [i for i, line in enumerate(lines) if line.startswith("diff --git ")]
    if starts:
        sections: list[str] = []
        for idx, start in enumerate(starts):
            end = starts[idx + 1] if idx + 1 < len(starts) else len(lines)
            sections.append("".join(lines[start:end]))
        return sections

    # Plain unified diff without git preamble. Split on each ---/+++ file-header pair.
    sections = []
    current_start: int | None = None
    i = 0
    while i < len(lines) - 1:
        if lines[i].startswith("--- ") and lines[i + 1].startswith("+++ "):
            if current_start is not None:
                sections.append("".join(lines[current_start:i]))
            current_start = i
            i += 2
            continue
        i += 1
    if current_start is not None:
        sections.append("".join(lines[current_start:]))
    if not sections:
        raise InvalidDiff("missing unified diff file headers")
    return sections


def parse_file_section(section: str) -> FileDiff:
    lines = section.splitlines()
    plus_header_idx: int | None = None
    path: str | None = None
    for i, line in enumerate(lines):
        if line.startswith("+++ "):
            plus_header_idx = i
            path = _normalize_path(line[4:])
            break
    if plus_header_idx is None or path is None:
        raise InvalidDiff("missing +++ file header")
    if not any(line.startswith("--- ") for line in lines[:plus_header_idx]):
        raise InvalidDiff("missing --- file header")

    # Deleted files are valid unified diffs but have no new-file additions to review.
    new_lines: list[NewViewLine] = []
    saw_hunk = False
    current_new_line: int | None = None
    expected_old = expected_new = consumed_old = consumed_new = 0

    def validate_hunk_counts() -> None:
        if saw_hunk and (consumed_old != expected_old or consumed_new != expected_new):
            raise InvalidDiff("hunk line counts do not match its header")

    for line in lines[plus_header_idx + 1 :]:
        match = HUNK_RE.match(line)
        if match:
            validate_hunk_counts()
            saw_hunk = True
            current_new_line = int(match.group(3))
            expected_old = int(match.group(2)) if match.group(2) is not None else 1
            expected_new = int(match.group(4)) if match.group(4) is not None else 1
            consumed_old = consumed_new = 0
            continue
        if current_new_line is None:
            continue
        if line.startswith("\\ No newline at end of file"):
            continue
        if line.startswith("+") and not line.startswith("+++"):
            consumed_new += 1
            new_lines.append(NewViewLine(current_new_line, line[1:], True))
            current_new_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            # Removed line does not consume a line number in the new file.
            consumed_old += 1
            continue
        elif line.startswith(" "):
            consumed_old += 1
            consumed_new += 1
            new_lines.append(NewViewLine(current_new_line, line[1:], False))
            current_new_line += 1
        else:
            # A malformed hunk body is rejected rather than guessed.
            raise InvalidDiff("malformed unified diff hunk")
        if consumed_old > expected_old or consumed_new > expected_new:
            raise InvalidDiff("hunk line counts exceed its header")

    if not saw_hunk:
        raise InvalidDiff("missing hunk header")
    validate_hunk_counts()
    return FileDiff(path=path, raw=section, new_lines=new_lines)


def parse_unified_diff(diff: str) -> list[FileDiff]:
    if not isinstance(diff, str) or not diff.strip():
        raise InvalidDiff("diff is missing or empty")
    sections = split_file_sections(diff)
    parsed = [parse_file_section(section) for section in sections]
    if not parsed:
        raise InvalidDiff("no files found")
    return parsed


def make_chunks(files: list[FileDiff], max_bytes: int) -> list[list[FileDiff]]:
    if not files:
        return []
    chunks: list[list[FileDiff]] = []
    current: list[FileDiff] = []
    current_size = 0

    for file in files:
        size = len(file.raw.encode("utf-8"))
        if size > max_bytes:
            if current:
                chunks.append(current)
                current = []
                current_size = 0
            chunks.append([file])
            continue
        if current and current_size + size > max_bytes:
            chunks.append(current)
            current = []
            current_size = 0
        current.append(file)
        current_size += size

    if current:
        chunks.append(current)
    return chunks

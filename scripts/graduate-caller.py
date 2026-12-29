#!/usr/bin/env python3
"""
Edit a repo's .github/workflows/lint.yml to set `soft-launch: false` on the
job that calls super-linter.yml, graduating it from soft-launch to blocking.

An existing `soft-launch` input is changed in place. Idempotent: a graduated
file is left as it is. A file this script cannot edit safely is refused.
"""

import re
import sys
from pathlib import Path

USES = re.compile(r"""( +)uses:\s*["']?[^\s#"']+/super-linter\.yml@""")
INPUT = re.compile(r"""(\s*["']?soft-launch["']?\s*:\s*)([^\s#]*)(.*)""", re.S)


def indent(line: str) -> int:
    """Return the indentation, or -1 for a blank line or a comment."""
    text = line.strip()
    if not text or text.startswith("#"):
        return -1
    return len(line) - len(line.lstrip(" "))


def block_end(lines: list[str], start: int, level: int) -> int:
    """Return the index after the last line from `start` indented by `level` or more."""
    end = start
    for i in range(start, len(lines)):
        depth = indent(lines[i])
        if depth == -1:
            continue
        if depth < level:
            break
        end = i + 1
    return end


def graduate(content: str) -> str:
    """Return the file with the input set; ValueError when it is ambiguous."""
    lines = content.splitlines(keepends=True)
    calls = [(i, m) for i, line in enumerate(lines) if (m := USES.match(line))]
    if len(calls) != 1:
        raise ValueError(
            f"expected one job that calls super-linter.yml, not {len(calls)}"
        )
    call, match = calls[0]
    level = len(match[1])
    newline = "\r\n" if lines[call].endswith("\r\n") else "\n"

    # The keys of this job: everything around the call that is not less indented.
    start = call
    while start > 0 and (
        indent(lines[start - 1]) == -1 or indent(lines[start - 1]) >= level
    ):
        start -= 1
    end = block_end(lines, call, level)
    if not lines[end - 1].endswith("\n"):
        lines[end - 1] += newline

    keys = [
        i
        for i in range(start, end)
        if indent(lines[i]) == level
        and re.match(r"""\s*["']?with["']?\s*:""", lines[i])
    ]
    if len(keys) > 1:
        raise ValueError("the job has more than one `with:`")
    if not keys:
        lines[call + 1 : call + 1] = [
            " " * level + "with:" + newline,
            " " * (level + 2) + "soft-launch: false" + newline,
        ]
        return "".join(lines)

    return set_input(lines, keys[0], level, newline)


def set_input(lines: list[str], header: int, level: int, newline: str) -> str:
    """Set the input in the `with:` block that starts at `header`."""
    if not re.fullmatch(r"\s*[^:]+:\s*(#.*)?", lines[header].rstrip()):
        raise ValueError("`with:` is not a block of `key: value` lines")
    first = header + 1
    last = block_end(lines, first, level + 1)
    depth = next(
        (indent(line) for line in lines[first:last] if indent(line) != -1), level + 2
    )
    found = [
        (i, m)
        for i in range(first, last)
        if indent(lines[i]) == depth and (m := INPUT.fullmatch(lines[i]))
    ]
    if len(found) > 1:
        raise ValueError("the job sets `soft-launch` more than once")
    if not found:
        lines.insert(last, " " * depth + "soft-launch: false" + newline)
        return "".join(lines)

    i, entry = found[0]
    if entry[2].lower() not in ("true", "false"):
        raise ValueError(f"`soft-launch` is {entry[2]!r}, not true or false")
    if entry[2].lower() == "true":
        lines[i] = entry[1] + "false" + entry[3]
    return "".join(lines)


def main() -> None:
    """Edit the file named on the command line."""
    if len(sys.argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} <path-to-lint.yml>")
    path = Path(sys.argv[1])
    # Bytes, so that line endings stay as they are.
    content = path.read_bytes().decode("utf-8")
    try:
        result = graduate(content)
    except ValueError as error:
        sys.exit(f"{path}: {error}; edit it by hand")
    if result == content:
        print(f"{path}: already graduated, skipping")
        return
    path.write_bytes(result.encode("utf-8"))
    print(f"{path}: graduated")


if __name__ == "__main__":
    main()

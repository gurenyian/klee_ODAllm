import re
from itertools import groupby


LINE_COUNT = re.compile(r'^[ \t]*(\d+)\|[ \t]*(\d+(?:\.\d+)?[A-Za-z]?)[ \t]*\|', re.M)
FOLDED_BRANCH = re.compile(r'Branch \((\d+):(\d+)\):\s*\[Folded[^\]]*\]')


def mapped_lines(segments):
    """Reproduce the LLVM 13 per-file line view from its exported segments."""
    if not segments:
        return {}
    groups = {line: list(entries) for line, entries in groupby(segments, key=lambda item: item[0])}
    counts = {}
    wrapped = None
    for line in range(segments[0][0], segments[-1][0] + 1):
        current = groups.get(line, [])
        skipped = current and not current[0][3] and current[0][4]
        starts = [entry[2] for entry in current if entry[3] and entry[4] and not entry[5]]
        if not skipped and (starts or wrapped and wrapped[3]):
            counts[line] = max(starts + [wrapped[2] if wrapped else 0])
        if current:
            wrapped = current[-1]
    return counts


def count_coverage(listing, branches, changed):
    lines = {}
    for match in LINE_COUNT.finditer(listing):
        lines[int(match[1])] = not bool(re.fullmatch(r'0+(?:\.0+)?', match[2]))

    changed_lines = set(lines) & changed
    branch_hits = branch_total = 0
    folded = {(int(line), int(column)) for line, column in FOLDED_BRANCH.findall(listing)}
    for first_line, first_column, end_line, end_column, taken, not_taken, *_ in branches:
        if (first_line, first_column) in folded:
            continue
        last_line = end_line - (end_column == 1 and end_line > first_line)
        if changed.intersection(range(first_line, last_line + 1)):
            branch_total += 2
            branch_hits += int(taken > 0) + int(not_taken > 0)

    return {
        'changed_lines': (sum(lines[line] for line in changed_lines), len(changed_lines)),
        'module_lines': (sum(lines.values()), len(lines)),
        'changed_branches': (branch_hits, branch_total),
    }

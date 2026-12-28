"""Combine two edits of one text, line by line: the port of apps/frontend/src/app/merge3.ts. Both run the cases in
merge3_cases.json; change them together."""
MAX_EDITS = 1500   # beyond this the diff gives up on detail: safe (more conflicts), and bounded in time and memory


def _matches(a, b):
    """The common lines of a and b as [(i, j, length)], from a shortest edit script (Myers)."""
    n, m = len(a), len(b)
    start = 0
    while start < n and start < m and a[start] == b[start]:
        start += 1
    end = 0
    while end < n - start and end < m - start and a[n - 1 - end] == b[m - 1 - end]:
        end += 1
    out = [(0, 0, start)] if start else []
    out += [(i + start, j + start, k) for i, j, k in _middle(a[start:n - end], b[start:m - end])]
    return out + ([(n - end, m - end, end)] if end else [])


def _middle(a, b):
    n, m = len(a), len(b)
    if not n or not m:
        return []
    reach, trace = {1: 0}, []
    for d in range(min(n + m, MAX_EDITS) + 1):
        trace.append(reach.copy())
        for k in range(-d, d + 1, 2):
            down = k == -d or (k != d and reach[k - 1] < reach[k + 1])
            x = reach[k + 1] if down else reach[k - 1] + 1
            y = x - k
            while x < n and y < m and a[x] == b[y]:
                x, y = x + 1, y + 1
            reach[k] = x
            if x >= n and y >= m:
                return _walk_back(trace, n, m)
    return []


def _walk_back(trace, x, y):
    out = []
    for d in range(len(trace) - 1, -1, -1):
        reach, k = trace[d], x - y
        down = k == -d or (k != d and reach[k - 1] < reach[k + 1])
        px = reach[k + 1] if down else reach[k - 1]
        py = px - (k + 1 if down else k - 1)
        sx = px if down else px + 1   # where the run of equal lines began
        if x > sx:
            out.append((sx, sx - k, x - sx))
        x, y = px, py
    return out[::-1]


def _regions(base, other, mine):
    """The line ranges of `base` that `other` replaces: (start, end, lines, mine). An insertion has start == end."""
    out, i, j = [], 0, 0
    for bi, oj, length in [*_matches(base, other), (len(base), len(other), 0)]:
        if bi > i or oj > j:
            out.append((i, bi, other[j:oj], mine))
        i, j = bi + length, oj + length
    return out


def _collide(a, b):
    if a[0] < b[1] and b[0] < a[1]:
        return True   # the same lines
    if a[0] == a[1] and b[0] == b[1]:
        return a[0] == b[0]   # two insertions at one point
    ins, other = (a, b) if a[0] == a[1] else (b, a) if b[0] == b[1] else (None, None)
    return ins is not None and other[0] < ins[0] < other[1]   # an insertion inside replaced lines


def merge3(base, mine, theirs):
    """The text with both edits, or None when they touch the same lines."""
    lines = base.split('\n')
    a, b = _regions(lines, mine.split('\n'), True), _regions(lines, theirs.split('\n'), False)
    i = j = 0
    while i < len(a) and j < len(b):   # both are in order, so only neighbours can collide
        if _collide(a[i], b[j]):
            return None
        if (a[i][1], a[i][0]) <= (b[j][1], b[j][0]):
            i += 1
        else:
            j += 1
    out, pos = [], 0
    for start, end, text, _ in sorted([*a, *b], key=lambda r: r[:2]):
        out += lines[pos:start] + text
        pos = end
    return '\n'.join(out + lines[pos:])

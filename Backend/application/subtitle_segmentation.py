"""Shared subtitle boundaries for ASR rows and previously translated projects."""
from bisect import bisect_left, bisect_right
from math import ceil
import unicodedata


MAX_DURATION_MS = 7500
TARGET_DURATION_MS = 6500
MIN_DURATION_MS = 600
MAX_WIDTH = 64  # 32 full-width characters
LINE_WIDTH = 44
_STOPS = "。！？!?…."
_PAUSES = "、，,；;：:"
_CLOSING = _STOPS + _PAUSES + "」』）】》〉”’)]}"
_OPENING = "「『（【《〈“‘([{"


def _width(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1
               for c in text if not unicodedata.combining(c))


def _boundaries(text, limit):
    """Keep punctuation with its phrase and avoid cutting through words."""
    offsets, widths = [0], [0]
    width = 0
    for i, c in enumerate(text[:-1], 1):
        width += _width(c)
        following = text[i]
        if (following.isspace() or following in _CLOSING or c in _OPENING
                or unicodedata.category(following).startswith("M")
                or "\u200d" in (c, following) or "\U0001f3fb" <= following <= "\U0001f3ff"):
            continue
        if (c.isspace() or c in _CLOSING or following in _OPENING or width - widths[-1] >= limit
                or unicodedata.east_asian_width(c) in "WF"
                or unicodedata.east_asian_width(following) in "WF"):
            if c in ".," and i >= 2 and text[i - 2].isdigit() and following.isdigit():
                continue
            offsets.append(i)
            widths.append(width)
    offsets.append(len(text))
    widths.append(_width(text))
    return offsets, widths


def _partition(text, count, limit, *, weights=None):
    if count <= 1:
        return [text]
    positions, widths = _boundaries(text, limit)
    count = min(count, len(positions) - 1)
    pieces = []
    first = 0
    weight_left = sum(weights) if weights else count
    for remaining in range(count, 1, -1):
        weight = weights[len(pieces)] if weights else 1
        average = (widths[-1] - widths[first]) * weight / weight_left
        weight_left -= weight
        target = widths[first] + average
        # Leave enough text for the remaining lines, allowing a little slack
        # when an entire word wouldn't fit on either side of a break.
        lower = max(target - average * .32, widths[-1] - limit * (remaining - 1))
        upper = min(target + average * .32, widths[first] + limit)
        last = len(positions) - remaining
        lo = max(first + 1, bisect_left(widths, lower))
        hi = min(last, bisect_right(widths, upper) - 1)
        if lo > hi:
            nearest = bisect_left(widths, target)
            lo, hi = max(first + 1, min(nearest - 1, last)), min(last, max(first + 1, nearest))

        def cost(j):
            end = positions[j] - 1
            if text[end].isspace() and end:
                end -= 1
            before = text[end]
            bonus = .30 if before in _STOPS else .20 if before in _PAUSES else 0
            return abs(widths[j] - target) - bonus * average

        split = min(range(lo, hi + 1), key=cost)
        pieces.append(text[positions[first]:positions[split]].strip())
        first = split
    pieces.append(text[positions[first]:].strip())
    return pieces


def wrap_lines(text):
    return "\n".join(part for line in text.split("\n")
                     for part in _partition(line, ceil(_width(line) / LINE_WIDTH), LINE_WIDTH))


def split_caption(lines, start, end):
    """Split one or two languages together, with proportional estimated times."""
    duration = end - start
    width = max(map(_width, lines))
    count = ceil(width / MAX_WIDTH)
    if duration > MAX_DURATION_MS:
        # A held word or a short interjection followed by silence shouldn't
        # produce one-character flashes across an entire minute.
        count = max(count, min(ceil(duration / TARGET_DURATION_MS), width // 8))
    count = max(1, min(count, duration // MIN_DURATION_MS))
    columns = [_partition(line, count, MAX_WIDTH) for line in lines]
    paired = min(map(len, columns))
    if paired < count and len(columns) > 1:
        columns = [_partition(line, paired, MAX_WIDTH) for line in lines]
    rows = list(zip(*columns))
    weights = [max(1, max(map(_width, row))) for row in rows]
    total = sum(weights)
    cursor = start
    consumed = 0
    for index, (row, weight) in enumerate(zip(rows, weights)):
        consumed += weight
        remaining = len(weights) - index - 1
        boundary = min(end - remaining * MIN_DURATION_MS,
                       max(cursor + MIN_DURATION_MS, start + round(duration * consumed / total)))
        if duration <= len(rows) * MAX_DURATION_MS:
            # Constrain proportional rounding so dense speech stays continuous.
            boundary = max(end - remaining * MAX_DURATION_MS, min(boundary, cursor + MAX_DURATION_MS))
        # Do not stretch a short phrase through an extended silence.
        yield row, cursor, min(boundary, cursor + MAX_DURATION_MS)
        cursor = boundary


def _timed_words(segment):
    """Map provider words back to the exact source, including original spaces."""
    text = segment["text"]
    indices = [i for i, c in enumerate(text) if not c.isspace()]
    compact = "".join(text.split())
    cursor = 0
    words = []
    for word in segment.get("words") or ():
        if not isinstance(word, dict) or not isinstance(word.get("text"), str):
            return []
        value = "".join(word["text"].split())
        if not value:
            continue
        start, end = word.get("start_ms"), word.get("end_ms")
        if (type(start) is not int or type(end) is not int
                or not segment["start_ms"] <= start < end <= segment["end_ms"]
                or words and start < words[-1][1] or not compact.startswith(value, cursor)):
            return []
        words.append((indices[cursor], start, end))
        cursor += len(value)
    return words if cursor == len(compact) else []


def needs_refinement(segment):
    return (segment["end_ms"] - segment["start_ms"] >= 30_000
            and len("".join(segment["text"].split())) >= 16 and len(_timed_words(segment)) < 2)


def _speech_groups(text, start, end, intervals):
    """Use only well-supported pauses. VAD can miss most of a recording."""
    fallback = [(text, start, end)]
    if not intervals or end - start <= MAX_DURATION_MS:
        return fallback
    spans = []
    detected = 0
    for interval in intervals:
        left = max(start, interval["start_ms"])
        right = min(end, interval["end_ms"])
        if left >= right:
            continue
        detected += right - left
        if spans and left - spans[-1][1] < 1200:
            spans[-1] = (spans[-1][0], right)
        else:
            spans.append((left, right))
    width = _width(text)
    if detected * 3 < end - start or width < len(spans) * 6:
        return fallback
    durations = [right - left for left, right in spans]
    if min(durations) < MIN_DURATION_MS or sum(durations) < width * 40:
        return fallback
    parts = _partition(text, len(spans), width, weights=durations)
    if len(parts) != len(spans):
        return fallback
    return [(part, left, right) for part, (left, right) in zip(parts, spans)]


def _word_groups(segment, words):
    text = segment["text"]
    first = 0
    for i in range(1, len(words)):
        offset, start, end = words[i]
        begin, left, _ = words[first]
        stop = words[i + 1][0] if i + 1 < len(words) else len(text)
        gap = start - words[i - 1][2]
        if (start <= left or text[offset] in _CLOSING
                or start - left < MIN_DURATION_MS and gap < 800
                or words[-1][2] - start < MIN_DURATION_MS and words[-1][2] - left <= MAX_DURATION_MS):
            continue
        if (gap >= 800 or end - left > TARGET_DURATION_MS or _width(text[begin:stop]) > MAX_WIDTH
                or start - left >= 3500 and text[begin:offset].rstrip()[-1] in _STOPS):
            yield text[begin:offset].strip(), left, min(start, words[i - 1][2])
            first = i
    offset, start, _ = words[first]
    yield text[offset:].strip(), start, words[-1][2]


def trim_overlaps(segments):
    """Trim small same-speaker overlaps caused by the ASR chunk margins."""
    rows = [dict(segment) for segment in segments]
    for left, right in zip(rows, rows[1:]):
        overlap = left["end_ms"] - right["start_ms"]
        if (left.get("speaker_id") != right.get("speaker_id") or not 0 < overlap <= 5000
                or left["start_ms"] > right["start_ms"] or left["end_ms"] >= right["end_ms"]):
            continue
        if right["start_ms"] - left["start_ms"] >= 500:
            left["end_ms"] = right["start_ms"]
        elif right["end_ms"] - left["end_ms"] >= 500:
            right["start_ms"] = left["end_ms"]
    return rows


def split_segments(segments, speech_intervals=()):
    """Retain all ASR text, even if the provider's word list is incomplete."""
    rows = []
    estimated = 0
    for segment in trim_overlaps(segments):
        text, start, end = segment["text"], segment["start_ms"], segment["end_ms"]
        if end - start <= MAX_DURATION_MS and _width(text) <= MAX_WIDTH:
            rows.append(segment)
            continue
        words = _timed_words(segment)
        groups = _word_groups(segment, words) if words else _speech_groups(text, start, end, speech_intervals)
        estimated += int(not words)
        for value, left, right in groups:
            if words and (right - left > MAX_DURATION_MS or _width(value) > MAX_WIDTH):
                estimated += 1
            for (part,), begin, finish in split_caption((value,), left, right):
                rows.append({"text": part, "start_ms": begin, "end_ms": finish,
                             "speaker_id": segment.get("speaker_id")})
    return rows, estimated

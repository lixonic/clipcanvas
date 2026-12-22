"""Map transcript selections to original timeline seconds and ripple captions."""
from bisect import bisect_right
from math import isfinite
from . import model, smart_cut


def words(cue):
    timings = cue.get('word_timings', [])
    if cue['text'].split() != [w['text'] for w in timings]:
        return []
    duration = cue['end'] - cue['start']
    return [(w['text'], cue['start'] + duration*w['start'],
             cue['start'] + duration*w['end']) for w in timings]


def clip_words(project, index):
    row = model.timeline(project)[index]
    start = row['start']
    return [(cue['id'], text, a, b)
            for cue in sorted(project['captions'], key=lambda c: c['start'])
            for text, a, b in words(cue)
            if start <= a and b <= start + row['duration']]


def merged(intervals):
    result = []
    for a, b in sorted(intervals):
        if not (isfinite(a) and isfinite(b) and a < b):
            raise ValueError('Choose words with valid speech timings.')
        if result and a <= result[-1][1]:
            result[-1] = (result[-1][0], max(b, result[-1][1]))
        else:
            result.append((a, b))
    return result


def ripple(cues, cuts):
    # Work from the original fractions once, even for several cuts in one cue.
    ends = [b for a, b in cuts]
    removed = [0.]
    for a, b in cuts:
        removed.append(removed[-1] + (b-a))

    def shift(t):
        i = bisect_right(ends, t)
        if i < len(cuts):
            t = min(t, cuts[i][0])
        return t - removed[i]

    result = []
    for cue in cues:
        start, end = cue['start'], cue['end']
        left, right = shift(start), shift(end)
        i = bisect_right(ends, start)
        if i == len(cuts) or cuts[i][0] >= end:
            cue.update(start=left, end=right)
            result.append(cue)
            continue
        tokens = words(cue)
        if not tokens:
            raise ValueError('A caption lacks matching word times. Regenerate captions first.')
        kept = []
        for text, a, b in tokens:
            i = bisect_right(ends, a)
            if i == len(cuts) or cuts[i][0] >= b:
                kept.append((text, shift(a), shift(b)))
            elif a < cuts[i][0] or b > cuts[i][1]:
                raise ValueError('A cut crosses overlapping speech. Select a wider phrase.')
        if not kept or right <= left:
            continue
        def fraction(t):
            return min(1., max(0., (t-left)/(right-left)))
        cue.update(start=left, end=right, text=' '.join(t for t, _, _ in kept),
                   word_timings=[dict(text=t, start=fraction(a), end=fraction(b))
                                 for t, a, b in kept])
        result.append(cue)
    return result


def cut_many(project, index, intervals):
    cuts = merged(intervals)
    row = model.timeline(project)[index]
    first = row['start']
    last = first + row['duration']
    left, right, minimum = smart_cut.bounds(project, index)
    if not cuts or any(a < first or b > last or b-a < 1/project['fps'] for a,b in cuts):
        raise ValueError('Each passage needs at least one frame within this clip.')
    inner = cuts.copy()
    edited = project
    offset = 0.
    if inner[0][0] == first:
        _, end = inner.pop(0)
        if left != first+minimum or end > right:
            raise ValueError('Keep video outside the cut and clear of fades and transitions.')
        offset = end-first
        edited = model.trim_item(edited, 'clips', index, 'left', offset)
    if inner and inner[-1][1] == last:
        start, _ = inner.pop()
        if right != last-minimum or start < max(left, first+offset+minimum):
            raise ValueError('Keep video outside the cut and clear of fades and transitions.')
        edited = model.trim_item(edited, 'clips', index, 'right', start-last)
    if inner:
        edited = smart_cut.cut_intervals(edited, index, [(a-offset,b-offset) for a,b in inner])
    edited['captions'] = ripple(edited['captions'], cuts)
    model.validate_project(edited, check_files=False)
    return edited


def cut(project, index, start, end):
    return cut_many(project, index, [(start, end)])

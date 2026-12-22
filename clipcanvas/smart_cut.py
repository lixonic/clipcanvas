"""Reviewable cuts in original project seconds, restricted to one clip."""
import copy
import math
import re
import subprocess
import uuid

from . import engine, model, platform_compat

# Minimum pause and margin on each side, in playback seconds.
PRESETS = {'Natural': (.70, .18), 'Tight': (.45, .10), 'Aggressive': (.30, .06)}


def detect(clip, threshold, cancel):
    """Return silence spans relative to the trimmed source, before speed changes."""
    binary, env = engine._tool('ffmpeg')
    length = clip['out'] - clip['in']
    args = [binary, '-nostdin', '-hide_banner', '-nostats', '-ss', str(clip['in']),
            '-t', str(length), '-i', clip['path'], '-map', '0:a:0',
            '-af', f'asetpts=PTS-STARTPTS,silencedetect=n={float(threshold)}dB:d={.30*clip.get("speed", 1)}',
            '-f', 'null', '-']
    with subprocess.Popen(args, env=env, stderr=subprocess.PIPE, text=True,
                          errors='replace', **platform_compat.subprocess_kwargs()) as process:
        while True:
            if cancel.is_set():
                process.kill()
                process.communicate()
                return []
            try:
                _, log = process.communicate(timeout=.2)
                break
            except subprocess.TimeoutExpired:
                continue
        if process.returncode:
            raise ValueError('Cannot read audio. Choose a video with an audio track.')
    spans = []
    start = None
    for kind, value in re.findall(r'silence_(start|end): ([-+.0-9eE]+)', log):
        if kind == 'start':
            start = max(0., float(value))
        elif start is not None:
            spans.append((start, min(length, float(value))))
            start = None
    return spans


def bounds(project, index):
    rows = model.timeline(project)
    row = rows[index]
    clip = project['clips'][index]
    minimum = max(.04 / clip.get('speed', 1), 1 / project['fps'])
    def fade(edge):
        return max(clip.get(prefix+'fade_'+edge, 0) for prefix in ('', 'transition_', 'video_'))
    left = max(minimum, fade('in'), 2*rows[index-1]['overlap'] if index else 0)
    right = max(minimum, fade('out'), 2*row['overlap'])
    return row['start']+left, row['start']+row['duration']-right, minimum


def proposals(project, index, spans, preset):
    pause, margin = PRESETS[preset]
    speed = project['clips'][index].get('speed', 1)
    row = model.timeline(project)[index]
    left, right, minimum = bounds(project, index)
    cuts = []
    for a, b in spans:
        if (b-a)/speed < pause or (a <= .001 and b >= row['duration']*speed-.001):
            continue
        start = row['start'] + a/speed + margin
        end = row['start'] + b/speed - margin
        if left <= start < end <= right and end-start >= 1/project['fps']:
            cuts.append((start, end))
            left = end + minimum
    return cuts


def cut_intervals(project, index, intervals):
    """Build kept segments in one pass. Only original outer edges retain fades."""
    if not intervals:
        raise ValueError('Select at least one pause.')
    left, right, minimum = bounds(project, index)
    row = model.timeline(project)[index]
    result = copy.deepcopy(project)
    clip = result['clips'][index]
    speed = clip.get('speed', 1)
    pieces = []
    cursor = clip['in']
    for start, end in sorted(intervals):
        if not (math.isfinite(start) and math.isfinite(end) and left <= start < end <= right):
            raise ValueError('Cut overlaps another cut, a fade or a transition.')
        piece = copy.deepcopy(clip)
        piece['in'] = cursor
        piece['out'] = clip['in'] + (start-row['start'])*speed
        piece['transition'] = 'none'
        for key in ('fade_out', 'transition_fade_out', 'video_fade_out'):
            if key in piece:
                piece[key] = 0.
        pieces.append(piece)
        clip['id'] = uuid.uuid4().hex
        for key in ('fade_in', 'transition_fade_in', 'video_fade_in'):
            if key in clip:
                clip[key] = 0.
        cursor = clip['in'] + (end-row['start'])*speed
        left = end + minimum
    clip['in'] = cursor
    result['clips'][index:index+1] = pieces + [clip]
    model.validate_project(result, check_files=False)
    return result

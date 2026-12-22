"""Project-local source transcripts. Stored strings stay cheap to copy in Undo."""
import copy
import hashlib
import json
from pathlib import Path

from . import captions, model, transcript


def key(clip, language, model_name):
    path = Path(clip['path'])
    stat = path.stat()
    digest = hashlib.sha256()
    digest.update(str((stat.st_size, stat.st_mtime_ns, language or '',
                       captions.model_for_language(model_name, language))).encode())
    with path.open('rb') as stream:
        for offset in sorted({0, max(0, stat.st_size//2-32768), max(0, stat.st_size-65536)}):
            stream.seek(offset)
            digest.update(stream.read(65536))
    return digest.hexdigest()


def encode(result):
    # Only recognized text and times belong here, never style or media paths.
    if not result['captions'] or not all(transcript.words(c) for c in result['captions']):
        return None
    groups = [transcript.words(c) for c in result['captions']]
    return json.dumps([result['language'], groups], ensure_ascii=False, separators=(',', ':'))


def decode(value):
    language, groups = json.loads(value)
    if not isinstance(language, str) or not isinstance(groups, list) or len(groups)>5000:
        raise ValueError('Invalid transcript.')
    result = []
    for group in groups:
        if not group or len(group)>2000:
            raise ValueError('Invalid word group.')
        a, b = group[0][1], group[-1][2]
        if b <= a:
            continue
        result.append(dict(text=' '.join(t for t,_,_ in group), start=a, end=b,
                           word_timings=[dict(text=t,start=(x-a)/(b-a),end=(y-a)/(b-a))
                                         for t,x,y in group]))
    return dict(language=language, captions=captions._entries(result))


def lookup(project, fingerprint):
    value = project.get('transcripts', {}).get(fingerprint)
    if not value:
        return None
    try:
        return decode(value)
    except (ValueError, TypeError, IndexError, KeyError, ArithmeticError, RecursionError):
        return None


def place(result, clip, origin):
    """Map source seconds to this occurrence of the video, including partial words."""
    speed = clip.get('speed', 1.)
    mapped = []
    def at(t):
        return origin + (min(clip['out'], max(clip['in'], t))-clip['in'])/speed
    for cue in result['captions']:
        if cue['end'] <= clip['in'] or cue['start'] >= clip['out']:
            continue
        tokens = transcript.words(cue)
        if not tokens:
            mapped.append(dict(copy.deepcopy(cue), start=at(cue['start']), end=at(cue['end'])))
            continue
        kept = [(t,at(a),at(b)) for t,a,b in tokens if b>clip['in'] and a<clip['out']]
        if not kept:
            continue
        left, right = kept[0][1], kept[-1][2]
        if right <= left:
            continue
        item = model.new_caption(' '.join(t for t,_,_ in kept), left, right)
        item['word_timings'] = [dict(text=t,start=(a-left)/(right-left),end=(b-left)/(right-left))
                                for t,a,b in kept]
        mapped.append(item)
    return mapped


def generate(project, indices, language, model_name, recognize, cancel, force=False):
    """Recognize each unique source at most once, then map it to the timeline."""
    rows = model.timeline(project)
    updates, seen, items = {}, {}, []
    actual = language
    for n, index in enumerate(indices):
        if cancel.is_set():
            raise captions.CaptionError('Cancelled')
        clip = project['clips'][index]
        fingerprint = key(clip, language, model_name)
        result = seen.get(fingerprint)
        if result is None and not force:
            result = lookup(project, fingerprint)
        if result is None:
            source = dict(clip, **{'in':0., 'out':clip['duration'], 'speed':1., 'transition':'none'})
            for name in ('fade_in','fade_out','transition_fade_in','transition_fade_out','video_fade_in','video_fade_out'):
                source.pop(name, None)
            snapshot = dict(project, clips=[source], audio=[], captions=[], layers=[], assets=[], transcripts={})
            result = recognize(snapshot, n, len(indices))
            if fingerprint != key(clip, language, model_name):
                raise ValueError('The source video changed during transcription. Please retry.')
            value = encode(result)
            if value:
                updates[fingerprint] = value
        seen[fingerprint] = result
        actual = result['language']
        items.extend(place(result, clip, rows[index]['start']))
    if len(items)>5000:
        raise ValueError('This edit has more than 5000 captions. Use a shorter timeline.')
    return dict(captions=items, language=actual, updates=updates)

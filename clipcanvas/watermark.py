"""Match the Erasio visible Gemini sparkle templates in source coordinates."""
from functools import lru_cache
from math import isfinite, sqrt
from operator import mul
import os
from pathlib import Path
from statistics import median
import subprocess
import tempfile

from . import platform_compat


# Template, side in pixels, short edge of the source, bottom-right offsets.
TEMPLATES = {
    '720': (48, 720, (144, 120, 128, 72)),
    '2026-48': (48, 720, (144, 120, 128, 72)),
    '1080': (84, 1080, (222, 186)),
    '2026-96': (96, 1080, (222, 186)),
}
CORNER_EDGE = {720: 200, 1080: 300}
SHIFTED_THRESHOLD = 0.72
TRANSIENT_SEED_THRESHOLD = 0.76
TRANSIENT_MIN_CONTRAST = 12.0
TRACK_LOCK_THRESHOLD = 0.68
TRACK_LOCK_CONTRAST = 10.0
TRACK_FADE_THRESHOLD = 0.35
TRACK_FADE_CONTRAST = 6.0


@lru_cache(maxsize=4)
def _template(name):
    path = Path(__file__).with_name('sparkle_masks') / (name + '.pgm')
    return path.read_bytes().split(b'\n', 3)[3]


def _downsample4(buf, size):
    step = size // 4
    out = [0] * (step * step)
    for cy in range(step):
        r0 = cy * 4 * size
        r1 = r0 + size
        r2 = r1 + size
        r3 = r2 + size
        row_out = cy * step
        for cx in range(step):
            x = cx * 4
            out[row_out + cx] = (
                sum(buf[r0+x:r0+x+4]) + sum(buf[r1+x:r1+x+4]) +
                sum(buf[r2+x:r2+x+4]) + sum(buf[r3+x:r3+x+4])
            ) >> 4
    return out


@lru_cache(maxsize=4)
def _template_stats(name):
    mask = _template(name)
    count = len(mask)
    total = sum(mask)
    var = count * sum(map(mul, mask, mask)) - total * total
    return mask, count, total, var


@lru_cache(maxsize=4)
def _template_regions(name):
    mask = _template(name)
    hi = max(mask) // 2
    core = tuple(i for i, v in enumerate(mask) if v >= hi)
    ring = tuple(i for i, v in enumerate(mask) if v == 0)
    return core, ring


@lru_cache(maxsize=4)
def _coarse_template_stats(name):
    side = TEMPLATES[name][0]
    mask = _downsample4(_template(name), side)
    count = len(mask)
    total = sum(mask)
    var = count * sum(map(mul, mask, mask)) - total * total
    return mask, side // 4, count, total, var


def patches(value):
    """Return a list of patch dicts from None, one patch dict, or a list."""
    if not value:
        return []
    return [value] if isinstance(value, dict) else list(value)


def _offsets(patch):
    if 'offset' in patch:
        offset = patch['offset']
        return offset, offset
    return patch['offset_x'], patch['offset_y']


def _make_patch(name, offset_x, offset_y):
    if offset_x == offset_y:
        return {'template': name, 'offset': offset_x}
    return {'template': name, 'offset_x': offset_x, 'offset_y': offset_y}


def _is_time(value):
    return type(value) in (int, float) and isfinite(value)


def _validate_single(patch):
    if not isinstance(patch, dict):
        raise ValueError('Invalid Gemini watermark patch.')
    name = patch.get('template')
    if not isinstance(name, str) or name not in TEMPLATES:
        raise ValueError('Unknown Gemini watermark template or position.')
    side, short, _ = TEMPLATES[name]
    limit = CORNER_EDGE[short]
    keys = set(patch)
    if keys == {'template', 'segments'}:
        segments = patch['segments']
        if not isinstance(segments, list) or not segments:
            raise ValueError('Unknown Gemini watermark template or position.')
        prev_start = -1.0
        for seg in segments:
            if not isinstance(seg, (list, tuple)) or len(seg) != 4:
                raise ValueError('Unknown Gemini watermark template or position.')
            start, end, ox, oy = seg
            if (not _is_time(start) or not _is_time(end) or start < 0 or end <= start or
                    start < prev_start - 1e-6 or
                    type(ox) is not int or type(oy) is not int or
                    not (side <= ox <= limit and side <= oy <= limit)):
                raise ValueError('Unknown Gemini watermark template or position.')
            prev_start = float(start)
        return
    timed = 'start' in keys or 'end' in keys
    if timed:
        if 'start' not in keys or 'end' not in keys:
            raise ValueError('Unknown Gemini watermark template or position.')
        start, end = patch['start'], patch['end']
        if not _is_time(start) or not _is_time(end) or start < 0 or end <= start:
            raise ValueError('Unknown Gemini watermark template or position.')
        pos_keys = keys - {'start', 'end'}
    else:
        pos_keys = keys
    if pos_keys == {'template', 'offset'}:
        offset = patch['offset']
        if type(offset) is not int or not (side <= offset <= limit):
            raise ValueError('Unknown Gemini watermark template or position.')
    elif pos_keys == {'template', 'offset_x', 'offset_y'}:
        ox, oy = patch['offset_x'], patch['offset_y']
        if type(ox) is not int or type(oy) is not int or not (side <= ox <= limit and side <= oy <= limit):
            raise ValueError('Unknown Gemini watermark template or position.')
    else:
        raise ValueError('Unknown Gemini watermark template or position.')


def validate(patch):
    if isinstance(patch, dict):
        _validate_single(patch)
    elif isinstance(patch, list) and patch:
        for item in patch:
            _validate_single(item)
    else:
        raise ValueError('Invalid Gemini watermark patch.')


def _patch_key(item):
    if 'segments' in item:
        return (item['template'], tuple(
            (round(float(s), 3), round(float(e), 3), ox, oy)
            for s, e, ox, oy in item['segments']
        ))
    if 'start' in item:
        return (item['template'], *_offsets(item),
                round(float(item['start']), 3), round(float(item['end']), 3))
    return (item['template'], *_offsets(item))


def _copy_patch(item):
    copied = dict(item)
    if 'segments' in copied:
        copied['segments'] = [list(seg) for seg in copied['segments']]
    return copied


def merge_patches(existing, added):
    """Combine existing and newly detected patches without duplicating positions."""
    items = []
    seen = set()
    for item in patches(existing) + patches(added):
        _validate_single(item)
        key = _patch_key(item)
        if key not in seen:
            seen.add(key)
            items.append(_copy_patch(item))
    if not items:
        return None
    return items[0] if len(items) == 1 else items


def _existing_positions_at(existing, at):
    positions = []
    for item in existing:
        if 'segments' in item:
            for start, end, ox, oy in item['segments']:
                if start - 1e-3 <= at <= end + 1e-3:
                    positions.append((ox, oy))
        elif 'start' in item:
            if item['start'] - 1e-3 <= at <= item['end'] + 1e-3:
                positions.append(_offsets(item))
        else:
            positions.append(_offsets(item))
    return positions


def _static_existing_positions(existing):
    return [_offsets(item) for item in existing if 'segments' not in item and 'start' not in item]


def _matches_size(width, height, short):
    return sorted((width, height)) == [short, {720: 1280, 1080: 1920}[short]]


def _ncc(mask, count, mask_sum, mask_var, patch):
    # Normalized correlation rejects uniform corners and ignores brightness.
    patch_sum = sum(patch)
    patch_var = count * sum(map(mul, patch, patch)) - patch_sum * patch_sum
    if patch_var <= 0 or mask_var <= 0:
        return 0
    covariance = count * sum(map(mul, mask, patch)) - mask_sum * patch_sum
    return covariance / sqrt(mask_var * patch_var)


def _contrast(patch, core, ring):
    return sum(patch[i] for i in core) / len(core) - sum(patch[i] for i in ring) / len(ring)


def _crop_patch(frame, edge, side, x0, y0):
    return b''.join(frame[(y0 + r) * edge + x0:(y0 + r) * edge + x0 + side] for r in range(side))


def _crop_patch_list(frame, edge, side, x0, y0):
    patch = []
    for r in range(side):
        start = (y0 + r) * edge + x0
        patch.extend(frame[start:start + side])
    return patch


def _detect_shifted(frames, edge, templates, existing_positions):
    coarse_frames = [_downsample4(frame, edge) for frame in frames]
    c_edge = edge // 4
    if len(coarse_frames) == 3:
        c0, c1, c2 = coarse_frames
        coarse_med = [sorted((a, b, c))[1] for a, b, c in zip(c0, c1, c2)]
    else:
        coarse_med = [sum(col) // len(col) for col in zip(*coarse_frames)]
    # Average full-res frames for fast local refinement; final decision checks each frame.
    count_frames = len(frames)
    mean_frame = bytes(sum(col) // count_frames for col in zip(*frames))
    matches = []
    for name in templates:
        side = TEMPLATES[name][0]
        c_mask, c_side, c_count, c_sum, c_var = _coarse_template_stats(name)
        candidates = []
        for cy in range(c_edge - c_side + 1):
            for cx in range(c_edge - c_side + 1):
                patch = _crop_patch_list(coarse_med, c_edge, c_side, cx, cy)
                score = _ncc(c_mask, c_count, c_sum, c_var, patch)
                if score >= 0.45:
                    candidates.append((score, cx, cy))
        if not candidates:
            continue
        candidates.sort(reverse=True)
        peaks = []
        min_gap = max(2, c_side // 2)
        for score, cx, cy in candidates:
            if all(abs(cx - px) > min_gap or abs(cy - py) > min_gap for _, px, py in peaks):
                peaks.append((score, cx, cy))
                if len(peaks) == 3:
                    break
        mask, count, mask_sum, mask_var = _template_stats(name)
        max_xy = edge - side
        for _, cx, cy in peaks:
            fx, fy = cx * 4, cy * 4
            best = (-1.0, fx, fy)
            for y0 in range(max(0, fy - 4), min(max_xy, fy + 4) + 1, 2):
                for x0 in range(max(0, fx - 4), min(max_xy, fx + 4) + 1, 2):
                    score = _ncc(mask, count, mask_sum, mask_var, _crop_patch(mean_frame, edge, side, x0, y0))
                    if score > best[0]:
                        best = (score, x0, y0)
            _, bx, by = best
            for y0 in range(max(0, by - 2), min(max_xy, by + 2) + 1):
                for x0 in range(max(0, bx - 2), min(max_xy, bx + 2) + 1):
                    score = _ncc(mask, count, mask_sum, mask_var, _crop_patch(mean_frame, edge, side, x0, y0))
                    if score > best[0]:
                        best = (score, x0, y0)
            _, x0, y0 = best
            ox, oy = edge - x0, edge - y0
            if any(abs(ox - px) <= 6 and abs(oy - py) <= 6 for px, py in existing_positions):
                continue
            values = [_ncc(mask, count, mask_sum, mask_var, _crop_patch(frame, edge, side, x0, y0))
                      for frame in frames]
            if sum(value >= SHIFTED_THRESHOLD for value in values) >= 2:
                matches.append((median(values), name, ox, oy, values))
    if matches:
        best_score, name, ox, oy, values = max(matches)
        return best_score, name, ox, oy, values
    return None


def _find_in_frame(frame, edge, templates, existing_positions):
    coarse = _downsample4(frame, edge)
    c_edge = edge // 4
    matches = []
    for name in templates:
        side = TEMPLATES[name][0]
        c_mask, c_side, c_count, c_sum, c_var = _coarse_template_stats(name)
        candidates = []
        for cy in range(c_edge - c_side + 1):
            for cx in range(c_edge - c_side + 1):
                score = _ncc(c_mask, c_count, c_sum, c_var,
                             _crop_patch_list(coarse, c_edge, c_side, cx, cy))
                if score >= 0.45:
                    candidates.append((score, cx, cy))
        if not candidates:
            continue
        candidates.sort(reverse=True)
        peaks = []
        min_gap = max(2, c_side // 2)
        for score, cx, cy in candidates:
            if all(abs(cx - px) > min_gap or abs(cy - py) > min_gap for _, px, py in peaks):
                peaks.append((score, cx, cy))
                if len(peaks) == 3:
                    break
        mask, count, mask_sum, mask_var = _template_stats(name)
        core, ring = _template_regions(name)
        max_xy = edge - side
        for _, cx, cy in peaks:
            fx, fy = cx * 4, cy * 4
            best = (-1.0, fx, fy)
            for y0 in range(max(0, fy - 4), min(max_xy, fy + 4) + 1, 2):
                for x0 in range(max(0, fx - 4), min(max_xy, fx + 4) + 1, 2):
                    score = _ncc(mask, count, mask_sum, mask_var, _crop_patch(frame, edge, side, x0, y0))
                    if score > best[0]:
                        best = (score, x0, y0)
            _, bx, by = best
            for y0 in range(max(0, by - 2), min(max_xy, by + 2) + 1):
                for x0 in range(max(0, bx - 2), min(max_xy, bx + 2) + 1):
                    score = _ncc(mask, count, mask_sum, mask_var, _crop_patch(frame, edge, side, x0, y0))
                    if score > best[0]:
                        best = (score, x0, y0)
            score, x0, y0 = best
            ox, oy = edge - x0, edge - y0
            if any(abs(ox - px) <= 6 and abs(oy - py) <= 6 for px, py in existing_positions):
                continue
            if score >= TRANSIENT_SEED_THRESHOLD:
                patch = _crop_patch(frame, edge, side, x0, y0)
                if _contrast(patch, core, ring) >= TRANSIENT_MIN_CONTRAST:
                    matches.append((score, name, ox, oy))
    return max(matches) if matches else None


def _track_frame(frame, edge, side, stats, regions, cx, cy, locked):
    mask, count, mask_sum, mask_var = stats
    core, ring = regions
    max_xy = edge - side

    def evaluate(x0, y0):
        patch = _crop_patch(frame, edge, side, x0, y0)
        return _ncc(mask, count, mask_sum, mask_var, patch), patch

    if locked:
        best_score, best_patch = evaluate(cx, cy)
        bx, by = cx, cy
        # Fast hill-climb within +/-2px; most camera pans move <= 1px/frame.
        for _ in range(2):
            improved = False
            for dy in (-1, 0, 1):
                ny = by + dy
                if not (0 <= ny <= max_xy) or abs(ny - cy) > 2:
                    continue
                for dx in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    nx = bx + dx
                    if not (0 <= nx <= max_xy) or abs(nx - cx) > 2:
                        continue
                    score, patch = evaluate(nx, ny)
                    if score > best_score:
                        best_score, best_patch = score, patch
                        bx, by = nx, ny
                        improved = True
            if not improved:
                break
        if best_score < 0.72:
            for dy in range(-4, 5, 2):
                ny = cy + dy
                if not (0 <= ny <= max_xy):
                    continue
                for dx in range(-4, 5, 2):
                    nx = cx + dx
                    if not (0 <= nx <= max_xy):
                        continue
                    score, patch = evaluate(nx, ny)
                    if score > best_score:
                        best_score, best_patch = score, patch
                        bx, by = nx, ny
            rx, ry = bx, by
            for dy in (-1, 0, 1):
                ny = ry + dy
                if not (0 <= ny <= max_xy):
                    continue
                for dx in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    nx = rx + dx
                    if not (0 <= nx <= max_xy):
                        continue
                    score, patch = evaluate(nx, ny)
                    if score > best_score:
                        best_score, best_patch = score, patch
                        bx, by = nx, ny
        if best_score >= TRACK_LOCK_THRESHOLD and _contrast(best_patch, core, ring) >= TRACK_LOCK_CONTRAST:
            return 'lock', bx, by
        # During fade-out, stay anchored at the locked position to avoid drifting onto texture.
        fade_score, fade_patch = evaluate(cx, cy)
        for dy in (-1, 0, 1):
            ny = cy + dy
            if not (0 <= ny <= max_xy):
                continue
            for dx in (-1, 0, 1):
                if dx == 0 and dy == 0:
                    continue
                nx = cx + dx
                if not (0 <= nx <= max_xy):
                    continue
                score, patch = evaluate(nx, ny)
                if score > fade_score:
                    fade_score, fade_patch = score, patch
        if fade_score >= TRACK_FADE_THRESHOLD and _contrast(fade_patch, core, ring) >= TRACK_FADE_CONTRAST:
            return 'fade', cx, cy
        return 'miss', cx, cy

    best_score, best_patch = evaluate(cx, cy)
    bx, by = cx, cy
    for dy in (-1, 0, 1):
        ny = cy + dy
        if not (0 <= ny <= max_xy):
            continue
        for dx in (-1, 0, 1):
            if dx == 0 and dy == 0:
                continue
            nx = cx + dx
            if not (0 <= nx <= max_xy):
                continue
            score, patch = evaluate(nx, ny)
            if score > best_score:
                best_score, best_patch = score, patch
                bx, by = nx, ny
    contrast = _contrast(best_patch, core, ring)
    if best_score >= TRACK_LOCK_THRESHOLD and contrast >= TRACK_LOCK_CONTRAST:
        return 'lock', bx, by
    if best_score >= TRACK_FADE_THRESHOLD and contrast >= TRACK_FADE_CONTRAST:
        return 'fade', cx, cy
    return 'miss', cx, cy


def _quantize_track(points, clip_in, clip_out, frame_dur):
    """Group frame-level (t, ox, oy) points into segments with <= 1px position error."""
    segments = []
    bucket = [points[0]]
    min_ox = max_ox = points[0][1]
    min_oy = max_oy = points[0][2]
    for point in points[1:]:
        _, ox, oy = point
        new_min_ox, new_max_ox = min(min_ox, ox), max(max_ox, ox)
        new_min_oy, new_max_oy = min(min_oy, oy), max(max_oy, oy)
        if new_max_ox - new_min_ox > 2 or new_max_oy - new_min_oy > 2:
            segments.append((bucket[0][0], bucket[-1][0],
                             (min_ox + max_ox) // 2, (min_oy + max_oy) // 2))
            bucket = [point]
            min_ox = max_ox = ox
            min_oy = max_oy = oy
        else:
            bucket.append(point)
            min_ox, max_ox = new_min_ox, new_max_ox
            min_oy, max_oy = new_min_oy, new_max_oy
    segments.append((bucket[0][0], bucket[-1][0],
                     (min_ox + max_ox) // 2, (min_oy + max_oy) // 2))

    # Convert sample times to contiguous half-frame intervals so PTS rounding never misses.
    result = []
    for index, (start_t, end_t, ox, oy) in enumerate(segments):
        if index == 0:
            s0 = clip_in if start_t <= clip_in + 0.5 * frame_dur else max(clip_in, start_t - 0.5 * frame_dur)
        else:
            s0 = (segments[index - 1][1] + start_t) / 2.0
        if index == len(segments) - 1:
            s1 = clip_out if end_t >= clip_out - 1.5 * frame_dur else min(clip_out, end_t + 0.5 * frame_dur)
        else:
            s1 = (end_t + segments[index + 1][0]) / 2.0
        if s1 > s0:
            result.append((s0, s1, ox, oy))
    return result


def _make_tracked_patch(name, segments, clip_in, clip_out):
    if len(segments) == 1:
        s0, s1, ox, oy = segments[0]
        patch = _make_patch(name, ox, oy)
        if s0 > clip_in + 0.15 or s1 < clip_out - 0.15:
            patch['start'] = round(s0, 4)
            patch['end'] = round(s1, 4)
        return patch
    return {
        'template': name,
        'segments': [[round(s0, 4), round(s1, 4), ox, oy] for s0, s1, ox, oy in segments],
    }


def _decode_corner_frame(binary, env, clip, info, existing, scratch, edge, at):
    fps = max(1.0, float(info['fps']))
    repair = removal_filter(existing, info, scratch, source_start=at, source_end=at + 1.0 / fps) if existing else []
    vf = ','.join(repair + [f'crop={edge}:{edge}:iw-{edge}:ih-{edge}'])
    result = subprocess.run([
        binary, '-nostdin', '-v', 'error', '-ss', str(at),
        '-threads', '1', '-i', clip['path'], '-map', f"0:{info['video_index']}",
        '-vf', vf, '-frames:v', '1',
        '-threads', '1', '-pix_fmt', 'gray', '-f', 'rawvideo', 'pipe:1'
    ], capture_output=True, env=env, timeout=20, check=True,
        **platform_compat.subprocess_kwargs())
    return result.stdout if len(result.stdout) == edge * edge else None


def _track_sparkle(binary, env, clip, info, existing, scratch, edge, seed_t, name, seed_ox, seed_oy):
    fps = max(1.0, float(info['fps']))
    frame_dur = 1.0 / fps
    clip_in = float(clip.get('in', 0.0))
    clip_out = float(clip['out'])
    side = TEMPLATES[name][0]
    stats = _template_stats(name)
    regions = _template_regions(name)
    frame_size = edge * edge
    max_gap = max(6, round(0.25 * fps))

    # Forward streaming pass from seed_t to clip_out (O(1) memory, stops early on disappearance).
    forward = []
    forward_fade_tail = 0
    span = max(frame_dur, clip_out - seed_t)
    repair = removal_filter(existing, info, scratch, source_start=seed_t, source_end=clip_out) if existing else []
    vf = ','.join(repair + [f'crop={edge}:{edge}:iw-{edge}:ih-{edge}'])
    proc = subprocess.Popen([
        binary, '-nostdin', '-v', 'error', '-ss', str(seed_t), '-t', str(span),
        '-threads', '1', '-i', clip['path'], '-map', f"0:{info['video_index']}",
        '-vf', vf, '-threads', '1', '-pix_fmt', 'gray', '-f', 'rawvideo', 'pipe:1'
    ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        **platform_compat.subprocess_kwargs())
    try:
        cx, cy = edge - seed_ox, edge - seed_oy
        locked = True
        misses = 0
        pending = []
        frame_index = 0
        while True:
            buf = proc.stdout.read(frame_size)
            if len(buf) < frame_size:
                break
            at = seed_t + frame_index * frame_dur
            frame_index += 1
            state, nx, ny = _track_frame(buf, edge, side, stats, regions, cx, cy, locked)
            if state == 'lock':
                cx, cy = nx, ny
                locked = True
                if pending:
                    forward.extend(pending)
                    pending.clear()
                forward.append((at, edge - cx, edge - cy))
                misses = 0
                forward_fade_tail = 0
            elif state == 'fade':
                locked = False
                if pending:
                    forward.extend(pending)
                    pending.clear()
                forward.append((at, edge - cx, edge - cy))
                misses = 0
                forward_fade_tail += 1
            else:
                if not forward:
                    # Seed frame itself must always be covered.
                    forward.append((at, edge - cx, edge - cy))
                    misses = 1
                else:
                    misses += 1
                    pending.append((at, edge - cx, edge - cy))
                if misses >= max_gap:
                    break
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    if not forward:
        forward.append((seed_t, seed_ox, seed_oy))
    if forward_fade_tail >= 2:
        # Gradual AI dissolve leaves a faint remnant for a few frames past the fade threshold.
        pad = min(round(0.25 * fps), forward_fade_tail + 2)
        last_t, last_ox, last_oy = forward[-1]
        for step in range(1, pad + 1):
            t_pad = last_t + step * frame_dur
            if t_pad <= clip_out:
                forward.append((t_pad, last_ox, last_oy))

    # Backward chunked pass only when the seed wasn't already at clip_in.
    backward = []
    if seed_t > clip_in + 0.5 * frame_dur:
        cx, cy = edge - seed_ox, edge - seed_oy
        locked = True
        misses = 0
        pending = []
        backward_fade_tail = 0
        chunk_end = seed_t
        while chunk_end > clip_in + 1e-4 and misses < max_gap:
            chunk_start = max(clip_in, chunk_end - 5.0)
            chunk_repair = (removal_filter(existing, info, scratch, source_start=chunk_start, source_end=chunk_end)
                            if existing else [])
            chunk_vf = ','.join(chunk_repair + [f'crop={edge}:{edge}:iw-{edge}:ih-{edge}'])
            result = subprocess.run([
                binary, '-nostdin', '-v', 'error', '-ss', str(chunk_start), '-t', str(chunk_end - chunk_start),
                '-threads', '1', '-i', clip['path'], '-map', f"0:{info['video_index']}",
                '-vf', chunk_vf, '-threads', '1', '-pix_fmt', 'gray', '-f', 'rawvideo', 'pipe:1'
            ], capture_output=True, env=env, timeout=30, check=True,
                **platform_compat.subprocess_kwargs())
            data = result.stdout
            count_frames = len(data) // frame_size
            if count_frames == 0:
                break
            for idx in range(count_frames - 1, -1, -1):
                buf = data[idx * frame_size:(idx + 1) * frame_size]
                at = chunk_start + idx * frame_dur
                if at >= seed_t - 0.5 * frame_dur:
                    continue
                state, nx, ny = _track_frame(buf, edge, side, stats, regions, cx, cy, locked)
                if state == 'lock':
                    cx, cy = nx, ny
                    locked = True
                    if pending:
                        backward.extend(pending)
                        pending.clear()
                    backward.append((at, edge - cx, edge - cy))
                    misses = 0
                    backward_fade_tail = 0
                elif state == 'fade':
                    locked = False
                    if pending:
                        backward.extend(pending)
                        pending.clear()
                    backward.append((at, edge - cx, edge - cy))
                    misses = 0
                    backward_fade_tail += 1
                else:
                    misses += 1
                    pending.append((at, edge - cx, edge - cy))
                    if misses >= max_gap:
                        break
            chunk_end = chunk_start
        if backward and backward_fade_tail >= 2:
            pad = min(round(0.25 * fps), backward_fade_tail + 2)
            first_t, first_ox, first_oy = backward[-1]
            for step in range(1, pad + 1):
                t_pad = first_t - step * frame_dur
                if t_pad >= clip_in:
                    backward.append((t_pad, first_ox, first_oy))
        backward.reverse()

    points = backward + forward
    segments = _quantize_track(points, clip_in, clip_out, frame_dur)
    return _make_tracked_patch(name, segments, clip_in, clip_out)


def detect(clip):
    from . import engine
    info = engine.probe(clip['path'])
    templates = [name for name, (_, short, _) in TEMPLATES.items()
                 if _matches_size(info['width'], info['height'], short)]
    if not templates:
        return None
    short = TEMPLATES[templates[0]][1]
    edge = CORNER_EDGE[short]
    binary, env = engine._tool('ffmpeg')
    existing = patches(clip.get('sparkle_patch'))
    static_existing = _static_existing_positions(existing)
    clip_in = float(clip.get('in', 0.0))
    clip_out = float(clip['out'])
    fps = max(1.0, float(info['fps']))
    sample_times = [
        clip_in + fraction * max(0.0, clip_out - clip_in - 1.0 / fps)
        for fraction in (.1, .5, .85)
    ]
    samples = []
    with tempfile.TemporaryDirectory(prefix='clipcanvas-sparkle-') as scratch:
        for at in sample_times:
            frame = _decode_corner_frame(binary, env, clip, info, existing, scratch, edge, at)
            if frame is not None:
                samples.append((at, frame))
        if not samples:
            return None
        frames = [frame for _, frame in samples]
        if len(frames) >= 2:
            scores = {}
            for name in templates:
                side, _, offsets = TEMPLATES[name]
                mask, count, mask_sum, mask_var = _template_stats(name)
                for offset in offsets:
                    if any(abs(offset - px) <= 6 and abs(offset - py) <= 6 for px, py in static_existing):
                        continue
                    x0 = edge - offset
                    values = [_ncc(mask, count, mask_sum, mask_var, _crop_patch(frame, edge, side, x0, x0))
                              for frame in frames]
                    scores[(name, offset)] = values
            matches = [(median(values), name, offset, values)
                       for (name, offset), values in scores.items()
                       if sum(value >= .6 for value in values) >= 2]
            static_match = None
            if matches:
                exact_score, name, offset, values = max(matches)
                static_match = (exact_score, name, offset, offset, values)
                if exact_score < 0.78:
                    shifted = _detect_shifted(frames, edge, templates, static_existing)
                    if shifted and shifted[0] > exact_score + 0.08:
                        static_match = shifted
            else:
                shifted = _detect_shifted(frames, edge, templates, static_existing)
                if shifted:
                    static_match = shifted
            if static_match:
                _, name, ox, oy, values = static_match
                if min(values) >= 0.45:
                    return _make_patch(name, ox, oy)
                # One sample missed the sparkle: track it to see whether it vanished partway through.
                best_idx = max(range(len(values)), key=values.__getitem__)
                return _track_sparkle(binary, env, clip, info, existing, scratch, edge,
                                      samples[best_idx][0], name, ox, oy)

        # Fallback: detect transient (disappearing) or drifting sparkles starting from frame 0 or sampled frames.
        probe_list = []
        if clip_in < samples[0][0] - 0.5 / fps:
            first_frame = _decode_corner_frame(binary, env, clip, info, existing, scratch, edge, clip_in)
            if first_frame is not None:
                probe_list.append((clip_in, first_frame))
        probe_list.extend(samples)
        for at, frame in probe_list:
            seed = _find_in_frame(frame, edge, templates, _existing_positions_at(existing, at))
            if seed:
                _, name, ox, oy = seed
                return _track_sparkle(binary, env, clip, info, existing, scratch, edge,
                                      at, name, ox, oy)
        return None


def _write_mask(path, width, height, entries, dilation):
    if path.exists():
        return
    mask = bytearray(width * height)
    deltas = range(-dilation, dilation + 1)
    for name, side, ox, oy in entries:
        x0, y0 = width - ox, height - oy
        template = _template(name)
        for i, alpha in enumerate(template):
            if alpha >= 4:
                y, x = divmod(i, side)
                for dy in deltas:
                    yy = y0 + y + dy
                    if 0 <= yy < height:
                        row_start = yy * width
                        for dx in deltas:
                            xx = x0 + x + dx
                            if 0 <= xx < width:
                                mask[row_start + xx] = 255
    path.write_bytes(f'P5\n{width} {height}\n255\n'.encode() + mask)


def removal_filter(patch, metadata, scratch, source_start=0.0, source_end=None):
    """Inpaint only the template silhouette(s) before applying picture transforms."""
    validate(patch)
    width, height = metadata['width'], metadata['height']
    static_entries = []
    timed_segments = []
    for item in patches(patch):
        name = item['template']
        side, short, _ = TEMPLATES[name]
        if not _matches_size(width, height, short):
            continue
        if 'segments' in item:
            for s0, s1, ox, oy in item['segments']:
                timed_segments.append((name, side, ox, oy, float(s0), float(s1), 2))
        elif 'start' in item:
            ox, oy = _offsets(item)
            timed_segments.append((name, side, ox, oy, float(item['start']), float(item['end']), 1))
        else:
            ox, oy = _offsets(item)
            static_entries.append((name, side, ox, oy))

    from .color_grading import filter_path
    filters = []
    if static_entries:
        key = '_'.join(sorted(f'{name}-{ox}' if ox == oy else f'{name}-{ox}x{oy}'
                              for name, _, ox, oy in static_entries))
        path = Path(scratch) / f'sparkle-{width}-{height}-{key}.pgm'
        _write_mask(path, width, height, static_entries, dilation=1)
        filters.append('removelogo=filename=' + filter_path(path))

    for name, side, ox, oy, s0, s1, dilation in timed_segments:
        if source_end is not None:
            if s1 <= source_start + 1e-4 or s0 >= source_end - 1e-4:
                continue
        elif s1 <= source_start + 1e-4:
            continue
        rel_start = s0 - source_start
        rel_end = s1 - source_start
        covers_start = rel_start <= 1e-4
        covers_end = source_end is not None and s1 >= source_end - 1e-4
        pos_key = f'{name}-{ox}' if ox == oy else f'{name}-{ox}x{oy}'
        path = Path(scratch) / f'sparkle-{width}-{height}-{pos_key}-d{dilation}.pgm'
        _write_mask(path, width, height, [(name, side, ox, oy)], dilation=dilation)
        spec = 'removelogo=filename=' + filter_path(path)
        if covers_start and covers_end:
            filters.append(spec)
        elif covers_start:
            filters.append(f"{spec}:enable='lt(t,{rel_end:.4f})'")
        elif covers_end:
            filters.append(f"{spec}:enable='gte(t,{rel_start:.4f})'")
        else:
            filters.append(f"{spec}:enable='gte(t,{rel_start:.4f})*lt(t,{rel_end:.4f})'")
    return filters


def validate_region(region):
    """Validate normalized left, top, right and bottom source coordinates."""
    if (not isinstance(region, (list, tuple)) or len(region) != 4 or
            any(type(v) not in (int, float) or not 0 <= v <= 1 for v in region) or
            region[0] >= region[2] or region[1] >= region[3]):
        raise ValueError('Select a rectangular watermark region inside the source frame.')


def region_filters(region, metadata):
    """Interpolate from the edges of the marked source rectangle."""
    from math import floor, ceil
    validate_region(region)
    width, height = metadata['width'], metadata['height']
    left, top, right, bottom = region
    x, y = floor(left * width), floor(top * height)
    w, h = ceil(right * width) - x, ceil(bottom * height) - y
    # delogo needs a sampling border. Extend edge pixels for marks that
    # touch the frame, then restore the exact input dimensions.
    border = x < 2 or y < 2 or x+w > width-2 or y+h > height-2
    offset = 2 if border else 0
    repair = f'delogo=x={x+offset}:y={y+offset}:w={w}:h={h}'
    if border:
        return ['pad=iw+4:ih+4:2:2', 'fillborders=2:2:2:2:smear', repair,
                f'crop={width}:{height}:2:2:exact=1']
    return [repair]


def _region_pixel_box(region, width, height):
    from math import floor, ceil
    left, top, right, bottom = region
    x = max(0, min(width - 1, floor(left * width)))
    y = max(0, min(height - 1, floor(top * height)))
    w = max(1, min(width - x, ceil(right * width) - x))
    h = max(1, min(height - y, ceil(bottom * height) - y))
    return x, y, w, h


def _magic_roi_params(region, width, height, feather=None):
    x, y, w, h = _region_pixel_box(region, width, height)
    pad = max(84, round(max(w, h) * 1.25))
    rx0, ry0 = max(0, x - pad), max(0, y - pad)
    rx1, ry1 = min(width, x + w + pad), min(height, y + h + pad)
    roi_w, roi_h = rx1 - rx0, ry1 - ry0
    bx, by = x - rx0, y - ry0
    if feather is None:
        feather = max(4, min(14, min(w, h) // 7))
    feather = int(max(0, min(64, feather)))
    touch_flags = (
        (1 if x == 0 else 0) |
        (2 if y == 0 else 0) |
        (4 if x + w >= width else 0) |
        (8 if y + h >= height else 0)
    )
    return x, y, w, h, rx0, ry0, rx1, ry1, roi_w, roi_h, bx, by, feather, touch_flags


def magic_cache_dir():
    return platform_compat.cache_dir() / 'magic-fill-v1'


def _magic_lib_filename():
    return '_magic_fill.dll' if os.name == 'nt' else '_magic_fill.so'


def _prune_magic_cache(max_files=128, max_bytes=1024 * 1024 * 1024):
    folder = magic_cache_dir()
    if not folder.is_dir():
        return
    entries = []
    total = 0
    for item in folder.iterdir():
        if item.suffix != '.mkv' or item.name.startswith('.'):
            continue
        try:
            st = item.stat()
        except OSError:
            continue
        entries.append((st.st_mtime_ns, st.st_size, item))
        total += st.st_size
    if len(entries) <= max_files and total <= max_bytes:
        return
    entries.sort(key=lambda row: row[0])
    remaining = len(entries)
    for _, size, item in entries:
        if remaining <= max_files and total <= max_bytes:
            break
        try:
            item.unlink()
            total -= size
            remaining -= 1
        except OSError:
            pass


import threading as _threading
_magic_lib_lock = _threading.Lock()
_magic_lib_loaded = False
_magic_lib_handle = None


def _bind_magic_lib(lib):
    import ctypes
    lib.mf_create.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    ]
    lib.mf_create.restype = ctypes.c_void_p
    lib.mf_process_frame.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    lib.mf_process_frame.restype = ctypes.c_int
    lib.mf_destroy.argtypes = [ctypes.c_void_p]
    lib.mf_destroy.restype = None
    return lib


def _load_cdll(path):
    """Load a native shared library, searching bundled Windows bin dirs if needed."""
    import contextlib
    import ctypes
    if os.name != 'nt':
        return ctypes.CDLL(str(path))
    try:
        return ctypes.CDLL(str(path))
    except OSError:
        with contextlib.ExitStack() as stack:
            add_dll_dir = getattr(os, 'add_dll_directory', None)
            if add_dll_dir is not None:
                for folder in [Path(path).resolve().parent, *platform_compat.bundled_bin_dirs()]:
                    if folder.is_dir():
                        try:
                            stack.enter_context(add_dll_dir(str(folder)))
                        except OSError:
                            pass
            return ctypes.CDLL(str(path), winmode=0)


def _load_magic_lib():
    """Load the native C temporal PatchMatch shared library (compiling on demand if needed)."""
    global _magic_lib_loaded, _magic_lib_handle
    with _magic_lib_lock:
        if _magic_lib_loaded:
            return _magic_lib_handle
        import os
        import shutil
        _magic_lib_loaded = True
        lib_name = _magic_lib_filename()
        bundled = Path(__file__).with_name(lib_name)
        if bundled.is_file():
            try:
                _magic_lib_handle = _bind_magic_lib(_load_cdll(bundled))
                return _magic_lib_handle
            except OSError:
                pass
        source = Path(__file__).with_name('magic_fill.c')
        cached = magic_cache_dir() / lib_name
        if cached.is_file() and (not source.is_file() or cached.stat().st_mtime_ns >= source.stat().st_mtime_ns):
            try:
                _magic_lib_handle = _bind_magic_lib(_load_cdll(cached))
                return _magic_lib_handle
            except OSError:
                pass
        cc = shutil.which('gcc') or shutil.which('cc')
        if cc and source.is_file():
            try:
                folder = magic_cache_dir()
                folder.mkdir(parents=True, exist_ok=True)
                suffix = '.dll' if os.name == 'nt' else '.so'
                fd, tmp_name = tempfile.mkstemp(prefix='.magic-fill-', suffix=suffix, dir=folder)
                os.close(fd)
                tmp_path = Path(tmp_name)
                try:
                    compile_cmd = [cc, '-O3', '-ffast-math']
                    compile_cmd.append('-static-libgcc' if os.name == 'nt' else '-fPIC')
                    compile_cmd.extend(['-shared', '-o', str(tmp_path), str(source), '-lm'])
                    subprocess.run(
                        compile_cmd,
                        capture_output=True, timeout=60, check=True,
                        **platform_compat.subprocess_kwargs(),
                    )
                    os.replace(tmp_path, cached)
                    _magic_lib_handle = _bind_magic_lib(_load_cdll(cached))
                    return _magic_lib_handle
                finally:
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
            except Exception:
                pass
        return None


def _magic_cache_path(path, x, y, w, h, k0, k1, feather, fps):
    import hashlib
    import json
    source = Path(path).resolve()
    st = source.stat()
    payload = [
        str(source), st.st_size, st.st_mtime_ns,
        int(x), int(y), int(w), int(h),
        int(k0), int(k1), int(feather), round(float(fps), 4),
        'temporal-v1',
    ]
    digest = hashlib.sha256(json.dumps(payload).encode('utf-8')).hexdigest()[:24]
    return magic_cache_dir() / f'{digest}.mkv'


def _read_exact(stream, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = stream.read(size - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def preview_magic_frame(path, region, at=0.0, metadata=None, feather=None):
    """Run fast 1-frame native Magic Fill on a single decoded ROI (~120 ms)."""
    import ctypes
    from . import engine

    validate_region(region)
    lib = _load_magic_lib()
    if lib is None:
        return None
    meta = metadata if metadata is not None else engine.probe(path)
    width, height = int(meta['width']), int(meta['height'])
    x, y, w, h, rx0, ry0, _, _, roi_w, roi_h, bx, by, eff_feather, touch_flags = _magic_roi_params(
        region, width, height, feather=feather
    )
    binary, env = engine._tool('ffmpeg')
    seek = max(0.0, min(float(at), max(0.0, float(meta.get('duration', 0.0)) - 0.04)))
    result = subprocess.run([
        binary, '-nostdin', '-v', 'error', '-ss', f'{seek:.6f}',
        '-threads', '1', '-i', str(Path(path).resolve()),
        '-map', f"0:{meta['video_index']}",
        '-vf', f'crop={roi_w}:{roi_h}:{rx0}:{ry0}:exact=1',
        '-frames:v', '1', '-threads', '1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1',
    ], capture_output=True, env=env, timeout=30, check=True,
        **platform_compat.subprocess_kwargs())
    if len(result.stdout) != roi_w * roi_h * 3:
        raise ValueError('Could not decode the source frame for Magic Fill preview.')

    ctx = lib.mf_create(roi_w, roi_h, bx, by, w, h, eff_feather, touch_flags)
    if not ctx:
        raise RuntimeError('Could not initialize native Magic Fill.')
    try:
        out = (ctypes.c_ubyte * (w * h * 4))()
        rc = lib.mf_process_frame(ctx, ctypes.c_char_p(result.stdout), out)
        if rc != 0:
            raise RuntimeError('Native Magic Fill preview failed.')
        return x, y, w, h, bytes(out)
    finally:
        lib.mf_destroy(ctx)


def preview_magic_overlay_filter(path, region, at, metadata, scratch, prefix='wmprev_', feather=None):
    """Build a 1-frame FFmpeg overlay filter for instant Magic Fill dialog preview."""
    from .color_grading import filter_path
    preview = preview_magic_frame(path, region, at=at, metadata=metadata, feather=feather)
    if preview is None:
        magic = solve_magic_region(path, region, at=at, metadata=metadata, feather=feather)
        return magic_region_filters(magic, metadata, scratch, prefix=prefix)
    x, y, w, h, rgba = preview
    pam = Path(scratch) / f'{prefix}patch.pam'
    header = f'P7\nWIDTH {w}\nHEIGHT {h}\nDEPTH 4\nMAXVAL 255\nTUPLTYPE RGB_ALPHA\nENDHDR\n'.encode('ascii')
    pam.write_bytes(header + rgba)
    p = prefix
    return [(
        f"null[{p}b];"
        f"movie={filter_path(pam)}[{p}pt];"
        f"[{p}b][{p}pt]overlay={x}:{y}:eof_action=repeat:shortest=0"
    )]


def bake_magic_region(path, region, bake_start=0.0, bake_end=None, metadata=None,
                      feather=None, progress=None, cancel=None):
    """Bake per-frame temporal PatchMatch RGBA patches into a tiny lossless FFV1 cache."""
    import ctypes
    import math
    import os
    from . import engine

    validate_region(region)
    meta = metadata if metadata is not None else engine.probe(path)
    lib = _load_magic_lib()
    if lib is None:
        return solve_magic_region(path, region, at=bake_start, metadata=meta, feather=feather)

    width, height = int(meta['width']), int(meta['height'])
    fps = float(meta.get('fps') or 30.0)
    if not isfinite(fps) or fps <= 0:
        fps = 30.0
    duration = float(meta.get('duration') or 0.0)
    start_s = max(0.0, float(bake_start))
    end_s = float(duration if bake_end is None else bake_end)
    if duration > 0:
        start_s = min(start_s, max(0.0, duration - 1.0 / fps))
        end_s = min(duration, max(start_s + 1.0 / fps, end_s))
    else:
        end_s = max(start_s + 1.0 / fps, end_s)

    k0 = max(0, math.floor(start_s * fps))
    k1 = max(k0 + 1, math.ceil(end_s * fps))
    expected_frames = max(1, k1 - k0)
    actual_start = k0 / fps
    actual_end = min(duration, k1 / fps) if duration > 0 else k1 / fps

    x, y, w, h, rx0, ry0, _, _, roi_w, roi_h, bx, by, eff_feather, touch_flags = _magic_roi_params(
        region, width, height, feather=feather
    )
    target = _magic_cache_path(path, x, y, w, h, k0, k1, eff_feather, fps)
    magic = {
        'mode': 'temporal',
        'region': [float(v) for v in region],
        'size': [width, height],
        'bake_start': float(actual_start),
        'bake_end': float(actual_end),
        'fps': float(fps),
        'feather': int(eff_feather),
    }
    validate_magic_region(magic)

    if target.is_file() and target.stat().st_size > 0:
        if progress is not None:
            progress(expected_frames, expected_frames)
        return magic

    folder = magic_cache_dir()
    folder.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.magic-patch-', suffix='.mkv', dir=folder)
    os.close(fd)
    tmp_path = Path(tmp_name)

    binary, env = engine._tool('ffmpeg')
    seek_bake = 0.0 if k0 == 0 else max(0.0, (k0 - 0.1) / fps)
    bake_dur = (k1 - k0 + 0.5) / fps
    dec_cmd = [
        binary, '-nostdin', '-v', 'error',
        '-ss', f'{seek_bake:.6f}', '-t', f'{bake_dur:.6f}',
        '-threads', '1', '-i', str(Path(path).resolve()),
        '-map', f"0:{meta['video_index']}",
        '-fps_mode', 'passthrough',
        '-vf', f'crop={roi_w}:{roi_h}:{rx0}:{ry0}:exact=1',
        '-frames:v', str(expected_frames),
        '-threads', '1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1',
    ]
    enc_cmd = [
        binary, '-nostdin', '-v', 'error', '-y',
        '-f', 'rawvideo', '-pix_fmt', 'rgba', '-s', f'{w}x{h}', '-r', f'{fps:.8g}',
        '-i', 'pipe:0',
        '-c:v', 'ffv1', '-level', '3', '-g', '1', '-pix_fmt', 'yuva444p',
        '-threads', '1', str(tmp_path),
    ]

    ctx = lib.mf_create(roi_w, roi_h, bx, by, w, h, eff_feather, touch_flags)
    if not ctx:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise RuntimeError('Could not initialize native Magic Fill.')

    dec = enc = None
    done = 0
    frame_bytes = roi_w * roi_h * 3
    out_buf = (ctypes.c_ubyte * (w * h * 4))()
    try:
        if cancel is not None and cancel.is_set():
            raise engine.RenderCancelled('Magic Fill baking cancelled.')
        dec = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                               **platform_compat.subprocess_kwargs())
        enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                               **platform_compat.subprocess_kwargs())
        if progress is not None:
            progress(0, expected_frames)
        while done < expected_frames:
            if cancel is not None and cancel.is_set():
                raise engine.RenderCancelled('Magic Fill baking cancelled.')
            raw = _read_exact(dec.stdout, frame_bytes)
            if len(raw) < frame_bytes:
                break
            if cancel is not None and cancel.is_set():
                raise engine.RenderCancelled('Magic Fill baking cancelled.')
            rc = lib.mf_process_frame(ctx, ctypes.c_char_p(raw), out_buf)
            if rc != 0:
                raise RuntimeError('Native Magic Fill failed on a video frame.')
            enc.stdin.write(memoryview(out_buf))
            done += 1
            if progress is not None:
                progress(done, expected_frames)
        enc.stdin.close()
        enc.stdin = None
        _, enc_err = enc.communicate(timeout=30)
        _, dec_err = dec.communicate(timeout=30)
        if cancel is not None and cancel.is_set():
            raise engine.RenderCancelled('Magic Fill baking cancelled.')
        if done == 0:
            raise ValueError('Could not decode frames for temporal Magic Fill.')
        if enc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            detail = (enc_err or b'').decode('utf-8', 'replace')[-400:]
            raise RuntimeError(f'Could not encode Magic Fill patch cache: {detail}')
        os.replace(tmp_path, target)
        _prune_magic_cache()
        return magic
    finally:
        lib.mf_destroy(ctx)
        for proc in (dec, enc):
            if proc is None:
                continue
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if pipe and not pipe.closed:
                        pipe.close()
                except OSError:
                    pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _solve_coherent_offsets(rgb_bytes, roi_w, roi_h, bx, by, bw, bh):
    """Compute a spatially coherent coarse offset grid via PatchMatch.

    Operates in pure Python stdlib on a compact coarse grid (~24-28 cells on
    the longer watermark edge) so solving takes ~0.5-1.5 s while preserving
    crisp 1:1 native video grain when expanded into FFmpeg's C `remap` filter.
    """
    import math
    import random

    scale = max(2, math.ceil(max(bw, bh) / 28))
    gw = max(8, roi_w // scale)
    gh = max(8, roi_h // scale)
    while (gw < 12 or gh < 12) and scale > 1:
        scale -= 1
        gw = max(1, roi_w // scale)
        gh = max(1, roi_h // scale)

    g_r = [0.0] * (gw * gh)
    g_g = [0.0] * (gw * gh)
    g_b = [0.0] * (gw * gh)
    g_mask = bytearray(gw * gh)

    mbx0 = max(0, bx // scale)
    mby0 = max(0, by // scale)
    mbx1 = min(gw, max(mbx0 + 1, math.ceil((bx + bw) / scale)))
    mby1 = min(gh, max(mby0 + 1, math.ceil((by + bh) / scale)))

    for cy in range(gh):
        sy0 = cy * scale
        sy1 = min(roi_h, sy0 + scale)
        row_out = cy * gw
        for cx in range(gw):
            sx0 = cx * scale
            sx1 = min(roi_w, sx0 + scale)
            sr = sg = sb = cnt = 0
            for sy in range(sy0, sy1):
                base = sy * roi_w * 3
                for sx in range(sx0, sx1):
                    i = base + sx * 3
                    sr += rgb_bytes[i]
                    sg += rgb_bytes[i + 1]
                    sb += rgb_bytes[i + 2]
                    cnt += 1
            k = row_out + cx
            inv = 1.0 / max(1, cnt)
            g_r[k] = sr * inv
            g_g[k] = sg * inv
            g_b[k] = sb * inv
            if mbx0 <= cx < mbx1 and mby0 <= cy < mby1:
                g_mask[k] = 1

    # Smooth Laplace initialization inside the coarse hole.
    for _ in range(70):
        for cy in range(mby0, mby1):
            row = cy * gw
            for cx in range(mbx0, mbx1):
                k = row + cx
                if not g_mask[k]:
                    continue
                sr = sg = sb = 0.0
                n = 0
                if cx > 0:
                    sr += g_r[k - 1]; sg += g_g[k - 1]; sb += g_b[k - 1]; n += 1
                if cx + 1 < gw:
                    sr += g_r[k + 1]; sg += g_g[k + 1]; sb += g_b[k + 1]; n += 1
                if cy > 0:
                    sr += g_r[k - gw]; sg += g_g[k - gw]; sb += g_b[k - gw]; n += 1
                if cy + 1 < gh:
                    sr += g_r[k + gw]; sg += g_g[k + gw]; sb += g_b[k + gw]; n += 1
                if n:
                    inv = 1.0 / n
                    g_r[k] = sr * inv
                    g_g[k] = sg * inv
                    g_b[k] = sb * inv

    half = min(4, max(1, (min(gw, gh) - 1) // 4))
    valid_src = bytearray(gw * gh)
    valid_list = []

    def collect_valid(margin):
        valid_src[:] = bytes(gw * gh)
        valid_list.clear()
        for cy in range(half, gh - half):
            for cx in range(half, gw - half):
                if (cx + half + margin > mbx0 and cx - half - margin < mbx1 and
                        cy + half + margin > mby0 and cy - half - margin < mby1):
                    continue
                valid_src[cy * gw + cx] = 1
                valid_list.append((cx, cy))

    collect_valid(1)
    if not valid_list:
        collect_valid(0)
    if not valid_list:
        # Fallback for an almost full-frame selection: allow any unmasked center.
        half = 1
        for cy in range(1, gh - 1):
            for cx in range(1, gw - 1):
                if not g_mask[cy * gw + cx]:
                    valid_src[cy * gw + cx] = 1
                    valid_list.append((cx, cy))

    hw, hh = mbx1 - mbx0, mby1 - mby0
    if not valid_list:
        return scale, mbx0, mby0, hw, hh, [0] * (hw * hh), [0] * (hw * hh)

    p_offsets = []
    sigma = max(1.0, half * 0.7)
    for dy in range(-half, half + 1):
        for dx in range(-half, half + 1):
            w = math.exp(-(dx * dx + dy * dy) / (2.0 * sigma * sigma))
            p_offsets.append((dx, dy, w))

    t_x0 = max(half, mbx0 - half)
    t_y0 = max(half, mby0 - half)
    t_x1 = min(gw - 1 - half, mbx1 - 1 + half)
    t_y1 = min(gh - 1 - half, mby1 - 1 + half)

    rng = random.Random(0xC11DCA5E ^ (gw * 73856093) ^ (gh * 19349663))
    nnx = [0] * (gw * gh)
    nny = [0] * (gw * gh)
    nnd = [1e18] * (gw * gh)
    n_valid = len(valid_list)

    for cy in range(t_y0, t_y1 + 1):
        row = cy * gw
        for cx in range(t_x0, t_x1 + 1):
            sx, sy = valid_list[rng.randrange(n_valid)]
            nnx[row + cx] = sx
            nny[row + cx] = sy

    def patch_dist(tx, ty, sx, sy):
        total = 0.0
        for dx, dy, pw in p_offsets:
            tk = (ty + dy) * gw + (tx + dx)
            sk = (sy + dy) * gw + (sx + dx)
            dr = g_r[tk] - g_r[sk]
            dg = g_g[tk] - g_g[sk]
            db = g_b[tk] - g_b[sk]
            mw = 1.0 if g_mask[tk] else 3.5
            total += (dr * dr + dg * dg + db * db) * pw * mw
        return total + math.hypot(sx - tx, sy - ty) * 6.0

    for _ in range(4):
        for cy in range(t_y0, t_y1 + 1):
            row = cy * gw
            for cx in range(t_x0, t_x1 + 1):
                k = row + cx
                nnd[k] = patch_dist(cx, cy, nnx[k], nny[k])

        for pm in range(4):
            rev = bool(pm & 1)
            ys = range(t_y1, t_y0 - 1, -1) if rev else range(t_y0, t_y1 + 1)
            xs = range(t_x1, t_x0 - 1, -1) if rev else range(t_x0, t_x1 + 1)
            step = -1 if rev else 1
            for cy in ys:
                row = cy * gw
                for cx in xs:
                    k = row + cx
                    bx_, by_, bd = nnx[k], nny[k], nnd[k]
                    nx = cx - step
                    if t_x0 <= nx <= t_x1:
                        nk = row + nx
                        sx, sy = nnx[nk] + step, nny[nk]
                        if half <= sx < gw - half and half <= sy < gh - half and valid_src[sy * gw + sx]:
                            d = patch_dist(cx, cy, sx, sy)
                            if d < bd:
                                bd, bx_, by_ = d, sx, sy
                    ny = cy - step
                    if t_y0 <= ny <= t_y1:
                        nk = ny * gw + cx
                        sx, sy = nnx[nk], nny[nk] + step
                        if half <= sx < gw - half and half <= sy < gh - half and valid_src[sy * gw + sx]:
                            d = patch_dist(cx, cy, sx, sy)
                            if d < bd:
                                bd, bx_, by_ = d, sx, sy
                    radius = max(gw, gh) * 0.45
                    while radius >= 1.0:
                        sx = round(bx_ + (rng.random() * 2.0 - 1.0) * radius)
                        sy = round(by_ + (rng.random() * 2.0 - 1.0) * radius)
                        if half <= sx < gw - half and half <= sy < gh - half and valid_src[sy * gw + sx]:
                            d = patch_dist(cx, cy, sx, sy)
                            if d < bd:
                                bd, bx_, by_ = d, sx, sy
                        radius *= 0.5
                    nnx[k], nny[k], nnd[k] = bx_, by_, bd

        acc_r = [0.0] * (gw * gh)
        acc_g = [0.0] * (gw * gh)
        acc_b = [0.0] * (gw * gh)
        acc_w = [0.0] * (gw * gh)
        for cy in range(t_y0, t_y1 + 1):
            row = cy * gw
            for cx in range(t_x0, t_x1 + 1):
                k = row + cx
                sx, sy = nnx[k], nny[k]
                sim = 1.0 / (1.0 + nnd[k] * 0.0008)
                for dx, dy, pw in p_offsets:
                    tk = (cy + dy) * gw + (cx + dx)
                    if not g_mask[tk]:
                        continue
                    sk = (sy + dy) * gw + (sx + dx)
                    w = sim * pw
                    acc_r[tk] += g_r[sk] * w
                    acc_g[tk] += g_g[sk] * w
                    acc_b[tk] += g_b[sk] * w
                    acc_w[tk] += w
        for cy in range(mby0, mby1):
            row = cy * gw
            for cx in range(mbx0, mbx1):
                k = row + cx
                if g_mask[k] and acc_w[k] > 0:
                    inv = 1.0 / acc_w[k]
                    g_r[k] = acc_r[k] * inv
                    g_g[k] = acc_g[k] * inv
                    g_b[k] = acc_b[k] * inv

    odx = [0] * (hw * hh)
    ody = [0] * (hw * hh)
    for ly in range(hh):
        cy = max(t_y0, min(t_y1, mby0 + ly))
        for lx in range(hw):
            cx = max(t_x0, min(t_x1, mbx0 + lx))
            k = cy * gw + cx
            odx[ly * hw + lx] = nnx[k] - cx
            ody[ly * hw + lx] = nny[k] - cy

    # Smooth isolated offset speckles so adjacent pixels copy contiguous grain.
    for _ in range(3):
        ndx = list(odx)
        ndy = list(ody)
        for ly in range(hh):
            for lx in range(hw):
                counts = {}
                for dy in (-1, 0, 1):
                    ny = ly + dy
                    if not (0 <= ny < hh):
                        continue
                    for dx in (-1, 0, 1):
                        nx = lx + dx
                        if not (0 <= nx < hw):
                            continue
                        pair = (odx[ny * hw + nx], ody[ny * hw + nx])
                        counts[pair] = counts.get(pair, 0) + (2 if dx == 0 and dy == 0 else 1)
                best_pair = max(counts.items(), key=lambda kv: kv[1])[0]
                cx = mbx0 + lx + best_pair[0]
                cy = mby0 + ly + best_pair[1]
                if 0 <= cx < gw and 0 <= cy < gh and not (mbx0 <= cx < mbx1 and mby0 <= cy < mby1):
                    ndx[ly * hw + lx], ndy[ly * hw + lx] = best_pair
        odx, ody = ndx, ndy

    return scale, mbx0, mby0, hw, hh, odx, ody


def solve_magic_region(path, region, at=0.0, metadata=None, feather=None):
    """Build a reusable Magic Fill coordinate map from one decoded source frame."""
    import base64
    import struct
    import zlib
    from . import engine

    validate_region(region)
    meta = metadata if metadata is not None else engine.probe(path)
    width, height = int(meta['width']), int(meta['height'])
    x, y, w, h = _region_pixel_box(region, width, height)

    pad = max(84, round(max(w, h) * 1.25))
    rx0, ry0 = max(0, x - pad), max(0, y - pad)
    rx1, ry1 = min(width, x + w + pad), min(height, y + h + pad)
    roi_w, roi_h = rx1 - rx0, ry1 - ry0

    binary, env = engine._tool('ffmpeg')
    seek = max(0.0, min(float(at), max(0.0, float(meta.get('duration', 0.0)) - 0.04)))
    result = subprocess.run([
        binary, '-nostdin', '-v', 'error', '-ss', f'{seek:.6f}',
        '-threads', '1', '-i', str(Path(path).resolve()),
        '-map', f"0:{meta['video_index']}",
        '-vf', f'crop={roi_w}:{roi_h}:{rx0}:{ry0}:exact=1',
        '-frames:v', '1', '-threads', '1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1',
    ], capture_output=True, env=env, timeout=30, check=True,
        **platform_compat.subprocess_kwargs())

    if len(result.stdout) != roi_w * roi_h * 3:
        raise ValueError('Could not decode the source frame for Magic Fill.')

    bx, by = x - rx0, y - ry0
    scale, mbx0, mby0, hw, hh, odx, ody = _solve_coherent_offsets(
        result.stdout, roi_w, roi_h, bx, by, w, h
    )
    packed = bytearray()
    for dx, dy in zip(odx, ody):
        packed.extend(struct.pack('<hh', dx, dy))
    encoded = base64.b64encode(zlib.compress(bytes(packed), level=6)).decode('ascii')

    if feather is None:
        feather = max(4, min(14, min(w, h) // 7))
    magic = {
        'region': [float(v) for v in region],
        'size': [width, height],
        'roi': [rx0, ry0, rx1, ry1],
        'grid': [mbx0, mby0, hw, hh, scale],
        'offsets': encoded,
        'feather': int(max(0, min(64, feather))),
    }
    validate_magic_region(magic)
    return magic


def validate_magic_region(magic):
    """Validate a saved Magic Fill watermark repair descriptor (temporal or legacy remap)."""
    import base64
    import zlib

    if not isinstance(magic, dict):
        raise ValueError('Invalid Magic Fill watermark settings.')
    if magic.get('mode') == 'temporal':
        expected_keys = {'mode', 'region', 'size', 'bake_start', 'bake_end', 'fps', 'feather'}
        if set(magic) != expected_keys:
            raise ValueError('Invalid temporal Magic Fill watermark settings.')
        validate_region(magic['region'])
        size = magic['size']
        if (not isinstance(size, list) or len(size) != 2 or
                any(type(v) is not int or v < 8 or v > 16384 for v in size)):
            raise ValueError('Invalid Magic Fill source dimensions.')
        bake_start, bake_end, fps = magic['bake_start'], magic['bake_end'], magic['fps']
        for value, label in ((bake_start, 'start'), (bake_end, 'end'), (fps, 'fps')):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
                raise ValueError(f'Invalid temporal Magic Fill {label}.')
        if bake_start < 0 or bake_end <= bake_start or not (0 < fps <= 240):
            raise ValueError('Invalid temporal Magic Fill time range.')
        feather = magic['feather']
        if type(feather) is not int or not (0 <= feather <= 64):
            raise ValueError('Invalid Magic Fill feather width.')
        return

    expected_keys = {'region', 'size', 'roi', 'grid', 'offsets', 'feather'}
    if set(magic) != expected_keys:
        raise ValueError('Invalid Magic Fill watermark settings.')
    validate_region(magic['region'])
    size = magic['size']
    if (not isinstance(size, list) or len(size) != 2 or
            any(type(v) is not int or v < 8 or v > 16384 for v in size)):
        raise ValueError('Invalid Magic Fill source dimensions.')
    width, height = size
    roi = magic['roi']
    if (not isinstance(roi, list) or len(roi) != 4 or
            any(type(v) is not int for v in roi) or
            not (0 <= roi[0] < roi[2] <= width and 0 <= roi[1] < roi[3] <= height)):
        raise ValueError('Invalid Magic Fill search region.')
    grid = magic['grid']
    if (not isinstance(grid, list) or len(grid) != 5 or
            any(type(v) is not int for v in grid) or
            grid[0] < 0 or grid[1] < 0 or grid[2] <= 0 or grid[3] <= 0 or
            grid[4] <= 0 or grid[2] * grid[3] > 16384):
        raise ValueError('Invalid Magic Fill offset grid.')
    feather = magic['feather']
    if type(feather) is not int or not (0 <= feather <= 64):
        raise ValueError('Invalid Magic Fill feather width.')
    offsets = magic['offsets']
    if not isinstance(offsets, str) or len(offsets) > 131072:
        raise ValueError('Invalid Magic Fill offset data.')
    try:
        raw = zlib.decompress(base64.b64decode(offsets.encode('ascii'), validate=True))
    except Exception as error:
        raise ValueError('Corrupted Magic Fill offset data.') from error
    if len(raw) != grid[2] * grid[3] * 4:
        raise ValueError('Magic Fill offset data length does not match its grid.')


def _write_magic_maps(scratch, magic, x, y, w, h, width, height):
    import base64
    import hashlib
    import struct
    import zlib

    rx0, ry0, rx1, ry1 = magic['roi']
    roi_w, roi_h = rx1 - rx0, ry1 - ry0
    bx, by = x - rx0, y - ry0
    mbx0, mby0, hw, hh, scale = magic['grid']
    feather = magic['feather']

    digest = hashlib.sha256(
        f"{x},{y},{w},{h},{rx0},{ry0},{rx1},{ry1},{mbx0},{mby0},{hw},{hh},{scale},{feather}:{magic['offsets']}".encode('ascii')
    ).hexdigest()[:16]
    folder = Path(scratch)
    x_path = folder / f'magic-{digest}-x.pgm'
    y_path = folder / f'magic-{digest}-y.pgm'
    a_path = folder / f'magic-{digest}-a.pgm'
    if x_path.exists() and y_path.exists() and a_path.exists():
        return x_path, y_path, a_path

    raw = zlib.decompress(base64.b64decode(magic['offsets'].encode('ascii')))
    odx = [0] * (hw * hh)
    ody = [0] * (hw * hh)
    for i in range(hw * hh):
        odx[i], ody[i] = struct.unpack_from('<hh', raw, i * 4)

    xm = bytearray(w * h * 2)
    ym = bytearray(w * h * 2)
    am = bytearray(w * h)
    touch_l = x == 0
    touch_t = y == 0
    touch_r = x + w >= width
    touch_b = y + h >= height
    eff_feather = min(feather, min(w, h) // 2)

    pack_into = struct.pack_into
    for v in range(h):
        ly = max(0, min(hh - 1, (by + v) // scale - mby0))
        row_off = ly * hw
        dv_top = 9999 if touch_t else v
        dv_bot = 9999 if touch_b else (h - 1 - v)
        dv = dv_top if dv_top < dv_bot else dv_bot
        row_idx = v * w
        for u in range(w):
            lx = max(0, min(hw - 1, (bx + u) // scale - mbx0))
            k = row_off + lx
            sx = max(0, min(roi_w - 1, bx + u + odx[k] * scale))
            sy = max(0, min(roi_h - 1, by + v + ody[k] * scale))
            px_i = row_idx + u
            pack_into('>H', xm, px_i * 2, sx)
            pack_into('>H', ym, px_i * 2, sy)
            if eff_feather <= 0:
                am[px_i] = 255
            else:
                du_l = 9999 if touch_l else u
                du_r = 9999 if touch_r else (w - 1 - u)
                ed = min(du_l, du_r, dv)
                if ed >= eff_feather:
                    am[px_i] = 255
                else:
                    t = (ed + 1.0) / (eff_feather + 1.0)
                    am[px_i] = round(255.0 * t * t * (3.0 - 2.0 * t))

    x_path.write_bytes(f'P5\n{w} {h}\n65535\n'.encode('ascii') + xm)
    y_path.write_bytes(f'P5\n{w} {h}\n65535\n'.encode('ascii') + ym)
    a_path.write_bytes(f'P5\n{w} {h}\n255\n'.encode('ascii') + am)
    return x_path, y_path, a_path


def _ensure_temporal_patch(magic, metadata, source_path, source_start, source_end):
    """Return (cache_mkv_path, k0, fps) covering [source_start, source_end]."""
    import math

    width, height = int(metadata['width']), int(metadata['height'])
    fps = float(magic['fps'])
    x, y, w, h = _region_pixel_box(magic['region'], width, height)
    feather = int(magic['feather'])

    bake_start = float(magic['bake_start'])
    bake_end = float(magic['bake_end'])
    req_start = max(0.0, float(source_start))
    req_end = bake_end if source_end is None else max(req_start + 1.0 / fps, float(source_end))

    k0 = max(0, math.floor(bake_start * fps))
    k1 = max(k0 + 1, math.ceil(bake_end * fps))

    # If the clip was trimmed outward beyond the original bake range, expand and
    # cache the covering range automatically; inward trims/splits reuse cache 0ms.
    if req_start < (k0 / fps) - 0.02 or req_end > (k1 / fps) + 0.05:
        duration = float(metadata.get('duration') or 0.0)
        exp_start = min(bake_start, req_start)
        exp_end = max(bake_end, req_end)
        if duration > 0:
            exp_end = min(duration, exp_end)
        k0 = max(0, math.floor(exp_start * fps))
        k1 = max(k0 + 1, math.ceil(exp_end * fps))
        bake_start = k0 / fps
        bake_end = k1 / fps

    target = _magic_cache_path(source_path, x, y, w, h, k0, k1, feather, fps)
    if target.is_file() and target.stat().st_size > 0:
        return target, k0, fps

    rebuilt = bake_magic_region(
        source_path, magic['region'],
        bake_start=bake_start, bake_end=bake_end,
        metadata=metadata, feather=feather,
    )
    if rebuilt.get('mode') != 'temporal':
        return None, 0, fps
    k0_r = max(0, math.floor(float(rebuilt['bake_start']) * float(rebuilt['fps'])))
    k1_r = max(k0_r + 1, math.ceil(float(rebuilt['bake_end']) * float(rebuilt['fps'])))
    target = _magic_cache_path(source_path, x, y, w, h, k0_r, k1_r, feather, float(rebuilt['fps']))
    if target.is_file() and target.stat().st_size > 0:
        return target, k0_r, float(rebuilt['fps'])
    return None, 0, fps


def magic_region_filters(magic, metadata, scratch, prefix='wm_',
                         source_path=None, source_start=0.0, source_end=None):
    """Apply a Magic Fill repair (temporal cached overlay or legacy remap) before framing."""
    import math

    validate_magic_region(magic)
    width, height = int(metadata['width']), int(metadata['height'])
    if [width, height] != magic['size']:
        return region_filters(magic['region'], metadata)

    from .color_grading import filter_path
    x, y, w, h = _region_pixel_box(magic['region'], width, height)
    p = prefix

    if magic.get('mode') == 'temporal':
        if not source_path:
            return region_filters(magic['region'], metadata)
        cache_mkv, k0, fps = _ensure_temporal_patch(magic, metadata, source_path, source_start, source_end)
        if cache_mkv is None:
            return region_filters(magic['region'], metadata)
        k_start = math.ceil(max(0.0, float(source_start)) * fps - 1e-4)
        idx = max(0, k_start - k0)
        if idx > 0:
            trim_t = (idx - 0.5) / fps
            sp = max(0.0, trim_t - 0.1)
            trim_part = f',trim=start={trim_t:.6f}'
        else:
            sp = 0.0
            trim_part = ''
        return [(
            f"null[{p}b];"
            f"movie={filter_path(cache_mkv)}:seek_point={sp:.6f}{trim_part},"
            f"settb=AVTB,setpts=N/({fps:.8g}*TB),"
            f"tpad=stop_mode=clone:stop_duration=1[{p}pt];"
            f"[{p}b][{p}pt]overlay={x}:{y}:eof_action=repeat:shortest=1"
        )]

    if scratch is None:
        return region_filters(magic['region'], metadata)
    rx0, ry0, rx1, ry1 = magic['roi']
    roi_w, roi_h = rx1 - rx0, ry1 - ry0
    x_path, y_path, a_path = _write_magic_maps(scratch, magic, x, y, w, h, width, height)
    # Keep the main frame untouched outside the marked rectangle; only the small
    # cropped ROI enters yuv444p for exact per-pixel remap + feathered overlay.
    return [(
        f"split=2[{p}b][{p}r];"
        f"[{p}r]crop={roi_w}:{roi_h}:{rx0}:{ry0}:exact=1,format=yuv444p[{p}roi];"
        f"movie={filter_path(x_path)},format=gray16le[{p}xm];"
        f"movie={filter_path(y_path)},format=gray16le[{p}ym];"
        f"movie={filter_path(a_path)},format=gray[{p}am];"
        f"[{p}roi][{p}xm][{p}ym]remap[{p}remapped];"
        f"[{p}remapped][{p}am]alphamerge[{p}patch];"
        f"[{p}b][{p}patch]overlay={x}:{y}:eof_action=repeat:shortest=0"
    )]


def active(clip):
    return bool(clip.get('sparkle_patch') or clip.get('watermark_region') or clip.get('watermark_magic'))

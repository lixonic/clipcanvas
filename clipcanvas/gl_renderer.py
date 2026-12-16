"""Zero-dependency OpenGL 3.3 / ES 3.0 GPU video compositor via libepoxy.

Renders planar YUV (I420 / NV12), RGB/RGBA/BGRA, and solid-color layers
directly inside a Gtk.GLArea without CPU color conversion, GdkPixbuf copies,
or Cairo software blitting. Primary color grading, saturation, crop/zoom,
rotation/flip, picture fades, clip transitions, and multi-layer compositing
all run on the GPU in a single render pass per frame.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import itertools
import logging
import math

_LOG = logging.getLogger(__name__)

_FRAME_IDS = itertools.count(1)


def next_frame_id() -> int:
    return next(_FRAME_IDS)


@dataclass(slots=True)
class FrameData:
    """Immutable decoded frame payload handed to the GPU renderer.

    ``planes`` contains ``(buffer, row_stride_bytes)`` tuples:
      - ``I420``: 3 planes (Y, U, V)
      - ``NV12``: 2 planes (Y, interleaved UV)
      - ``RGB`` / ``RGBA`` / ``BGRA``: 1 plane
      - ``SOLID``: empty tuple; ``color`` holds ``(r, g, b, a)`` in 0..1
    """
    fmt: str
    width: int
    height: int
    planes: tuple[tuple[object, int], ...] = ()
    full_range: bool = False
    matrix: str = 'bt709'
    color: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 1.0)
    src_rotation: int = 0
    frame_id: int = field(default_factory=next_frame_id)


@dataclass(slots=True)
class LayerSpec:
    """Visual layer placement, grading, and animation state for one GPU pass."""
    slot: str
    frame: FrameData
    rect: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    fit: str = 'fill'
    zoom: float = 1.0
    position_x: float = 0.5
    position_y: float = 0.5
    offset_x: float = 0.0
    offset_y: float = 0.0
    rotation: int = 0
    flip_x: bool = False
    flip_y: bool = False
    opacity: float = 1.0
    fade_black: float = 1.0
    wipe: float = 1.0
    grade: dict | None = None
    saturation: float = 1.0
    premultiplied: bool = False
    opaque_bg: bool = False


@dataclass(slots=True)
class TransitionSpec:
    """GPU transition between two composited base clip FBOs."""
    kind: str
    progress: float
    direction: str = 'left'
    colour: tuple[float, float, float] = (0.545, 0.239, 1.0)


@dataclass(slots=True)
class SceneSpec:
    """Complete frame description rendered by ``GLRenderer.render``."""
    base_a: LayerSpec | None = None
    base_b: LayerSpec | None = None
    transition: TransitionSpec | None = None
    overlays: list[LayerSpec] = field(default_factory=list)
    cairo_overlay: LayerSpec | None = None
    canvas_size: tuple[int, int] = (1920, 1080)
    clear_color: tuple[float, float, float] = (0.12, 0.12, 0.13)
    frame_token: object = None


# OpenGL constants
GL_COLOR_BUFFER_BIT = 0x00004000
GL_TRIANGLES = 0x0004
GL_TRIANGLE_STRIP = 0x0005
GL_BLEND = 0x0BE2
GL_SCISSOR_TEST = 0x0C11
GL_SRC_ALPHA = 0x0302
GL_ONE_MINUS_SRC_ALPHA = 0x0303
GL_ONE = 0x0001
GL_TEXTURE_2D = 0x0DE1
GL_TEXTURE0 = 0x84C0
GL_TEXTURE_MIN_FILTER = 0x2801
GL_TEXTURE_MAG_FILTER = 0x2800
GL_TEXTURE_WRAP_S = 0x2802
GL_TEXTURE_WRAP_T = 0x2803
GL_LINEAR = 0x2601
GL_CLAMP_TO_EDGE = 0x812F
GL_UNPACK_ALIGNMENT = 0x0CF5
GL_UNPACK_ROW_LENGTH = 0x0CF2
GL_RED = 0x1903
GL_RG = 0x8227
GL_RGB = 0x1907
GL_RGBA = 0x1908
GL_R8 = 0x8229
GL_RG8 = 0x822B
GL_RGB8 = 0x8051
GL_RGBA8 = 0x8058
GL_UNSIGNED_BYTE = 0x1401
GL_VERTEX_SHADER = 0x8B31
GL_FRAGMENT_SHADER = 0x8B30
GL_COMPILE_STATUS = 0x8B81
GL_LINK_STATUS = 0x8B82
GL_FRAMEBUFFER = 0x8D40
GL_FRAMEBUFFER_BINDING = 0x8CA6
GL_COLOR_ATTACHMENT0 = 0x8CE0
GL_FRAMEBUFFER_COMPLETE = 0x8CD5


class _EpoxyGL:
    """Thin ctypes wrapper over libepoxy.so.0 (bundled with GTK 3 on Linux)."""

    def __init__(self):
        self._lib = ctypes.CDLL('libepoxy.so.0')
        self._lib.epoxy_gl_version.restype = ctypes.c_int
        self._lib.epoxy_is_desktop_gl.restype = ctypes.c_bool

        c_int = ctypes.c_int
        c_uint = ctypes.c_uint
        c_float = ctypes.c_float
        c_char_p = ctypes.c_char_p
        c_void_p = ctypes.c_void_p
        p_int = ctypes.POINTER(c_int)
        p_uint = ctypes.POINTER(c_uint)

        self.glViewport = self._fn('glViewport', None, [c_int, c_int, c_int, c_int])
        self.glScissor = self._fn('glScissor', None, [c_int, c_int, c_int, c_int])
        self.glEnable = self._fn('glEnable', None, [c_uint])
        self.glDisable = self._fn('glDisable', None, [c_uint])
        self.glBlendFunc = self._fn('glBlendFunc', None, [c_uint, c_uint])
        self.glBlendFuncSeparate = self._fn('glBlendFuncSeparate', None, [c_uint, c_uint, c_uint, c_uint])
        self.glClearColor = self._fn('glClearColor', None, [c_float, c_float, c_float, c_float])
        self.glClear = self._fn('glClear', None, [c_uint])
        self.glGetIntegerv = self._fn('glGetIntegerv', None, [c_uint, p_int])
        self.glPixelStorei = self._fn('glPixelStorei', None, [c_uint, c_int])

        self.glGenVertexArrays = self._fn('glGenVertexArrays', None, [c_int, p_uint])
        self.glBindVertexArray = self._fn('glBindVertexArray', None, [c_uint])
        self.glDeleteVertexArrays = self._fn('glDeleteVertexArrays', None, [c_int, p_uint])

        self.glCreateShader = self._fn('glCreateShader', c_uint, [c_uint])
        self.glShaderSource = self._fn('glShaderSource', None, [c_uint, c_int, ctypes.POINTER(c_char_p), p_int])
        self.glCompileShader = self._fn('glCompileShader', None, [c_uint])
        self.glGetShaderiv = self._fn('glGetShaderiv', None, [c_uint, c_uint, p_int])
        self.glGetShaderInfoLog = self._fn('glGetShaderInfoLog', None, [c_uint, c_int, p_int, c_char_p])
        self.glDeleteShader = self._fn('glDeleteShader', None, [c_uint])

        self.glCreateProgram = self._fn('glCreateProgram', c_uint, [])
        self.glAttachShader = self._fn('glAttachShader', None, [c_uint, c_uint])
        self.glLinkProgram = self._fn('glLinkProgram', None, [c_uint])
        self.glGetProgramiv = self._fn('glGetProgramiv', None, [c_uint, c_uint, p_int])
        self.glGetProgramInfoLog = self._fn('glGetProgramInfoLog', None, [c_uint, c_int, p_int, c_char_p])
        self.glUseProgram = self._fn('glUseProgram', None, [c_uint])
        self.glDeleteProgram = self._fn('glDeleteProgram', None, [c_uint])

        self.glGetUniformLocation = self._fn('glGetUniformLocation', c_int, [c_uint, c_char_p])
        self.glUniform1i = self._fn('glUniform1i', None, [c_int, c_int])
        self.glUniform1f = self._fn('glUniform1f', None, [c_int, c_float])
        self.glUniform2f = self._fn('glUniform2f', None, [c_int, c_float, c_float])
        self.glUniform3f = self._fn('glUniform3f', None, [c_int, c_float, c_float, c_float])
        self.glUniform4f = self._fn('glUniform4f', None, [c_int, c_float, c_float, c_float, c_float])

        self.glGenTextures = self._fn('glGenTextures', None, [c_int, p_uint])
        self.glDeleteTextures = self._fn('glDeleteTextures', None, [c_int, p_uint])
        self.glActiveTexture = self._fn('glActiveTexture', None, [c_uint])
        self.glBindTexture = self._fn('glBindTexture', None, [c_uint, c_uint])
        self.glTexParameteri = self._fn('glTexParameteri', None, [c_uint, c_uint, c_int])
        self.glTexImage2D = self._fn('glTexImage2D', None, [c_uint, c_int, c_int, c_int, c_int, c_int, c_uint, c_uint, c_void_p])
        self.glTexSubImage2D = self._fn('glTexSubImage2D', None, [c_uint, c_int, c_int, c_int, c_int, c_int, c_uint, c_uint, c_void_p])

        self.glGenFramebuffers = self._fn('glGenFramebuffers', None, [c_int, p_uint])
        self.glDeleteFramebuffers = self._fn('glDeleteFramebuffers', None, [c_int, p_uint])
        self.glBindFramebuffer = self._fn('glBindFramebuffer', None, [c_uint, c_uint])
        self.glFramebufferTexture2D = self._fn('glFramebufferTexture2D', None, [c_uint, c_uint, c_uint, c_uint, c_int])
        self.glCheckFramebufferStatus = self._fn('glCheckFramebufferStatus', c_uint, [c_uint])

        self.glDrawArrays = self._fn('glDrawArrays', None, [c_uint, c_int, c_int])
        self.glReadPixels = self._fn('glReadPixels', None, [c_int, c_int, c_int, c_int, c_uint, c_uint, c_void_p])

    def _fn(self, name: str, restype, argtypes):
        ptr = ctypes.c_void_p.in_dll(self._lib, 'epoxy_' + name).value
        if not ptr:
            raise RuntimeError(f'OpenGL symbol {name} is unavailable in libepoxy.')
        return ctypes.CFUNCTYPE(restype, *argtypes)(ptr)

    @property
    def is_desktop(self) -> bool:
        return bool(self._lib.epoxy_is_desktop_gl())

    @property
    def gl_version(self) -> int:
        return int(self._lib.epoxy_gl_version())


_QUAD_VERT = """
out vec2 v_uv;
uniform vec4 u_dst_rect; // (x0, y0, x1, y1) in NDC

void main() {
    vec2 corner = vec2((gl_VertexID & 1) != 0 ? 1.0 : 0.0,
                       (gl_VertexID & 2) != 0 ? 1.0 : 0.0);
    v_uv = corner;
    vec2 pos = vec2(mix(u_dst_rect.x, u_dst_rect.z, corner.x),
                    mix(u_dst_rect.y, u_dst_rect.w, corner.y));
    gl_Position = vec4(pos, 0.0, 1.0);
}
"""

_LAYER_FRAG = """
in vec2 v_uv;
out vec4 fragColor;

uniform sampler2D u_tex0;
uniform sampler2D u_tex1;
uniform sampler2D u_tex2;

uniform int u_fmt;          // 0=I420, 1=NV12, 2=RGB, 3=RGBA, 4=BGRA, 5=SOLID
uniform int u_full_range;   // 0=limited (TV), 1=full (PC)
uniform int u_matrix;       // 0=bt709, 1=bt601
uniform vec4 u_solid_color;

uniform vec2 u_uv_scale;
uniform vec2 u_uv_bias;
uniform int u_rotation;     // 0, 1 (90 CW), 2 (180), 3 (270 CW)
uniform vec2 u_flip;        // (flip_x, flip_y)

uniform int u_grade_active;
uniform float u_exposure;
uniform float u_contrast;
uniform float u_gamma;
uniform float u_shadows;
uniform float u_highlights;
uniform float u_temp;
uniform float u_tint;
uniform float u_strength;
uniform float u_saturation;

uniform float u_fade_black;
uniform float u_opacity;
uniform float u_wipe;
uniform int u_premultiplied;
uniform int u_opaque_bg;

vec3 yuv_to_rgb(float y_raw, float u_raw, float v_raw) {
    float y, u, v;
    if (u_full_range != 0) {
        y = y_raw;
        u = u_raw - (128.0 / 255.0);
        v = v_raw - (128.0 / 255.0);
    } else {
        y = (y_raw - (16.0 / 255.0)) * (255.0 / 219.0);
        u = (u_raw - (128.0 / 255.0)) * (255.0 / 224.0);
        v = (v_raw - (128.0 / 255.0)) * (255.0 / 224.0);
    }
    if (u_matrix == 1) {
        // BT.601
        return clamp(vec3(
            y + 1.402 * v,
            y - 0.344136 * u - 0.714136 * v,
            y + 1.772 * u
        ), 0.0, 1.0);
    }
    // BT.709
    return clamp(vec3(
        y + 1.5748 * v,
        y - 0.187324 * u - 0.468124 * v,
        y + 1.8556 * u
    ), 0.0, 1.0);
}

vec3 apply_grade(vec3 rgb) {
    vec3 orig = clamp(rgb, 0.0, 1.0);
    if (u_grade_active != 0) {
        vec3 x = clamp(orig * exp2(u_exposure), 0.0, 1.0);
        x = pow(clamp((x - 0.5) * u_contrast + 0.5, 0.0, 1.0), vec3(1.0 / max(0.01, u_gamma)));
        x += 0.3 * u_shadows * (1.0 - x) * (1.0 - x) + 0.3 * u_highlights * x * x;
        x += vec3(0.12 * u_temp + 0.06 * u_tint, -0.12 * u_tint, -0.12 * u_temp + 0.06 * u_tint);
        orig = mix(orig, clamp(x, 0.0, 1.0), u_strength);
    }
    if (abs(u_saturation - 1.0) > 1e-4) {
        float luma = dot(orig, vec3(0.2126, 0.7152, 0.0722));
        orig = clamp(mix(vec3(luma), orig, u_saturation), 0.0, 1.0);
    }
    return orig;
}

void main() {
    if (v_uv.x > u_wipe) {
        discard;
    }
    vec2 uv_o = v_uv * u_uv_scale + u_uv_bias;
    if (uv_o.x < 0.0 || uv_o.x > 1.0 || uv_o.y < 0.0 || uv_o.y > 1.0) {
        if (u_opaque_bg != 0) {
            fragColor = vec4(0.0, 0.0, 0.0, u_opacity);
            return;
        }
        discard;
    }
    if (u_flip.x > 0.5) uv_o.x = 1.0 - uv_o.x;
    if (u_flip.y > 0.5) uv_o.y = 1.0 - uv_o.y;

    vec2 uv;
    if (u_rotation == 1) {
        uv = vec2(uv_o.y, 1.0 - uv_o.x);
    } else if (u_rotation == 2) {
        uv = vec2(1.0 - uv_o.x, 1.0 - uv_o.y);
    } else if (u_rotation == 3) {
        uv = vec2(1.0 - uv_o.y, uv_o.x);
    } else {
        uv = uv_o;
    }

    vec4 col;
    if (u_fmt == 0) {
        float y = texture(u_tex0, uv).r;
        float u = texture(u_tex1, uv).r;
        float v = texture(u_tex2, uv).r;
        col = vec4(yuv_to_rgb(y, u, v), 1.0);
    } else if (u_fmt == 1) {
        float y = texture(u_tex0, uv).r;
        vec2 uv_p = texture(u_tex1, uv).rg;
        col = vec4(yuv_to_rgb(y, uv_p.x, uv_p.y), 1.0);
    } else if (u_fmt == 2) {
        col = vec4(texture(u_tex0, uv).rgb, 1.0);
    } else if (u_fmt == 3) {
        col = texture(u_tex0, uv);
    } else if (u_fmt == 4) {
        vec4 raw = texture(u_tex0, uv);
        col = vec4(raw.b, raw.g, raw.r, raw.a);
    } else {
        col = u_solid_color;
    }

    if (u_premultiplied != 0) {
        if (col.a > 1e-4 && (u_grade_active != 0 || abs(u_saturation - 1.0) > 1e-4)) {
            col.rgb = apply_grade(col.rgb / col.a) * col.a;
        }
        col.rgb *= u_fade_black * u_opacity;
        col.a *= u_opacity;
    } else {
        col.rgb = apply_grade(col.rgb) * u_fade_black;
        col.a *= u_opacity;
    }
    fragColor = col;
}
"""

_TRANSITION_FRAG = """
in vec2 v_uv;
out vec4 fragColor;

uniform sampler2D u_tex_a;
uniform sampler2D u_tex_b;
uniform int u_kind;         // 0=fade, 1=slide, 2=stack, 3=circle, 4=colour_wipe, 5=line_wipe, 6=flow, 7=wipe
uniform int u_dir;          // 0=left, 1=right, 2=up, 3=down
uniform float u_progress;   // 0..1 (incoming weight)
uniform vec3 u_colour;
uniform float u_aspect;     // width / height

float dir_axis(vec2 uv) {
    if (u_dir == 0) return 1.0 - uv.x;
    if (u_dir == 1) return uv.x;
    if (u_dir == 2) return 1.0 - uv.y;
    return uv.y;
}

void main() {
    // FBO texture origin is bottom-left while v_uv.y runs top-to-bottom.
    vec2 fbo_uv = vec2(v_uv.x, 1.0 - v_uv.y);
    float p = clamp(u_progress, 0.0, 1.0);

    if (u_kind == 0) {
        vec4 a = texture(u_tex_a, fbo_uv);
        vec4 b = texture(u_tex_b, fbo_uv);
        fragColor = mix(a, b, p);
        return;
    }
    if (u_kind == 1 || u_kind == 2) {
        // Slide pushes A away; Stack slides B over stationary A.
        float ax = dir_axis(v_uv);
        if (ax < p) {
            vec2 b_uv = v_uv;
            if (u_dir == 0) b_uv.x -= (1.0 - p);
            else if (u_dir == 1) b_uv.x += (1.0 - p);
            else if (u_dir == 2) b_uv.y -= (1.0 - p);
            else b_uv.y += (1.0 - p);
            fragColor = texture(u_tex_b, vec2(b_uv.x, 1.0 - b_uv.y));
        } else {
            vec2 a_uv = v_uv;
            if (u_kind == 1) {
                if (u_dir == 0) a_uv.x += p;
                else if (u_dir == 1) a_uv.x -= p;
                else if (u_dir == 2) a_uv.y += p;
                else a_uv.y -= p;
            }
            fragColor = texture(u_tex_a, vec2(a_uv.x, 1.0 - a_uv.y));
        }
        return;
    }
    if (u_kind == 3) {
        vec2 delta = (v_uv - 0.5) * vec2(u_aspect, 1.0);
        float max_r = length(vec2(0.5 * u_aspect, 0.5));
        fragColor = (length(delta) <= max_r * p) ? texture(u_tex_b, fbo_uv) : texture(u_tex_a, fbo_uv);
        return;
    }
    if (u_kind == 4) {
        float ax = dir_axis(v_uv);
        if (ax < 2.0 * p - 1.0) fragColor = texture(u_tex_b, fbo_uv);
        else if (ax < 2.0 * p) fragColor = vec4(u_colour, 1.0);
        else fragColor = texture(u_tex_a, fbo_uv);
        return;
    }
    if (u_kind == 5) {
        float ax = dir_axis(v_uv);
        if (p <= 0.0) fragColor = texture(u_tex_a, fbo_uv);
        else if (p >= 1.0) fragColor = texture(u_tex_b, fbo_uv);
        else if (ax < p - 0.02) fragColor = texture(u_tex_b, fbo_uv);
        else if (ax < p + 0.02) fragColor = vec4(u_colour, 1.0);
        else fragColor = texture(u_tex_a, fbo_uv);
        return;
    }
    if (u_kind == 6) {
        // Smooth eased Flow crossfade matching transitions.py.
        float eased = p * p * (3.0 - 2.0 * p);
        vec2 shift_a = vec2(0.0);
        vec2 shift_b = vec2(0.0);
        float s = (u_dir == 0 || u_dir == 2) ? 1.0 : -1.0;
        if (u_dir == 0 || u_dir == 1) {
            shift_a.x = s * 0.2 * eased;
            shift_b.x = -s * 0.2 * (1.0 - eased);
        } else {
            shift_a.y = s * 0.2 * eased;
            shift_b.y = -s * 0.2 * (1.0 - eased);
        }
        vec2 a_uv = clamp(v_uv + shift_a, 0.0, 1.0);
        vec2 b_uv = clamp(v_uv + shift_b, 0.0, 1.0);
        vec4 a = texture(u_tex_a, vec2(a_uv.x, 1.0 - a_uv.y));
        vec4 b = texture(u_tex_b, vec2(b_uv.x, 1.0 - b_uv.y));
        fragColor = mix(a, b, p);
        return;
    }
    // Plain directional wipe (legacy wipeleft).
    float ax = dir_axis(v_uv);
    fragColor = (ax < p) ? texture(u_tex_b, fbo_uv) : texture(u_tex_a, fbo_uv);
}
"""


_TRANSITION_KIND_MAP = {
    'fade': 0,
    'dissolve': 0,
    'match_move': 0,
    'slide': 1,
    'slideright': 1,
    'stack': 2,
    'circle_wipe': 3,
    'colour_wipe': 4,
    'line_wipe': 5,
    'flow': 6,
    'wipeleft': 7,
}
_DIRECTION_MAP = {'left': 0, 'right': 1, 'up': 2, 'down': 3}
_FMT_MAP = {'I420': 0, 'NV12': 1, 'RGB': 2, 'RGBA': 3, 'BGRA': 4, 'SOLID': 5}


def _as_c_ptr(buf, offset: int = 0):
    """Return a zero-copy ctypes pointer and keep-alive ref for bytes/bytearray/memoryview."""
    if isinstance(buf, bytes):
        base = ctypes.cast(ctypes.c_char_p(buf), ctypes.c_void_p).value
        return ctypes.c_void_p((base or 0) + offset), buf
    if isinstance(buf, bytearray):
        arr = (ctypes.c_char * len(buf)).from_buffer(buf)
        base = ctypes.addressof(arr)
        return ctypes.c_void_p(base + offset), arr
    mv = memoryview(buf)
    if not mv.c_contiguous:
        raw = mv.tobytes()
        base = ctypes.cast(ctypes.c_char_p(raw), ctypes.c_void_p).value
        return ctypes.c_void_p((base or 0) + offset), raw
    if isinstance(mv.obj, bytes):
        raw = mv.obj
        base = ctypes.cast(ctypes.c_char_p(raw), ctypes.c_void_p).value
        return ctypes.c_void_p((base or 0) + offset), raw
    raw = mv.tobytes()
    base = ctypes.cast(ctypes.c_char_p(raw), ctypes.c_void_p).value
    return ctypes.c_void_p((base or 0) + offset), raw


class _TextureSlot:
    """Reusable GPU texture set for one logical layer slot."""

    def __init__(self, gl: _EpoxyGL):
        self._gl = gl
        arr = (ctypes.c_uint * 3)()
        gl.glGenTextures(3, arr)
        self.ids = (int(arr[0]), int(arr[1]), int(arr[2]))
        for tid in self.ids:
            gl.glBindTexture(GL_TEXTURE_2D, tid)
            gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR)
            gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR)
            gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE)
            gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE)
        self.allocated_spec: tuple[str, int, int] | None = None
        self.uploaded_frame_id: int = -1

    def upload(self, frame: FrameData) -> None:
        if frame.fmt == 'SOLID' or frame.frame_id == self.uploaded_frame_id:
            return
        gl = self._gl
        spec = (frame.fmt, frame.width, frame.height)
        realloc = spec != self.allocated_spec
        gl.glPixelStorei(GL_UNPACK_ALIGNMENT, 1)

        if frame.fmt == 'I420':
            cw = (frame.width + 1) // 2
            ch = (frame.height + 1) // 2
            plane_specs = (
                (0, GL_R8, GL_RED, frame.width, frame.height, 1),
                (1, GL_R8, GL_RED, cw, ch, 1),
                (2, GL_R8, GL_RED, cw, ch, 1),
            )
        elif frame.fmt == 'NV12':
            cw = (frame.width + 1) // 2
            ch = (frame.height + 1) // 2
            plane_specs = (
                (0, GL_R8, GL_RED, frame.width, frame.height, 1),
                (1, GL_RG8, GL_RG, cw, ch, 2),
            )
        elif frame.fmt == 'RGB':
            plane_specs = ((0, GL_RGB8, GL_RGB, frame.width, frame.height, 3),)
        elif frame.fmt in ('RGBA', 'BGRA'):
            plane_specs = ((0, GL_RGBA8, GL_RGBA, frame.width, frame.height, 4),)
        else:
            return

        for idx, internal_fmt, pix_fmt, pw, ph, bpp in plane_specs:
            if idx >= len(frame.planes):
                break
            entry = frame.planes[idx]
            if len(entry) == 3:
                buf, offset, stride = entry
            else:
                buf, stride = entry
                offset = 0
            ptr, _keep = _as_c_ptr(buf, offset)
            row_pixels = stride // bpp if stride > pw * bpp else 0
            gl.glPixelStorei(GL_UNPACK_ROW_LENGTH, row_pixels)
            gl.glBindTexture(GL_TEXTURE_2D, self.ids[idx])
            if realloc:
                gl.glTexImage2D(GL_TEXTURE_2D, 0, internal_fmt, pw, ph, 0, pix_fmt, GL_UNSIGNED_BYTE, ptr)
            else:
                gl.glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, pw, ph, pix_fmt, GL_UNSIGNED_BYTE, ptr)
        gl.glPixelStorei(GL_UNPACK_ROW_LENGTH, 0)
        self.allocated_spec = spec
        self.uploaded_frame_id = frame.frame_id

    def destroy(self) -> None:
        arr = (ctypes.c_uint * 3)(*self.ids)
        self._gl.glDeleteTextures(3, arr)


class _OffscreenFBO:
    """Reusable offscreen RGBA8 framebuffer for two-input GPU transitions."""

    def __init__(self, gl: _EpoxyGL):
        self._gl = gl
        fbo = ctypes.c_uint()
        tex = ctypes.c_uint()
        gl.glGenFramebuffers(1, ctypes.byref(fbo))
        gl.glGenTextures(1, ctypes.byref(tex))
        self.fbo = int(fbo.value)
        self.tex = int(tex.value)
        self.width = 0
        self.height = 0
        gl.glBindTexture(GL_TEXTURE_2D, self.tex)
        gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR)
        gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR)
        gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE)
        gl.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE)

    def ensure(self, width: int, height: int) -> None:
        width = max(2, int(width))
        height = max(2, int(height))
        if width == self.width and height == self.height:
            return
        gl = self._gl
        gl.glBindTexture(GL_TEXTURE_2D, self.tex)
        gl.glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA8, width, height, 0, GL_RGBA, GL_UNSIGNED_BYTE, None)
        gl.glBindFramebuffer(GL_FRAMEBUFFER, self.fbo)
        gl.glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, self.tex, 0)
        self.width = width
        self.height = height

    def destroy(self) -> None:
        fbo = ctypes.c_uint(self.fbo)
        tex = ctypes.c_uint(self.tex)
        self._gl.glDeleteFramebuffers(1, ctypes.byref(fbo))
        self._gl.glDeleteTextures(1, ctypes.byref(tex))


class GLRenderer:
    """Manages OpenGL shaders, textures, and FBOs bound to one Gtk.GLArea."""

    def __init__(self):
        self._gl: _EpoxyGL | None = None
        self._vao: int = 0
        self._layer_prog: int = 0
        self._trans_prog: int = 0
        self._lu: dict[str, int] = {}
        self._tu: dict[str, int] = {}
        self._slots: dict[str, _TextureSlot] = {}
        self._fbo_a: _OffscreenFBO | None = None
        self._fbo_b: _OffscreenFBO | None = None
        self._read_fbo: _OffscreenFBO | None = None
        self.ready: bool = False
        self.error: str | None = None

    def initialize(self) -> bool:
        """Compile shaders and allocate the VAO while the GLArea context is current."""
        if self.ready:
            return True
        try:
            gl = _EpoxyGL()
            header = '#version 330 core\n' if gl.is_desktop else '#version 300 es\nprecision highp float;\n'
            self._layer_prog = self._build_program(gl, header + _QUAD_VERT, header + _LAYER_FRAG)
            self._trans_prog = self._build_program(gl, header + _QUAD_VERT, header + _TRANSITION_FRAG)
            vao = ctypes.c_uint()
            gl.glGenVertexArrays(1, ctypes.byref(vao))
            self._vao = int(vao.value)
            self._lu = {
                name: gl.glGetUniformLocation(self._layer_prog, name.encode('ascii'))
                for name in (
                    'u_dst_rect', 'u_tex0', 'u_tex1', 'u_tex2', 'u_fmt', 'u_full_range',
                    'u_matrix', 'u_solid_color', 'u_uv_scale', 'u_uv_bias', 'u_rotation',
                    'u_flip', 'u_grade_active', 'u_exposure', 'u_contrast', 'u_gamma',
                    'u_shadows', 'u_highlights', 'u_temp', 'u_tint', 'u_strength',
                    'u_saturation', 'u_fade_black', 'u_opacity', 'u_wipe',
                    'u_premultiplied', 'u_opaque_bg',
                )
            }
            self._tu = {
                name: gl.glGetUniformLocation(self._trans_prog, name.encode('ascii'))
                for name in ('u_dst_rect', 'u_tex_a', 'u_tex_b', 'u_kind', 'u_dir', 'u_progress', 'u_colour', 'u_aspect')
            }
            self._gl = gl
            self.ready = True
            self.error = None
            return True
        except Exception as problem:
            self.error = str(problem)
            _LOG.warning('OpenGL GPU renderer unavailable, falling back to Cairo: %s', problem)
            self.destroy()
            return False

    @staticmethod
    def _compile(gl: _EpoxyGL, shader_type: int, source: str) -> int:
        sid = gl.glCreateShader(shader_type)
        raw = source.encode('utf-8')
        c_src = ctypes.c_char_p(raw)
        length = ctypes.c_int(len(raw))
        gl.glShaderSource(sid, 1, ctypes.byref(c_src), ctypes.byref(length))
        gl.glCompileShader(sid)
        ok = ctypes.c_int(0)
        gl.glGetShaderiv(sid, GL_COMPILE_STATUS, ctypes.byref(ok))
        if not ok.value:
            buf = ctypes.create_string_buffer(2048)
            gl.glGetShaderInfoLog(sid, len(buf), None, buf)
            gl.glDeleteShader(sid)
            raise RuntimeError('GLSL compile failed: ' + buf.value.decode('utf-8', 'replace'))
        return int(sid)

    @classmethod
    def _build_program(cls, gl: _EpoxyGL, vert_src: str, frag_src: str) -> int:
        vs = cls._compile(gl, GL_VERTEX_SHADER, vert_src)
        fs = cls._compile(gl, GL_FRAGMENT_SHADER, frag_src)
        prog = gl.glCreateProgram()
        gl.glAttachShader(prog, vs)
        gl.glAttachShader(prog, fs)
        gl.glLinkProgram(prog)
        gl.glDeleteShader(vs)
        gl.glDeleteShader(fs)
        ok = ctypes.c_int(0)
        gl.glGetProgramiv(prog, GL_LINK_STATUS, ctypes.byref(ok))
        if not ok.value:
            buf = ctypes.create_string_buffer(2048)
            gl.glGetProgramInfoLog(prog, len(buf), None, buf)
            gl.glDeleteProgram(prog)
            raise RuntimeError('GLSL link failed: ' + buf.value.decode('utf-8', 'replace'))
        return int(prog)

    def _slot(self, name: str) -> _TextureSlot:
        slot = self._slots.get(name)
        if slot is None:
            assert self._gl is not None
            slot = _TextureSlot(self._gl)
            self._slots[name] = slot
        return slot

    def _draw_layer(self, layer: LayerSpec, dst_ndc: tuple[float, float, float, float],
                    dst_w: float, dst_h: float, *, blend: bool) -> None:
        gl = self._gl
        assert gl is not None
        frame = layer.frame
        slot = self._slot(layer.slot)
        slot.upload(frame)

        total_rot = (int(frame.src_rotation) + int(layer.rotation)) % 360
        rot_code = {0: 0, 90: 1, 180: 2, 270: 3}.get(total_rot, 0)
        if frame.fmt == 'SOLID':
            uv_sx = uv_sy = 1.0
            uv_bx = uv_by = 0.0
        else:
            fw, fh = max(1.0, float(frame.width)), max(1.0, float(frame.height))
            ow, oh = (fh, fw) if rot_code in (1, 3) else (fw, fh)
            rw, rh = max(1.0, float(dst_w)), max(1.0, float(dst_h))
            factor = (min if layer.fit == 'fit' else max)(rw / ow, rh / oh) * max(0.01, float(layer.zoom))
            scaled_w = max(1e-6, ow * factor)
            scaled_h = max(1e-6, oh * factor)
            align_x = float(layer.position_x) if scaled_w > rw else 0.5
            align_y = float(layer.position_y) if scaled_h > rh else 0.5
            dx = (rw - scaled_w) * align_x + float(layer.offset_x) * rw
            dy = (rh - scaled_h) * align_y + float(layer.offset_y) * rh
            uv_sx = rw / scaled_w
            uv_sy = rh / scaled_h
            uv_bx = -dx / scaled_w
            uv_by = -dy / scaled_h

        if blend:
            gl.glEnable(GL_BLEND)
            if layer.premultiplied:
                gl.glBlendFuncSeparate(GL_ONE, GL_ONE_MINUS_SRC_ALPHA, GL_ONE, GL_ONE_MINUS_SRC_ALPHA)
            else:
                gl.glBlendFuncSeparate(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA, GL_ONE, GL_ONE_MINUS_SRC_ALPHA)
        else:
            gl.glDisable(GL_BLEND)

        gl.glUseProgram(self._layer_prog)
        lu = self._lu
        gl.glUniform4f(lu['u_dst_rect'], *dst_ndc)
        gl.glUniform1i(lu['u_fmt'], _FMT_MAP.get(frame.fmt, 5))
        gl.glUniform1i(lu['u_full_range'], 1 if frame.full_range else 0)
        gl.glUniform1i(lu['u_matrix'], 1 if frame.matrix == 'bt601' else 0)
        gl.glUniform4f(lu['u_solid_color'], *frame.color)
        gl.glUniform2f(lu['u_uv_scale'], uv_sx, uv_sy)
        gl.glUniform2f(lu['u_uv_bias'], uv_bx, uv_by)
        gl.glUniform1i(lu['u_rotation'], rot_code)
        gl.glUniform2f(lu['u_flip'], 1.0 if layer.flip_x else 0.0, 1.0 if layer.flip_y else 0.0)

        grade = layer.grade
        if grade and grade.get('enabled', True) and float(grade.get('strength', 1.0)) > 0.0:
            gl.glUniform1i(lu['u_grade_active'], 1)
            gl.glUniform1f(lu['u_exposure'], float(grade.get('exposure', 0.0)))
            gl.glUniform1f(lu['u_contrast'], float(grade.get('contrast', 1.0)))
            gl.glUniform1f(lu['u_gamma'], float(grade.get('gamma', 1.0)))
            gl.glUniform1f(lu['u_shadows'], float(grade.get('shadows', 0.0)))
            gl.glUniform1f(lu['u_highlights'], float(grade.get('highlights', 0.0)))
            gl.glUniform1f(lu['u_temp'], float(grade.get('temperature', 0.0)))
            gl.glUniform1f(lu['u_tint'], float(grade.get('tint', 0.0)))
            gl.glUniform1f(lu['u_strength'], float(grade.get('strength', 1.0)))
        else:
            gl.glUniform1i(lu['u_grade_active'], 0)
            gl.glUniform1f(lu['u_exposure'], 0.0)
            gl.glUniform1f(lu['u_contrast'], 1.0)
            gl.glUniform1f(lu['u_gamma'], 1.0)
            gl.glUniform1f(lu['u_shadows'], 0.0)
            gl.glUniform1f(lu['u_highlights'], 0.0)
            gl.glUniform1f(lu['u_temp'], 0.0)
            gl.glUniform1f(lu['u_tint'], 0.0)
            gl.glUniform1f(lu['u_strength'], 0.0)

        gl.glUniform1f(lu['u_saturation'], float(layer.saturation))
        gl.glUniform1f(lu['u_fade_black'], max(0.0, min(1.0, float(layer.fade_black))))
        gl.glUniform1f(lu['u_opacity'], max(0.0, min(1.0, float(layer.opacity))))
        gl.glUniform1f(lu['u_wipe'], max(0.0, min(1.0, float(layer.wipe))))
        gl.glUniform1i(lu['u_premultiplied'], 1 if layer.premultiplied else 0)
        gl.glUniform1i(lu['u_opaque_bg'], 1 if layer.opaque_bg else 0)

        for idx, uname in ((0, 'u_tex0'), (1, 'u_tex1'), (2, 'u_tex2')):
            gl.glActiveTexture(GL_TEXTURE0 + idx)
            gl.glBindTexture(GL_TEXTURE_2D, slot.ids[idx])
            gl.glUniform1i(lu[uname], idx)

        gl.glBindVertexArray(self._vao)
        gl.glDrawArrays(GL_TRIANGLE_STRIP, 0, 4)

    @staticmethod
    def _rect_to_ndc(x: float, y: float, w: float, h: float, total_w: float, total_h: float) -> tuple[float, float, float, float]:
        """Map top-left pixel rect into OpenGL NDC (y-top -> +1, y-bottom -> -1)."""
        x0 = (x / total_w) * 2.0 - 1.0
        x1 = ((x + w) / total_w) * 2.0 - 1.0
        y0 = 1.0 - (y / total_h) * 2.0
        y1 = 1.0 - ((y + h) / total_h) * 2.0
        return (x0, y0, x1, y1)

    def render(self, scene: SceneSpec, widget_w: int, widget_h: int, scale: int,
               canvas_rect: tuple[float, float, float, float],
               viewport_rect: tuple[float, float, float, float]) -> None:
        """Render ``scene`` into the currently bound Gtk.GLArea framebuffer."""
        if not self.ready or self._gl is None:
            return
        gl = self._gl
        scale = max(1, int(scale))
        fb_w = max(1, int(widget_w) * scale)
        fb_h = max(1, int(widget_h) * scale)

        target_fbo = ctypes.c_int(0)
        gl.glGetIntegerv(GL_FRAMEBUFFER_BINDING, ctypes.byref(target_fbo))

        gl.glBindFramebuffer(GL_FRAMEBUFFER, target_fbo.value)
        gl.glDisable(GL_SCISSOR_TEST)
        gl.glDisable(GL_BLEND)
        gl.glViewport(0, 0, fb_w, fb_h)
        cr, cg, cb = scene.clear_color
        gl.glClearColor(cr, cg, cb, 1.0)
        gl.glClear(GL_COLOR_BUFFER_BIT)

        has_visual = (scene.base_a is not None or scene.base_b is not None
                      or bool(scene.overlays) or scene.cairo_overlay is not None)
        if not has_visual:
            return

        vx, vy, vw, vh = viewport_rect
        cx, cy, cw, ch = canvas_rect
        svx = max(0, int(math.floor(vx * scale)))
        svy = max(0, int(math.floor((widget_h - (vy + vh)) * scale)))
        svw = max(1, int(math.ceil(vw * scale)))
        svh = max(1, int(math.ceil(vh * scale)))

        gl.glEnable(GL_SCISSOR_TEST)
        gl.glScissor(svx, svy, svw, svh)
        gl.glClearColor(0.015, 0.015, 0.02, 1.0)
        gl.glClear(GL_COLOR_BUFFER_BIT)

        canvas_ndc = self._rect_to_ndc(cx, cy, cw, ch, float(widget_w), float(widget_h))

        # Base clip(s) + optional two-input GPU transition
        if scene.base_a is not None and scene.base_b is not None and scene.transition is not None:
            if self._fbo_a is None:
                self._fbo_a = _OffscreenFBO(gl)
                self._fbo_b = _OffscreenFBO(gl)
            # Cap intermediate transition FBO at 1920 px longest side (same as viewer sharpness cap).
            tw = max(2, min(1920, int(round(cw * scale))))
            th = max(2, min(1920, int(round(ch * scale))))
            if max(tw, th) > 1920:
                s = 1920.0 / max(tw, th)
                tw, th = max(2, int(round(tw * s))), max(2, int(round(th * s)))
            self._fbo_a.ensure(tw, th)
            self._fbo_b.ensure(tw, th)
            gl.glDisable(GL_SCISSOR_TEST)
            gl.glViewport(0, 0, tw, th)
            full_ndc = (-1.0, 1.0, 1.0, -1.0)

            gl.glBindFramebuffer(GL_FRAMEBUFFER, self._fbo_a.fbo)
            gl.glClearColor(0.0, 0.0, 0.0, 1.0)
            gl.glClear(GL_COLOR_BUFFER_BIT)
            self._draw_layer(scene.base_a, full_ndc, float(tw), float(th), blend=False)

            gl.glBindFramebuffer(GL_FRAMEBUFFER, self._fbo_b.fbo)
            gl.glClearColor(0.0, 0.0, 0.0, 1.0)
            gl.glClear(GL_COLOR_BUFFER_BIT)
            self._draw_layer(scene.base_b, full_ndc, float(tw), float(th), blend=False)

            gl.glBindFramebuffer(GL_FRAMEBUFFER, target_fbo.value)
            gl.glViewport(0, 0, fb_w, fb_h)
            gl.glEnable(GL_SCISSOR_TEST)
            gl.glScissor(svx, svy, svw, svh)
            gl.glDisable(GL_BLEND)

            trans = scene.transition
            gl.glUseProgram(self._trans_prog)
            tu = self._tu
            gl.glUniform4f(tu['u_dst_rect'], *canvas_ndc)
            gl.glUniform1i(tu['u_kind'], _TRANSITION_KIND_MAP.get(trans.kind, 0))
            gl.glUniform1i(tu['u_dir'], _DIRECTION_MAP.get(trans.direction, 0))
            gl.glUniform1f(tu['u_progress'], float(trans.progress))
            gl.glUniform3f(tu['u_colour'], *trans.colour)
            gl.glUniform1f(tu['u_aspect'], max(1e-4, float(cw) / max(1.0, float(ch))))
            gl.glActiveTexture(GL_TEXTURE0)
            gl.glBindTexture(GL_TEXTURE_2D, self._fbo_a.tex)
            gl.glUniform1i(tu['u_tex_a'], 0)
            gl.glActiveTexture(GL_TEXTURE0 + 1)
            gl.glBindTexture(GL_TEXTURE_2D, self._fbo_b.tex)
            gl.glUniform1i(tu['u_tex_b'], 1)
            gl.glBindVertexArray(self._vao)
            gl.glDrawArrays(GL_TRIANGLE_STRIP, 0, 4)
        elif scene.base_a is not None:
            self._draw_layer(scene.base_a, canvas_ndc, cw * scale, ch * scale, blend=False)

        # Video overlays in stacking order
        for ov in scene.overlays:
            rx, ry, rw, rh = ov.rect
            ov_x = cx + rx * cw
            ov_y = cy + ry * ch
            ov_w = rw * cw
            ov_h = rh * ch
            ov_ndc = self._rect_to_ndc(ov_x, ov_y, ov_w, ov_h, float(widget_w), float(widget_h))
            self._draw_layer(ov, ov_ndc, ov_w * scale, ov_h * scale, blend=True)

        # Cached Cairo RGBA overlay (captions, text layers, shapes, static image layers)
        if scene.cairo_overlay is not None:
            self._draw_layer(scene.cairo_overlay, canvas_ndc, cw * scale, ch * scale, blend=True)

        gl.glDisable(GL_SCISSOR_TEST)
        gl.glDisable(GL_BLEND)

    def render_to_rgb(self, scene: SceneSpec, width: int, height: int) -> bytes | None:
        """Render ``scene`` into an offscreen FBO and return top-down RGB bytes.

        Only invoked lazily when a snapshot pixbuf is requested (never during
        normal 60 fps playback).
        """
        if not self.ready or self._gl is None:
            return None
        gl = self._gl
        w = max(2, int(width))
        h = max(2, int(height))
        if self._read_fbo is None:
            self._read_fbo = _OffscreenFBO(gl)
        self._read_fbo.ensure(w, h)

        prev_fbo = ctypes.c_int(0)
        gl.glGetIntegerv(GL_FRAMEBUFFER_BINDING, ctypes.byref(prev_fbo))
        gl.glBindFramebuffer(GL_FRAMEBUFFER, self._read_fbo.fbo)
        try:
            self.render(scene, w, h, 1, (0.0, 0.0, float(w), float(h)), (0.0, 0.0, float(w), float(h)))
            gl.glBindFramebuffer(GL_FRAMEBUFFER, self._read_fbo.fbo)
            gl.glPixelStorei(0x0D05, 1)  # GL_PACK_ALIGNMENT = 1
            buf = (ctypes.c_ubyte * (w * h * 3))()
            gl.glReadPixels(0, 0, w, h, GL_RGB, GL_UNSIGNED_BYTE, buf)
            raw = bytes(buf)
        finally:
            gl.glBindFramebuffer(GL_FRAMEBUFFER, prev_fbo.value)

        # Flip bottom-up OpenGL readback into top-down RGB rows.
        row_bytes = w * 3
        return b''.join(raw[(h - 1 - y) * row_bytes:(h - y) * row_bytes] for y in range(h))

    def destroy(self) -> None:
        gl = self._gl
        if gl is None:
            return
        for slot in self._slots.values():
            try:
                slot.destroy()
            except Exception:
                pass
        self._slots.clear()
        if self._fbo_a is not None:
            self._fbo_a.destroy()
            self._fbo_a = None
        if self._fbo_b is not None:
            self._fbo_b.destroy()
            self._fbo_b = None
        if self._read_fbo is not None:
            self._read_fbo.destroy()
            self._read_fbo = None
        if self._vao:
            vao = ctypes.c_uint(self._vao)
            gl.glDeleteVertexArrays(1, ctypes.byref(vao))
            self._vao = 0
        if self._layer_prog:
            gl.glDeleteProgram(self._layer_prog)
            self._layer_prog = 0
        if self._trans_prog:
            gl.glDeleteProgram(self._trans_prog)
            self._trans_prog = 0
        self.ready = False
        self._gl = None

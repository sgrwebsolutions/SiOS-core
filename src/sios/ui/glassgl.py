"""OpenGL ES renderer for the Breath evolved liquid-glass form (GTK4 GLArea).

Uses ctypes against libGL/libGLESv2 so no PyOpenGL dependency is needed.
Any failure raises GlassGLError; the caller falls back to pre-rendered frames.
"""

from __future__ import annotations

import ctypes
import ctypes.util
from pathlib import Path
from typing import Any

from sios.ui.glassform import ASSET_DIR, SPRITES

GL_FRAGMENT_SHADER = 0x8B30
GL_VERTEX_SHADER = 0x8B31
GL_COMPILE_STATUS = 0x8B81
GL_LINK_STATUS = 0x8B82
GL_TEXTURE_2D = 0x0DE1
GL_TEXTURE0 = 0x84C0
GL_RGBA = 0x1908
GL_UNSIGNED_BYTE = 0x1401
GL_TEXTURE_MIN_FILTER = 0x2801
GL_TEXTURE_MAG_FILTER = 0x2800
GL_LINEAR = 0x2601
GL_TEXTURE_WRAP_S = 0x2802
GL_TEXTURE_WRAP_T = 0x2803
GL_CLAMP_TO_EDGE = 0x812F
GL_TRIANGLE_STRIP = 0x0005
GL_COLOR_BUFFER_BIT = 0x4000
GL_BLEND = 0x0BE2
GL_ONE = 1
GL_ONE_MINUS_SRC_ALPHA = 0x0303
GL_UNPACK_ALIGNMENT = 0x0CF5

VERT = b"""#version 300 es
precision highp float;
out vec2 vUV;
void main() {
    vec2 p = vec2(float((gl_VertexID << 1) & 2), float(gl_VertexID & 2));
    vUV = vec2(p.x, 1.0 - p.y);
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""


class GlassGLError(RuntimeError):
    pass


def _load_lib() -> Any:
    for name in ("libGLESv2.so.2", "libGL.so.1"):
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    raise GlassGLError("no OpenGL library")


class _GL:
    def __init__(self) -> None:
        lib = _load_lib()
        self.lib = lib
        c = ctypes
        lib.glCreateShader.restype = c.c_uint
        lib.glCreateProgram.restype = c.c_uint
        lib.glGetUniformLocation.restype = c.c_int
        lib.glGetUniformLocation.argtypes = [c.c_uint, c.c_char_p]
        lib.glCreateShader.argtypes = [c.c_uint]
        lib.glShaderSource.argtypes = [c.c_uint, c.c_int, c.POINTER(c.c_char_p), c.c_void_p]
        lib.glCompileShader.argtypes = [c.c_uint]
        lib.glGetShaderiv.argtypes = [c.c_uint, c.c_uint, c.POINTER(c.c_int)]
        lib.glGetShaderInfoLog.argtypes = [c.c_uint, c.c_int, c.c_void_p, c.c_char_p]
        lib.glAttachShader.argtypes = [c.c_uint, c.c_uint]
        lib.glLinkProgram.argtypes = [c.c_uint]
        lib.glGetProgramiv.argtypes = [c.c_uint, c.c_uint, c.POINTER(c.c_int)]
        lib.glGetProgramInfoLog.argtypes = [c.c_uint, c.c_int, c.c_void_p, c.c_char_p]
        lib.glUseProgram.argtypes = [c.c_uint]
        lib.glUniform1i.argtypes = [c.c_int, c.c_int]
        lib.glUniform1f.argtypes = [c.c_int, c.c_float]
        lib.glUniform2f.argtypes = [c.c_int, c.c_float, c.c_float]
        lib.glGenVertexArrays.argtypes = [c.c_int, c.POINTER(c.c_uint)]
        lib.glBindVertexArray.argtypes = [c.c_uint]
        lib.glGenTextures.argtypes = [c.c_int, c.POINTER(c.c_uint)]
        lib.glBindTexture.argtypes = [c.c_uint, c.c_uint]
        lib.glActiveTexture.argtypes = [c.c_uint]
        lib.glPixelStorei.argtypes = [c.c_uint, c.c_int]
        lib.glTexImage2D.argtypes = [c.c_uint, c.c_int, c.c_int, c.c_int, c.c_int, c.c_int, c.c_uint, c.c_uint, c.c_char_p]
        lib.glTexParameteri.argtypes = [c.c_uint, c.c_uint, c.c_int]
        lib.glViewport.argtypes = [c.c_int, c.c_int, c.c_int, c.c_int]
        lib.glClearColor.argtypes = [c.c_float, c.c_float, c.c_float, c.c_float]
        lib.glClear.argtypes = [c.c_uint]
        lib.glEnable.argtypes = [c.c_uint]
        lib.glDisable.argtypes = [c.c_uint]
        lib.glBlendFunc.argtypes = [c.c_uint, c.c_uint]
        lib.glDrawArrays.argtypes = [c.c_uint, c.c_int, c.c_int]


class GlassGLRenderer:
    """Compiles the shader and draws one form per GLArea render."""

    def __init__(self) -> None:
        self.gl = _GL().lib
        self.prog: int | None = None
        self.textures: dict[str, tuple[int, int, int]] = {}
        self.vao: int | None = None

    # -- setup -------------------------------------------------------------
    def _compile(self, kind: int, src: bytes) -> int:
        gl = self.gl
        sh = gl.glCreateShader(kind)
        buf = ctypes.c_char_p(src)
        gl.glShaderSource(sh, 1, ctypes.byref(buf), None)
        gl.glCompileShader(sh)
        ok = ctypes.c_int(0)
        gl.glGetShaderiv(sh, GL_COMPILE_STATUS, ctypes.byref(ok))
        if not ok.value:
            log = ctypes.create_string_buffer(4096)
            gl.glGetShaderInfoLog(sh, 4096, None, log)
            raise GlassGLError("shader compile failed: " + log.value.decode(errors="replace"))
        return sh

    def init(self) -> None:
        gl = self.gl
        frag = (ASSET_DIR / "glass.frag").read_bytes()
        vs = self._compile(GL_VERTEX_SHADER, VERT)
        fs = self._compile(GL_FRAGMENT_SHADER, frag)
        prog = gl.glCreateProgram()
        gl.glAttachShader(prog, vs)
        gl.glAttachShader(prog, fs)
        gl.glLinkProgram(prog)
        ok = ctypes.c_int(0)
        gl.glGetProgramiv(prog, GL_LINK_STATUS, ctypes.byref(ok))
        if not ok.value:
            log = ctypes.create_string_buffer(4096)
            gl.glGetProgramInfoLog(prog, 4096, None, log)
            raise GlassGLError("program link failed: " + log.value.decode(errors="replace"))
        self.prog = prog
        vao = ctypes.c_uint(0)
        gl.glGenVertexArrays(1, ctypes.byref(vao))
        self.vao = vao.value

    def _texture(self, name: str) -> tuple[int, int, int]:
        if name in self.textures:
            return self.textures[name]
        from gi.repository import GdkPixbuf

        pb = GdkPixbuf.Pixbuf.new_from_file(str(ASSET_DIR / SPRITES[name]))
        if not pb.get_has_alpha():
            pb = pb.add_alpha(False, 0, 0, 0)
        w, h, stride, n = pb.get_width(), pb.get_height(), pb.get_rowstride(), pb.get_n_channels()
        raw = pb.get_pixels()
        data = bytearray(w * h * 4)
        for y in range(h):
            row = raw[y * stride : y * stride + w * n]
            data[y * w * 4 : (y + 1) * w * 4] = row[: w * 4]
        gl = self.gl
        tex = ctypes.c_uint(0)
        gl.glGenTextures(1, ctypes.byref(tex))
        gl.glBindTexture(GL_TEXTURE_2D, tex.value)
        gl.glPixelStorei(GL_UNPACK_ALIGNMENT, 1)
        gl.glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, w, h, 0, GL_RGBA, GL_UNSIGNED_BYTE, bytes(data))
        for p, v in (
            (GL_TEXTURE_MIN_FILTER, GL_LINEAR),
            (GL_TEXTURE_MAG_FILTER, GL_LINEAR),
            (GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE),
            (GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE),
        ):
            gl.glTexParameteri(GL_TEXTURE_2D, p, v)
        self.textures[name] = (tex.value, w, h)
        return self.textures[name]

    # -- draw --------------------------------------------------------------
    def draw(self, width: int, height: int, *, mode: int, time_s: float, progress: float,
             form: str, sprite_units: float) -> None:
        gl = self.gl
        if self.prog is None:
            self.init()
        tex, tw, th = self._texture(form)
        gl.glViewport(0, 0, width, height)
        gl.glDisable(GL_BLEND)
        gl.glClearColor(0.0, 0.0, 0.0, 0.0)
        gl.glClear(GL_COLOR_BUFFER_BIT)
        gl.glEnable(GL_BLEND)
        gl.glBlendFunc(GL_ONE, GL_ONE_MINUS_SRC_ALPHA)
        gl.glUseProgram(self.prog)
        gl.glBindVertexArray(self.vao)

        def loc(n: str) -> int:
            return gl.glGetUniformLocation(self.prog, n.encode())

        gl.glActiveTexture(GL_TEXTURE0)
        gl.glBindTexture(GL_TEXTURE_2D, tex)
        gl.glUniform1i(loc("uForm"), 0)
        if mode == 1:
            lt, _, _ = self._texture("liquid")
            gl.glActiveTexture(GL_TEXTURE0 + 1)
            gl.glBindTexture(GL_TEXTURE_2D, lt)
            gl.glUniform1i(loc("uLiquid"), 1)
        scale = float(sprite_units)
        gl.glUniform2f(loc("uView"), float(width), float(height))
        gl.glUniform2f(loc("uSprite"), float(tw), float(th))
        gl.glUniform1f(loc("uScale"), float(scale))
        cx, cy = SPRITE_CENTERS[form]
        gl.glUniform2f(loc("uCenter"), float(cx), float(cy))
        gl.glUniform1f(loc("uTime"), float(time_s))
        gl.glUniform1i(loc("uMode"), int(mode))
        gl.glUniform1f(loc("uProgress"), float(progress))
        gl.glUniform2f(loc("uSilY"), 37.0, 435.0)
        gl.glDrawArrays(GL_TRIANGLE_STRIP, 0, 4)
        gl.glBindVertexArray(0)


SPRITE_CENTERS = {
    "home": (291.0, 219.0),
    "ready": (291.5, 239.0),
    "shell": (290.5, 236.0),
    "liquid": (290.5, 236.0),
}

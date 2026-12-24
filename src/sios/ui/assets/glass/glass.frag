#version 300 es
precision highp float;

// Breath evolved liquid-glass form.
// The artwork is the owner's original "Breath evolved" mockup, cut out with a
// soft alpha (home / ready forms, and the working glass shell + liquid).
// The shader animates it: slow organic morph + breathing, liquid fill with a
// sloshing surface, ready glow, listening / speaking pulse.

in vec2 vUV;              // 0..1 across the widget, y down
out vec4 fragColor;

uniform sampler2D uForm;    // home/ready sprite, or working shell
uniform sampler2D uLiquid;  // working liquid
uniform vec2 uView;         // widget size in px
uniform vec2 uSprite;       // sprite size in px
uniform float uScale;       // sprite px -> widget px
uniform vec2 uCenter;       // sprite centre in sprite px
uniform float uTime;
uniform int uMode;          // 0 home, 1 working, 2 ready, 3 listening, 4 speaking
uniform float uProgress;
uniform vec2 uSilY;         // working silhouette top/bottom in sprite px
uniform float uGlow;

const float TAU = 6.2831853;

vec2 warp(vec2 q, float t) {
    // q: sprite px relative to centre. Returns source coordinate.
    float breathe = 1.0 + 0.016 * sin(t * 0.85) + 0.006 * sin(t * 1.7 + 1.0);
    if (uMode == 3 || uMode == 4) {
        breathe += 0.022 * sin(t * (uMode == 4 ? 5.0 : 3.2));
    }
    vec2 p = q / breathe;
    // slow organic morph: smooth, low-amplitude domain warp
    float ax = 7.0;
    float ay = 7.0;
    vec2 d;
    d.x = ax * sin(p.y * 0.0110 + t * 0.55) * cos(p.x * 0.0060 - t * 0.31)
        + 3.0 * sin(p.x * 0.0170 + p.y * 0.0090 + t * 0.42);
    d.y = ay * sin(p.x * 0.0100 - t * 0.47) * cos(p.y * 0.0070 + t * 0.36)
        + 3.0 * cos(p.y * 0.0150 - p.x * 0.0080 + t * 0.39);
    // gentle sway rotation
    float ang = 0.035 * sin(t * 0.33);
    mat2 R = mat2(cos(ang), -sin(ang), sin(ang), cos(ang));
    p = R * p;
    return p + d;
}

void main() {
    vec2 px = vec2(vUV.x, vUV.y) * uView;
    vec2 q = (px - 0.5 * uView) / uScale;
    float t = uTime;
    vec2 s = warp(q, t);
    vec2 uv = (s + uCenter) / uSprite;
    // Outside the sprite must be fully transparent.  Without this, GL_CLAMP_TO_EDGE
    // smears a non-transparent border texel (the ready sprite touches its bottom
    // edge) into a vertical streak below the form.
    float inside = step(0.0, uv.x) * step(uv.x, 1.0) * step(0.0, uv.y) * step(uv.y, 1.0);

    vec4 form = texture(uForm, uv) * inside;
    vec3 rgb = form.rgb;
    float a = form.a;

    if (uMode == 1) {
        float top = uSilY.x;
        float bot = uSilY.y;
        float prog = clamp(uProgress, 0.0, 1.0);
        float level = bot - (bot - top) * prog;
        float xn = s.x / 170.0;
        float slosh = 4.0 * sin(xn * 2.2 + t * 1.6) + 1.8 * sin(xn * 4.1 - t * 2.3);
        // fade slosh near empty/full
        slosh *= smoothstep(0.0, 0.12, prog) * smoothstep(1.0, 0.88, prog);
        float surf = level + slosh;
        vec4 liq = texture(uLiquid, uv) * inside;
        float below = smoothstep(-1.5, 1.5, s.y + uCenter.y - surf);
        float la = liq.a * below;
        // liquid under the shell
        rgb = mix(rgb, liq.rgb, la * (1.0 - 0.0));
        a = a + la * (1.0 - a);
        // premultiplied mix: compute properly
        vec3 formP = form.rgb * form.a;
        vec3 liqP = liq.rgb * la;
        vec3 outP = liqP * (1.0 - form.a) + formP;
        float outA = la * (1.0 - form.a) + form.a;
        // meniscus highlight
        float dist = abs(s.y + uCenter.y - surf);
        float men = (1.0 - smoothstep(0.8, 3.6, dist)) * step(0.02, prog) * step(prog, 0.985) * liq.a;
        vec3 mcol = mix(vec3(1.0, 0.94, 0.91), vec3(0.91, 0.91, 1.0), smoothstep(-0.6, 0.6, xn));
        outP = outP * (1.0 - 0.75 * men) + mcol * 0.75 * men;
        outA = outA * (1.0 - 0.75 * men) + 0.75 * men;
        fragColor = vec4(outP, outA);
        return;
    }

    vec3 p = rgb * a;
    if (uMode == 2) {
        float pulse = 0.5 + 0.5 * sin(t * 1.1);
        p = p * (1.0 + 0.06 + 0.05 * pulse);
        p = min(p, vec3(a));
    }
    if (uMode == 3 || uMode == 4) {
        float pulse = 0.5 + 0.5 * sin(t * (uMode == 4 ? 5.0 : 3.2));
        p = min(p * (1.0 + 0.08 * pulse), vec3(a));
    }
    fragColor = vec4(p, a);
}

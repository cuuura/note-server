"""사용자가 추가하는 항목(업무 구분 등)의 추천 색.

이름을 해시(FNV-1a)해 시작 색상(hue)을 정하고, 황금각(137.508°)씩 돌려 가며 후보를 만든다. 후보는
- 화면 테마의 카드 배경과 대비 3:1 이상(light: 흰 카드, dark: 어두운 카드, both: 둘 다)
- 이미 쓰는 색(taken)과 OKLab 거리 min_d 이상
을 만족해야 한다. 자리가 모자라면 거리 기준을 단계적으로 낮춘다. 같은 이름·같은 taken·같은 테마면 늘 같은 결과다.

웹 화면(설정 > 업무 구분)도 같은 규칙을 JS로 쓴다(SUGGEST_JS). 두 구현은 tests/test_colors.py가 같은지 확인한다.
"""

from __future__ import annotations

import math
import re

CARD_BG = {"light": "#ffffff", "dark": "#212321"}
BASE_L = {"light": 0.52, "dark": 0.76, "both": 0.60}
L_OFFSETS = (0.0, 0.07, -0.07)
CHROMA = 0.13
MIN_CONTRAST = 3.0
# 거리 기준(OKLab). 앞에서부터 쓰고, 후보가 모자라면 다음 값으로 낮춘다.
THRESHOLDS = (0.09, 0.065, 0.045, 0.03, 0.015)
# 화면이 이미 뜻을 담아 쓰는 색(기한 지남·오류 빨강)과 겹치지 않게 늘 피한다.
RESERVED = ("#b42318", "#f08a7a")
GOLDEN = 137.508
STEPS = 360
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


def name_hash(name: str) -> int:
    h = 0x811C9DC5
    for b in name.strip().lower().encode("utf-8"):
        h = ((h ^ b) * 0x01000193) & 0xFFFFFFFF
    return h


def _lin(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _gam(c: float) -> float:
    return 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def _oklab_to_lin(L: float, a: float, b: float) -> tuple[float, float, float]:
    l_ = L + 0.3963377774 * a + 0.2158037573 * b
    m_ = L - 0.1055613458 * a - 0.0638541728 * b
    s_ = L - 0.0894841775 * a - 1.2914855480 * b
    l, m, s = l_ * l_ * l_, m_ * m_ * m_, s_ * s_ * s_
    return (4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
            -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
            -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s)


def _hex_to_lab(hx: str) -> tuple[float, float, float]:
    r, g, b = (_lin(int(hx[i:i + 2], 16) / 255) for i in (1, 3, 5))
    l = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b
    l, m, s = (math.copysign(abs(v) ** (1 / 3), v) for v in (l, m, s))
    return (0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
            1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
            0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s)


def _luminance(hx: str) -> float:
    r, g, b = (_lin(int(hx[i:i + 2], 16) / 255) for i in (1, 3, 5))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    x, y = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (x + 0.05) / (y + 0.05)


def _oklch_hex(L: float, C: float, h: float) -> str | None:
    """sRGB 안에 들도록 채도를 조금씩 낮춘다. 끝내 못 들면 None."""
    rad = math.radians(h)
    while C >= 0.03:
        rgb = _oklab_to_lin(L, C * math.cos(rad), C * math.sin(rad))
        if all(-1e-4 <= v <= 1 + 1e-4 for v in rgb):
            return "#" + "".join(f"{math.floor(min(1.0, max(0.0, _gam(max(0.0, v)))) * 255 + 0.5):02x}" for v in rgb)
        C -= 0.01
    return None


def _readable(hx: str, mode: str) -> bool:
    bgs = CARD_BG.values() if mode == "both" else (CARD_BG[mode],)
    return all(contrast(hx, bg) >= MIN_CONTRAST for bg in bgs)


def _dist(p: tuple[float, float, float], q: tuple[float, float, float]) -> float:
    return math.sqrt((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 + (p[2] - q[2]) ** 2)


def candidates(name: str, taken: list[str] | tuple[str, ...] = (), mode: str = "both", n: int = 8) -> list[str]:
    """조건을 만족하는 추천 색 n개(앞일수록 우선). 🎲 버튼은 이 목록을 차례로 돈다."""
    if mode not in BASE_L:
        mode = "both"
    used = [_hex_to_lab(c.lower()) for c in list(taken) + list(RESERVED) if isinstance(c, str) and _HEX.match(c)]
    h0 = name_hash(name) % 360
    pool: list[tuple[str, tuple[float, float, float]]] = []
    for i in range(STEPS):
        hx = _oklch_hex(BASE_L[mode] + L_OFFSETS[i % 3], CHROMA, (h0 + i * GOLDEN) % 360)
        if hx and _readable(hx, mode) and all(hx != p[0] for p in pool):
            pool.append((hx, _hex_to_lab(hx)))
    out: list[str] = []
    picked: list[tuple[float, float, float]] = []
    for th in THRESHOLDS:
        for hx, lab in pool:
            if len(out) >= n:
                return out
            if hx in out:
                continue
            # 후보끼리도 조금은 떨어지게(🎲가 비슷한 색만 돌지 않게)
            if all(_dist(lab, u) >= th for u in used) and all(_dist(lab, p) >= th / 2 for p in picked):
                out.append(hx)
                picked.append(lab)
    for hx, _ in pool:  # 꽉 찼을 때도 색은 준다
        if len(out) >= n:
            break
        if hx not in out:
            out.append(hx)
    return out


def suggest(name: str, taken: list[str] | tuple[str, ...] = (), mode: str = "both") -> str:
    c = candidates(name, taken, mode, 1)
    return c[0] if c else "#8a948f"


# 위 규칙을 그대로 옮긴 브라우저용 코드. window.suggestColors(name, taken, mode, n)
SUGGEST_JS = r"""
window.suggestColors = (function () {
  const CARD_BG = {light: '#ffffff', dark: '#212321'}, BASE_L = {light: 0.52, dark: 0.76, both: 0.60};
  const L_OFFSETS = [0, 0.07, -0.07], CHROMA = 0.13, MIN_CONTRAST = 3.0;
  const THRESHOLDS = [0.09, 0.065, 0.045, 0.03, 0.015], RESERVED = ['#b42318', '#f08a7a'];
  const GOLDEN = 137.508, STEPS = 360, HEX = /^#[0-9a-fA-F]{6}$/;
  function nameHash(name) { let h = 0x811C9DC5;
    for (const b of new TextEncoder().encode(String(name).trim().toLowerCase())) h = Math.imul(h ^ b, 0x01000193) >>> 0;
    return h; }
  const lin = c => c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  const gam = c => c <= 0.0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - 0.055;
  const cbrt = v => Math.sign(v) * Math.abs(v) ** (1 / 3);
  function labToLin(L, a, b) {
    const l_ = L + 0.3963377774 * a + 0.2158037573 * b, m_ = L - 0.1055613458 * a - 0.0638541728 * b,
      s_ = L - 0.0894841775 * a - 1.2914855480 * b, l = l_ * l_ * l_, m = m_ * m_ * m_, s = s_ * s_ * s_;
    return [4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
      -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
      -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s]; }
  const rgbOf = hx => [1, 3, 5].map(i => lin(parseInt(hx.slice(i, i + 2), 16) / 255));
  function hexToLab(hx) { const [r, g, b] = rgbOf(hx);
    const l = cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b),
      m = cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b),
      s = cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
    return [0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
      1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
      0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s]; }
  function lum(hx) { const [r, g, b] = rgbOf(hx); return 0.2126 * r + 0.7152 * g + 0.0722 * b; }
  function contrast(a, b) { const x = lum(a), y = lum(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); }
  function oklchHex(L, C, h) { const rad = h * Math.PI / 180;
    while (C >= 0.03) { const rgb = labToLin(L, C * Math.cos(rad), C * Math.sin(rad));
      if (rgb.every(v => v >= -1e-4 && v <= 1 + 1e-4))
        return '#' + rgb.map(v => Math.floor(Math.min(1, Math.max(0, gam(Math.max(0, v)))) * 255 + 0.5)
          .toString(16).padStart(2, '0')).join('');
      C -= 0.01; }
    return null; }
  const readable = (hx, mode) => (mode === 'both' ? [CARD_BG.light, CARD_BG.dark] : [CARD_BG[mode]])
    .every(bg => contrast(hx, bg) >= MIN_CONTRAST);
  const dist = (p, q) => Math.sqrt((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 + (p[2] - q[2]) ** 2);
  return function (name, taken, mode, n) {
    if (!(mode in BASE_L)) mode = 'both'; n = n || 8;
    const used = (taken || []).concat(RESERVED).filter(c => typeof c === 'string' && HEX.test(c))
      .map(c => hexToLab(c.toLowerCase()));
    const h0 = nameHash(name || '') % 360, pool = [];
    for (let i = 0; i < STEPS; i++) {
      const hx = oklchHex(BASE_L[mode] + L_OFFSETS[i % 3], CHROMA, (h0 + i * GOLDEN) % 360);
      if (hx && readable(hx, mode) && !pool.some(p => p[0] === hx)) pool.push([hx, hexToLab(hx)]); }
    const out = [], picked = [];
    for (const th of THRESHOLDS) for (const [hx, lab] of pool) {
      if (out.length >= n) return out;
      if (out.includes(hx)) continue;
      if (used.every(u => dist(lab, u) >= th) && picked.every(p => dist(lab, p) >= th / 2)) { out.push(hx); picked.push(lab); } }
    for (const [hx] of pool) { if (out.length >= n) break; if (!out.includes(hx)) out.push(hx); }
    return out; };
})();
"""

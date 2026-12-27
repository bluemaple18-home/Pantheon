"""產生四個主題的金線刻版圖（命盤羅盤、人格花窗、塔羅星星牌、星座圓盤）；純線稿，由樣式決定顏色。"""
from __future__ import annotations

import math
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "app/web/static"
C = 200.0

# 十二星座符號以線條自繪，避免各裝置把字元換成彩色貼圖。
ZODIAC = (
    "M12 21V10C12 5 9 3 6.500 4C4 5 4 8.500 6.500 9.500M12 10C12 5 15 3 17.500 4C20 5 20 8.500 17.500 9.500",
    "M12 21A5.500 5.500 0 1 0 12 10A5.500 5.500 0 1 0 12 21M5 3C6 8 8.500 10 12 10C15.500 10 18 8 19 3",
    "M5 3.500C9 6 15 6 19 3.500M5 20.500C9 18 15 18 19 20.500M9 5.500V18.500M15 5.500V18.500",
    "M7 12A2.600 2.600 0 1 0 7 6.800A2.600 2.600 0 1 0 7 12M4.500 8.500C7 4 15 3.500 20 7M17 17.200A2.600 2.600 0 1 0 17 12A2.600 2.600 0 1 0 17 17.200M19.500 15.500C17 20 9 20.500 4 17",
    "M7 17A3 3 0 1 0 7 11A3 3 0 1 0 7 17M9.300 12C6 7 8 3 12.500 3.500C18 4 17 9 15 13C13.500 16.500 14 20.500 18.500 19.500",
    "M3.500 5C5.500 5 5.500 6.500 5.500 8.500V18M5.500 8.500C5.500 4.500 9.500 4.500 9.500 8.500V18M9.500 8.500C9.500 4.500 13.500 4.500 13.500 8.500V16.500C13.500 19 15 21 18.500 21M13.500 11C16 7.500 20 9.500 18.500 13C17.500 16 14 18.500 11.500 20",
    "M4 20H20M4 16H9C5.500 13 6.500 6 12 6C17.500 6 18.500 13 15 16H20",
    "M3 5C5 5 5 6.500 5 8.500V18M5 8.500C5 4.500 9 4.500 9 8.500V18M9 8.500C9 4.500 13 4.500 13 8.500V16C13 19 15 19.500 19.500 19.500M17 16.800L20 19.500L17 22.200",
    "M5 19.500L19.500 5M11.500 4.500H19.800V12.800M7 10.500L13.800 17.300",
    "M4 4.500C7 4.500 7 7.500 7 10.500V16M7 10C7 4.500 13 4.500 13 10V16.500C13 19.500 11.500 21 9 21M13 15.500C13 11.500 20 11.500 20 15.500C20 19.500 13 19.500 13 15.500",
    "M3 10L6.800 7L10.200 10L13.800 7L17.200 10L21 7M3 17L6.800 14L10.200 17L13.800 14L17.200 17L21 14",
    "M6.500 3.500C10 8.500 10 15.500 6.500 20.500M17.500 3.500C14 8.500 14 15.500 17.500 20.500M4.500 12H19.500",
)


def polar(radius: float, degrees: float) -> tuple[float, float]:
    """以正上方為零度、順時針計算座標。"""
    angle = math.radians(degrees - 90)
    return C + radius * math.cos(angle), C + radius * math.sin(angle)


def circle(radius: float, width: float = 0.8, opacity: float = 1, extra: str = "", x: float = C, y: float = C) -> str:
    return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{radius:g}" stroke-width="{width:g}" opacity="{opacity:g}"{extra}/>'


def line(a: tuple[float, float], b: tuple[float, float], width: float = 0.8, opacity: float = 1) -> str:
    return f'<path d="M{a[0]:.1f} {a[1]:.1f}L{b[0]:.1f} {b[1]:.1f}" stroke-width="{width:g}" opacity="{opacity:g}"/>'


def ticks(inner: float, outer: float, count: int, width: float = 0.7, opacity: float = 0.8, offset: float = 0) -> str:
    path = "".join(
        "M{:.1f} {:.1f}L{:.1f} {:.1f}".format(*polar(inner, i * 360 / count + offset), *polar(outer, i * 360 / count + offset))
        for i in range(count))
    return f'<path d="{path}" stroke-width="{width:g}" opacity="{opacity:g}"/>'


def star(x: float, y: float, long: float, short: float, points: int = 4, turn: float = 0) -> str:
    pairs = []
    for i in range(points * 2):
        radius = long if i % 2 == 0 else short
        angle = math.radians(i * 180 / points - 90 + turn)
        pairs.append(f"{x + radius * math.cos(angle):.1f} {y + radius * math.sin(angle):.1f}")
    return "M" + "L".join(pairs) + "Z"


def svg(parts: list[str]) -> str:
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 400" fill="none" stroke="#000" '
            'stroke-linecap="round" stroke-linejoin="round">' + "".join(parts) + "</svg>\n")


def text(value: str, radius: float, degrees: float, size: float) -> str:
    x, y = polar(radius, degrees)
    return (f'<text x="{x:.1f}" y="{y:.1f}" transform="rotate({degrees:g} {x:.1f} {y:.1f})" font-size="{size:g}" fill="#000" stroke="none" '
            f'text-anchor="middle" dominant-baseline="central" font-family="Songti TC,Noto Serif TC,PMingLiU,serif">{value}</text>')


def fortune() -> str:
    """羅盤：南方在上，由外到內為刻度、二十四分、十二地支、後天八卦與太極。"""
    parts = [circle(192, 1.4), circle(186, 0.5, 0.7), ticks(178, 186, 120, 0.5, 0.7), ticks(174, 186, 24, 0.9),
             circle(174, 0.8), circle(140, 0.8), ticks(140, 174, 12, 0.5, 0.55, 15)]
    parts += [text(value, 157, i * 30, 19) for i, value in enumerate("午未申酉戌亥子丑寅卯辰巳")]
    parts += [circle(134, 0.5, 0.6), circle(84, 0.8), circle(78, 0.5, 0.6), ticks(84, 134, 8, 0.5, 0.45, 22.5)]
    # 由內而外的三爻，1 為陽、0 為陰；順時針從正南起：離坤兌乾坎艮震巽。
    for index, lines in enumerate(("101", "000", "110", "111", "010", "001", "100", "011")):
        path = ""
        for level, solid in enumerate(lines):
            y = C - (97 + level * 12)
            path += f"M181 {y:g}H219" if solid == "1" else f"M181 {y:g}H196M204 {y:g}H219"
        parts.append(f'<path d="{path}" stroke-width="3.4" stroke-linecap="butt" transform="rotate({index * 45} 200 200)"/>')
    parts.append('<path d="M200 142A58 58 0 1 1 200 258A58 58 0 1 1 200 142" stroke-width="1"/>'
                 '<path d="M200 142A29 29 0 0 1 200 200A29 29 0 0 0 200 258A58 58 0 0 1 200 142Z" fill="#000" fill-opacity=".82" stroke-width=".8"/>'
                 '<circle cx="200" cy="229" r="6.500" fill="#000" stroke="none"/><circle cx="200" cy="171" r="6.500" stroke-width="1.200"/>')
    return svg(parts)


def personality() -> str:
    """花窗：四組對立傾向交疊成十六個外點。"""
    parts = [circle(192, 1.2), circle(184, 0.5, 0.6), circle(150, 0.6, 0.8), circle(46, 0.8), circle(20, 0.6)]
    for turn in range(0, 180, 45):
        for radius, opacity in ((52, 1), (74, 0.55)):
            parts.append(f'<ellipse cx="200" cy="200" rx="150" ry="{radius}" stroke-width=".9" opacity="{opacity}" transform="rotate({turn} 200 200)"/>')
    for i in range(16):
        x, y = polar(167, i * 22.5)
        parts.append(circle(5 if i % 2 else 9.5, 0.9, 1, "" if i % 2 else ' fill="#000" fill-opacity=".14"', x, y))
        parts.append(line(polar(150, i * 22.5), polar(162 if i % 2 else 157.5, i * 22.5), 0.6, 0.7))
    parts += [text(value, 167, i * 45, 11.5).replace("Songti TC,Noto Serif TC,PMingLiU,serif", "Iowan Old Style,Palatino,Georgia,serif")
              for i, value in enumerate("ENTJISFP")]
    square = "".join(star(C, C, 150, 150, 4, turn) for turn in (0, 22.5, 45, 67.5))
    parts += [f'<path d="{square}" stroke-width=".45" opacity=".5"/>', ticks(184, 192, 96, 0.5, 0.7),
              f'<path d="{star(C, C, 46, 14, 8)}" stroke-width=".9"/>', '<circle cx="200" cy="200" r="4" fill="#000" stroke="none"/>']
    return svg(parts)


def tarot() -> str:
    """星星牌：拱形牌框、八芒主星、七顆小星與月相。"""
    parts = ['<rect x="92" y="14" width="216" height="372" rx="16" stroke-width="1.500"/>',
             '<rect x="101" y="23" width="198" height="354" rx="10" stroke-width=".6" opacity=".7"/>',
             '<path d="M116 330V146A84 84 0 0 1 284 146V330Z" stroke-width="1"/>',
             '<path d="M122 330V146A78 78 0 0 1 278 146V330" stroke-width=".5" opacity=".7"/>']
    center = (200, 160)
    rays = "".join(
        "M{:.1f} {:.1f}L{:.1f} {:.1f}".format(
            center[0] + 60 * math.cos(a), center[1] + 60 * math.sin(a), center[0] + r * math.cos(a), center[1] + r * math.sin(a))
        for i in range(48) for a in [math.radians(i * 7.5)] for r in [72 if i % 2 else 66])
    parts += [f'<path d="{rays}" stroke-width=".7" opacity=".85"/>',
              f'<path d="{star(*center, 54, 13, 8, 22.5)}" stroke-width=".7" opacity=".7"/>',
              f'<path d="{star(*center, 58, 12, 4)}{star(*center, 40, 11, 4, 45)}" fill="#000" fill-opacity=".2" stroke-width="1.100"/>',
              circle(9, 1, 1, ' fill="#000"', *center), circle(16, 0.6, 0.8, "", *center)]
    small = ((146, 118), (254, 118), (138, 176), (262, 176), (152, 232), (248, 232), (200, 252))
    parts.append('<path d="' + "".join(star(x, y, 11, 2.6) for x, y in small) + '" fill="#000" fill-opacity=".55" stroke-width=".6"/>')
    waves = "".join(f"M122 {y}" + "".join(f"q9.750 {-7 if k % 2 else 7} 19.500 0" for k in range(8)) for y in (282, 292, 302, 312, 322))
    parts.append(f'<path d="{waves}" stroke-width=".7" opacity=".75"/>')
    for i, x in enumerate((140, 170, 200, 230, 260)):
        parts.append(circle(8, 0.8, 1, ' fill="#000"' if i == 2 else "", x, 45))
        if i != 2:
            side = 0 if i < 2 else 1
            bulge = 3 if i in (0, 4) else 14
            parts.append(f'<path d="M{x} 37A8 8 0 0 {1 - side} {x} 53A{bulge} {bulge if bulge > 8 else 9} 0 0 {side if i in (0, 4) else 1 - side} {x} 37Z" fill="#000" stroke="none" opacity=".85"/>')
    parts.append('<text x="200" y="354" font-size="20" letter-spacing="5" fill="#000" stroke="none" text-anchor="middle" dominant-baseline="central" font-family="Iowan Old Style,Palatino,Georgia,serif">XVII</text>')
    parts.append('<path d="M116 354H160M240 354H284" stroke-width=".7"/>')
    return svg(parts)


def astro() -> str:
    """星座圓盤：十二宮、五度刻度與行星相位線。"""
    parts = [circle(192, 1.4), circle(187, 0.5, 0.6), ticks(181, 187, 72, 0.5, 0.8), ticks(176, 187, 12, 1), circle(176, 0.7),
             circle(132, 0.9), circle(126, 0.5, 0.6), ticks(132, 176, 12, 0.7, 0.8), circle(54, 0.7), ticks(54, 126, 12, 0.4, 0.4)]
    for i, path in enumerate(ZODIAC):
        x, y = polar(154, i * 30 + 15)
        parts.append(f'<path d="{path}" stroke-width="1.700" transform="translate({x:.1f} {y:.1f}) rotate({i * 30 + 15}) scale(1.080) translate(-12 -12)"/>')
    planets = [12, 58, 101, 132, 187, 221, 252, 308, 341]
    for a in range(len(planets)):
        for b in range(a + 1, len(planets)):
            gap = min(abs(planets[a] - planets[b]), 360 - abs(planets[a] - planets[b]))
            if min(abs(gap - target) for target in (60, 90, 120, 180)) <= 9:
                parts.append(line(polar(118, planets[a]), polar(118, planets[b]), 0.6, 0.7))
    for index, angle in enumerate(planets):
        x, y = polar(118, angle)
        parts.append(circle(4.6 if index % 3 else 6.4, 0.9, 1, ' fill="#000"' if index % 2 else ' fill="#000" fill-opacity=".25"', x, y))
    parts += [ticks(20, 34, 24, 0.7, 0.9), circle(18, 1), '<circle cx="200" cy="200" r="3.500" fill="#000" stroke="none"/>']
    return svg(parts)


def main() -> int:
    for name, build in (("fortune", fortune), ("personality", personality), ("tarot", tarot), ("astro", astro)):
        (STATIC / f"motif-{name}.svg").write_text(build(), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Combmind's "Seven Cells" mark (D-0415) → src/brain/favicon.svg (full colour, switches ink for dark mode),
src/brain/logo-mono.svg (one colour, currentColor), and with --ico (needs Pillow): src/brain/favicon.ico (16–256 px) plus the
installable-app icons icon-192.png, icon-512.png, icon-maskable-512.png and apple-touch-icon.png (docs/ui-brand.md → PWA).
Spec: docs/ui-brand.md → Logo. Run: python3 scripts/make-logo.py [--ico]"""
import io
import math
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src" / "brain"
R, GAP = 15, 2.5
INK, INK_DARK, HONEY_A, HONEY_B = "#26262c", "#ecebe6", "#FFC94A", "#F08A00"


def hexpts(cx, cy, r):
    return [(cx + r * math.cos(math.radians(-90 + 60 * k)), cy + r * math.sin(math.radians(-90 + 60 * k))) for k in range(6)]


def centres():
    d = math.sqrt(3) * R + GAP
    return [(50.0, 50.0)] + [(50 + d * math.cos(math.radians(-60 + 60 * k)), 50 + d * math.sin(math.radians(-60 + 60 * k)))
                             for k in range(6)]


def fmt(pts):
    return " ".join(f"{x:.2f},{y:.2f}" for x, y in pts)


def svg_colour() -> str:
    c = centres()
    s = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="-2 -2 104 104" role="img" aria-label="Combmind">',
         f'<style>.o{{stroke:{INK}}}.n{{fill:{INK}}}@media (prefers-color-scheme:dark){{.o{{stroke:{INK_DARK}}}.n{{fill:{INK_DARK}}}}}</style>',
         f'<defs><linearGradient id="h" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{HONEY_A}"/>'
         f'<stop offset="1" stop-color="{HONEY_B}"/></linearGradient><radialGradient id="g"><stop offset="0" stop-color="#FFD66B" '
         f'stop-opacity=".9"/><stop offset="1" stop-color="#FFD66B" stop-opacity="0"/></radialGradient></defs>',
         '<circle cx="50" cy="50" r="26" fill="url(#g)"/>']
    s += [f'<line x1="50" y1="50" x2="{x:.1f}" y2="{y:.1f}" stroke="url(#h)" stroke-width="2" opacity=".55"/>' for x, y in c[1:]]
    s.append(f'<polygon points="{fmt(hexpts(50, 50, R))}" fill="url(#h)"/>')
    for x, y in c[1:]:
        s.append(f'<polygon class="o" points="{fmt(hexpts(x, y, R))}" fill="none" stroke-width="3" stroke-linejoin="round"/>')
        s.append(f'<circle class="n" cx="{x:.1f}" cy="{y:.1f}" r="3.2"/>')
    return "".join(s) + "</svg>\n"


def svg_mono() -> str:
    c = centres()
    s = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="-2 -2 104 104" role="img" aria-label="Combmind" fill="currentColor">']
    s += [f'<line x1="50" y1="50" x2="{x:.1f}" y2="{y:.1f}" stroke="currentColor" stroke-width="2" opacity=".45"/>' for x, y in c[1:]]
    s.append(f'<polygon points="{fmt(hexpts(50, 50, R))}"/>')
    for x, y in c[1:]:
        s.append(f'<polygon points="{fmt(hexpts(x, y, R))}" fill="none" stroke="currentColor" stroke-width="3" stroke-linejoin="round"/>')
        s.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.2"/>')
    return "".join(s) + "</svg>\n"


def mark(ink_hex: str = INK, S: int = 1024):
    """The full-colour mark on transparent, S×S px (drawn big; callers scale it down)."""
    from PIL import Image, ImageDraw, ImageFilter
    k = S / 104
    P = lambda x, y: ((x + 2) * k, (y + 2) * k)       # noqa: E731
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    cx, cy = P(50, 50)
    gd.ellipse([cx - 22 * k, cy - 22 * k, cx + 22 * k, cy + 22 * k], fill=(255, 214, 107, 150))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(6 * k)))
    d = ImageDraw.Draw(img)
    c = centres()
    for x, y in c[1:]:
        d.line([P(50, 50), P(x, y)], fill=(248, 170, 40, 150), width=int(2 * k))
    grad = Image.new("RGBA", (S, S))
    for yy in range(S):                              # the honey gradient, top-left → bottom-right (approximated by rows)
        t = yy / S
        a = tuple(int(int(HONEY_A[i:i + 2], 16) * (1 - t) + int(HONEY_B[i:i + 2], 16) * t) for i in (1, 3, 5))
        ImageDraw.Draw(grad).line([(0, yy), (S, yy)], fill=a + (255,))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).polygon([P(*p) for p in hexpts(50, 50, R)], fill=255)
    img.paste(grad, (0, 0), mask)
    ink = tuple(int(ink_hex[i:i + 2], 16) for i in (1, 3, 5)) + (255,)
    for x, y in c[1:]:
        pts = [P(*p) for p in hexpts(x, y, R)]
        d.line(pts + [pts[0], pts[1]], fill=ink, width=int(3.4 * k), joint="curve")
        px, py = P(x, y)
        d.ellipse([px - 3.6 * k, py - 3.6 * k, px + 3.6 * k, py + 3.6 * k], fill=ink)
    return img


def ico() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    mark().resize((256, 256), Image.LANCZOS).save(buf, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (256, 256)])
    return buf.getvalue()


def app_icon(size: int, scale: float, rounded: bool) -> bytes:
    """The mark in light ink on the dark --bg: `scale` = the mark's share of the side; rounded = a rounded square on
    transparent (purpose any), else full bleed (maskable / Apple, which round it themselves)."""
    from PIL import Image, ImageDraw
    S = size * 4
    bg = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    if rounded:
        ImageDraw.Draw(bg).rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * 0.22), fill=(28, 28, 31, 255))
    else:
        bg.paste((28, 28, 31, 255), [0, 0, S, S])
    m = int(S * scale)
    bg.alpha_composite(mark(INK_DARK).resize((m, m), Image.LANCZOS), ((S - m) // 2, (S - m) // 2))
    buf = io.BytesIO()
    bg.resize((size, size), Image.LANCZOS).save(buf, format="PNG", optimize=True)
    return buf.getvalue()


if __name__ == "__main__":
    (OUT / "favicon.svg").write_text(svg_colour())
    (OUT / "logo-mono.svg").write_text(svg_mono())
    if "--ico" in sys.argv:
        (OUT / "favicon.ico").write_bytes(ico())
        (OUT / "icon-192.png").write_bytes(app_icon(192, 0.78, True))
        (OUT / "icon-512.png").write_bytes(app_icon(512, 0.78, True))
        (OUT / "icon-maskable-512.png").write_bytes(app_icon(512, 0.62, False))
        (OUT / "apple-touch-icon.png").write_bytes(app_icon(180, 0.72, False))
    print("written:", "favicon.svg logo-mono.svg" + (" favicon.ico + 4 app icons" if "--ico" in sys.argv else ""))

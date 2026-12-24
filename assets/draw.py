"""Draws the mcp-nap artwork: the word mark, the memory chart and the social preview.
Every letter is outlined from JetBrains Mono, so no SVG here holds <text> and none of
them depends on the viewer's fonts.

Needs JetBrains Mono Nerd Font Propo, Regular and Bold, in ~/Library/Fonts
(brew install --cask font-jetbrains-mono-nerd-font).

uv run --no-project --with fonttools python assets/draw.py
rsvg-convert assets/social-preview.svg -o assets/social-preview.png
"""
from pathlib import Path

from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

NIGHT, MOON, AWAKE = "#1B1A4B", "#E9E6FF", "#FFB84D"
MUTED_ON_LIGHT, MUTED_ON_DARK = "#72718F", "#9595A7"

# the 1-session row of the README table (bench/measure.py)
BARE_MB, NAP_MB = 1124, 8

# the lid is as heavy as the Bold hyphen it stands in for
LID, LASH = 116, 84
HALF, TOP, SAG, AIR = 250, -420, 120, 120

CHART_W, CHART_H = 800, 214
AXIS, FULL, ROW_H, ROW_GAP = 115, 600, 30, 18

here = Path(__file__).parent
faces = {}


def face(weight):
    if weight not in faces:
        faces[weight] = TTFont(Path.home() / f"Library/Fonts/JetBrainsMonoNerdFontPropo-{weight}.ttf")
    return faces[weight]


def outline(text, weight, x=0):
    """Path data for text on baseline y=0 in font units, y down, with its ink box."""
    font = face(weight)
    glyphs, cmap = font.getGlyphSet(), font.getBestCmap()
    path = SVGPathPen(glyphs, ntos=lambda v: f"{v:.0f}")
    box = BoundsPen(glyphs)
    for ch in text:
        glyph = glyphs[cmap[ord(ch)]]
        flip = (1, 0, 0, -1, x, 0)
        glyph.draw(TransformPen(path, flip))
        glyph.draw(TransformPen(box, flip))
        x += glyph.width
    return path.getCommands(), box.bounds


def closed_eye(cx):
    """The hyphen as a closed eye: a lid sagging from TOP and three lashes square to it.
    Returns lid path, lash path, ink box."""
    lid = f"M{cx - HALF:.0f} {TOP}Q{cx:.0f} {TOP + 2 * SAG} {cx + HALF:.0f} {TOP}"
    lashes, foot = "", TOP
    for t, length in [(0.2, 165), (0.5, 175), (0.8, 165)]:
        x, y = cx + HALF * (2 * t - 1), TOP + 4 * SAG * t * (1 - t)
        tx, ty = 2 * HALF, 4 * SAG * (1 - 2 * t)
        norm = (tx * tx + ty * ty) ** 0.5
        ex, ey = x - ty / norm * length, y + tx / norm * length
        lashes += f"M{x:.0f} {y:.0f}L{ex:.0f} {ey:.0f}"
        foot = max(foot, ey)
    reach = HALF + LID / 2
    return lid, lashes, (cx - reach, TOP - LID / 2, cx + reach, foot + LASH / 2)


def wordmark(ink, accent):
    mcp, b1 = outline("mcp", "Bold")
    lid, lashes, b2 = closed_eye(b1[2] + AIR + HALF + LID / 2)
    bearing = outline("n", "Bold")[1][0]
    nap, b3 = outline("nap", "Bold", b2[2] + AIR - bearing)
    x0, y0, x1, y1 = zip(b1, b2, b3)
    # lashes first, so the lid covers where they start
    return (f'<path fill="{ink}" d="{mcp}{nap}"/>'
            f'<g fill="none" stroke-linecap="round"><path stroke="{accent}" stroke-width="{LASH}" d="{lashes}"/>'
            f'<path stroke="{ink}" stroke-width="{LID}" d="{lid}"/></g>'), (min(x0), min(y0), max(x1), max(y1))


def svg(body, box, width=None, at=None):
    """A standalone SVG cropped to box, or with width and at, the same thing placed inside another."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    place = ""
    if width:
        place = f' x="{at[0]}" y="{at[1]}" width="{width}" height="{width * h / w:.1f}"'
    ns = "" if width else ' xmlns="http://www.w3.org/2000/svg"'
    return f'<svg{ns}{place} viewBox="{x0:.0f} {y0:.0f} {w:.0f} {h:.0f}">{body}</svg>'


def label(text, x, y, size, fill, weight="Regular"):
    d, _ = outline(text, weight)
    return f'<path fill="{fill}" transform="translate({x} {y}) scale({size / 1000})" d="{d}"/>'


def right(text, x, y, size, fill):
    return label(text, x - len(text) * 0.6 * size, y, size, fill)


def bar(y, mb, fill):
    w = FULL * mb / BARE_MB
    r = min(4, w)
    return (f'<path fill="{fill}" d="M{AXIS} {y}h{w - r:.1f}a{r} {r} 0 0 1 {r} {r}v{ROW_H - 2 * r}'
            f'a{r} {r} 0 0 1 -{r} {r}h-{w - r:.1f}z"/>'), AXIS + w


def bars(ink, muted):
    """Both bars with their names and values, the top bar at y=0, CHART_W wide."""
    low, mid = ROW_H + ROW_GAP, ROW_H / 2 + 5
    bare, bare_end = bar(0, BARE_MB, AWAKE)
    nap, nap_end = bar(low, NAP_MB, ink)
    return "".join([
        f'<rect x="{AXIS - 1}" y="-8" width="1" height="{low + ROW_H + 16}" fill="{muted}" fill-opacity=".5"/>',
        bare, nap,
        right("bare", AXIS - 14, mid, 14, ink),
        right("with mcp-nap", AXIS - 14, low + mid, 14, ink),
        label(f"{BARE_MB} MB", bare_end + 12, mid + 1, 16, ink, "Bold"),
        label(f"{NAP_MB} MB", nap_end + 12, low + mid + 1, 16, ink, "Bold"),
        label(f"{BARE_MB - NAP_MB} MB less per session", nap_end + 96, low + mid, 13, muted),
    ])


def chart(ink, muted):
    parts = [
        label("Memory one session holds while idle", 0, 22, 17, ink, "Bold"),
        label("4 MCP servers: mui, shadcn, playwright, chrome-devtools", 0, 46, 12.5, muted),
        f'<g transform="translate(0 78)">{bars(ink, muted)}</g>',
        label("Resident memory after startup, macOS arm64. Rerun it: python3 bench/measure.py",
              0, CHART_H - 8, 11.5, muted),
    ]
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {CHART_W} {CHART_H}" role="img" '
            f'aria-label="Memory one session holds while idle with 4 MCP servers: {BARE_MB} MB bare, '
            f'{NAP_MB} MB with mcp-nap">' + "".join(parts) + "</svg>\n")


def social():
    """GitHub's social preview, 1280x640, on night with the dark-ground mark and bars."""
    w, h, margin = 1280, 640, 80
    scale = (w - 2 * margin) / CHART_W
    mark, box = wordmark(MOON, AWAKE)
    parts = [
        f'<rect width="{w}" height="{h}" fill="{NIGHT}"/>',
        svg(mark, box, 470, (margin, 84)),
        label("Your MCP servers sleep until you call a tool.", margin, 236, 31, MOON),
        label("Memory one session holds while idle, 4 MCP servers", margin, 340, 20, MUTED_ON_DARK),
        f'<g transform="translate({margin} 376) scale({scale})">{bars(MOON, MUTED_ON_DARK)}</g>',
        label("uvx mcp-nap setup", margin, 566, 21, MUTED_ON_DARK),
    ]
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
            + "".join(parts) + "</svg>\n")


if __name__ == "__main__":
    for tone, ink, muted in [("light", NIGHT, MUTED_ON_LIGHT), ("dark", MOON, MUTED_ON_DARK)]:
        (here / f"wordmark-{tone}.svg").write_text(svg(*wordmark(ink, AWAKE)) + "\n")
        (here / f"chart-{tone}.svg").write_text(chart(ink, muted))
    (here / "social-preview.svg").write_text(social())

# /// script
# requires-python = ">=3.11"
# dependencies = ["resvg_py"]
# ///
"""Draw the icon: a grain in the middle with its husks coming away, which is what winnowing is.

Run it with `uv run dev/icon/draw.py`. Everything is drawn on a 90-unit tile with corners of 20,
Apple's icon shape near enough. 

- The husks sit one higher and one lower, with a clear gap, so they read as leaving the grain.
- The grain is smooth, with no line down its middle, and holds the center: it's what the eye goes to.
- The browser tab's version drops the shine and the shadow and has bolder husks.
"""
import pathlib
import resvg_py

TILE = 90


def tile(top, bottom):
    return (f'<defs><linearGradient id="tile" x2="0" y2="1"><stop stop-color="{top}"/>'
            f'<stop offset="1" stop-color="{bottom}"/></linearGradient></defs>'
            f'<rect width="{TILE}" height="{TILE}" rx="20" fill="url(#tile)"/>')


GREEN = ("#3F6149", "#20342A")
HUSK = "#DCE8DF"
GRAIN = "M0-31C-9-20-16-8-16 7C-16 21-9 29 0 29C9 29 16 21 16 7C16-8 9-20 0-31Z"
SHELL = "M0-26C-13-12-13 12 0 26C-4 10-4-10 0-26Z"
DEFS = ('<defs><radialGradient id="grain" gradientUnits="userSpaceOnUse" cx="-6" cy="6" r="34" fx="-8" fy="3">'
        '<stop stop-color="#FFE3A3"/><stop offset=".45" stop-color="#F2BE5C"/><stop offset="1" stop-color="#B9731E"/>'
        '</radialGradient><filter id="blur" x="-60%" y="-60%" width="220%" height="220%">'
        '<feGaussianBlur stdDeviation="3"/></filter></defs>')


def husk(side, out, slide, size, opacity):
    return (f'<path transform="translate({side * out} {side * slide}) scale({-side * size} {size})" d="{SHELL}" '
            f'fill="{HUSK}" stroke="{HUSK}" stroke-width="2" stroke-linejoin="round" opacity="{opacity}"/>')


def icon(grain, husks, detail):
    shadow = f'<path d="{GRAIN}" transform="translate(3 3)" fill="#0C1A12" opacity=".45" filter="url(#blur)"/>'
    shine = ('<path d="M-9.5 9C-10-1-7-10-3-17" fill="none" stroke="#FFF6DD" stroke-width="2.6" '
             'stroke-linecap="round" opacity=".75"/>')
    return (tile(*GREEN) + DEFS + '<g transform="translate(45 45) rotate(35)">' + husk(-1, *husks) + husk(1, *husks)
        # The grain is fatter at one end, so it's moved 3 up its length to put its weight in the middle.
        + f'<g transform="scale({grain}) translate(0 -3)">{shadow if detail else ""}'
          f'<path d="{GRAIN}" fill="url(#grain)"/>{shine if detail else ""}</g></g>')


BIG = icon(.95, (24, 9, .82, .5), detail=True)
SMALL = icon(1.02, (27, 8, .86, .7), detail=False)


def svg(body):
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {TILE} {TILE}">{body}</svg>'


root = pathlib.Path(__file__).resolve().parents[2]
(root / "docs/icon.png").write_bytes(bytes(resvg_py.svg_to_bytes(svg_string=svg(BIG), width=512, height=512)))
(root / "ref/favicon.svg").write_text(svg(SMALL) + "\n")
print("wrote docs/icon.png and ref/favicon.svg")

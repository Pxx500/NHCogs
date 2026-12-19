"""Static Pillow artwork for the six-button CAPTCHA test puzzles."""

from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from NHCogs.messages import message

from .captcha_puzzles import SIX

DARK = "#101b2c"
SLATE = "#283955"
GOLD = "#ffcf62"
MINT = "#74efd2"
WHITE = "#fffcf1"
PINS = "ABCDEF"
COLORS = ("#ff4141", "#419aff", "#5edd74", "#fff45d", "#ff82cd", "#ff902c")
TILE = (420, 280)


@lru_cache(maxsize=1)
def _atlas():
    with Image.open(Path(__file__).with_name("captcha_tiles.webp")) as sheet:
        return sheet.convert("RGBA")


def _sprite(index):
    x, y = index % 8 * TILE[0], index // 8 * TILE[1]
    return _atlas().crop((x, y, x + TILE[0], y + TILE[1]))


def _text(draw, x, y, value, size=44, color=WHITE):  # noqa: PLR0917 - drawing primitive
    font = ImageFont.load_default(size=size)
    draw.text(
        (x, y), str(value), fill=color, font=font, anchor="mm", stroke_width=1, stroke_fill=color
    )


def _label(draw, value):
    draw.rounded_rectangle((5, 5, 69, 67), 12, DARK, WHITE, 3)
    _text(draw, 37, 35, value)


def _masked_tile(base, mask, centers):
    tile = _sprite(base)
    decorated = _sprite(base + 1)
    for i, (x, y) in enumerate(centers):
        if mask & (1 << i):
            tile.paste(decorated.crop((x - 40, y - 30, x + 40, y + 30)), (x - 40, y - 30))
    return tile


def _machine(values):
    volts, amps, red, fans, warning, serial = values
    tile = Image.new("RGB", TILE, "#bd384c" if red else "#467396")
    draw = ImageDraw.Draw(tile)
    draw.rounded_rectangle((83, 10, 337, 75), 10, DARK)
    _text(draw, 210, 41, f"#{serial}")
    if warning:
        draw.polygon([(375, 6), (415, 76), (335, 76)], GOLD, DARK, 4)
        _text(draw, 375, 51, "!", 38, DARK)
    draw.rounded_rectangle((12, 91, 408, 171), 10, DARK)
    _text(draw, 210, 129, f"{volts} V x {amps} A", 48, MINT)
    for j in range(fans):
        x = 210 + 82 * j - 41 * (fans - 1)
        draw.ellipse((x - 33, 193, x + 33, 259), DARK, WHITE, 3)
        for k in range(4):
            draw.pieslice((x - 26, 200, x + 26, 252), 90 * k, 90 * k + 52, "#abc6e1")
    return tile


def _tile(p, i):
    kind = p["kind"]
    if kind == "rats":
        return _masked_tile(
            56, p["pens"][i], [(112 + 110 * (k % 3), 70 + 134 * (k // 3)) for k in SIX]
        )
    if kind == "machines":
        return _machine(p["machines"][i])
    if kind == "belts":
        top, bottom = p["cells"][i]
        tile = _sprite(int(top < 0) + 2 * int(bottom < 0) + 48)
        draw = ImageDraw.Draw(tile)
        for y, move in ((70, top), (210, bottom)):
            draw.rounded_rectangle((138, y - 46, 282, y + 46), 16, DARK, WHITE, 2)
            _text(draw, 210, y, abs(move), 55, GOLD)
        return tile
    value = p["parents"][i] if i < 0 else p["options"][i]
    if kind == "pasta":
        return _masked_tile(
            54, value, [(130, 106), (210, 98), (290, 106), (134, 172), (210, 180), (286, 172)]
        )
    # Robots occupy the first 32 slots, followed by 16 chickens.
    return _sprite(value + (32 if kind == "chickens" else 0))


def _grid(p):
    parents = p.get("parents", [])
    offset = 296 if parents else 0
    image = Image.new("RGB", (1320, 592 + offset), DARK)
    for i in range(-len(parents), 6):
        tile = _tile(p, i)
        if i < 0:
            x = (1320 - 440 * len(parents)) // 2 + 440 * (len(parents) + i) + 10
            y = 8
            label = PINS[len(parents) + i]
        else:
            x = 14 + 436 * (i % 3)
            y = offset + 10 + 292 * (i // 3)
            label = i + 1
        _label(ImageDraw.Draw(tile), label)
        image.paste(tile, (x, y))
    return image


def _wiring(p):
    image = Image.new("RGB", (1320, 800), DARK)
    draw = ImageDraw.Draw(image)
    for k, pairs in enumerate(p["links"]):
        for i in SIX:
            delta = int(i in pairs) - int(i - 1 in pairs)
            points = []
            for j in range(35):
                t = j / 34
                points.append((116 + k * 136 + j * 4, 72 + 104 * (i + delta * t * t * (3 - 2 * t))))
            draw.line(points, fill="#060d18", width=36)
            draw.line(points, fill=MINT, width=20)
            draw.line(points, fill="#c9fff5", width=4)
    for i in SIX:
        y = 72 + 104 * i
        for x, label in ((78, PINS[i]), (1242, i + 1)):
            selected = label == PINS[p["start"]]
            draw.ellipse((x - 39, y - 39, x + 39, y + 39), GOLD if selected else SLATE, WHITE, 3)
            _text(draw, x, y, label, 46, DARK if selected else WHITE)
        x = 12 + 218 * i
        draw.rounded_rectangle((x, 660, x + 206, 776), 14, SLATE)
        _text(draw, x + 103, 717, f"{i + 1} > {PINS[p['jump'][i]]}", 48, MINT)
    return image


def _color(i):
    return message(
        "honeypot_captcha.turbo." + ("red", "blue", "green", "yellow", "pink", "orange")[i]
    )


def _ink(p):
    image = Image.new("RGB", (1320, 1000), DARK)
    draw = ImageDraw.Draw(image)
    for j, table in enumerate(p["tables"]):
        y = 332 * j
        draw.rounded_rectangle((12, y + 10, 1308, y + 322), 20, SLATE)
        _text(draw, 63, y + 166, PINS[j], 52, MINT)
        for i, word in enumerate(p["order"][j]):
            left = 114 + 396 * (i % 3)
            top = y + 28 + 144 * (i // 3)
            draw.rounded_rectangle((left, top, left + 384, top + 130), 16, DARK)
            _text(draw, left + 192, top + 65, _color(word), 58, COLORS[table[word]])
    for i, step in enumerate(p["steps"]):
        direction = "W>I" if step > 0 else "I>W"
        _text(draw, 134 + 263 * i, 718, PINS[i % 2] + " " + direction, 46, GOLD)
    for i, color in enumerate(p["options"]):
        x, y = 14 + 436 * (i % 3), 776 + 108 * (i // 3)
        draw.rounded_rectangle((x, y, x + 420, y + 96), 12, SLATE)
        _text(draw, x + 40, y + 48, i + 1)
        draw.ellipse((x + 82, y + 27, x + 124, y + 69), COLORS[color])
        _text(draw, x + 278, y + 48, _color(color), 44)
    return image


def _frogs(p):
    image = Image.new("RGB", (1320, 850), DARK)
    draw = ImageDraw.Draw(image)
    frog = _sprite(52).resize((210, 140))
    for i, (a, b, same) in enumerate(p["clues"]):
        y = 8 + i * 140
        draw.rounded_rectangle((12, y, 1308, y + 130), 20, SLATE if i % 2 else "#20324b")
        _text(draw, 65, y + 65, i + 1, 52, GOLD)
        image.paste(frog, (90, y - 5), frog)
        key = "honeypot_captcha.turbo.agree" if same else "honeypot_captcha.turbo.disagree"
        _text(draw, 770, y + 65, message(key, a=a + 1, b=b + 1), 52)
    return image


def _logistics(p):
    image = Image.new("RGB", (1320, 870), DARK)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((10, 5, 1310, 106), 16, SLATE)
    rat = _sprite(53).resize((180, 120))
    image.paste(rat, (-5, 0), rat)
    _text(
        draw,
        370,
        56,
        message("honeypot_captcha.turbo.stock", row=PINS[p["start"]], count=p["initial"]),
        43,
        GOLD,
    )
    for x, word, color, d in ((810, "even", MINT, -1), (1100, "odd", "#ffa0b2", 1)):
        _text(draw, x, 56, message("honeypot_captcha.turbo." + word), 46, color)
        draw.line([(x + 93, 56 - 26 * d), (x + 93, 56 + 25 * d)], color, 8)
        draw.line([(x + 75, 56 + 7 * d), (x + 93, 56 + 25 * d), (x + 111, 56 + 7 * d)], color, 8)
    for k, move in enumerate(p["moves"]):
        _text(draw, 184 + 136 * k, 150, move, 46, GOLD)
    for i in SIX:
        y = 200 + 110 * i
        selected = i == p["start"]
        draw.ellipse((15, y + 4, 105, y + 94), GOLD if selected else SLATE)
        _text(draw, 60, y + 49, PINS[i], 48, DARK if selected else WHITE)
        for k, col in enumerate(p["cells"]):
            x = 122 + 136 * k
            multiply = col[i][0] == "x"
            draw.rounded_rectangle(
                (x, y, x + 124, y + 96), 16, "#533551" if multiply else "#213950"
            )
            _text(draw, x + 62, y + 48, col[i], 52, "#ffbfce" if multiply else WHITE)
        draw.ellipse((1230, y + 6, 1316, y + 92), "#19514d")
        _text(draw, 1273, y + 49, i + 1, 48, MINT)
    return image


def draw_puzzle(p):
    kind = p["kind"]
    fields = {}
    if kind == "wiring":
        fields.update(pin=PINS[p["start"]])
    elif kind == "rats":
        fields.update(rank=p["rank"])
    elif kind == "ink":
        fields.update(color=_color(p["start"]))
    elif kind == "belts":
        fields.update(start=p["start"] + 1)
    elif kind == "frogs":
        fields.update(start=p["start"] + 1, rank=p["rank"], honest=p["honest"])
    elif kind == "pasta" and p["swap"]:
        kind = "pasta_swap"
    render = {"frogs": _frogs, "logistics": _logistics, "wiring": _wiring, "ink": _ink}.get(
        kind, _grid
    )
    return message("honeypot_captcha.turbo." + kind, **fields), render(p)

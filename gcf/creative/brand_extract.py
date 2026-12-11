"""Build a brand kit from a logo image.

Most small teams have a logo and nothing else: no hex codes, no style guide.
``extract_brand`` reads the logo's own colours and turns them into a complete,
contrast-checked :class:`~gcf.creative.brand.BrandKit`:

1. The background is found. A transparent PNG is used as is; on a flat
   background (a JPG on white, a logo on a coloured square) the border colour
   is keyed out, so the logo can be placed on any canvas.
2. The logo's ink is clustered into a few colours in CIE Lab, merging shades
   that look alike (anti-aliasing, gradients).
3. Roles are assigned the way a designer would: the most prominent saturated
   colour is ``primary``; a second, clearly different one is ``secondary``;
   the colour furthest in hue from primary is the ``accent`` for CTAs and
   badges. Missing roles are derived from the primary hue.
4. ``dark``, ``paper`` and ``ink`` are tinted with the primary hue, and every
   pair that is drawn on top of another is pushed until it meets WCAG AA
   (body text 7:1, CTA on dark 4.5:1).

Everything runs offline in a fraction of a second with numpy and Pillow.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Dict, List, Optional, Tuple, Union

import numpy as np
from PIL import Image

from gcf.creative.brand import BrandKit
from gcf.creative.color import RGB, contrast_ratio, rgb_to_hex

_MAX_PIXELS = 160_000  # analyse at most this many pixels
_INK_ALPHA = 128  # alpha at or above this is logo ink
_BG_KEY = 30.0  # Lab ΔE to the border colour below which a pixel is background
_BG_SOFT = 14.0  # ...with a soft edge this wide
_MERGE_DE = 14.0  # colours closer than this are one swatch
_CHROMATIC = 16.0  # Lab chroma above this counts as a colour, below as a neutral
_MIN_SHARE = 0.01  # swatches covering less of the ink than this are noise
_DISTINCT_DE = 18.0  # secondary must differ from primary by at least this


@dataclass(frozen=True)
class Swatch:
    """One colour found in the logo."""

    rgb: RGB
    share: float  # fraction of the logo's ink
    lab: Tuple[float, float, float]

    @property
    def hex(self) -> str:
        return rgb_to_hex(self.rgb)

    @property
    def chroma(self) -> float:
        return float(np.hypot(self.lab[1], self.lab[2]))

    @property
    def hue(self) -> float:
        return float(np.degrees(np.arctan2(self.lab[2], self.lab[1])) % 360)


@dataclass
class BrandExtraction:
    """The kit plus what was found and decided, for the CLI and the UI."""

    kit: BrandKit
    swatches: List[Swatch]
    background: Optional[RGB]  # keyed-out background colour, None if transparent
    logo: Image.Image  # RGBA logo with the background removed
    notes: List[str] = field(default_factory=list)
    contrast: Dict[str, float] = field(default_factory=dict)

    @property
    def light_logo(self) -> bool:
        """True when the logo is light ink (made for dark backgrounds)."""
        if not self.swatches:
            return False
        weight = sum(s.share for s in self.swatches)
        return sum(s.lab[0] * s.share for s in self.swatches) / weight >= 70


# ── colour space ────────────────────────────────────────────────────────────
_M = np.array(
    [
        [0.4124564, 0.3575761, 0.1804375],
        [0.2126729, 0.7151522, 0.0721750],
        [0.0193339, 0.1191920, 0.9503041],
    ]
)
_WHITE = np.array([0.95047, 1.0, 1.08883])


def rgb_to_lab(rgb: np.ndarray) -> np.ndarray:
    """sRGB (0-255, shape ``(..., 3)``) → CIE Lab (D65)."""
    c = np.asarray(rgb, dtype=np.float64) / 255.0
    c = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    xyz = c @ _M.T / _WHITE
    f = np.where(xyz > 216 / 24389, np.cbrt(xyz), (24389 / 27 * xyz + 16) / 116)
    lab = np.empty_like(f)
    lab[..., 0] = 116 * f[..., 1] - 16
    lab[..., 1] = 500 * (f[..., 0] - f[..., 1])
    lab[..., 2] = 200 * (f[..., 1] - f[..., 2])
    return lab


def lab_to_rgb(lab: np.ndarray) -> np.ndarray:
    """CIE Lab → sRGB 0-255 (clipped to the gamut)."""
    lab = np.asarray(lab, dtype=np.float64)
    fy = (lab[..., 0] + 16) / 116
    fx = fy + lab[..., 1] / 500
    fz = fy - lab[..., 2] / 200
    f = np.stack([fx, fy, fz], axis=-1)
    xyz = np.where(f**3 > 216 / 24389, f**3, (116 * f - 16) / (24389 / 27)) * _WHITE
    c = xyz @ np.linalg.inv(_M).T
    c = np.clip(c, 0, 1)
    c = np.where(c <= 0.0031308, 12.92 * c, 1.055 * np.power(c, 1 / 2.4) - 0.055)
    return np.clip(np.round(c * 255), 0, 255)


def _lch(lightness: float, chroma: float, hue: float) -> RGB:
    """An in-gamut colour from Lightness/Chroma/hue, losing chroma rather than hue."""
    h = np.radians(hue)
    for c in np.linspace(chroma, 0, 24):
        lab = np.array([lightness, c * np.cos(h), c * np.sin(h)])
        rgb = lab_to_rgb(lab)
        if np.linalg.norm(rgb_to_lab(rgb) - lab) < 2.5:
            return tuple(int(v) for v in rgb)  # type: ignore[return-value]
    return tuple(int(v) for v in lab_to_rgb(np.array([lightness, 0.0, 0.0])))  # type: ignore[return-value]


def _hue_gap(a: float, b: float) -> float:
    d = abs(a - b) % 360
    return min(d, 360 - d)


# ── background and ink ──────────────────────────────────────────────────────
def _thumb(img: Image.Image) -> Image.Image:
    img = img.convert("RGBA")
    n = img.width * img.height
    if n > _MAX_PIXELS:
        s = (_MAX_PIXELS / n) ** 0.5
        img = img.resize(
            (max(1, round(img.width * s)), max(1, round(img.height * s))),
            Image.Resampling.LANCZOS,
        )
    return img


def remove_background(img: Image.Image) -> Tuple[Image.Image, Optional[RGB]]:
    """Return the logo with its flat background made transparent.

    A logo that already has transparency is returned unchanged. Otherwise the
    median border colour is the background, if the border is uniform enough;
    a busy border (a photo) leaves the image opaque.
    """
    rgba = img.convert("RGBA")
    arr = np.asarray(rgba)
    alpha = arr[..., 3]
    if (alpha < 250).mean() > 0.02:
        return rgba, None
    rgb = arr[..., :3].astype(np.float64)
    border = np.concatenate(
        [
            rgb[:2].reshape(-1, 3),
            rgb[-2:].reshape(-1, 3),
            rgb[:, :2].reshape(-1, 3),
            rgb[:, -2:].reshape(-1, 3),
        ]
    )
    bg = np.median(border, axis=0)
    lab = rgb_to_lab(rgb)
    bg_lab = rgb_to_lab(bg)
    if np.median(np.linalg.norm(rgb_to_lab(border) - bg_lab, axis=1)) > 6 or (
        np.mean(np.linalg.norm(rgb_to_lab(border) - bg_lab, axis=1) < _BG_KEY) < 0.85
    ):
        return rgba, None  # not a flat background
    dist = np.linalg.norm(lab - bg_lab, axis=-1)
    new_alpha = np.clip((dist - (_BG_KEY - _BG_SOFT)) / _BG_SOFT, 0, 1)
    if new_alpha.mean() < 0.005:
        return rgba, None  # nothing would be left: keep it
    # Un-blend anti-aliased edge pixels from the background colour.
    a = new_alpha[..., None]
    fg = np.where(a > 0.02, (rgb - (1 - a) * bg) / np.maximum(a, 1e-3), rgb)
    out = np.dstack([np.clip(fg, 0, 255), new_alpha * 255]).round().astype(np.uint8)
    return Image.fromarray(out, "RGBA"), tuple(int(v) for v in bg)  # type: ignore[return-value]


def palette(img: Image.Image, colors: int = 8) -> List[Swatch]:
    """The logo's ink colours, most used first."""
    arr = np.asarray(_thumb(img))
    ink = arr[arr[..., 3] >= _INK_ALPHA][:, :3]
    if len(ink) == 0:
        return []
    strip = Image.fromarray(ink.reshape(1, -1, 3).astype(np.uint8), "RGB")
    q = strip.quantize(
        colors=colors, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE
    )
    idx = np.asarray(q).ravel()
    pal = np.asarray(q.getpalette()[: colors * 3]).reshape(-1, 3)
    counts = np.bincount(idx, minlength=len(pal))
    groups: List[Tuple[np.ndarray, int]] = []  # (lab, count), merged
    for i in np.argsort(-counts):
        if counts[i] == 0:
            continue
        lab = rgb_to_lab(pal[i])
        for j, (glab, gn) in enumerate(groups):
            if np.linalg.norm(glab - lab) < _MERGE_DE:
                groups[j] = (
                    (glab * gn + lab * counts[i]) / (gn + counts[i]),
                    gn + int(counts[i]),
                )
                break
        else:
            groups.append((lab, int(counts[i])))
    total = float(sum(n for _, n in groups))
    swatches = [
        Swatch(
            rgb=tuple(int(v) for v in lab_to_rgb(lab)),  # type: ignore[arg-type]
            share=n / total,
            lab=(float(lab[0]), float(lab[1]), float(lab[2])),
        )
        for lab, n in groups
        if n / total >= _MIN_SHARE
    ]
    return sorted(swatches, key=lambda s: -s.share)


# ── roles ───────────────────────────────────────────────────────────────────
def _lift(color: RGB, against: RGB, target: float, lighter: bool) -> RGB:
    """Move *color*'s lightness until it reaches *target* contrast on *against*."""
    lab = rgb_to_lab(np.array(color))
    hue = float(np.degrees(np.arctan2(lab[2], lab[1])) % 360)
    chroma = float(np.hypot(lab[1], lab[2]))
    lightness = float(lab[0])
    out = color
    for _ in range(60):
        if contrast_ratio(out, against) >= target:
            return out
        lightness = (
            min(100.0, lightness + 1.5) if lighter else max(0.0, lightness - 1.5)
        )
        out = _lch(lightness, chroma, hue)
    return out


def _ink_rgb(lightness: float, s: Swatch, max_chroma: float) -> RGB:
    return _lch(lightness, min(s.chroma, max_chroma), s.hue)


def extract_brand(
    logo: Union[str, Path, BinaryIO, Image.Image], name: str = ""
) -> BrandExtraction:
    """Analyse *logo* (a path, file object or image) and return a brand kit."""
    img = logo if isinstance(logo, Image.Image) else Image.open(logo)
    img.load()
    clean, bg = remove_background(img)
    swatches = palette(clean)
    notes: List[str] = []
    if bg is not None:
        notes.append(f"Removed the flat {rgb_to_hex(bg)} background around the logo.")
    if not swatches:
        raise ValueError("The image has no visible logo pixels to read colours from.")

    colourful = [s for s in swatches if s.chroma >= _CHROMATIC]
    if colourful:
        # Prominent and saturated wins; a colour that can carry white text is
        # preferred, so a bright yellow dot does not out-rank a navy wordmark.
        primary = max(
            colourful,
            key=lambda s: s.share
            * (0.8 + min(s.chroma, 80) / 200)
            * (1.0 if s.lab[0] <= 62 else 0.55),
        )
    else:
        primary = swatches[0]
        notes.append("The logo has no saturated colour; built a neutral kit around it.")

    # A pale or very light primary cannot carry white text on buttons and gradients.
    p_rgb = primary.rgb
    p_light = primary.lab[0]
    if primary.chroma < _CHROMATIC:
        # Neutral logo (black, white or grey): a near-black, like a luxury kit.
        p_light = min(max(p_light, 12.0), 22.0)
        p_rgb = _ink_rgb(p_light, primary, 10)
    elif p_light > 62:
        p_rgb = _ink_rgb(58, primary, 120)
        notes.append(
            f"Darkened the main colour {primary.hex} so white text stays readable on it."
        )
    elif p_light < 18 and primary.chroma >= _CHROMATIC:
        p_rgb = _ink_rgb(24, primary, 120)

    others = [
        s
        for s in colourful
        if s is not primary
        and np.linalg.norm(np.subtract(s.lab, primary.lab)) >= _DISTINCT_DE
    ]
    # Secondary: a nearby second brand colour, else a deeper analogous shade.
    near = [s for s in others if _hue_gap(s.hue, primary.hue) <= 60]
    if near:
        secondary = max(near, key=lambda s: s.share).rgb
    elif primary.chroma >= _CHROMATIC:
        hue2 = (primary.hue - 28) % 360
        secondary = _lch(max(12.0, min(p_light, 62) - 14), primary.chroma * 0.95, hue2)
    else:
        secondary = _ink_rgb(p_light + 14, primary, 10)  # a lifted grey for gradients

    # Accent: the boldest colour far from primary in hue, else a complementary pop.
    far = [s for s in others if _hue_gap(s.hue, primary.hue) > 45]
    if far:
        acc = max(far, key=lambda s: s.share * s.chroma)
        accent = acc.rgb
    elif primary.chroma >= _CHROMATIC:
        accent = _lch(80, 75, (primary.hue + 165) % 360)
        notes.append(
            "No contrasting colour in the logo; derived the accent from the opposite hue."
        )
    else:
        accent = _lch(76, 70, 80)  # warm amber reads as premium next to neutrals
        notes.append("Picked a warm amber accent for the neutral logo.")

    dark = _ink_rgb(9, primary, 18)
    paper = _ink_rgb(97, primary, 5)
    ink = _ink_rgb(16, primary, 16)

    # Contrast rules the templates rely on.
    ink = _lift(ink, paper, 7.0, lighter=False)
    accent = _lift(accent, dark, 4.5, lighter=True)
    p_rgb = _lift(p_rgb, (255, 255, 255), 3.0, lighter=False)
    contrast = {
        "ink on paper": round(contrast_ratio(ink, paper), 2),
        "white on dark": round(contrast_ratio((255, 255, 255), dark), 2),
        "white on primary": round(contrast_ratio((255, 255, 255), p_rgb), 2),
        "accent on dark": round(contrast_ratio(accent, dark), 2),
    }
    kit = BrandKit(
        name=name or "My Brand",
        primary=rgb_to_hex(p_rgb),
        secondary=rgb_to_hex(secondary),
        accent=rgb_to_hex(accent),
        dark=rgb_to_hex(dark),
        paper=rgb_to_hex(paper),
        ink=rgb_to_hex(ink),
    ).validate()
    return BrandExtraction(kit, swatches, bg, clean, notes, contrast)


def save_brand(result: BrandExtraction, out_dir: Union[str, Path]) -> Path:
    """Write ``brand.yaml`` and the logo variants into *out_dir*.

    A dark logo becomes ``logo_dark`` (used on light canvases) and a white
    silhouette is written as ``logo`` for dark and colour canvases; a light
    logo is used as ``logo`` directly.
    """
    import yaml

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    kit = result.kit
    data = {
        "name": kit.name,
        "primary": kit.primary,
        "secondary": kit.secondary,
        "accent": kit.accent,
        "dark": kit.dark,
        "paper": kit.paper,
        "ink": kit.ink,
    }
    logo = result.logo
    if result.light_logo:
        logo.save(out / "logo.png")
        data["logo"] = "logo.png"
    else:
        logo.save(out / "logo-dark.png")
        white = Image.new("RGBA", logo.size, (255, 255, 255, 0))
        white.putalpha(logo.getchannel("A"))
        white.save(out / "logo.png")
        data["logo"] = "logo.png"
        data["logo_dark"] = "logo-dark.png"
    header = (
        "# Brand kit extracted from a logo by `gcf brand-from-logo`.\n"
        "# Edit any value, then: gcf create ... --brand "
        + str(out / "brand.yaml")
        + "\n"
    )
    path = out / "brand.yaml"
    path.write_text(
        header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path

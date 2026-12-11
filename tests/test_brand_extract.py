"""Brand kit extraction from a logo image."""

from __future__ import annotations

import numpy as np
import pytest
import yaml
from click.testing import CliRunner
from PIL import Image, ImageDraw

from gcf.cli import cli
from gcf.creative import load_brand
from gcf.creative.brand_extract import (
    extract_brand,
    lab_to_rgb,
    remove_background,
    rgb_to_lab,
    save_brand,
)
from gcf.creative.color import contrast_ratio, hex_to_rgb

TEAL = (15, 118, 110)
ORANGE = (249, 115, 22)


def _logo(bg, marks, size=(400, 160)) -> Image.Image:
    """A dot plus a bar of 'wordmark', in the given colours."""
    mode = "RGBA" if len(bg) == 4 else "RGB"
    img = Image.new(mode, size, bg)
    d = ImageDraw.Draw(img)
    d.ellipse((20, 40, 100, 120), fill=marks[-1])
    d.rounded_rectangle((120, 55, 380, 105), radius=12, fill=marks[0])
    return img


def _hue(rgb) -> float:
    lab = rgb_to_lab(np.array(rgb))
    return float(np.degrees(np.arctan2(lab[2], lab[1])) % 360)


def _contrast_ok(kit) -> None:
    c = lambda k: hex_to_rgb(getattr(kit, k))  # noqa: E731
    assert contrast_ratio(c("ink"), c("paper")) >= 7
    assert contrast_ratio((255, 255, 255), c("dark")) >= 7
    assert contrast_ratio(c("accent"), c("dark")) >= 4.5
    assert contrast_ratio((255, 255, 255), c("primary")) >= 3


def test_lab_round_trip():
    rgb = np.array([[12, 200, 90], [255, 255, 255], [0, 0, 0], [200, 30, 160]])
    assert np.abs(lab_to_rgb(rgb_to_lab(rgb)) - rgb).max() <= 1


def test_two_colour_logo_gets_primary_and_accent_from_the_logo():
    r = extract_brand(_logo((0, 0, 0, 0), [TEAL, ORANGE]), name="Tealio")
    kit = r.kit
    assert kit.name == "Tealio"
    assert r.background is None  # already transparent
    assert kit.primary == "#0F766E"  # the wordmark colour can carry white text
    assert kit.accent == "#F97316"
    _contrast_ok(kit)
    # Canvases are tinted with the primary hue.
    assert abs(_hue(hex_to_rgb(kit.dark)) - _hue(TEAL)) < 25


def test_flat_background_is_keyed_out():
    jpg_like = _logo((255, 255, 255), [TEAL, ORANGE])
    clean, bg = remove_background(jpg_like)
    assert bg == (255, 255, 255)
    a = np.asarray(clean.getchannel("A"))
    assert a[0, 0] == 0 and a[80, 60] == 255 and a[80, 250] == 255
    # An off-white background is found too, and noted.
    r = extract_brand(_logo((253, 242, 248), [(219, 39, 119)]))
    assert r.background == (253, 242, 248)
    assert any("background" in n for n in r.notes)


def test_photo_like_border_is_left_alone():
    rng = np.random.default_rng(0)
    noise = Image.fromarray(rng.integers(0, 255, (120, 200, 3), dtype=np.uint8), "RGB")
    clean, bg = remove_background(noise)
    assert bg is None
    assert np.asarray(clean.getchannel("A")).min() == 255


def test_single_colour_logo_derives_a_contrasting_accent():
    r = extract_brand(_logo((255, 255, 255), [(37, 99, 235)]))
    kit = r.kit
    gap = abs(_hue(hex_to_rgb(kit.accent)) - _hue(hex_to_rgb(kit.primary))) % 360
    assert min(gap, 360 - gap) > 90
    assert kit.secondary != kit.primary
    assert any("accent" in n for n in r.notes)
    _contrast_ok(kit)


def test_neutral_logo_builds_a_near_black_kit():
    r = extract_brand(_logo((255, 255, 255), [(20, 20, 20)]))
    kit = r.kit
    lab = rgb_to_lab(np.array(hex_to_rgb(kit.primary)))
    assert lab[0] < 25 and np.hypot(lab[1], lab[2]) < 8
    assert kit.secondary != kit.primary
    assert any("no saturated colour" in n for n in r.notes)
    _contrast_ok(kit)


def test_pale_primary_is_darkened_for_white_text():
    r = extract_brand(_logo((0, 0, 0, 0), [(253, 224, 71)]))  # yellow only
    assert contrast_ratio((255, 255, 255), hex_to_rgb(r.kit.primary)) >= 3
    assert any("Darkened" in n for n in r.notes)


@pytest.mark.parametrize(
    "colours",
    [
        [(220, 38, 38)],
        [(22, 163, 74), (250, 204, 21)],
        [(124, 58, 237), (236, 72, 153)],
        [(14, 165, 233), (2, 6, 23)],
        [(234, 179, 8), (30, 64, 175)],
    ],
)
def test_every_kit_meets_contrast_rules(colours):
    _contrast_ok(extract_brand(_logo((255, 255, 255), colours)).kit)


def test_empty_image_is_rejected():
    with pytest.raises(ValueError):
        extract_brand(Image.new("RGBA", (50, 50), (0, 0, 0, 0)))


def test_save_writes_kit_and_logo_variants(tmp_path):
    r = extract_brand(_logo((255, 255, 255), [TEAL, ORANGE]), name="Tealio")
    path = save_brand(r, tmp_path / "kit")
    data = yaml.safe_load(path.read_text())
    assert data["primary"] == r.kit.primary
    assert data["logo"] == "logo.png" and data["logo_dark"] == "logo-dark.png"
    white = Image.open(tmp_path / "kit" / "logo.png")
    px = np.asarray(white)
    assert (px[..., :3][px[..., 3] > 0] == 255).all()  # a white silhouette
    kit = load_brand(str(path))
    assert kit.logo and kit.logo.endswith("logo.png")
    assert kit.logo_dark and kit.logo_dark.endswith("logo-dark.png")


def test_light_logo_is_used_as_is(tmp_path):
    r = extract_brand(_logo((0, 0, 0, 0), [(255, 255, 255)]))
    assert r.light_logo
    data = yaml.safe_load(save_brand(r, tmp_path).read_text())
    assert "logo_dark" not in data


def test_load_brand_accepts_a_logo_file(tmp_path):
    p = tmp_path / "acme-coffee.png"
    _logo((255, 255, 255), [(120, 53, 15), (234, 179, 8)]).save(p)
    kit = load_brand(str(p))
    assert kit.name == "Acme Coffee"
    assert kit.primary == extract_brand(p).kit.primary
    assert kit.logo_dark and kit.logo_dark.endswith("logo-dark.png")


def test_cli_brand_from_logo(tmp_path):
    p = tmp_path / "tealio.jpg"
    _logo((255, 255, 255), [TEAL, ORANGE]).save(p, quality=90)
    out = tmp_path / "kit"
    res = CliRunner().invoke(cli, ["brand-from-logo", str(p), "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert "primary" in res.output and "ink on paper" in res.output
    assert (out / "brand.yaml").is_file()
    prev = Image.open(out / "preview.png")
    assert prev.size == (1440, 720)
    res = CliRunner().invoke(
        cli, ["brand-from-logo", str(p), "--out", str(out), "--no-preview"]
    )
    assert res.exit_code == 0, res.output

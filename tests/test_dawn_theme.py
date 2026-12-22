"""Check the published Dawn colors, asset revisions and representative contrast pairs."""
import json
from pathlib import Path
import re
import unittest


def asset(name):
    return (Path("static") / name).read_text(encoding="utf8")


def luminance(color):
    def linear(v):
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    channels = [linear(v / 255) for v in bytes.fromhex(color[1:])]
    return sum(c * w for c, w in zip(channels, (0.2126, 0.7152, 0.0722)))


class DawnThemeTests(unittest.TestCase):
    def test_dawn_shell_and_cache_versions(self):
        main, offline = asset("index.html"), asset("offline.html")
        gradient = "linear-gradient(180deg, #263E70 0%, #596F9F 38%, #A29FC5 67%, #E4B3C1 86%, #FFD5AE 100%)"
        for style in (asset("workspace.css"), offline):
            self.assertIn("--dawn:" + gradient.replace(" ", ""), re.sub(r"\s", "", style))
            self.assertIn("background:var(--dawn)", style)
        manifest = json.loads(asset("market.webmanifest"))
        for key in ("background_color", "theme_color"):
            self.assertEqual(manifest[key], "#263E70")
        for html in (main, offline):
            self.assertIn('<meta name="theme-color" content="#263E70">', html)
        for name in ("workspace.css", "charts.js", "screener.js", "favicon.svg", "market.webmanifest"):
            version = re.search(r'/static/' + re.escape(name) + r'\?v=(\d+)"', main)
            self.assertIsNotNone(version, name)
            self.assertGreaterEqual(int(version[1]), 20261226, name)

    def test_dawn_text_controls_and_taiwan_quote_colors(self):
        css = asset("workspace.css")
        colors = dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", css))
        for role, token, channel in (("rise", "red-400", 0), ("fall", "green-400", 1)):
            self.assertIn(".quote-" + role + "{color:var(--" + token + ")}", re.sub(r"\s", "", css))
            rgb = bytes.fromhex(colors[token][1:])
            self.assertEqual(rgb.index(max(rgb)), channel)
        for fg, bg, minimum in (("paper", "navy", 4.5), ("ink", "surface", 4.5),
                                ("peach-ink", "accent", 4.5), ("field-edge", "raised", 3),
                                ("red-400", "surface", 4.5), ("green-400", "surface", 4.5)):
            low, high = sorted((luminance(colors[fg]), luminance(colors[bg])))
            self.assertGreaterEqual((high + 0.05) / (low + 0.05), minimum, (fg, bg))
        self.assertIn("color: red, color0: green", asset("charts.js"))

    def test_dawn_editorial_footer_and_about_button_contrast(self):
        self.assertRegex(asset("index.html"), r'<footer class="editorial-footer">\s*<button class="btn-ghost"')
        css = asset("workspace.css")
        colors = dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", css))
        footer = re.search(r"\.editorial-footer\s*\{([^}]+)\}", css)[1]
        self.assertIn("background:var(--twilight)", footer)
        button = re.search(r"\.btn-ghost\s*\{([^}]+)\}", css)[1]
        # White is a conservative upper bound for every point in the gradient behind the footer.
        rgba = re.search(r"--twilight:\s*rgba\(([^)]+)\)", css)[1]
        r, g, b, alpha = map(float, rgba.split(","))
        lightest = "#" + bytes(round(c * alpha + 255 * (1 - alpha)) for c in (r, g, b)).hex()
        for rule in (footer, button):
            token = re.search(r"(?:^|;)\s*color:\s*var\(--([\w-]+)\)", rule)[1]
            ratio = (luminance(colors[token]) + 0.05) / (luminance(lightest) + 0.05)
            self.assertGreaterEqual(ratio, 4.5, token)

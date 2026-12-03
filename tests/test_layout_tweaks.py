"""Offline regressions for actual raster extents and subscription/header placement."""
import unittest

from PIL import Image, ImageDraw

from renderer.config import RenderConfig
from renderer.drawing import Painter, font
from renderer.render_dashboard import render_dashboard
from tests.test_dashboard import NOW, snapshot_document
from tests.test_subscription_title import cards


class LayoutTweaksTests(unittest.TestCase):
    def test_deepseek_full_monochrome_raster_matches_uncropped_reference(self):
        cfg = RenderConfig()
        painter = Painter(cfg)
        painter.text("DeepSeek", (0, 0, 180, 40), size="api_label", raster_safe=True)
        face = font(cfg.font_path(latin=True), cfg.font_sizes["api_label"])
        left, top, right, bottom = face.getbbox("DeepSeek", anchor="ls")
        reference = Image.new("1", (180, 40))
        ImageDraw.Draw(reference).text((-left, (40 - (bottom-top))//2 - top), "DeepSeek",
                                       font=face, fill=1, anchor="ls")
        actual = painter.image.crop((0, 0, 180, 40)).convert("L").point(lambda value: 255 if value == 0 else 0).convert("1")
        self.assertEqual([bool(v) for v in actual.get_flattened_data()],
                         [bool(v) for v in reference.get_flattened_data()])
        self.assertGreater(reference.getbbox()[2], right-left)
        self.assertGreaterEqual(painter.text_bounds[0]["ink"][2], reference.getbbox()[2])

    def test_codex_spacing_and_expiry_right_edge(self):
        cfg = RenderConfig()
        for codex in (cards(1), cards(3), cards(1, ["2026-11-30T15:59:00Z"])):
            data = snapshot_document()
            data["providers"]["codex"].update(codex)
            _, texts = render_dashboard(data, now=NOW)
            titles = [t for t in texts if t["box"][1] == 186 and t["box"][2] <= 240]
            self.assertEqual(len(titles), 3)
            self.assertGreaterEqual(titles[1]["ink"][0] - titles[0]["ink"][2], cfg.codex_title_gap)
            self.assertGreaterEqual(titles[2]["ink"][0] - titles[1]["ink"][2], cfg.codex_title_gap)
            self.assertEqual(titles[2]["ink"][2], 239)

    def test_subscription_date_uses_real_cache_timezone_not_monthly_reset(self):
        state = {"product": "agent-plan", "edition": "personal", "tier": "small", "status": "partial",
                 "expires_at": "2026-11-14T15:59:59Z"}
        for source, expected in ((state, "Nov 14"),
                                 ({**state, "expires_at": "2026-11-06T23:59:59Z"}, "Nov 07"),
                                 ({**state, "expires_at": None}, "--"),
                                 ({**state, "product": "coding-plan"}, "--")):
            _, texts = render_dashboard(snapshot_document(), now=NOW, subscription_state=source)
            header = [t for t in texts if t["box"][0] >= 248 and t["box"][1] == 186]
            self.assertEqual([t["text"] for t in header], ["Claude源"])


if __name__ == "__main__":
    unittest.main()

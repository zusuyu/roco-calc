import json
from pathlib import Path
import unittest

import stream_battle as sb


class StreamBattleUnitTests(unittest.TestCase):
    def test_parse_hp_strict_and_preview(self):
        self.assertEqual(sb.parse_hp_strict("455/455"), (455, 455, "exact"))
        self.assertEqual(sb.parse_hp_strict("435/435)"), (435, 435, "exact"))
        self.assertEqual(sb.parse_hp_strict("3177398", known_max_hp=398), (317, 398, "known_max_hp_sep_fix"))
        self.assertEqual(sb.parse_hp_strict("999/398"), (None, None, "unresolved"))
        self.assertEqual(sb.parse_full_hp_preview("4457445"), 445)
        self.assertEqual(sb.parse_full_hp_preview("447/447"), 447)
        self.assertIsNone(sb.parse_full_hp_preview("4457446"))

    def test_parse_percent_and_energy(self):
        self.assertEqual(sb.parse_hp_percent("100 %"), 100)
        self.assertEqual(sb.parse_hp_percent("0%"), 0)
        self.assertIsNone(sb.parse_hp_percent("105%"))
        self.assertEqual(sb.parse_energy("0"), 0)
        self.assertEqual(sb.parse_energy("10"), 10)
        self.assertIsNone(sb.parse_energy("11"))

    def test_window_strictly_capped_at_three_frames(self):
        layout = json.loads((sb.ROOT / "configs" / "stream_1920x1080.json").read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            sb.OnlineBattleTracker(layout=layout, max_window=4)

        tracker = sb.OnlineBattleTracker(layout=layout, max_window=3)
        tracker._read_hud = lambda _img: None
        tracker._try_parse_team_preview = lambda _img, _meta: False
        for i in range(10):
            tracker.feed({"file": f"frame_{i:04d}_{i}.000s.png", "elapsed_s": float(i)}, object())
            self.assertLessEqual(len(tracker.window), 3)
        self.assertEqual(tracker.peak_window_size, 3)
        self.assertEqual(tracker.frames_processed, 10)

    def test_normalize_display_name_and_glitch_suppression(self):
        layout = json.loads((sb.ROOT / "configs" / "stream_1920x1080.json").read_text(encoding="utf-8"))
        tracker = sb.OnlineBattleTracker(layout=layout, max_window=3)
        tracker.roster_by_display["our"]["加尔"] = {"pet_name": "加尔", "max_hp": 455}
        tracker.roster_by_display["opponent"]["水灵"] = {"pet_name": "水灵"}
        tracker.roster_by_display["opponent"]["圣区翼王"] = {"pet_name": None}

        self.assertEqual(tracker._normalize_display_name("opponent", "水灵6"), "水灵")
        self.assertEqual(tracker._normalize_display_name("opponent", "圣区翼王？"), "圣区翼王")
        self.assertEqual(tracker._normalize_display_name("our", "加你"), "加尔")

    def test_switch_energy_jump_not_marked_as_charge(self):
        layout = json.loads((sb.ROOT / "configs" / "stream_1920x1080.json").read_text(encoding="utf-8"))
        tracker = sb.OnlineBattleTracker(layout=layout, max_window=3)
        tracker.roster_by_display["our"]["圣羽翼王"] = {"pet_name": "圣羽翼王", "max_hp": 445}
        tracker.roster_by_display["our"]["椰浆布丁"] = {"pet_name": "椰浆布丁", "max_hp": 447}
        tracker.roster_by_display["opponent"]["水灵"] = {"pet_name": "水灵"}

        frames = [
            ("圣羽翼王", 271, 445, 1, "水灵", 100, 10),
            ("椰浆布丁", 447, 447, 10, "水灵", 100, 10),
            ("椰浆布丁", 447, 447, 10, "水灵", 100, 10),
            ("椰浆布丁", 447, 447, 10, "水灵", 100, 10),
        ]
        idx = {"i": 0}

        def fake_read_hud(_img):
            on, oh, om, oe, pn, pp, pe = frames[idx["i"]]
            idx["i"] += 1
            return {
                "our": {"display_name": on, "pet_name": on, "hp": oh, "max_hp": om, "energy": oe, "raw": {"name": on}},
                "opponent": {"display_name": pn, "pet_name": pn, "hp_percent": pp, "energy": pe, "raw": {"name": pn}},
            }

        tracker._read_hud = fake_read_hud
        tracker._read_our_skills_if_needed = lambda _img, _hud: None
        orig_detect = sb.ocr_detect_box
        try:
            sb.ocr_detect_box = lambda *_args, **_kwargs: []
            for t in range(len(frames)):
                tracker.feed({"file": f"f{t}.png", "elapsed_s": float(t)}, object())
            tracker.finish()
        finally:
            sb.ocr_detect_box = orig_detect

        self.assertEqual(len(tracker.turns), 1)
        events = tracker.turns[0]["events"]
        self.assertTrue(any(e["type"] == "switch" and e["to_pet"] == "椰浆布丁" for e in events))
        energy_evs = [e for e in events if e["type"] == "energy_change"]
        self.assertEqual(len(energy_evs), 1)
        self.assertFalse(energy_evs[0]["inferred_charge"])

    def test_raw_image_closed_and_source_deleted_after_each_frame(self):
        import tempfile

        layout = json.loads((sb.ROOT / "configs" / "stream_1920x1080.json").read_text(encoding="utf-8"))
        tracker = sb.OnlineBattleTracker(layout=layout, max_window=3, delete_processed=True)
        tracker._read_hud = lambda _img: None
        tracker._try_parse_team_preview = lambda _img, _meta: False

        class DummyImage:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as tmp:
            png = Path(tmp) / "frame_0000001_000000.200s.png"
            png.write_bytes(b"fake-png")
            img = DummyImage()
            rec = tracker.feed({"file": png.name, "elapsed_s": 0.2, "_source_path": str(png)}, img)
            self.assertTrue(img.closed)
            self.assertFalse(png.exists())
            self.assertEqual(tracker.deleted_source_files, 1)
            self.assertFalse(hasattr(rec, "image"))


if __name__ == "__main__":
    unittest.main()

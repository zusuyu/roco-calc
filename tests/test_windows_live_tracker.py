import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

from windows_capture import Area
from windows_live_tracker import LiveRecognitionSession


class FakeEngine:
    def __call__(self, _image, **_kwargs):
        return SimpleNamespace(txts=[], scores=[], boxes=None)


class LiveTrackerTests(unittest.TestCase):
    def test_five_fps_bounded_three_frames_and_deletes_all_raw_pngs(self):
        class Shot:
            rgb = b"\x20\x40\x60" * (16 * 16)
            size = (16, 16)

        class Grabber:
            monitors = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def grab(self, region):
                if session.snapshot()["captured"] >= 8:
                    session.stop.set()
                return Shot()

        def encode(rgb, size, level, output):
            Image.frombytes("RGB", size, rgb).save(output, format="PNG")

        api = SimpleNamespace(
            dpi_mode="test",
            title=lambda hwnd: "洛克王国：世界",
            dpi=lambda hwnd: 120,
            area=lambda hwnd: Area(0, 0, 16, 16),
            foreground=lambda hwnd: True,
            user=SimpleNamespace(IsWindow=lambda hwnd: True, IsIconic=lambda hwnd: False),
        )

        class SlowFakeEngine(FakeEngine):
            def __call__(self, image, **kwargs):
                time.sleep(0.015)
                return super().__call__(image, **kwargs)

        modules = {
            "mss": SimpleNamespace(MSS=Grabber),
            "mss.tools": SimpleNamespace(to_png=encode),
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict("sys.modules", modules):
            session = LiveRecognitionSession(
                api,
                123,
                Path(directory),
                duration=5,
                require_foreground=False,
                engine=SlowFakeEngine(),
                matcher_factory=lambda: None,
            )
            self.assertEqual((session.fps, session.max_buffer_frames), (5, 3))
            session.fps = 60  # 加速单测以触发背压淘汰
            session.thread.start()
            session.thread.join(10)
            self.assertFalse(session.thread.is_alive())
            stats = session.snapshot()
            self.assertIsNone(stats["failure"])
            self.assertLessEqual(stats["peak_pending_files"], 3)
            self.assertGreaterEqual(stats["processed"], 1)
            self.assertEqual(stats["processed"] + stats["dropped_oldest"], stats["captured"])
            # 核心规则：结束后磁盘上不留任何原图 PNG，只保留提取出的 JSON 信息
            self.assertEqual(list(session.folder.glob("*.png")), [])
            for name in ("battle_inferred.json", "summary.json", "timeline.json", "session.json"):
                self.assertTrue((session.folder / name).is_file(), f"missing {name}")
            report = json.loads((session.folder / "battle_inferred.json").read_text(encoding="utf-8"))
            self.assertEqual(report["window_rule"]["max_retained_frames"], 3)
            self.assertEqual(report["window_rule"]["raw_images_retained_in_window"], 0)
            self.assertTrue(report["window_rule"]["release_raw_after_frame"])


if __name__ == "__main__":
    unittest.main()

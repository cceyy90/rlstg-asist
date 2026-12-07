import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import dikey, media


def _ffmpeg_var():
    return bool(media.FFMPEG_BIN) and Path(str(media.FFMPEG_BIN)).exists()


def _uret(yol, boyut):
    subprocess.run([str(media.FFMPEG_BIN), "-y", "-f", "lavfi", "-i", f"testsrc2=duration=2:size={boyut}:rate=15",
                    "-pix_fmt", "yuv420p", str(yol)], capture_output=True, timeout=60)


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class DikeyTests(unittest.TestCase):
    def test_yatay_dikeye_cevrilir(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "yatay.mp4"
            _uret(v, "320x180")
            yol, cevrildi = dikey.videoyu_dikeye_cevir(str(v), lambda m: None)
            try:
                self.assertTrue(cevrildi)
                self.assertEqual((1080, 1920), dikey.gorunen_boyut(yol))
            finally:
                if cevrildi:
                    os.remove(yol)

    def test_dikey_video_dokunulmaz(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "dikey.mp4"
            _uret(v, "180x320")
            yol, cevrildi = dikey.videoyu_dikeye_cevir(str(v), lambda m: None)
            self.assertFalse(cevrildi)
            self.assertEqual(str(v), yol)

    def test_bozuk_dosyada_orijinal_doner(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "bozuk.mp4"
            v.write_bytes(b"x" * 100)
            yol, cevrildi = dikey.videoyu_dikeye_cevir(str(v), lambda m: None)
            self.assertFalse(cevrildi)
            self.assertEqual(str(v), yol)


if __name__ == "__main__":
    unittest.main()

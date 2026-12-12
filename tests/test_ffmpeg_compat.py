import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ffmpeg_compat as fc  # noqa: E402

OLD, NEW = "-filter_complex_script", "-/filter_complex"


def result(stderr="", stdout=""):
    return types.SimpleNamespace(stdout=stdout, stderr=stderr, returncode=1)


class AcceptsOptionTest(unittest.TestCase):
    def accepts(self, stderr):
        with patch.object(fc.subprocess, "run", return_value=result(stderr)):
            return fc._accepts_option("ffmpeg", OLD)

    def test_unrecognised_spellings_from_old_and_new_builds_are_both_detected(self):
        self.assertFalse(self.accepts("Unrecognized option 'filter_complex_script'.\nError splitting the argument list: Option not found"))
        self.assertFalse(self.accepts("Error splitting the argument list: Option not found"))  # what FFmpeg 9 prints for a removed option

    def test_a_recognised_option_that_fails_for_another_reason_still_counts(self):
        self.assertTrue(self.accepts("__probe__: No such file or directory"))
        self.assertTrue(self.accepts("Error parsing global options: Invalid argument"))
        self.assertTrue(self.accepts(""))

    def test_a_missing_binary_is_not_a_crash(self):
        with patch.object(fc.subprocess, "run", side_effect=FileNotFoundError):
            self.assertFalse(fc._accepts_option("nope", OLD))

    def test_the_probe_really_runs_the_option_instead_of_reading_help_text(self):
        with patch.object(fc.subprocess, "run", return_value=result()) as run:
            fc._accepts_option("/x/ffmpeg", NEW)
        self.assertEqual(run.call_args.args[0], ["/x/ffmpeg", "-hide_banner", NEW, "__probe__", "-f", "null", "-"])


class FilterScriptOptionTest(unittest.TestCase):
    def setUp(self):
        fc.filter_script_option.cache_clear()
        self.addCleanup(fc.filter_script_option.cache_clear)

    def choose(self, supported, ffmpeg="ffmpeg"):
        calls = []

        def fake(binary, option):
            calls.append(option)
            return option in supported
        with patch.object(fc, "_accepts_option", side_effect=fake):
            return fc.filter_script_option(ffmpeg), calls

    def test_old_builds_keep_the_original_option_and_are_probed_once(self):
        self.assertEqual(self.choose({OLD}), (OLD, [OLD]))
        fc.filter_script_option.cache_clear()
        self.assertEqual(self.choose({OLD, NEW}), (OLD, [OLD]))   # a build that knows both keeps the old behaviour

    def test_new_builds_fall_back_to_the_slash_syntax(self):
        self.assertEqual(self.choose({NEW}), (NEW, [OLD, NEW]))

    def test_unknown_builds_return_the_old_option_so_the_real_error_surfaces(self):
        self.assertEqual(self.choose(set())[0], OLD)

    def test_without_ffmpeg_nothing_is_probed(self):
        with patch.object(fc.shutil, "which", return_value=None), patch.object(fc, "_accepts_option") as probe:
            self.assertEqual(fc.filter_script_option(), OLD)
        probe.assert_not_called()

    def test_the_answer_is_cached_per_binary(self):
        with patch.object(fc, "_accepts_option", return_value=True) as probe:
            fc.filter_script_option("a"), fc.filter_script_option("a")
            self.assertEqual(probe.call_count, 1)
            fc.filter_script_option("b")
            self.assertEqual(probe.call_count, 2)


class RenderersTest(unittest.TestCase):
    def test_no_renderer_hardcodes_a_filter_script_option_any_more(self):
        for name in ("render_project.py", "render_series_project.py"):
            code = (ROOT / "scripts" / name).read_text(encoding="utf-8")
            self.assertNotRegex(code, r"['\"]-filter_complex_script['\"]", name)
            self.assertIn("filter_script_option", code)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
class RealFfmpegTest(unittest.TestCase):
    """Whatever FFmpeg this machine has, the option we pick must actually work with it."""

    def setUp(self):
        fc.filter_script_option.cache_clear()
        self.addCleanup(fc.filter_script_option.cache_clear)

    def test_the_chosen_option_is_accepted_and_renders(self):
        option = fc.filter_script_option()
        self.assertIn(option, (OLD, NEW))
        ffmpeg = shutil.which("ffmpeg")
        self.assertTrue(fc._accepts_option(ffmpeg, option))
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "graph.txt"
            script.write_text("[0:v]null[v]", encoding="utf-8")
            done = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.5",
                                   option, str(script), "-map", "[v]", "-f", "null", "-"], capture_output=True, text=True, errors="replace")
            self.assertEqual(done.returncode, 0, done.stderr)

    def test_at_least_one_spelling_is_unrecognised_or_both_are_known(self):
        """Sanity for the probe itself: it must never call a spelling 'unknown' that FFmpeg then happily runs."""
        ffmpeg = shutil.which("ffmpeg")
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "graph.txt"
            script.write_text("[0:v]null[v]", encoding="utf-8")
            for option in (OLD, NEW):
                done = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.5",
                                       option, str(script), "-map", "[v]", "-f", "null", "-"], capture_output=True, text=True, errors="replace")
                if done.returncode == 0:
                    self.assertTrue(fc._accepts_option(ffmpeg, option), option)


if __name__ == "__main__":
    unittest.main()

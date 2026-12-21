from contextlib import redirect_stdout, redirect_stderr
from importlib.util import find_spec
import io
import json
from pathlib import Path
import struct
import unittest
from unittest.mock import patch

# The dedicated release-quality job installs Pillow explicitly; normal CI
# test dependencies do not require it on all platforms.
if find_spec("PIL") is None:
    raise unittest.SkipTest("the optional encoder probe requires Pillow")
import encoder_compare as compare


class PacketReaderTests(unittest.TestCase):
    def test_native_headers_are_not_copied_into_h264_sample(self):
        def packet(kind, data):
            return struct.pack("<BII", kind, 501, len(data)) + data

        source = io.BytesIO(packet(0, b"config") + packet(2, b"key") + packet(1, b"P"))
        raw = []
        output = compare.packet_reader(source.read, "native", raw)
        self.assertEqual(output(), (3, True))
        self.assertEqual(output(), (1, False))
        self.assertEqual(raw, [b"config", b"key", b"P"])

    def test_flv_sample_retains_headers_but_counts_only_video_payload(self):
        def packet(payload):
            head = bytes([9]) + len(payload).to_bytes(3, "big") + bytes(7)
            return head + payload + (len(head) + len(payload)).to_bytes(4, "big")

        blob = (b"FLV\x01\x01" + struct.pack(">II", 9, 0)
                + packet(b"\x17\x00\x00\x00\x00config")
                + packet(b"\x17\x01\x00\x00\x00key")
                + packet(b"\x27\x01\x00\x00\x00P"))
        raw = []
        output = compare.packet_reader(io.BytesIO(blob).read, "flv", raw)
        self.assertEqual(output(), (3, True))
        self.assertEqual(output(), (1, False))
        self.assertEqual(b"".join(raw), blob)


class ComparisonTests(unittest.TestCase):
    @staticmethod
    def _invoke(args):
        from PIL import Image
        run_metrics = {"fps": 60, "frames": 2, "frame_bytes": [3, 5]}
        with (patch.dict(compare.SCENARIOS, {key: lambda: [Image.new("RGB", (4, 4))]
                                             for key in compare.SCENARIOS}),
              patch.object(compare, "run", return_value=([b"abc"], run_metrics)) as run,
              patch.object(compare, "quality", return_value={"decoded_frames": 2}) as quality,
              patch.object(Path, "write_text") as report,
              redirect_stdout(io.StringIO())):
            compare.main(args)
        return run.call_args_list, quality.call_args_list, report.call_args

    def test_legacy_ci_arguments_still_include_matched_gop(self):
        runs, decoded, report = self._invoke(["stable.exe", "candidate.exe", "--quality"])
        self.assertEqual([x.args[0] for x in runs],
                         ["stable", "rust", "rust", "stable", "stable_gop_1s"])
        self.assertEqual([x.kwargs["container"] for x in runs], ["flv", "native", "native", "flv", "flv"])
        gop = runs[-1].args[1].index("-g") + 1
        self.assertEqual(runs[0].args[1][gop], "18000")
        self.assertEqual(runs[-1].args[1][gop], "60")
        self.assertEqual([x.args[1] for x in decoded], ["flv"] * 4 + ["h264"] * 2)
        self.assertIsNone(report)

    def test_native_comparison_reports_abba_without_flv_or_gop(self):
        runs, decoded, report = self._invoke([
            "baseline.exe", "candidate.exe", "--baseline-mode", "native",
            "--decoder-ffmpeg", "decoder.exe", "--quality", "--scenario", "text-scroll", "--json-out", "out.json",
        ])
        self.assertEqual([x.args[0] for x in runs], ["baseline", "candidate", "candidate", "baseline"])
        for x in runs:
            self.assertEqual(x.args[1][1], "raw")
            self.assertEqual(x.kwargs["container"], "native")
        self.assertEqual([x.args[1] for x in decoded], ["h264"] * 4)
        self.assertTrue(all(Path(x.args[0]).name == "decoder.exe" for x in decoded))
        result = json.loads(report.args[0])
        self.assertEqual(result["scenario"], "text-scroll")
        self.assertEqual(result["baseline_mode"], "native")
        self.assertEqual([x["frame_bytes"] for x in result["runs"]], [[3, 5]] * 4)
        self.assertEqual([x["run"] for x in result["quality"]], [4, 4, 3, 3])

    def test_decoder_required_only_for_native_quality(self):
        args = ["baseline.exe", "candidate.exe", "--baseline-mode", "native"]
        self.assertEqual(compare.parse_args(args).baseline_mode, "native")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            compare.parse_args([*args, "--quality"])
        self.assertEqual(exc.exception.code, 2)

    def test_optional_scenes_deterministic_and_move(self):
        with patch.object(compare, "w", 160), patch.object(compare, "h", 122):
            for label in ("text-scroll", "textured-motion"):
                with self.subTest(label=label):
                    make = compare.SCENARIOS[label]
                    a, b = make(), make()
                    self.assertEqual(a[0].tobytes(), b[0].tobytes())
                    self.assertNotEqual(a[0].tobytes(), a[-1].tobytes())


if __name__ == "__main__":
    unittest.main()

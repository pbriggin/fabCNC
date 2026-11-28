import math
import re
import sys
import time
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cnc_ui"))

from toolpath_planning.toolpath_generator import ToolpathGenerator  # noqa: E402
from toolpath_planning.shape_metadata import store_shape_snapshot  # noqa: E402
from toolpath_planning.overlap_detector import find_overlapping_pairs  # noqa: E402


class ToolpathRegressionTests(unittest.TestCase):
    def test_shape_move_without_segment_fields_preserves_notch_segmentation(self):
        shapes = {'part': [(0, 0), (10, 0), (10, 10)]}
        breaks = {'part': [0, 1, 2]}
        types = {'part': ['line', 'arc', 'line']}

        store_shape_snapshot(
            'part', [(5, 5), (15, 5), (15, 15)], {'shapeName': 'part'},
            shapes, breaks, types, preserve_missing_metadata=True,
        )

        self.assertEqual(breaks['part'], [0, 1, 2])
        self.assertEqual(types['part'], ['line', 'arc', 'line'])
        self.assertEqual(shapes['part'], [(5, 5), (15, 5), (15, 15)])

    def test_shape_snapshot_updates_segment_data_or_defaults_new_shape(self):
        shapes, breaks, types = {}, {}, {}
        points = [(0, 0), (10, 0), (10, 10)]
        metadata = {'segmentBreaks': [0, 2], 'segmentTypes': ['line', 'arc']}

        store_shape_snapshot('part', points, metadata, shapes, breaks, types)
        self.assertEqual(breaks['part'], [0, 2])
        self.assertEqual(types['part'], ['line', 'arc'])

        store_shape_snapshot('legacy', points, {}, shapes, breaks, types)
        self.assertEqual(breaks['legacy'], [0])
        self.assertEqual(types['legacy'], [])

    def make_generator(self, output_dir: str) -> ToolpathGenerator:
        generator = ToolpathGenerator()
        generator.output_dir = output_dir
        return generator

    def test_generated_job_establishes_units_mode_and_completion_barrier(self):
        with tempfile.TemporaryDirectory() as output_dir:
            gcode = self.make_generator(output_dir).generate_toolpath(
                {"square": [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]}
            )

        executable = [line.split(";", 1)[0].strip() for line in gcode.splitlines()]
        executable = [line for line in executable if line]
        self.assertLess(executable.index("G21"), executable.index("G90"))
        self.assertIn("G28 X Y Z", executable)
        self.assertIn("G28 A", executable)
        self.assertLess(executable.index("M18 Y"), executable.index("G28 X Y Z"))
        self.assertLess(executable.index("M17 Y"), executable.index("G28 X Y Z"))
        self.assertIn("M400", executable)
        self.assertLess(executable.index("M400"), executable.index("M18"))

    def test_a_axis_commands_never_jump_more_than_180_degrees(self):
        with tempfile.TemporaryDirectory() as output_dir:
            gcode = self.make_generator(output_dir).generate_toolpath(
                {"loop": [(0, 0), (20, 0), (20, 20), (0, 20), (0, 0)]}
            )

        angles = []
        for line in gcode.splitlines():
            command = line.split(";", 1)[0].strip()
            if not command.startswith(("G0 ", "G1 ")):
                continue
            match = re.search(r"\bA(-?\d+(?:\.\d+)?)", command)
            if match:
                angles.append(float(match.group(1)))
        self.assertGreater(len(angles), 3)
        for previous, current in zip(angles, angles[1:]):
            self.assertLessEqual(abs(current - previous), 180.0)

    def test_notches_are_emitted_before_shape_outlines(self):
        notch = {"apex": [5, 2], "e1": [3, 0], "e2": [7, 0]}
        with tempfile.TemporaryDirectory() as output_dir:
            gcode = self.make_generator(output_dir).generate_toolpath(
                {"part": [(0, 0), (10, 0), (10, 10)]},
                notches={"part": [notch]},
            )

        self.assertLess(gcode.index("; Notch on part"), gcode.index("; Shape: part"))

    @staticmethod
    def circle_points(cx, cy, radius, count, clockwise=False):
        sign = -1 if clockwise else 1
        pts = [
            (cx + radius * math.cos(sign * 2 * math.pi * k / count),
             cy + radius * math.sin(sign * 2 * math.pi * k / count))
            for k in range(count)
        ]
        return pts + [pts[0]]

    def test_full_circle_is_cut_as_one_arc_with_tangent_blade(self):
        for clockwise, command, sweep in ((False, "G3", 360.0), (True, "G2", -360.0)):
            with tempfile.TemporaryDirectory() as output_dir:
                gcode = self.make_generator(output_dir).generate_toolpath(
                    {"hole": self.circle_points(50, 40, 10, 720, clockwise)}
                )
            moves = [line.split(";", 1)[0].strip() for line in gcode.splitlines()]
            arcs = [m for m in moves if m.startswith(("G2 ", "G3 "))]
            self.assertEqual(len(arcs), 1)
            self.assertFalse([m for m in moves if m.startswith("G1 ")])
            arc = arcs[0]
            self.assertTrue(arc.startswith(command + " "))
            travel = moves[moves.index(arc) - 2]
            # Arc ends where it starts (full circle) and I/J point at the center.
            self.assertEqual(re.findall(r"[XY]-?[\d.]+", travel),
                             re.findall(r"[XY]-?[\d.]+", arc))
            x = float(re.search(r"X(-?[\d.]+)", arc).group(1))
            y = float(re.search(r"Y(-?[\d.]+)", arc).group(1))
            i = float(re.search(r"I(-?[\d.]+)", arc).group(1))
            j = float(re.search(r"J(-?[\d.]+)", arc).group(1))
            self.assertAlmostEqual(x + i, 50, places=3)
            self.assertAlmostEqual(y + j, 40, places=3)
            # Blade starts tangent to the circle and turns once with it.
            start_a = float(re.search(r"A(-?[\d.]+)", travel).group(1))
            end_a = float(re.search(r"A(-?[\d.]+)", arc).group(1))
            self.assertAlmostEqual(end_a - start_a, sweep, places=2)
            heading = math.degrees(math.atan2(y - 40, x - 50)) + (-90 if clockwise else 90)
            expected = (heading + 90) % 360
            self.assertAlmostEqual(((start_a - expected + 180) % 360) - 180, 0, delta=0.02)

    def test_non_circles_still_cut_point_by_point(self):
        ellipse = [(20 * math.cos(2 * math.pi * k / 200), 10 * math.sin(2 * math.pi * k / 200))
                   for k in range(200)]
        half_circle = [(10 * math.cos(math.pi * k / 100), 10 * math.sin(math.pi * k / 100))
                       for k in range(101)]
        for points in (ellipse + [ellipse[0]], half_circle):
            with tempfile.TemporaryDirectory() as output_dir:
                gcode = self.make_generator(output_dir).generate_toolpath({"part": points})
            self.assertNotRegex(gcode, r"(?m)^G[23] ")
            self.assertRegex(gcode, r"(?m)^G1 ")

    def test_arcs_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as output_dir:
            generator = ToolpathGenerator(use_arcs=False)
            generator.output_dir = output_dir
            gcode = generator.generate_toolpath({"hole": self.circle_points(0, 0, 10, 360)})
        self.assertNotRegex(gcode, r"(?m)^G[23] ")

    def test_overlap_detects_nested_closed_shapes(self):
        outer = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]
        inner = [(2, 2), (4, 2), (4, 4), (2, 4), (2, 2)]
        beside = [(10, 0), (20, 0), (20, 10), (10, 10), (10, 0)]
        pairs = find_overlapping_pairs({"outer": outer, "inner": inner, "beside": beside})
        self.assertEqual(pairs, [("outer", "inner")])

    def test_overlap_check_is_fast_for_concentric_circles(self):
        shapes = {f"ring{n}": self.circle_points(0, 0, 5 + 4 * n, 900) for n in range(8)}
        started = time.perf_counter()
        pairs = find_overlapping_pairs(shapes)
        self.assertEqual(len(pairs), 28)
        self.assertLess(time.perf_counter() - started, 2.0)

    def test_circle_preview_shows_marlin_arc_chords(self):
        with tempfile.TemporaryDirectory() as output_dir:
            generator = self.make_generator(output_dir)
            viz = generator.generate_visualization_data(
                {"hole": self.circle_points(0, 0, 32.737, 1800)}
            )
        segments = viz["shapes"]["hole"]["segments"]
        # 2*pi*32.737 = 205.7 mm -> floor at 1 mm per chord, like Marlin.
        self.assertEqual(len(segments), 205)
        self.assertAlmostEqual(segments[-1]["angle"] - segments[0]["angle"], 360 - 360 / 205, delta=0.05)
        self.assertEqual((segments[0]["x1"], segments[0]["y1"]), (segments[-1]["x2"], segments[-1]["y2"]))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""
Toolpath Generator for Fabric CNC

Takes output from DXF processor and generates GCODE with:
- X, Y positioning
- Z height management (raise at corners with angle changes > 5 degrees)
- Z rotation (cutting blade parallel to current segment)
- Corner handling: raise Z → rotate Z → lower Z
"""

import math
import logging
import numpy as np
import os
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple, Optional
from dxf_processing.dxf_processor import DXFProcessor

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

class ToolpathGenerator:
    """
    Generates GCODE toolpaths from DXF shapes with intelligent Z-axis management.
    """
    
    def __init__(self, 
                 cutting_height: float = -20.0,  # Z height when cutting (lower)
                 safe_height: float = -10.0,  # Z height when raised (higher)
                 corner_angle_threshold: float = 20.0,  # Standardized threshold across all corner detection
                 feed_rate: float = 12000.0,  # 200 mm/s (firmware max is 300)
                 plunge_rate: float = 3000.0,
                 rapid_rate: float = 10000.0,  # Rapid/jog moves between cuts (mm/min)
                 min_curve_feed_rate: float = 3000.0,  # Minimum feed rate for tight curves (mm/min)
                 curve_slowdown_radius: float = 50.0,  # Radius below which to start slowing down (mm)
                 use_arcs: bool = True,  # Emit full circles as one G2/G3 (needs Marlin ARC_SUPPORT)
                 arc_fit_tolerance: float = 0.02):  # Max deviation (mm) for a shape to count as a circle
        """
        Initialize the toolpath generator.
        
        Args:
            cutting_height: Z height when cutting in mm (more negative = lower)
            safe_height: Z height when raised in mm (less negative = higher)
            corner_angle_threshold: Angle in degrees above which to raise Z at corners
            feed_rate: Feed rate for cutting moves (mm/min)
            plunge_rate: Feed rate for Z plunges (mm/min)
            rapid_rate: Feed rate for rapid/travel moves (mm/min)
            min_curve_feed_rate: Minimum feed rate for tight curves (mm/min)
            curve_slowdown_radius: Radius below which to start slowing down (mm)
            use_arcs: Emit closed shapes that are true circles as a single G2/G3
                full-circle move instead of one G1 per point
            arc_fit_tolerance: Largest distance (mm) any point may sit from the
                fitted circle for the shape to be cut as an arc
        """
        self.cutting_height = cutting_height
        self.safe_height = safe_height
        self.corner_angle_threshold_radians = math.radians(corner_angle_threshold)
        self.feed_rate = feed_rate
        self.plunge_rate = plunge_rate
        self.rapid_rate = rapid_rate
        self.min_curve_feed_rate = min_curve_feed_rate
        self.curve_slowdown_radius = curve_slowdown_radius
        self.use_arcs = use_arcs
        self.arc_fit_tolerance = arc_fit_tolerance
        self.current_z = safe_height  # Track current Z position
        self.current_a = 0.0  # Track current A position for continuous rotation
        
        # Directory for saving gcode output files
        self.output_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'uploads', 'gcode_output')
        os.makedirs(self.output_dir, exist_ok=True)
        
    def generate_toolpath(
        self,
        shapes: Dict[str, List[Tuple[float, float]]],
        source_filename: str = None,
        notches: dict = None,
        canvas_name: str = None,
        firmware_version: str = None,
        cut_last_shapes: set = None,
    ) -> str:
        """
        Generate GCODE from DXF shapes.
        
        Args:
            shapes: Dictionary of shape names to point lists from DXF processor
            source_filename: Optional source filename for naming the output file
            notches: Optional dict of shape_name -> list of notch dicts {apex, e1, e2}
            canvas_name: Optional canvas name to include in the G-code header
            firmware_version: Optional firmware identity returned by Marlin M115
            
        Returns:
            GCODE string
        """
        gcode_lines = []
        
        # Reset A tracking so the gcode pass always starts from a clean 0°
        # (generate_visualization_data may have left current_a at a non-zero value)
        self.current_a = 0.0
        
        # Add header
        gcode_lines.extend(self._generate_header(
            canvas_name=canvas_name,
            firmware_version=firmware_version,
        ))

        gcode_lines.extend([
            "; Job Start",
            "",
        ])
        
        # --- Cut notches in nearest-neighbor order, before shape outlines ---
        planned_notches = self._plan_notches_by_proximity(notches or {})
        if planned_notches:
            gcode_lines.append("; === NOTCH CUTS (cut before outlines) ===")
            for shape_name, notch, first_arm in planned_notches:
                gcode_lines.extend(
                    self._generate_notch_gcode(shape_name, notch, first_arm)
                )
            gcode_lines.append("")
        
        # Notch cuts run before outlines and finish at the last notch apex.
        # Use that point as the start of the nearest-neighbor outline route.
        start_point = (0.0, 0.0)
        if planned_notches:
            start_point = tuple(planned_notches[-1][1]['apex'])

        sorted_shapes = self._plan_shapes_by_proximity(
            shapes, start_point, cut_last_shapes=cut_last_shapes
        )
        
        # Process each shape
        for shape_name, points in sorted_shapes:
            logger.info(f"Generating toolpath for {shape_name} with {len(points)} points")
            # Don't reset A position - keep continuous tracking so the motor
            # takes the shortest path from the previous shape's ending angle
            
            shape_gcode = self._generate_shape_toolpath(shape_name, points)
            gcode_lines.extend(shape_gcode)
        
        # Add footer
        gcode_lines.extend(self._generate_footer())
        
        gcode_str = '\n'.join(gcode_lines)
        
        # Save gcode to file
        self._save_gcode_file(gcode_str, source_filename)
        
        return gcode_str
    
    def _save_gcode_file(self, gcode: str, source_filename: str = None) -> str:
        """
        Save generated GCODE to a file.
        
        Args:
            gcode: The GCODE string to save
            source_filename: Optional source filename to use for naming
            
        Returns:
            Path to the saved file
        """
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        
        if source_filename:
            # Remove extension and create output filename
            base_name = os.path.splitext(os.path.basename(source_filename))[0]
            # Suffix is "_YYYYMMDD_HHMMSS.gcode" = 22 chars; cap base to stay under NAME_MAX (255)
            base_name = base_name[:233]
            output_filename = f"{base_name}_{timestamp}.gcode"
        else:
            output_filename = f"toolpath_{timestamp}.gcode"
        
        output_path = os.path.join(self.output_dir, output_filename)
        
        with open(output_path, 'w') as f:
            f.write(gcode)
        
        logger.info(f"Saved GCODE to: {output_path} ({len(gcode.splitlines())} lines)")
        
        # Prune old gcode files — keep only the 50 most recent so the SD card
        # doesn't fill up (a full disk makes the Pi entirely unresponsive).
        try:
            all_gcode = sorted(
                Path(self.output_dir).glob('*.gcode'),
                key=lambda f: f.stat().st_mtime,
                reverse=True
            )
            for old_file in all_gcode[50:]:
                old_file.unlink(missing_ok=True)
        except Exception as prune_err:
            logger.warning(f"gcode prune failed: {prune_err}")
        
        return output_path
    
    def _generate_header(
        self,
        canvas_name: str = None,
        firmware_version: str = None,
    ) -> List[str]:
        """Generate GCODE header for Marlin firmware."""
        firmware_line = firmware_version or 'Marlin (version unavailable)'
        firmware_line = ' '.join(firmware_line.replace('\r', ' ').replace('\n', ' ').split())
        return [
            "; fabCNC Toolpath",
            f"; Date & Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"; Firmware: {firmware_line}",
            f"; Canvas: {canvas_name or 'Unknown canvas'}",
            "",
            "; Job Setup",
            "G90 ; Set absolute positioning",
            "",
            "; Home all axes for safe starting position",
            "G28 ; Home X, Y, Z, A",
            "",
        ] + [
            f"G0 Z{self.safe_height} F{self.plunge_rate} ; Move to safe height",
            ""
        ]
    
    def _generate_footer(self) -> List[str]:
        """Generate GCODE footer for Marlin firmware."""
        # Find nearest multiple of 360 to current A position (shortest path to an equivalent of 0°)
        nearest_a_zero = round(self.current_a / 360.0) * 360.0
        return [
            "",
            "; Job Ending",
            f"G0 Z{self.safe_height} F{self.plunge_rate} ; Return to safe height",
            f"G0 A{nearest_a_zero:.2f} F{self.rapid_rate} ; Rotate to nearest 0° equivalent",
            f"G0 X0 Y0 Z0 F{self.rapid_rate} ; Return to XYZ origin",
            "G92 A0 ; Reset A axis to 0",
            "M400 ; Wait for moves to finish",
            "",
            "M18 ; Disable steppers",
        ]
    
    def _generate_notch_gcode(
        self,
        shape_name: str,
        notch: dict,
        first_arm: str = 'e1',
    ) -> list:
        """
        Generate GCODE for a single V-notch cut.

        The V has two arms, each 4 mm, meeting at an apex 3 mm inside the shape
        boundary.  We cut arm-1 endpoint → apex, retract, then arm-2 endpoint → apex.

        Args:
            shape_name: Name of the parent shape (used for comments)
            notch: Dict with keys 'apex', 'e1', 'e2' — each a [x, y] list in mm

        Returns:
            List of GCODE lines
        """
        apex = notch['apex']
        arms = [('e1', notch['e1']), ('e2', notch['e2'])]
        if first_arm == 'e2':
            arms.reverse()
        lines = [f"; Notch on {shape_name}"]

        for arm_name, endpoint in arms:
            arm_number = '1' if arm_name == 'e1' else '2'
            target_a = self._calculate_z_rotation(endpoint, apex)
            self.current_a = self._calculate_continuous_a(target_a)
            lines.append(
                f"G0 X{endpoint[0]:.3f} Y{endpoint[1]:.3f} A{self.current_a:.2f} "
                f"F{self.rapid_rate:.0f} ; Move to notch arm {arm_number} and align blade"
            )
            lines.append(f"G0 Z{self.cutting_height} F{self.plunge_rate:.0f} ; Plunge")
            lines.append(
                f"G1 X{apex[0]:.3f} Y{apex[1]:.3f} A{self.current_a:.2f} "
                f"F{self.feed_rate:.0f} ; Cut to apex"
            )
            lines.append(f"G0 Z{self.safe_height} F{self.plunge_rate:.0f} ; Raise")
        lines.append("")

        return lines

    def _generate_shape_toolpath(self, shape_name: str, points: List[Tuple[float, float]]) -> List[str]:
        """
        Generate GCODE for a single shape with simple corner detection.
        Z lifts only when angle change between adjacent line segments > 15 degrees.
        
        Args:
            shape_name: Name of the shape
            points: List of (x, y) coordinate tuples
            
        Returns:
            List of GCODE lines for this shape
        """
        if len(points) < 2:
            logger.warning(f"Shape {shape_name} has less than 2 points, skipping")
            return []
        
        gcode_lines = []
        gcode_lines.append(f"; Shape: {shape_name}")

        circle = self._fit_full_circle(points) if self.use_arcs else None
        if circle is not None:
            gcode_lines.extend(self._generate_circle_toolpath(points[0], *circle))
            return gcode_lines
        
        # Travel to the next shape while orienting the blade. At this point
        # Z is already at safe_height from homing, the previous shape, or the
        # last notch, so XY and A can move together without dragging the blade.
        first_point = points[0]
        target_a = self._calculate_z_rotation(first_point, points[1])
        self.current_a = self._calculate_continuous_a(target_a)
        gcode_lines.append(
            f"G0 X{first_point[0]:.3f} Y{first_point[1]:.3f} "
            f"A{self.current_a:.2f} F{self.rapid_rate} ; Travel to start and align blade"
        )
        
        gcode_lines.append(f"G0 Z{self.cutting_height} F{self.plunge_rate} ; Plunge to cutting height")
        
        # Process each segment
        for i in range(len(points) - 1):
            current_point = points[i]
            next_point = points[i + 1]
            
            is_corner = False
            
            # Check for corner at current point (if not first or last point)
            if i > 0:
                prev_point = points[i - 1]
                angle_change = self._calculate_line_angle_change(prev_point, current_point, next_point)
                threshold_degrees = math.degrees(self.corner_angle_threshold_radians)
                
                if angle_change > threshold_degrees:  # Angle change > threshold
                    is_corner = True
                    # Lift Z, rotate A, lower Z
                    gcode_lines.append(f"G0 Z{self.safe_height} F{self.plunge_rate} ; Raise Z for corner")
                    target_a = self._calculate_z_rotation(current_point, next_point)
                    self.current_a = self._calculate_continuous_a(target_a)
                    gcode_lines.append(f"G0 A{self.current_a:.2f} F{self.rapid_rate} ; Rotate blade for new direction")
                    gcode_lines.append(f"G0 Z{self.cutting_height} F{self.plunge_rate} ; Lower Z to cutting height")
                else:
                    # No corner, just update A angle
                    target_a = self._calculate_z_rotation(current_point, next_point)
                    self.current_a = self._calculate_continuous_a(target_a)
            else:
                # First segment, just update A angle
                target_a = self._calculate_z_rotation(current_point, next_point)
                self.current_a = self._calculate_continuous_a(target_a)
            
            # Calculate feed rate based on curve radius (only for non-corner segments)
            # Sharp corners already lift Z, so no need to slow down there
            if is_corner:
                # After a corner, use full feed rate (the corner is handled by Z lift)
                segment_feed_rate = self.feed_rate
            elif i > 0 and i < len(points) - 2:
                # We have enough points to calculate curvature at current_point
                prev_point = points[i - 1]
                radius = self._calculate_curve_radius(prev_point, current_point, next_point)
                segment_feed_rate = self._calculate_feed_rate_for_curve(radius)
            else:
                # First or last segment, use full feed rate
                segment_feed_rate = self.feed_rate
            
            # Cut to next point with variable feed rate based on curvature
            gcode_lines.append(f"G1 X{next_point[0]:.3f} Y{next_point[1]:.3f} A{self.current_a:.2f} F{segment_feed_rate:.0f} ; Cut to next point")
        
        # Raise tool to safe height
        gcode_lines.append(f"G0 Z{self.safe_height} F{self.plunge_rate} ; Raise tool to safe height")
        gcode_lines.append("")
        
        return gcode_lines
    
    def _fit_full_circle(
        self, points: List[Tuple[float, float]]
    ) -> Optional[Tuple[float, float, float, bool]]:
        """Detect a closed path that traces one full circle.

        Returns (center_x, center_y, radius, counterclockwise), or None when the
        path is open, has too few points, strays from the best-fit circle by
        more than ``arc_fit_tolerance``, or does not go around exactly once in
        one direction.
        """
        if len(points) < 17 or math.dist(points[0], points[-1]) > 1e-3:
            return None
        pts = np.asarray(points[:-1], dtype=float)
        x, y = pts[:, 0], pts[:, 1]
        # Algebraic least-squares fit: x^2 + y^2 = a*x + b*y + c
        design = np.column_stack((x, y, np.ones_like(x)))
        (a, b, c), *_ = np.linalg.lstsq(design, x * x + y * y, rcond=None)
        cx, cy = a / 2.0, b / 2.0
        r_sq = c + cx * cx + cy * cy
        if not np.isfinite(r_sq) or r_sq <= 0:
            return None
        radius = math.sqrt(r_sq)
        if radius < 0.5:
            return None
        if np.max(np.abs(np.hypot(x - cx, y - cy) - radius)) > self.arc_fit_tolerance:
            return None
        # Must sweep monotonically through exactly one revolution.
        angles = np.arctan2(y - cy, x - cx)
        steps = np.diff(np.concatenate((angles, angles[:1])))
        steps = (steps + math.pi) % (2 * math.pi) - math.pi
        if not (np.all(steps > 0) or np.all(steps < 0)):
            return None
        if abs(abs(steps.sum()) - 2 * math.pi) > 1e-3:
            return None
        return float(cx), float(cy), radius, bool(steps.sum() > 0)

    def _generate_circle_toolpath(
        self,
        start: Tuple[float, float],
        cx: float,
        cy: float,
        radius: float,
        counterclockwise: bool,
    ) -> List[str]:
        """Cut a full circle as one Marlin G2/G3 move.

        Marlin interpolates A linearly along the arc. On a circle the blade's
        heading also changes linearly with arc angle, so ending the move at
        A + 360 (CCW) or A - 360 (CW) keeps the blade tangent the whole way.
        """
        radial = math.degrees(math.atan2(start[1] - cy, start[0] - cx))
        heading = radial + (90.0 if counterclockwise else -90.0)
        target_a = round((heading + 90.0) % 360.0, 2)  # same convention as _calculate_z_rotation
        self.current_a = self._calculate_continuous_a(target_a)

        x_str = f"{start[0]:.3f}"
        y_str = f"{start[1]:.3f}"
        # I/J are relative to the start as Marlin will see it, i.e. the rounded
        # coordinates. Reusing the exact X/Y strings makes Marlin treat the end
        # point as identical to the start and cut a full circle.
        i_off = cx - float(x_str)
        j_off = cy - float(y_str)
        sweep = 360.0 if counterclockwise else -360.0
        end_a = self.current_a + sweep
        command = "G3" if counterclockwise else "G2"
        feed = self._calculate_feed_rate_for_curve(radius)

        lines = [
            f"G0 X{x_str} Y{y_str} A{self.current_a:.2f} F{self.rapid_rate} ; Travel to start and align blade",
            f"G0 Z{self.cutting_height} F{self.plunge_rate} ; Plunge to cutting height",
            f"{command} X{x_str} Y{y_str} I{i_off:.4f} J{j_off:.4f} A{end_a:.2f} F{feed:.0f} "
            f"; Full circle r={radius:.3f}",
            f"G0 Z{self.safe_height} F{self.plunge_rate} ; Raise tool to safe height",
            "",
        ]
        self.current_a = end_a
        return lines

    # Must match Marlin's Configuration_adv.h so the preview shows the real moves.
    MARLIN_MIN_ARC_SEGMENT_MM = 0.1
    MARLIN_MAX_ARC_SEGMENT_MM = 1.0
    MARLIN_MIN_CIRCLE_SEGMENTS = 72

    def _arc_preview_points(
        self,
        start: Tuple[float, float],
        cx: float,
        cy: float,
        radius: float,
        counterclockwise: bool,
    ) -> List[Tuple[float, float]]:
        """Points along a full circle, split the way Marlin splits a G2/G3."""
        # Same rule as Marlin's plan_arc() without ARC_SEGMENTS_PER_SEC.
        circumference = 2 * math.pi * radius
        count = max(
            self.MARLIN_MIN_CIRCLE_SEGMENTS,
            math.floor(circumference / self.MARLIN_MAX_ARC_SEGMENT_MM),
        )
        if circumference / count < self.MARLIN_MIN_ARC_SEGMENT_MM:
            count = max(1, math.floor(circumference / self.MARLIN_MIN_ARC_SEGMENT_MM))
        start_angle = math.atan2(start[1] - cy, start[0] - cx)
        step = (2 * math.pi / count) * (1 if counterclockwise else -1)
        pts = [
            (cx + radius * math.cos(start_angle + k * step),
             cy + radius * math.sin(start_angle + k * step))
            for k in range(count)
        ]
        return [tuple(start)] + pts[1:] + [tuple(start)]

    def _calculate_curve_radius(self, p1: Tuple[float, float], p2: Tuple[float, float], p3: Tuple[float, float]) -> float:
        """
        Calculate the radius of curvature at point p2 using the circumradius formula.
        This uses the formula: R = (a * b * c) / (4 * Area) where a, b, c are side lengths.
        
        Args:
            p1, p2, p3: Three consecutive points
            
        Returns:
            Radius of curvature in mm. Returns float('inf') for straight lines.
        """
        # Calculate side lengths
        a = math.sqrt((p2[0] - p3[0])**2 + (p2[1] - p3[1])**2)  # p2 to p3
        b = math.sqrt((p1[0] - p3[0])**2 + (p1[1] - p3[1])**2)  # p1 to p3
        c = math.sqrt((p1[0] - p2[0])**2 + (p1[1] - p2[1])**2)  # p1 to p2
        
        # Check for degenerate cases (very short segments)
        if a < 1e-6 or b < 1e-6 or c < 1e-6:
            return float('inf')
        
        # Calculate area using cross product (shoelace formula for triangle)
        # Area = 0.5 * |cross product of (p2-p1) and (p3-p1)|
        area = abs((p2[0] - p1[0]) * (p3[1] - p1[1]) - (p3[0] - p1[0]) * (p2[1] - p1[1])) / 2.0
        
        # If area is very small, points are nearly collinear (straight line)
        if area < 1e-6:
            return float('inf')
        
        # Circumradius formula: R = (a * b * c) / (4 * Area)
        radius = (a * b * c) / (4.0 * area)
        
        return radius
    
    def _calculate_feed_rate_for_curve(self, radius: float) -> float:
        """
        Calculate the appropriate feed rate based on curve radius.
        Uses linear interpolation between min_curve_feed_rate and feed_rate.
        
        Args:
            radius: The radius of curvature in mm
            
        Returns:
            Feed rate in mm/min
        """
        # If radius is infinite or very large, use full feed rate
        if radius >= self.curve_slowdown_radius:
            return self.feed_rate
        
        # For very tight curves (radius approaching 0), use minimum feed rate
        if radius <= 0:
            return self.min_curve_feed_rate
        
        # Linear interpolation based on radius
        # At radius = 0, use min_curve_feed_rate
        # At radius = curve_slowdown_radius, use feed_rate
        ratio = radius / self.curve_slowdown_radius
        adjusted_feed = self.min_curve_feed_rate + ratio * (self.feed_rate - self.min_curve_feed_rate)
        
        return adjusted_feed

    def _calculate_line_angle_change(self, p1: Tuple[float, float], p2: Tuple[float, float], p3: Tuple[float, float]) -> float:
        """
        Calculate angle change between two line segments: p1->p2 and p2->p3.
        
        Args:
            p1, p2, p3: Three consecutive points
            
        Returns:
            Angle change in degrees (0-180)
        """
        # Vector from p1 to p2
        v1 = (p2[0] - p1[0], p2[1] - p1[1])
        # Vector from p2 to p3  
        v2 = (p3[0] - p2[0], p3[1] - p2[1])
        
        # Calculate magnitudes
        mag1 = math.sqrt(v1[0]**2 + v1[1]**2)
        mag2 = math.sqrt(v2[0]**2 + v2[1]**2)
        
        # Check for zero length vectors
        if mag1 < 1e-10 or mag2 < 1e-10:
            return 0.0
        
        # Calculate dot product
        dot_product = v1[0] * v2[0] + v1[1] * v2[1]
        
        # Calculate angle using dot product
        cos_angle = dot_product / (mag1 * mag2)
        cos_angle = max(-1, min(1, cos_angle))  # Clamp to [-1, 1]
        
        angle_radians = math.acos(cos_angle)
        angle_degrees = math.degrees(angle_radians)
        
        return angle_degrees
    
    def _is_genuine_corner(self, points: List[Tuple[float, float]], point_index: int) -> bool:
        """
        Determine if a point represents a corner using simple angle-based detection.
        
        Args:
            points: List of points
            point_index: Index of the point to check
            
        Returns:
            True if this is a corner (angle > threshold), False otherwise
        """
        if point_index == 0 or point_index >= len(points) - 1:
            return False
        
        # Get three consecutive points
        prev_point = points[point_index - 1]
        current_point = points[point_index]
        next_point = points[point_index + 1]
        
        # Calculate vectors
        v1 = (current_point[0] - prev_point[0], current_point[1] - prev_point[1])
        v2 = (next_point[0] - current_point[0], next_point[1] - current_point[1])
        
        # Calculate magnitudes
        mag1 = math.sqrt(v1[0]**2 + v1[1]**2)
        mag2 = math.sqrt(v2[0]**2 + v2[1]**2)
        
        # Check for zero or very small magnitudes (numerical stability)
        if mag1 < 1e-10 or mag2 < 1e-10:
            return False
        
        # Calculate dot product
        dot_product = v1[0] * v2[0] + v1[1] * v2[1]
        
        # Calculate angle using the exact formula from Google Sheets
        cos_angle = dot_product / (mag1 * mag2)
        cos_angle = max(-1, min(1, cos_angle))  # Clamp to [-1, 1]
        
        angle_radians = math.acos(cos_angle)
        angle_degrees = math.degrees(angle_radians)
        
        
        # Use the configured corner angle threshold (convert radians to degrees for comparison)
        threshold_degrees = math.degrees(self.corner_angle_threshold_radians)
        return angle_degrees > threshold_degrees
    
    def _reduce_adjacent_corners(self, points: List[Tuple[float, float]]) -> set:
        """
        Reduce multiple adjacent corners to single corners by identifying the most significant
        angle change in each sequence of adjacent corners.
        
        Args:
            points: List of points
            
        Returns:
            Set of point indices that should be treated as corners after reduction
        """
        if len(points) < 3:
            return set()
        
        # First, identify all potential corners
        all_corners = []
        for i in range(1, len(points) - 1):
            if self._is_genuine_corner(points, i):
                angle = self._calculate_angle_at_point(points, i)
                all_corners.append((i, angle))
        
        if not all_corners:
            return set()
        
        # Group adjacent corners
        corner_groups = []
        current_group = [all_corners[0]]
        
        for i in range(1, len(all_corners)):
            current_idx, current_angle = all_corners[i]
            prev_idx, prev_angle = all_corners[i-1]
            
            # Check if corners should be merged based on geometric proximity
            # Merge if they're physically close (within 10mm)
            if current_idx - prev_idx <= 10:  # Only check if reasonably close in index
                # Calculate distance between corner points
                current_point = points[current_idx]
                prev_point = points[prev_idx]
                distance = math.sqrt((current_point[0] - prev_point[0])**2 + 
                                   (current_point[1] - prev_point[1])**2)
                
                if distance <= 10.0:  # 10mm threshold
                    # Close together - merge corners
                    current_group.append(all_corners[i])
                else:
                    # Far apart - separate corners
                    corner_groups.append(current_group)
                    current_group = [all_corners[i]]
            else:
                corner_groups.append(current_group)
                current_group = [all_corners[i]]
        
        if current_group:
            corner_groups.append(current_group)
        
        # For each group, keep only the corner with the largest angle change
        reduced_corners = set()
        for group in corner_groups:
            if len(group) == 1:
                # Single corner, keep it
                reduced_corners.add(group[0][0])
            else:
                # Multiple adjacent corners, keep the one with largest angle
                max_corner = max(group, key=lambda x: x[1])
                reduced_corners.add(max_corner[0])
                logger.info(f"Reduced {len(group)} adjacent corners to single corner at index {max_corner[0]}")
        
        return reduced_corners
    
    def _calculate_angle_at_point(self, points: List[Tuple[float, float]], point_index: int) -> float:
        """
        Calculate the angle change at a specific point.
        
        Args:
            points: List of points
            point_index: Index of the point to check
            
        Returns:
            Angle in degrees (0-180)
        """
        if point_index == 0 or point_index >= len(points) - 1:
            return 0.0
        
        # Get three consecutive points
        prev_point = points[point_index - 1]
        current_point = points[point_index]
        next_point = points[point_index + 1]
        
        # Calculate vectors
        v1 = (current_point[0] - prev_point[0], current_point[1] - prev_point[1])
        v2 = (next_point[0] - current_point[0], next_point[1] - current_point[1])
        
        # Calculate magnitudes
        mag1 = math.sqrt(v1[0]**2 + v1[1]**2)
        mag2 = math.sqrt(v2[0]**2 + v2[1]**2)
        
        # Check for zero or very small magnitudes
        if mag1 < 1e-10 or mag2 < 1e-10:
            return 0.0
        
        # Calculate dot product and angle
        dot_product = v1[0] * v2[0] + v1[1] * v2[1]
        cos_angle = dot_product / (mag1 * mag2)
        cos_angle = max(-1, min(1, cos_angle))  # Clamp to [-1, 1]
        
        angle_radians = math.acos(cos_angle)
        angle_degrees = math.degrees(angle_radians)
        
        return angle_degrees
    
    def _calculate_z_rotation(self, point1: Tuple[float, float], point2: Tuple[float, float]) -> float:
        """
        Calculate A-axis position to make cutting blade parallel to line segment.
        Tool starts parallel to Y-axis, so we need to adjust by 90 degrees.
        
        Args:
            point1: First point (x, y)
            point2: Second point (x, y)
            
        Returns:
            A-axis position in degrees (for Marlin firmware)
        """
        dx = point2[0] - point1[0]
        dy = point2[1] - point1[1]
        
        # Calculate angle from X-axis
        angle_radians = math.atan2(dy, dx)
        
        # Convert to degrees (positive = counterclockwise from X-axis)
        angle_degrees = math.degrees(angle_radians)
        
        # Adjust for tool starting parallel to Y-axis (add 90 degrees)
        adjusted_angle = angle_degrees + 90.0
        
        # Normalize angle to 0-360 range
        while adjusted_angle < 0:
            adjusted_angle += 360.0
        while adjusted_angle >= 360:
            adjusted_angle -= 360.0
        
        # Return angle in degrees directly (Marlin uses degrees for rotary axes)
        a_position_degrees = adjusted_angle
        
        # Round to 2 decimal places for degrees
        return round(a_position_degrees, 2)
    
    def generate_visualization_data(
        self,
        shapes: Dict[str, List[Tuple[float, float]]],
        notches: dict = None,
        cut_last_shapes: set = None,
    ) -> Dict:
        """
        Generate toolpath visualization data for the canvas.
        
        Args:
            shapes: Dictionary of shape names to point lists
            
        Returns:
            Dictionary with visualization data for each shape including segments,
            angles, and corners
        """
        result = {'shapes': {}}
        
        start_point = (0.0, 0.0)
        planned_notches = self._plan_notches_by_proximity(notches or {})
        if planned_notches:
            start_point = tuple(planned_notches[-1][1]['apex'])

        sorted_shapes = self._plan_shapes_by_proximity(
            shapes, start_point, cut_last_shapes=cut_last_shapes
        )
        
        for shape_name, points in sorted_shapes:
            if len(points) < 2:
                continue
                
            # Reset A position tracking for each new shape
            self.current_a = 0.0
            
            optimized_points = points

            # Shapes cut as one G2/G3 are previewed as the chords Marlin
            # actually plans, not as every point from the DXF.
            circle = self._fit_full_circle(points) if self.use_arcs else None
            if circle is not None:
                optimized_points = self._arc_preview_points(points[0], *circle)

            # Get reduced corners (merges adjacent corners)
            reduced_corners = self._reduce_adjacent_corners(optimized_points)
            
            segments = []
            
            # Process each segment
            for i in range(len(optimized_points) - 1):
                current_point = optimized_points[i]
                next_point = optimized_points[i + 1]
                
                # Calculate A angle for this segment
                target_a = self._calculate_z_rotation(current_point, next_point)
                continuous_a = self._calculate_continuous_a(target_a)
                
                # Check for corner at current point (using reduced corners)
                is_corner = i in reduced_corners
                corner_angle = None
                if is_corner and i > 0:
                    prev_point = optimized_points[i - 1]
                    corner_angle = self._calculate_line_angle_change(prev_point, current_point, next_point)
                
                segments.append({
                    'x1': current_point[0],
                    'y1': current_point[1],
                    'x2': next_point[0],
                    'y2': next_point[1],
                    'angle': continuous_a,
                    'isCorner': is_corner,
                    'cornerAngle': corner_angle
                })
            
            # Count corners and calculate shape center
            corner_count = len(reduced_corners)
            all_x = [p[0] for p in optimized_points]
            all_y = [p[1] for p in optimized_points]
            center_x = (min(all_x) + max(all_x)) / 2
            center_y = (min(all_y) + max(all_y)) / 2
            
            result['shapes'][shape_name] = {
                'segments': segments,
                'cornerCount': corner_count,
                'centerX': center_x,
                'centerY': center_y
            }
            logger.info(f"Generated visualization for {shape_name}: {len(segments)} segments, {corner_count} corners")
        
        return result

    def _plan_notches_by_proximity(
        self,
        notches: Dict[str, list],
        start_point: Tuple[float, float] = (0.0, 0.0),
    ) -> List[Tuple[str, dict, str]]:
        """Greedily order notches from the closest available arm endpoint.

        Each notch ends at its apex, so that becomes the current position for
        selecting the next notch. The nearer endpoint is cut first.
        """
        remaining = [
            (shape_name, notch)
            for shape_name, shape_notches in notches.items()
            for notch in shape_notches
        ]
        planned = []
        current = tuple(start_point)

        while remaining:
            best_choice = None
            best_distance = float('inf')

            for index, (shape_name, notch) in enumerate(remaining):
                for arm_name in ('e1', 'e2'):
                    distance = math.dist(current, notch[arm_name])
                    if distance < best_distance:
                        best_distance = distance
                        best_choice = (index, shape_name, notch, arm_name)

            index, shape_name, notch, first_arm = best_choice
            remaining.pop(index)
            planned.append((shape_name, notch, first_arm))
            current = tuple(notch['apex'])

        logger.info("Planned %d notches by nearest travel start", len(planned))
        return planned

    def _plan_shapes_by_proximity(
        self,
        shapes: Dict[str, List[Tuple[float, float]]],
        start_point: Tuple[float, float] = (0.0, 0.0),
        cut_last_shapes: set = None,
    ) -> List[Tuple[str, List[Tuple[float, float]]]]:
        """Greedily order shapes and choose each shape's nearest safe start.

        Open paths may be reversed so the closest endpoint is used. Closed paths
        retain their original cutting direction and rotate to the closest vertex.
        """
        # Shapes with fewer than two points are ignored by both G-code and
        # preview generation, so they must not influence route selection.
        remaining = [(name, points) for name, points in shapes.items() if len(points) >= 2]
        cut_last_shapes = cut_last_shapes or set()
        regular_shapes = [item for item in remaining if item[0] not in cut_last_shapes]
        last_shapes = [item for item in remaining if item[0] in cut_last_shapes]
        planned = []
        current = tuple(start_point)

        for group in (regular_shapes, last_shapes):
            remaining = list(group)
            while remaining:
                best_choice = None
                best_distance = float('inf')

                for index, (name, points) in enumerate(remaining):
                    is_closed = math.dist(points[0], points[-1]) < 0.15
                    if is_closed:
                        unique_points = points[:-1]
                        start_index = min(
                            range(len(unique_points)),
                            key=lambda i: math.dist(current, unique_points[i]),
                        )
                        distance = math.dist(current, unique_points[start_index])
                        candidate = (
                            unique_points[start_index:]
                            + unique_points[:start_index]
                            + [unique_points[start_index]]
                        )
                    else:
                        reverse = math.dist(current, points[-1]) < math.dist(current, points[0])
                        candidate = list(reversed(points)) if reverse else points
                        distance = math.dist(current, candidate[0])

                    if distance < best_distance:
                        best_distance = distance
                        best_choice = (index, name, candidate)

                index, name, points = best_choice
                remaining.pop(index)
                planned.append((name, points))
                if points:
                    current = tuple(points[-1])

        logger.info("Planned %d shapes by nearest travel start", len(planned))
        return planned
    
    def _calculate_continuous_a(self, target_a: float) -> float:
        """
        Calculate continuous A-axis position to avoid unnecessary 360° rotations.
        
        Args:
            target_a: Target A position in degrees (0.0 to 360.0)
            
        Returns:
            Continuous A position in degrees that takes shortest path from current position
        """
        # Calculate the difference between target and current (normalized to 0-360 range)
        diff = target_a - (self.current_a % 360.0)
        
        # If difference is greater than 180, it's shorter to go the other way
        if diff > 180.0:
            # Go backwards (subtract 360)
            continuous_a = self.current_a + diff - 360.0
        elif diff < -180.0:
            # Go forwards (add 360)
            continuous_a = self.current_a + diff + 360.0
        else:
            # Direct path is shortest
            continuous_a = self.current_a + diff
        
        # Update current position
        self.current_a = continuous_a
        
        return round(continuous_a, 2)
    
    def _sort_shapes_by_position(self, shapes: Dict[str, List[Tuple[float, float]]]) -> List[Tuple[str, List[Tuple[float, float]]]]:
        """
        Sort shapes by position: left to right, top to bottom.
        
        Args:
            shapes: Dictionary of shape names to point lists
            
        Returns:
            List of (shape_name, points) tuples sorted by position
        """
        def get_shape_position(shape_data):
            name, points = shape_data
            if not points:
                return (0, 0)
            
            # Calculate bounding box center
            min_x = min(p[0] for p in points)
            max_x = max(p[0] for p in points)
            min_y = min(p[1] for p in points)
            max_y = max(p[1] for p in points)
            
            center_x = (min_x + max_x) / 2
            center_y = (min_y + max_y) / 2
            
            # Sort by Y first (top to bottom), then X (left to right)
            # Negate Y to sort top to bottom (higher Y values first)
            return (-center_y, center_x)
        
        shape_list = list(shapes.items())
        shape_list.sort(key=get_shape_position)
        
        logger.info(f"Sorted {len(shape_list)} shapes by position (left to right, top to bottom)")
        return shape_list
    
    def _optimize_starting_point(self, points: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
        """
        Find the best starting point for a shape, preferring corners.
        
        Args:
            points: Original list of points
            
        Returns:
            Reordered list of points starting from the best point
        """
        if len(points) < 3:
            return points
        
        # Find all corners in the shape
        corners = []
        for i in range(len(points)):
            if self._is_corner_point(points, i):
                angle = self._calculate_line_angle_change(
                    points[(i-1) % len(points)], 
                    points[i], 
                    points[(i+1) % len(points)]
                )
                corners.append((i, angle, points[i]))
        
        if corners:
            # Sort corners by angle change (largest first) to prefer sharp corners
            corners.sort(key=lambda x: x[1], reverse=True)
            best_start_idx = corners[0][0]
            best_angle = corners[0][1]
            best_point = corners[0][2]
            logger.info(f"Starting shape from corner at index {best_start_idx} (angle={best_angle:.1f}°, point={best_point[0]:.3f},{best_point[1]:.3f}, found {len(corners)} corners)")
            
            # Log all corners found
            for i, (idx, angle, pt) in enumerate(corners[:5]):  # Show first 5 corners
                logger.info(f"  Corner {i+1}: index {idx}, angle {angle:.1f}°, point ({pt[0]:.3f},{pt[1]:.3f})")
        else:
            # No corners found, start from the leftmost point
            best_start_idx = min(range(len(points)), key=lambda i: points[i][0])
            best_point = points[best_start_idx]
            logger.info(f"No corners found, starting from leftmost point at index {best_start_idx} ({best_point[0]:.3f},{best_point[1]:.3f})")
        
        # Reorder points to start from the best starting point
        if best_start_idx == 0:
            return points
        
        # Check if this is a closed shape (first and last points are close)
        first_point = points[0]
        last_point = points[-1]
        distance = math.sqrt((first_point[0] - last_point[0])**2 + (first_point[1] - last_point[1])**2)
        is_closed = distance < 0.15  # Allow up to 0.15" gap to be considered closed
        
        if is_closed:
            # For closed shapes, rotate the list and ensure closure
            reordered = points[best_start_idx:-1] + points[:best_start_idx] + [points[best_start_idx]]
            logger.info(f"Reordered closed shape: original start ({points[0][0]:.3f},{points[0][1]:.3f}) -> new start ({reordered[0][0]:.3f},{reordered[0][1]:.3f})")
        else:
            # For open shapes, do NOT wrap — wrapping joins end back to start
            # creating a false closed loop. Just return as-is.
            reordered = points
            logger.info(f"Open shape: keeping original point order (start={points[0][0]:.3f},{points[0][1]:.3f})")
        
        return reordered
    
    def _is_corner_point(self, points: List[Tuple[float, float]], point_index: int) -> bool:
        """
        Check if a point is a corner using angle detection.
        
        Args:
            points: List of points
            point_index: Index of point to check
            
        Returns:
            True if the point is a corner
        """
        num_points = len(points)
        if num_points < 3:
            return False
        
        # Handle wraparound for closed shapes
        prev_idx = (point_index - 1) % num_points
        next_idx = (point_index + 1) % num_points
        
        # Skip if we're at the same point due to wraparound
        if prev_idx == point_index or next_idx == point_index:
            return False
        
        prev_point = points[prev_idx]
        current_point = points[point_index]
        next_point = points[next_idx]
        
        # Calculate angle change
        angle_change = self._calculate_line_angle_change(prev_point, current_point, next_point)
        
        # Use the configured corner angle threshold
        threshold_degrees = math.degrees(self.corner_angle_threshold_radians)
        return angle_change > threshold_degrees


def main():
    """Test the toolpath generator with the integrated DXF processor."""
    # Initialize processors
    dxf_processor = DXFProcessor()
    toolpath_generator = ToolpathGenerator(
        cutting_height=-0.5,
        safe_height=-2.0,
        corner_angle_threshold=15.0,  # Match main_app setting
        feed_rate=3000.0,
        plunge_rate=3000.0
    )
    
    # Process DXF file
    dxf_path = "/Users/peterbriggs/Downloads/big_test.dxf"
    
    try:
        # Get shapes from DXF processor (now includes positioning and merging)
        shapes = dxf_processor.process_dxf(dxf_path)
        
        if not shapes:
            print("No shapes found in DXF file")
            return
        
        print(f"Processing {len(shapes)} shapes for toolpath generation...")
        
        # Show shape details
        for name, points in shapes.items():
            print(f"  {name}: {len(points)} points")
        
        # Generate toolpath
        gcode = toolpath_generator.generate_toolpath(shapes)
        
        # Save GCODE to file
        output_filename = f"toolpath_{dxf_path.split('/')[-1].replace('.dxf', '.gcode')}"
        with open(output_filename, 'w') as f:
            f.write(gcode)
        
        print(f"Toolpath saved to: {output_filename}")
        print(f"Generated {len(gcode.split(chr(10)))} lines of GCODE")
        
        # Show first few lines as preview
        print("\nGCODE Preview (first 20 lines):")
        print("-" * 50)
        lines = gcode.split('\n')
        for i, line in enumerate(lines[:20]):
            print(f"{i+1:3d}: {line}")
        if len(lines) > 20:
            print("...")
        
    except Exception as e:
        print(f"Error generating toolpath: {e}")
        import traceback
        traceback.print_exc()


if __name__ == "__main__":
    main()

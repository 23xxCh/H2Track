"""Costmap guard node for Behavior Tree.

Monitors Nav2 costmap and path deviation to detect obstacles.

Reads ``nav2.target_pose`` (common target for both Patrol and SeekTrack branches).
Domain logic (stuck detection, projection, action selection) lives in
``CostmapChecker.evaluate_safety()``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import py_trees
from py_trees.common import Status

from ...tracking.costmap_checker import CostmapChecker
from ...tracking.types import Pose2D

if TYPE_CHECKING:
    from ..blackboard import H2TrackBlackboard


class CostmapGuardNode(py_trees.behaviour.Behaviour):
    """py_trees Behaviour: dynamic safety guard based on costmap.

    Delegates domain logic to CostmapChecker.evaluate_safety().
    Keeps only tick-counting state and blackboard I/O.

    Inputs (blackboard):
        nav2.target_pose, sensor.robot_pose, nav2.status

    Outputs (blackboard):
        safety.obstacle_detected
    """

    def __init__(
        self,
        name: str,
        bb: H2TrackBlackboard,
        costmap_checker: CostmapChecker,
        *,
        max_deviation: float = 2.0,
    ) -> None:
        super().__init__(name)
        self._bb = bb
        self._checker = costmap_checker
        self._max_dev = max_deviation

    def update(self) -> Status:
        target: Pose2D | None = self._bb.nav2.target_pose
        robot_pose: Pose2D | None = self._bb.sensor.robot_pose

        if target is None or robot_pose is None:
            return Status.SUCCESS

        assessment = self._checker.evaluate_safety(
            target,
            robot_pose,
            nav_status=self._bb.nav2.status or "idle",
            path_deviation=self._bb.nav2.path_deviation or 0.0,
            max_deviation=self._max_dev,
        )

        self._bb.safety.obstacle_detected = assessment.obstacle_detected

        return Status.SUCCESS

    def terminate(self, new_status: Status) -> None:
        pass

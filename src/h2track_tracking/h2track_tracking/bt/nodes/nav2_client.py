"""Nav2 client node for Behavior Tree.

Wraps the Nav2 ``navigate_to_pose`` action as a py_trees Behaviour.

Fix #2: Accepts action_server_name via constructor (no hardcoded topic).
Fix #4: Uses internal _nav_status instead of reading own blackboard writes.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

import py_trees
from geometry_msgs.msg import Quaternion
from nav2_msgs.action import NavigateToPose
from py_trees.common import Status
from rclpy.action import ActionClient
from rclpy.node import Node
from rclpy.task import Future

from ...tracking.types import Pose2D

if TYPE_CHECKING:
    from ..blackboard import H2TrackBlackboard


class Nav2ClientNode(py_trees.behaviour.Behaviour):
    """py_trees Behaviour: sends goal to Nav2, monitors progress.

    Writes terminal status (succeeded/failed) to blackboard at lifecycle end.
    Uses internal _nav_status during update to avoid circular reads.
    """

    def __init__(
        self,
        name: str,
        bb: H2TrackBlackboard,
        node: Node,
        *,
        action_server_name: str = "/navigate_to_pose",
        timeout: float = 60.0,
        max_reject_retries: int = 3,
    ) -> None:
        super().__init__(name)
        self._bb = bb
        self._node = node
        self._action_server = action_server_name   # Fix #2: configurable
        self._timeout = timeout
        self._max_reject_retries = max_reject_retries

        self._action_client: ActionClient | None = None
        self._goal_handle = None
        self._result_future: Future | None = None
        self._start_time_s: float | None = None
        self._nav_status = "idle"                    # Fix #4: internal state
        self._reject_count = 0

    # -- py_trees lifecycle ---------------------------------------------------

    def setup(self, **kwargs: object) -> None:
        self._action_client = ActionClient(
            self._node, NavigateToPose, self._action_server
        )

    def _send_goal(self) -> None:
        """Send navigation goal to Nav2 action server."""
        target: Pose2D | None = self._bb.nav2.target_pose
        if target is None:
            self.feedback_message = "no target_pose on blackboard"
            self._nav_status = "failed"
            return

        if self._action_client is None:
            self.feedback_message = "action client None"
            self._nav_status = "failed"
            return

        yaw = self._bb.nav2.target_yaw or 0.0

        goal = NavigateToPose.Goal()
        goal.pose.header.frame_id = "map"
        goal.pose.header.stamp = self._node.get_clock().now().to_msg()
        goal.pose.pose.position.x = target.x
        goal.pose.pose.position.y = target.y
        goal.pose.pose.position.z = 0.0
        qz = math.sin(yaw / 2.0)
        qw = math.cos(yaw / 2.0)
        goal.pose.pose.orientation = Quaternion(x=0.0, y=0.0, z=qz, w=qw)

        send_future = self._action_client.send_goal_async(goal)
        send_future.add_done_callback(self._on_goal_response)
        self._start_time_s = self._node.get_clock().now().nanoseconds / 1e9
        self._nav_status = "navigating"
        self._bb.nav2.status = "navigating"
        self.feedback_message = f"-> ({target.x:.2f}, {target.y:.2f})"

    def initialise(self) -> None:
        self._reject_count = 0
        self._send_goal()

    def update(self) -> Status:
        # Fix #4: read internal status, not blackboard
        if self._nav_status == "idle":
            return Status.INVALID

        if self._nav_status == "retry":
            # Retry sending the goal
            self._send_goal()
            return Status.RUNNING

        if self._nav_status == "navigating":
            if self._start_time_s is not None:
                elapsed = (
                    self._node.get_clock().now().nanoseconds / 1e9
                    - self._start_time_s
                )
                if elapsed > self._timeout:
                    # Cancel the in-flight goal to prevent concurrent goals
                    if self._goal_handle is not None:
                        self._goal_handle.cancel_goal_async()
                    self._goal_handle = None
                    self._result_future = None
                    self._nav_status = "failed"
                    self._bb.nav2.status = "failed"
                    self.feedback_message = "timeout"
                    return Status.FAILURE
            return Status.RUNNING

        if self._nav_status == "succeeded":
            self._bb.nav2.goal_reached_count = (
                self._bb.nav2.goal_reached_count or 0
            ) + 1
            self._bb.nav2.task_complete = True
            self._nav_status = "idle"   # report success exactly once
            return Status.SUCCESS

        if self._nav_status == "failed":
            return Status.FAILURE

        return Status.RUNNING

    def terminate(self, new_status: Status) -> None:
        # Write terminal status to blackboard
        self._bb.nav2.status = self._nav_status
        # Always cancel in-flight goal to prevent goal leak
        if self._goal_handle is not None:
            self._goal_handle.cancel_goal_async()
            self._nav_status = "cancelled"
        self._goal_handle = None
        self._result_future = None

    # -- action callbacks -----------------------------------------------------

    def _on_goal_response(self, future: Future) -> None:
        try:
            self._goal_handle = future.result()
        except Exception:
            self._nav_status = "failed"
            self._bb.nav2.status = "failed"
            self.feedback_message = "goal response future raised"
            return
        if self._goal_handle is None or not self._goal_handle.accepted:
            self._reject_count += 1
            if self._reject_count < self._max_reject_retries:
                self._nav_status = "retry"
                self.feedback_message = (
                    f"goal rejected (attempt {self._reject_count}/{self._max_reject_retries})"
                )
            else:
                self._nav_status = "failed"
                self._bb.nav2.status = "failed"
                self.feedback_message = "goal rejected (max retries)"
            return

        self._result_future = self._goal_handle.get_result_async()
        self._result_future.add_done_callback(self._on_result)

    def _on_result(self, future: Future) -> None:
        try:
            result = future.result()
        except Exception:
            self._nav_status = "failed"
            self._bb.nav2.status = "failed"
            self.feedback_message = "result future raised"
            return
        if result is not None and result.status == 4:  # SUCCEEDED
            self._nav_status = "succeeded"
            self._bb.nav2.status = "succeeded"
        else:
            self._nav_status = "failed"
            self._bb.nav2.status = "failed"

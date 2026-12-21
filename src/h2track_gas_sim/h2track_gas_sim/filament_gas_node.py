"""ROS 2 node wrapping FilamentEngine for Gazebo / RViz2 integration.

Publishes:
- /gas_concentration        (std_msgs/Float32) — primary height matching gas species
- /gas_concentration_low    (std_msgs/Float32) — z_low (0.3m) channel
- /gas_concentration_high   (std_msgs/Float32) — z_high (1.2m) channel
- /gas_filaments            (visualization_msgs/MarkerArray) — live 3D filaments
"""

from __future__ import annotations

from pathlib import Path

import rclpy
from geometry_msgs.msg import Point
from nav_msgs.msg import Odometry
from rclpy.node import Node
from std_msgs.msg import Float32
from visualization_msgs.msg import Marker, MarkerArray

from h2track_utils.paths import get_scenes_dir

from .filament_engine import (
    FilamentConfig,
    FilamentEngine,
    OccupancyGridMap,
    OUWindConfig,
    load_scene_map,
)
from .gas_types import get_gas_behavior


class FilamentGasNode(Node):
    """ROS 2 publisher for obstacle-aware 3D filament plume simulation."""

    def __init__(self) -> None:
        super().__init__("filament_gas_node")
        self.declare_parameter("scene", "baseline")
        self.declare_parameter("gas_type", "H2")
        self.declare_parameter("sensor_profile", "fast_ec")
        self.declare_parameter("wind_mode", "meandering")
        self.declare_parameter("wind_speed", 0.55)
        self.declare_parameter("wind_direction_deg", -12.0)
        self.declare_parameter("publish_rate_hz", 5.0)
        self.declare_parameter("source_x", -3.8)
        self.declare_parameter("source_y", 1.9)
        self.declare_parameter("source_z", 0.65)
        self.declare_parameter("z_low", 0.30)
        self.declare_parameter("z_high", 1.20)
        self.declare_parameter("map_yaml", "")

        scene = str(self.get_parameter("scene").value)
        map_yaml = str(self.get_parameter("map_yaml").value)
        if map_yaml:
            gmap = OccupancyGridMap.from_ros_yaml(Path(map_yaml), name=scene)
            meta = {}
        else:
            scenes_dir = get_scenes_dir()
            if scenes_dir is not None and (scenes_dir / scene).is_dir():
                gmap, meta = load_scene_map(scenes_dir, scene)
            else:
                gmap, meta = OccupancyGridMap.empty_room(10.0, 8.0, name=scene), {}

        src = meta.get("gas_source", {}) if meta else {}
        sx = float(src.get("x", self.get_parameter("source_x").value))
        sy = float(src.get("y", self.get_parameter("source_y").value))

        self._engine = FilamentEngine(
            gmap,
            FilamentConfig(
                source_x=sx,
                source_y=sy,
                source_z=float(self.get_parameter("source_z").value),
                gas_type=str(self.get_parameter("gas_type").value),
                sensor_profile=str(self.get_parameter("sensor_profile").value),
                z_low=float(self.get_parameter("z_low").value),
                z_high=float(self.get_parameter("z_high").value),
                enable_demo_robot=False,
            ),
            OUWindConfig(
                mean_speed=float(self.get_parameter("wind_speed").value),
                mean_direction_deg=float(self.get_parameter("wind_direction_deg").value),
                mode=str(self.get_parameter("wind_mode").value),
            ),
        )
        self._engine.warmup(duration_sec=8.0, dt=0.1)

        self._pub_primary = self.create_publisher(Float32, "/gas_concentration", 10)
        self._pub_low = self.create_publisher(Float32, "/gas_concentration_low", 10)
        self._pub_high = self.create_publisher(Float32, "/gas_concentration_high", 10)
        self._pub_markers = self.create_publisher(MarkerArray, "/gas_filaments", 10)
        self.create_subscription(Odometry, "/odom", self._on_odom, 10)

        rate = max(1.0, float(self.get_parameter("publish_rate_hz").value))
        self._dt = 1.0 / rate
        self._timer = self.create_timer(self._dt, self._on_tick)
        self.get_logger().info(
            f"filament_gas_node ready: scene={scene} gas={self._engine.gas_type.value} "
            f"profile={self._engine.sensor_profile_key}"
        )

    def _on_odom(self, msg: Odometry) -> None:
        self._engine.robot_x = float(msg.pose.pose.position.x)
        self._engine.robot_y = float(msg.pose.pose.position.y)

    def _on_tick(self) -> None:
        self._engine.step(self._dt)
        low_v = self._engine.sensor_low.reading
        high_v = self._engine.sensor_high.reading
        primary = low_v if get_gas_behavior(self._engine.gas_type) == "sinking" else high_v

        self._pub_low.publish(Float32(data=float(low_v)))
        self._pub_high.publish(Float32(data=float(high_v)))
        self._pub_primary.publish(Float32(data=float(primary)))

        ma = MarkerArray()
        marker = Marker()
        marker.header.frame_id = "map"
        marker.header.stamp = self.get_clock().now().to_msg()
        marker.ns = "filaments"
        marker.id = 0
        marker.type = Marker.SPHERE_LIST
        marker.action = Marker.ADD
        marker.scale.x = 0.22
        marker.scale.y = 0.22
        marker.scale.z = 0.22
        marker.color.a = 0.55
        if get_gas_behavior(self._engine.gas_type) == "sinking":
            marker.color.r, marker.color.g, marker.color.b = 0.65, 0.55, 0.98
        else:
            marker.color.r, marker.color.g, marker.color.b = 0.22, 0.74, 0.97

        snap = self._engine.snapshot(include_slice=False)
        for fx, fy, fz, _sig, _alpha in snap["filaments"][::2]:
            marker.points.append(Point(x=float(fx), y=float(fy), z=float(fz)))
        ma.markers.append(marker)
        self._pub_markers.publish(ma)


def main(args: list[str] | None = None) -> None:
    rclpy.init(args=args)
    node = FilamentGasNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()

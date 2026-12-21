# H2Track Makefile
SHELL := /bin/bash

.PHONY: help build test coverage lint format sim-baseline web clean ci-local

help:  ## Show this help message
	@echo "H2Track Development Commands"
	@echo "============================"
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-16s\033[0m %s\n", $$1, $$2}'

build:  ## Build all ROS 2 packages in workspace
	source /opt/ros/humble/setup.bash && colcon build --symlink-install

test:  ## Run unit tests across all packages
	source /opt/ros/humble/setup.bash && source install/setup.bash && pytest

coverage:  ## Run tests with coverage report
	source /opt/ros/humble/setup.bash && source install/setup.bash && pytest --cov --cov-report=term-missing

lint:  ## Run Ruff linter across all Python packages
	ruff check src/h2track_tracking src/h2track_gas_sim src/h2track_web src/h2track_utils

format:  ## Format code with Ruff
	ruff format src/h2track_tracking src/h2track_gas_sim src/h2track_web src/h2track_utils

sim-baseline:  ## Launch baseline Gazebo + Nav2 + tracking simulation (no GADEN required)
	source /opt/ros/humble/setup.bash && source install/setup.bash && ros2 launch h2track_bringup bringup.launch.py scene:=baseline use_gaden:=false use_bt:=true

web:  ## Launch FastAPI Web Console on port 18080
	source /opt/ros/humble/setup.bash && source install/setup.bash && ros2 run h2track_web demo_web_server --host 0.0.0.0 --port 18080

clean:  ## Clean build and cache artifacts
	rm -rf build/ install/ log/ htmlcov/ .coverage coverage.xml .pytest_cache/
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true

ci-local: lint test  ## Run local lint + full test suite
	@echo "All local CI checks passed!"

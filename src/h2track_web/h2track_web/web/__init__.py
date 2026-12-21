"""Web console modules for H2Track simulation control."""

from . import app
from .app import (
    STATIC_CONSOLE_DIRNAME,
    UI_MODE_LEGACY,
    UI_MODE_STATIC,
    _resolve_static_console_dir,
    _resolve_static_index_html,
    _resolve_ui_meta,
    create_app,
    main,
)
from .auth import (
    AuthSettings,
    get_auth_dependency,
    verify_api_key,
)
from .auth import settings as auth_settings
from .config import (
    DEFAULT_LAUNCH_PROFILE,
    build_demo_launch_command,
    build_demo_prep_command,
    normalize_launch_profile,
)
from .metrics_store import (
    CONCENTRATION_RE,
    MODE_TRANSITION_RE,
    NAV_BEGIN_RE,
    MetricsStore,
    summarize_gas_signal,
)
from .reports import build_run_report_markdown
from .routes import FASTAPI_AVAILABLE, WEBSOCKET_AVAILABLE
from .simulation_controller import (
    CommandResult,
    SimulationController,
    _candidate_scene_yaml_paths,  # noqa: F401
    load_scene_thresholds,
)
from .templates import HTML_PAGE
from .topic_collector import TopicMetricsCollector
from .websocket import (
    ClientState,
    ConnectionManager,
    parse_client_command,
    websocket_endpoint,
)

__all__ = [
    # app module
    "app",
    # app symbols
    "STATIC_CONSOLE_DIRNAME",
    "UI_MODE_LEGACY",
    "UI_MODE_STATIC",
    "create_app",
    "main",
    "_resolve_static_console_dir",
    "_resolve_static_index_html",
    "_resolve_ui_meta",
    # auth
    "AuthSettings",
    "auth_settings",
    "get_auth_dependency",
    "verify_api_key",
    # config
    "DEFAULT_LAUNCH_PROFILE",
    "build_demo_launch_command",
    "build_demo_prep_command",
    "normalize_launch_profile",
    # metrics_store
    "CONCENTRATION_RE",
    "MODE_TRANSITION_RE",
    "NAV_BEGIN_RE",
    "MetricsStore",
    "summarize_gas_signal",
    # routes
    "FASTAPI_AVAILABLE",
    "WEBSOCKET_AVAILABLE",
    # simulation_controller
    "CommandResult",
    "SimulationController",
    "load_scene_thresholds",
    # templates
    "HTML_PAGE",
    "build_run_report_markdown",
    # topic_collector
    "TopicMetricsCollector",
    # websocket
    "ConnectionManager",
    "ClientState",
    "parse_client_command",
    "websocket_endpoint",
]

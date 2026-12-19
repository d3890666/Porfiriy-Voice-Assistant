"""Modular HTTP API route mixins for `WebServer`."""
from api.debug_and_legacy_routes import DebugAndLegacyRoutesMixin
from api.devices_station_routes import DevicesAndStationRoutesMixin
from api.providers_plugins_routes import ProvidersAndPluginsRoutesMixin
from api.system_cluster_schedules_routes import SystemClusterSchedulesRoutesMixin
from api.users_biometrics_routes import UsersAndBiometricsRoutesMixin

__all__ = [
    "DevicesAndStationRoutesMixin",
    "UsersAndBiometricsRoutesMixin",
    "ProvidersAndPluginsRoutesMixin",
    "SystemClusterSchedulesRoutesMixin",
    "DebugAndLegacyRoutesMixin",
]

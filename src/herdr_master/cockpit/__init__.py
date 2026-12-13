"""AiHead web cockpit backend."""

from .core_bridge import CockpitError, CoreBridge
from .services import CockpitServices

__all__ = ["CockpitError", "CoreBridge", "CockpitServices", "CockpitServer", "CockpitConfig"]


def __getattr__(name):
    if name in ("CockpitServer", "CockpitConfig"):
        from .server import CockpitConfig, CockpitServer

        return {"CockpitServer": CockpitServer, "CockpitConfig": CockpitConfig}[name]
    raise AttributeError(name)

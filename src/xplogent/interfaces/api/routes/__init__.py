"""API routers, one module per dashboard area."""

from xplogent.interfaces.api.routes import (
    auth,
    branding,
    chat,
    knowledge,
    memory,
    sessions,
    settings,
    system,
    voip,
)

ALL_ROUTERS = [
    system.router, auth.router, sessions.router, chat.router, voip.router,
    settings.router, memory.router,
    knowledge.router, branding.router,
]

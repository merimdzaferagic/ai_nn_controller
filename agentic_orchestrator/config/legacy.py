"""Decides between one configuration file and the earlier environment settings. Never both."""

CONFIG = "AGENTIC_CONFIG"
SWITCH = "AGENTIC_ORCHESTRATOR_ENABLED"
# The service reads these without a configuration file, exactly as before.
EARLIER = ("AGENTIC_INSPECTION", "AGENTIC_SYNTHETIC_MCP", "AGENTIC_GOAL_INTAKE", "AGENTIC_GOAL_BACKEND",
           "AGENTIC_ORCHESTRATOR_STORE", "AGENTIC_MEMORY", "AGENTIC_COORDINATOR", "AGENTIC_MODEL_PROVIDERS",
           "AGENTIC_NETWORK_CONTEXT", "AGENTIC_CONTEXT_REVIEWS")


class Conflict(ValueError):
    """Two sources of settings. The text names them and is safe to print."""


def chosen(env):
    """Return the path of the configuration file, or None to use the earlier settings."""
    path = env.get(CONFIG)
    if path is None:
        return None
    both = [name for name in EARLIER if name in env]
    if both:
        raise Conflict(f"{CONFIG} replaces {', '.join(both)}. Set only one of them")
    return path

"""Pure-Python core engine for mcpm.

Architectural rule:
    ``mcpm.core`` MUST NEVER import from ``mcpm.cli`` or ``mcpm.server``.
    UI layers consume ``mcpm.core`` via its public models, services, and
    the async ``EventSink`` protocol.
"""

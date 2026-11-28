"""Gate-lite v0 prototype package (P0 slice; separate from WMv9)."""

__all__ = ["ExecResult", "LandlockRunner", "Orchestrator", "SandboxRunner", "StubRunner"]


def __getattr__(name: str):
    if name in __all__:
        from . import orchestrator  # noqa: PLC0415

        return getattr(orchestrator, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

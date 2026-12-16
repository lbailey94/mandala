"""Gate-lite v0 prototype package (P0 slice; separate from WMv9)."""

__all__ = [
    "ExecResult",
    "FenceCeilingConfig",
    "FenceDecisionReceipt",
    "FenceViolation",
    "Harness2EvolutionGate",
    "KekkaiFenceValidator",
    "LandlockRunner",
    "Orchestrator",
    "ProtectedPillar",
    "SandboxRunner",
    "SoftComponent",
    "StubRunner",
]

_FENCE_EXPORTS = frozenset(
    {
        "FenceCeilingConfig",
        "FenceDecisionReceipt",
        "FenceViolation",
        "Harness2EvolutionGate",
        "KekkaiFenceValidator",
        "ProtectedPillar",
        "SoftComponent",
    }
)


def __getattr__(name: str):
    if name in _FENCE_EXPORTS:
        from . import fence_validator  # noqa: PLC0415

        return getattr(fence_validator, name)
    if name in __all__:
        from . import orchestrator  # noqa: PLC0415

        return getattr(orchestrator, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

"""SwingPilot P1 Shadow Observer — Isolated EOD-to-Morning Volatility Context.

Read-only research and observation package. Contains zero trading, order-placement,
position-management, or broker-execution capabilities.
"""

from shadow_observer.config import ShadowObserverConfig, ThresholdCalibrationConfig
from shadow_observer.controller import ShadowObserverController
from shadow_observer.models import (
    ClassificationResult,
    EODSnapshot,
    MorningSnapshot,
    ValidationResult,
)

__all__ = [
    "ShadowObserverConfig",
    "ThresholdCalibrationConfig",
    "ShadowObserverController",
    "EODSnapshot",
    "MorningSnapshot",
    "ValidationResult",
    "ClassificationResult",
]

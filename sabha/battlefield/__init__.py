"""BattleField: Glass-Box Agent & Sabha World Model (SWM) Transparency Arena.

Integrates mechanistic white-box interpretability (Jacobian Lens, Free Energy,
Layer-wise JSD conflict, Hidden-state trajectory curvature, Affective/Discomfort
vectors, NLA deep reads) with Sabha's ADITI Core v1.0 World Model and harnesses.
"""
from __future__ import annotations

from .api import BattlefieldManager, add_routes

__all__ = ["BattlefieldManager", "add_routes"]

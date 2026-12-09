#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
STANDALONE COMPATIBILITY FALLBACKS FOR `navier_stokes` (`navier_stokes._compat`)
License: GNU AGPLv3-or-later
Attestation: probabilistic_structural

Provides clear, self-contained fallbacks when optional external sibling packages
(`obb_primitives`, `navier_stokes_snipe`) are not installed alongside `bsa-r`:
  - `canonical_sha256` -> delegates to `bsar.hypercube.canonical_sha256`
  - `Interval`, `_down`, `_up` -> rigorous IEEE-754 outward-rounded binary64 interval
    (consistent with `bsar.round4_bridge.OutwardInterval`, extended with `div`, `sqrt`,
    `exp`, `midpoint`, `format_compact`, and `to_dict`)
  - `ObbLibraryLedger`, `ObbUndoEngine`, `SpreadsheetRow11D` -> hash-chained SHA-256
    provenance ledger and 11-column record container
  - `seed_kida_pelz_3d` -> exact 24-mode divergence-free 3D Kida-Pelz initial data
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
import hashlib
import json
import math
from typing import Any, Dict, List, Optional, Tuple

from bsar.hypercube import canonical_sha256 as _bsar_canonical_sha256

try:
    from obb_primitives import canonical_sha256 as canonical_sha256  # type: ignore
except ImportError:
    canonical_sha256 = _bsar_canonical_sha256


def _down(val: float) -> float:
    return math.nextafter(val, -math.inf) if math.isfinite(val) else val


def _up(val: float) -> float:
    return math.nextafter(val, math.inf) if math.isfinite(val) else val


@dataclass(frozen=True)
class _FallbackInterval:
    """Outward-rounded IEEE-754 binary64 interval `[lo, hi]` using `math.nextafter`."""

    lo: float
    hi: float

    def __post_init__(self) -> None:
        if math.isnan(self.lo) or math.isnan(self.hi) or self.lo > self.hi:
            raise ValueError(f"Invalid Interval [{self.lo}, {self.hi}]")

    @classmethod
    def exact(cls, val: int | float) -> "_FallbackInterval":
        f = float(val)
        return cls(f, f)

    @classmethod
    def zero(cls) -> "_FallbackInterval":
        return cls(0.0, 0.0)

    @classmethod
    def from_rational(cls, num: int, den: int = 1) -> "_FallbackInterval":
        if den == 0:
            raise ZeroDivisionError("Interval denominator cannot be zero.")
        q = float(Fraction(num, den))
        if (abs(den) & (abs(den) - 1)) == 0:
            return cls(q, q)
        return cls(_down(q), _up(q))

    @property
    def midpoint(self) -> float:
        return 0.5 * (self.lo + self.hi)

    @property
    def width(self) -> float:
        return self.hi - self.lo

    def contains(self, val: float) -> bool:
        return self.lo <= val <= self.hi

    def hull(self, other: "_FallbackInterval") -> "_FallbackInterval":
        return _FallbackInterval(min(self.lo, other.lo), max(self.hi, other.hi))

    def __neg__(self) -> "_FallbackInterval":
        return _FallbackInterval(-self.hi, -self.lo)

    def __pos__(self) -> "_FallbackInterval":
        return self

    def __add__(self, other: "_FallbackInterval") -> "_FallbackInterval":
        lo_raw = self.lo + other.lo
        hi_raw = self.hi + other.hi
        lo = 0.0 if (self.lo == 0.0 and other.lo == 0.0) else _down(lo_raw)
        hi = 0.0 if (self.hi == 0.0 and other.hi == 0.0) else _up(hi_raw)
        return _FallbackInterval(lo, hi)

    def __sub__(self, other: "_FallbackInterval") -> "_FallbackInterval":
        lo_raw = self.lo - other.hi
        hi_raw = self.hi - other.lo
        lo = 0.0 if (self.lo == 0.0 and other.hi == 0.0) else _down(lo_raw)
        hi = 0.0 if (self.hi == 0.0 and other.lo == 0.0) else _up(hi_raw)
        return _FallbackInterval(lo, hi)

    def __mul__(self, other: "_FallbackInterval") -> "_FallbackInterval":
        if (self.lo == 0.0 and self.hi == 0.0) or (other.lo == 0.0 and other.hi == 0.0):
            return _FallbackInterval(0.0, 0.0)
        prods = (
            self.lo * other.lo,
            self.lo * other.hi,
            self.hi * other.lo,
            self.hi * other.hi,
        )
        lo_m = min(prods)
        hi_m = max(prods)
        return _FallbackInterval(0.0 if lo_m == 0.0 else _down(lo_m), 0.0 if hi_m == 0.0 else _up(hi_m))

    def __truediv__(self, other: "_FallbackInterval") -> "_FallbackInterval":
        if other.lo <= 0.0 <= other.hi:
            raise ZeroDivisionError(f"Division by interval containing zero: [{other.lo}, {other.hi}]")
        quots = (
            self.lo / other.lo,
            self.lo / other.hi,
            self.hi / other.lo,
            self.hi / other.hi,
        )
        return _FallbackInterval(_down(min(quots)), _up(max(quots)))

    def sqr(self) -> "_FallbackInterval":
        if self.lo >= 0.0:
            return _FallbackInterval(_down(self.lo * self.lo), _up(self.hi * self.hi))
        if self.hi <= 0.0:
            return _FallbackInterval(_down(self.hi * self.hi), _up(self.lo * self.lo))
        top = max(abs(self.lo), abs(self.hi))
        return _FallbackInterval(0.0, _up(top * top))

    def sqrt(self) -> "_FallbackInterval":
        if self.hi < 0.0:
            raise ValueError(f"Square root of strictly negative interval [{self.lo}, {self.hi}]")
        lo_s = 0.0 if self.lo <= 0.0 else max(0.0, _down(math.sqrt(self.lo)))
        hi_s = 0.0 if self.hi == 0.0 else _up(math.sqrt(self.hi))
        return _FallbackInterval(lo_s, hi_s)

    def exp(self) -> "_FallbackInterval":
        lo_e = max(0.0, _down(_down(math.exp(self.lo))))
        hi_e = _up(_up(math.exp(self.hi)))
        return _FallbackInterval(lo_e, hi_e)

    def abs(self) -> "_FallbackInterval":
        if self.lo >= 0.0:
            return self
        if self.hi <= 0.0:
            return -self
        return _FallbackInterval(0.0, max(-self.lo, self.hi))

    def format_compact(self, digits: int = 4) -> str:
        return f"[{self.lo:.{digits}g}, {self.hi:.{digits}g}]"

    def to_dict(self) -> Dict[str, float]:
        return {"lo": self.lo, "hi": self.hi, "midpoint": self.midpoint}


try:
    from navier_stokes_snipe.interval_kernel import (  # type: ignore
        Interval as Interval,
        _down as _down,
        _up as _up,
    )
except ImportError:
    Interval = _FallbackInterval


@dataclass(frozen=True)
class _FallbackSnapshot:
    snapshot_id: str
    label: str
    state: Dict[str, Any]
    entry_sha256: str


class _FallbackObbLibraryLedger:
    """Minimal hash-chained SHA-256 provenance ledger fallback for standalone `bsa-r` runs."""

    def __init__(self) -> None:
        self._entries: List[Dict[str, Any]] = []
        self._head_hash: str = hashlib.sha256(b"bsar-fallback-genesis").hexdigest()

    @property
    def head_hash(self) -> str:
        return self._head_hash

    def append(self, label: str, payload: Dict[str, Any]) -> str:
        record = {
            "index": len(self._entries),
            "prev_hash": self._head_hash,
            "label": label,
            "payload": payload,
        }
        entry_hash = hashlib.sha256(
            json.dumps(record, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()
        record["entry_hash"] = entry_hash
        self._entries.append(record)
        self._head_hash = entry_hash
        return entry_hash

    def verify_chain(self) -> bool:
        expected_prev = hashlib.sha256(b"bsar-fallback-genesis").hexdigest()
        for idx, rec in enumerate(self._entries):
            if rec.get("index") != idx or rec.get("prev_hash") != expected_prev:
                return False
            check = {
                "index": rec["index"],
                "prev_hash": rec["prev_hash"],
                "label": rec["label"],
                "payload": rec["payload"],
            }
            digest = hashlib.sha256(
                json.dumps(check, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
            ).hexdigest()
            if digest != rec.get("entry_hash"):
                return False
            expected_prev = digest
        return expected_prev == self._head_hash


class _FallbackObbUndoEngine:
    """Reversible snapshot engine backed by `_FallbackObbLibraryLedger`."""

    def __init__(
        self,
        initial_state: Optional[Dict[str, Any]] = None,
        ledger: Optional[_FallbackObbLibraryLedger] = None,
    ) -> None:
        self.ledger = ledger if ledger is not None else _FallbackObbLibraryLedger()
        self.state: Dict[str, Any] = dict(initial_state or {})
        self.snapshots: List[_FallbackSnapshot] = []

    def commit(self, label: str, new_state: Dict[str, Any]) -> _FallbackSnapshot:
        self.state = dict(new_state)
        entry_hash = self.ledger.append(label, self.state)
        snap = _FallbackSnapshot(
            snapshot_id=f"snap-{len(self.snapshots) + 1:04d}-{entry_hash[:12]}",
            label=label,
            state=dict(self.state),
            entry_sha256=entry_hash,
        )
        self.snapshots.append(snap)
        return snap


try:
    from obb_primitives import (  # type: ignore
        ObbLibraryLedger as ObbLibraryLedger,
        ObbUndoEngine as ObbUndoEngine,
    )
except ImportError:
    ObbLibraryLedger = _FallbackObbLibraryLedger
    ObbUndoEngine = _FallbackObbUndoEngine


@dataclass(frozen=True)
class _FallbackSpreadsheetRow11D:
    """11-column epistemic PDE audit ledger row fallback."""

    col_A_operator_momentum_bounds: str
    col_B_certificate_state: str
    col_C_provenance_lean_sha: str
    col_D_causal_origin: str
    col_E_teleological_role: str
    col_F_reversible_snapshot_id: str
    col_G_definition_version_lock: str
    col_H_deal_D_defect_disclosure: str
    col_I_deal_E_viscous_subsidy: str
    col_J_deal_A_adversarial_margin: str
    col_K_deal_L_time_calibration: str

    @classmethod
    def column_headers(cls) -> List[str]:
        return [
            "col_A_operator_momentum_bounds",
            "col_B_certificate_state",
            "col_C_provenance_lean_sha",
            "col_D_causal_origin",
            "col_E_teleological_role",
            "col_F_reversible_snapshot_id",
            "col_G_definition_version_lock",
            "col_H_deal_D_defect_disclosure",
            "col_I_deal_E_viscous_subsidy",
            "col_J_deal_A_adversarial_margin",
            "col_K_deal_L_time_calibration",
        ]

    def to_ordered_list(self) -> List[str]:
        return [
            self.col_A_operator_momentum_bounds,
            self.col_B_certificate_state,
            self.col_C_provenance_lean_sha,
            self.col_D_causal_origin,
            self.col_E_teleological_role,
            self.col_F_reversible_snapshot_id,
            self.col_G_definition_version_lock,
            self.col_H_deal_D_defect_disclosure,
            self.col_I_deal_E_viscous_subsidy,
            self.col_J_deal_A_adversarial_margin,
            self.col_K_deal_L_time_calibration,
        ]


try:
    from navier_stokes_snipe.ai_verbs import (  # type: ignore
        SpreadsheetRow11D as SpreadsheetRow11D,
    )
except ImportError:
    SpreadsheetRow11D = _FallbackSpreadsheetRow11D


def fallback_seed_kida_pelz_3d(
    amplitude_num: int = 1,
    amplitude_den: int = 4,
) -> Dict[Tuple[int, int, int], Tuple[Any, Any, Any]]:
    """
    Exact 24-mode divergence-free 3D Kida-Pelz octahedral vortex initial condition:
        u_x(x,y,z) = A * sin(x) * (cos(3y) cos(z) - cos(y) cos(3z))
        u_y(x,y,z) = A * sin(y) * (cos(3z) cos(x) - cos(z) cos(3x))
        u_z(x,y,z) = A * sin(z) * (cos(3x) cos(y) - cos(x) cos(3y))
    All 24 nonzero Fourier modes sit on shell |k|^2 = 11 and satisfy k . u_hat(k) == 0.
    """
    from .fourier_3d_navier_11d import ComplexInterval, vec3_add, vec3_zero

    amp_over_8 = Interval.from_rational(amplitude_num, 8 * amplitude_den)
    modes: Dict[Tuple[int, int, int], Tuple[ComplexInterval, ComplexInterval, ComplexInterval]] = {}

    def _add_component(k: Tuple[int, int, int], axis: int, coeff_im: Interval) -> None:
        z = ComplexInterval.zero()
        val = ComplexInterval.from_real_imag(0.0, coeff_im)
        delta = (val, z, z) if axis == 0 else ((z, val, z) if axis == 1 else (z, z, val))
        cur = modes.get(k, vec3_zero())
        modes[k] = vec3_add(cur, delta)

    for sx in (-1, 1):
        for sy in (-1, 1):
            for sz in (-1, 1):
                # u_x: sin(x) = (e^{ix} - e^{-ix})/(2i) = -i/2 * s_x * e^{i s_x x}
                c_x = -(Interval.exact(float(sx)) * amp_over_8)
                _add_component((sx, 3 * sy, sz), 0, c_x)
                _add_component((sx, sy, 3 * sz), 0, -c_x)

                # u_y: cyclic permutation
                c_y = -(Interval.exact(float(sy)) * amp_over_8)
                _add_component((sx, sy, 3 * sz), 1, c_y)
                _add_component((3 * sx, sy, sz), 1, -c_y)

                # u_z: cyclic permutation
                c_z = -(Interval.exact(float(sz)) * amp_over_8)
                _add_component((3 * sx, sy, sz), 2, c_z)
                _add_component((sx, 3 * sy, sz), 2, -c_z)

    return modes


try:
    from navier_stokes_snipe.solenoidal_chip_and_stress import (  # type: ignore
        seed_kida_pelz_3d as seed_kida_pelz_3d,
    )
except ImportError:
    seed_kida_pelz_3d = fallback_seed_kida_pelz_3d

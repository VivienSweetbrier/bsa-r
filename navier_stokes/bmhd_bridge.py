#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
BRIDGE 2 LOADER: `bmhd` 3D NON-SYMMETRIC BELTRAMI EQUILIBRIA -> `bsa-r` NAVIER-STOKES RED-TEAM
(`navier_stokes.bmhd_bridge`)
Bridge 2 (DarkSnail `bmhd` CC0-1.0 JSON export -> `bsa-r` AGPL-3.0-or-later)
License: GNU AGPLv3-or-later
Attestation: probabilistic_structural

Ingests 3D non-symmetric Beltrami / Flow-MRxMHD equilibria exported as JSON from `bmhd`
(via `export_beltrami_equilibria_json()`), converts either spectral Fourier modes or
3D physical-space vector fields `(3, Z, Y, X)` / `(Z, Y, X, 3)` into exact divergence-free
Leray-projected `bsa-r` Fourier modes (`Dict[WaveVector3D, Vec3C]`), and computes
Round-2..Round-6 red-team spectral diagnostics (Wiener `F^0`, enstrophy `D`, palinstrophy `P`,
Round-4 spectral dispersion `Theta`, Beltrami collinearity alignment, and symmetry checks).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ._compat import Interval, canonical_sha256
from .fourier_3d_navier_11d import (
    ComplexInterval,
    Vec3C,
    WaveVector3D,
    leray_project_3d,
)


def _extract_mode_list(payload: Mapping[str, Any]) -> Optional[Sequence[Mapping[str, Any]]]:
    for key in ("fourier_modes", "modes", "spectral_modes", "beltrami_modes"):
        val = payload.get(key)
        if isinstance(val, list) and val:
            return val
    eq = payload.get("equilibrium")
    if isinstance(eq, Mapping):
        for key in ("fourier_modes", "modes", "spectral_modes", "beltrami_modes"):
            val = eq.get(key)
            if isinstance(val, list) and val:
                return val
    return None


def _extract_grid_field(payload: Mapping[str, Any]) -> Tuple[Optional[Any], str]:
    """
    Extract a 3D physical vector grid and its axis order (`'xyz'` for `bmhd` `fields.u`
    `(nx, ny, nz, 3)` vs `'zyx'` for `(3, nz, ny, nx)` / `(nz, ny, nx, 3)`).
    """
    fields = payload.get("fields")
    if isinstance(fields, Mapping):
        for key in ("u", "B", "velocity", "magnetic_field"):
            if fields.get(key) is not None:
                return fields[key], "xyz"
    for key in ("u_grid", "velocity_grid", "B_grid", "stepped_B", "field_grid", "beltrami_field"):
        val = payload.get(key)
        if val is not None:
            return val, "zyx"
    eq = payload.get("equilibrium")
    if isinstance(eq, Mapping):
        return _extract_grid_field(eq)
    return None, "zyx"


def _modes_from_spectral_list(
    raw_modes: Sequence[Mapping[str, Any]],
    *,
    mode_threshold: float,
    k_max: Optional[int],
) -> Dict[WaveVector3D, Tuple[complex, complex, complex]]:
    modes: Dict[WaveVector3D, Tuple[complex, complex, complex]] = {}
    for entry in raw_modes:
        k_raw = entry.get("k") or entry.get("wavevector") or entry.get("wave_vector")
        if not isinstance(k_raw, (list, tuple)) or len(k_raw) != 3:
            raise ValueError(f"Invalid wavevector entry in bmhd Beltrami JSON: {entry!r}")
        k: WaveVector3D = (int(k_raw[0]), int(k_raw[1]), int(k_raw[2]))
        if k == (0, 0, 0):
            continue
        if k_max is not None and max(abs(k[0]), abs(k[1]), abs(k[2])) > k_max:
            continue

        re_vec = (
            entry.get("u_hat_re")
            or entry.get("b_hat_re")
            or entry.get("re")
            or entry.get("real")
        )
        im_vec = (
            entry.get("u_hat_im")
            or entry.get("b_hat_im")
            or entry.get("im")
            or entry.get("imag")
        )
        if re_vec is None and im_vec is None:
            # Support nested [[re, im], [re, im], [re, im]] under "u_hat" / "b_hat" / "coeff"
            cvec = entry.get("u_hat") or entry.get("b_hat") or entry.get("coeff")
            if isinstance(cvec, (list, tuple)) and len(cvec) == 3:
                re_vec = [float(c[0]) if isinstance(c, (list, tuple)) else float(c) for c in cvec]
                im_vec = [float(c[1]) if isinstance(c, (list, tuple)) and len(c) > 1 else 0.0 for c in cvec]
            else:
                raise ValueError(f"Missing Fourier coefficient vectors in mode entry: {entry!r}")
        else:
            re_vec = [float(v) for v in (re_vec if re_vec is not None else (0.0, 0.0, 0.0))]
            im_vec = [float(v) for v in (im_vec if im_vec is not None else (0.0, 0.0, 0.0))]

        if len(re_vec) != 3 or len(im_vec) != 3:
            raise ValueError(f"Expected 3D Fourier vector components, got {re_vec!r}, {im_vec!r}")

        vec = (
            complex(re_vec[0], im_vec[0]),
            complex(re_vec[1], im_vec[1]),
            complex(re_vec[2], im_vec[2]),
        )
        mag = math.sqrt(sum((c.real * c.real + c.imag * c.imag) for c in vec))
        if mag < mode_threshold:
            continue
        if k in modes:
            prev = modes[k]
            modes[k] = (prev[0] + vec[0], prev[1] + vec[1], prev[2] + vec[2])
        else:
            modes[k] = vec
    return modes


def _modes_from_3d_grid(
    grid_data: Any,
    *,
    mode_threshold: float,
    k_max: Optional[int],
    axis_order: str = "zyx",
) -> Dict[WaveVector3D, Tuple[complex, complex, complex]]:
    try:
        import numpy as np
    except ImportError as exc:
        raise ImportError(
            "numpy is required to FFT physical-space 3D `bmhd` grid fields into Fourier modes"
        ) from exc

    arr = np.asarray(grid_data, dtype=np.float64)
    if arr.ndim != 4:
        raise ValueError(f"Expected 4D vector field (3,Z,Y,X) or (X,Y,Z,3), got shape {arr.shape}")
    if arr.shape[0] == 3 and axis_order != "xyz":
        field_3zyx = arr
    elif arr.shape[-1] == 3:
        field_3 = np.moveaxis(arr, -1, 0)  # (3, A0, A1, A2)
        field_3zyx = np.transpose(field_3, (0, 3, 2, 1)) if axis_order == "xyz" else field_3
    elif arr.shape[0] == 3:
        field_3zyx = np.transpose(arr, (0, 3, 2, 1)) if axis_order == "xyz" else arr
    else:
        raise ValueError(f"Cannot identify 3-component vector axis in shape {arr.shape}")

    _, nz, ny, nx = field_3zyx.shape
    scale = 1.0 / float(nz * ny * nx)
    # Axis convention: grid (z, y, x) -> wavevector (kx, ky, kz)
    u_hat = np.fft.fftn(field_3zyx, axes=(1, 2, 3)) * scale
    fz = np.fft.fftfreq(nz, d=1.0 / nz).astype(int)
    fy = np.fft.fftfreq(ny, d=1.0 / ny).astype(int)
    fx = np.fft.fftfreq(nx, d=1.0 / nx).astype(int)

    modes: Dict[WaveVector3D, Tuple[complex, complex, complex]] = {}
    for iz, kz in enumerate(fz):
        if k_max is not None and abs(int(kz)) > k_max:
            continue
        for iy, ky in enumerate(fy):
            if k_max is not None and abs(int(ky)) > k_max:
                continue
            for ix, kx in enumerate(fx):
                if k_max is not None and abs(int(kx)) > k_max:
                    continue
                k = (int(kx), int(ky), int(kz))
                if k == (0, 0, 0):
                    continue
                v = (
                    complex(u_hat[0, iz, iy, ix]),
                    complex(u_hat[1, iz, iy, ix]),
                    complex(u_hat[2, iz, iy, ix]),
                )
                mag = math.sqrt(sum((c.real * c.real + c.imag * c.imag) for c in v))
                if mag >= mode_threshold:
                    modes[k] = v
    return modes


def _project_complex_solenoidal(
    k: WaveVector3D, v: Tuple[complex, complex, complex]
) -> Tuple[complex, complex, complex]:
    ksq = float(k[0] * k[0] + k[1] * k[1] + k[2] * k[2])
    if ksq == 0.0:
        return (0j, 0j, 0j)
    kdotv = k[0] * v[0] + k[1] * v[1] + k[2] * v[2]
    factor = kdotv / ksq
    return (v[0] - factor * k[0], v[1] - factor * k[1], v[2] - factor * k[2])


def load_bmhd_beltrami_equilibria(
    source: Union[str, Path, Mapping[str, Any]],
    *,
    equilibrium_index: int = 0,
    equilibrium_name: Optional[str] = None,
    project_solenoidal: bool = True,
    mode_threshold: float = 1e-12,
    k_max: Optional[int] = None,
    enforce_hermitian: bool = False,
) -> Dict[str, Any]:
    """
    Bridge 2 loader accepting `bmhd`'s exported 3D non-symmetric Beltrami equilibria JSON
    (either a file path or parsed dict) for `bsa-r` 3D Navier-Stokes red-teaming.

    Supports both:
      - `bmhd.beltrami_equilibria.v1` multi-equilibrium envelopes (`equilibria: [...]`
        with `fields.u` of shape `(nx, ny, nz, 3)`), selecting by `equilibrium_name` or
        `equilibrium_index`, AND
      - Single-equilibrium spectral (`modes` / `fourier_modes`) or grid (`B_grid` / `u_grid`) JSON.
    """
    source_path: Optional[str] = None
    if isinstance(source, (str, Path)):
        p = Path(source)
        source_path = str(p)
        payload = json.loads(p.read_text(encoding="utf-8"))
    elif isinstance(source, Mapping):
        payload = dict(source)
    else:
        raise TypeError(f"Expected JSON file path or mapping, got {type(source).__name__}")

    if not isinstance(payload, dict):
        raise ValueError("bmhd Beltrami equilibria JSON root must be a JSON object")

    envelope_meta: Dict[str, Any] = {}
    record: Dict[str, Any] = payload
    available_equilibria: List[str] = []

    if isinstance(payload.get("equilibria"), list) and payload["equilibria"]:
        eq_list = payload["equilibria"]
        available_equilibria = [str(item.get("name", f"eq_{i}")) for i, item in enumerate(eq_list)]
        selected = None
        if equilibrium_name is not None:
            for item in eq_list:
                if item.get("name") == equilibrium_name or equilibrium_name in str(item.get("name", "")):
                    selected = item
                    break
            if selected is None:
                raise KeyError(
                    f"Equilibrium {equilibrium_name!r} not found; available: {available_equilibria}"
                )
        else:
            if not (0 <= equilibrium_index < len(eq_list)):
                raise IndexError(
                    f"equilibrium_index={equilibrium_index} out of range for {len(eq_list)} equilibria"
                )
            selected = eq_list[equilibrium_index]
        for k in ("schema", "license", "source", "target_consumer", "equilibria_count"):
            if k in payload:
                envelope_meta[k] = payload[k]
        record = dict(selected)

    raw_modes = _extract_mode_list(record)
    raw_grid, axis_order = _extract_grid_field(record) if raw_modes is None else (None, "zyx")
    if raw_modes is not None:
        complex_modes = _modes_from_spectral_list(
            raw_modes, mode_threshold=mode_threshold, k_max=k_max
        )
        ingestion_mode = "spectral_modes"
    elif raw_grid is not None:
        complex_modes = _modes_from_3d_grid(
            raw_grid, mode_threshold=mode_threshold, k_max=k_max, axis_order=axis_order
        )
        ingestion_mode = "grid_fft_3d"
    else:
        raise ValueError(
            "bmhd Beltrami JSON must contain either spectral modes (`modes`/`fourier_modes`), "
            "a `bmhd.beltrami_equilibria.v1` `equilibria[].fields.u` volume, "
            "or a 3D physical vector grid (`B_grid`/`stepped_B`/`u_grid`/`velocity_grid`)."
        )

    if enforce_hermitian:
        sym: Dict[WaveVector3D, Tuple[complex, complex, complex]] = {}
        for k, v in complex_modes.items():
            neg_k = (-k[0], -k[1], -k[2])
            if neg_k in complex_modes:
                vn = complex_modes[neg_k]
                avg = (
                    0.5 * (v[0] + vn[0].conjugate()),
                    0.5 * (v[1] + vn[1].conjugate()),
                    0.5 * (v[2] + vn[2].conjugate()),
                )
                sym[k] = avg
            else:
                sym[k] = v
                sym[neg_k] = (v[0].conjugate(), v[1].conjugate(), v[2].conjugate())
        complex_modes = sym

    raw_div_max = 0.0
    for k, v in complex_modes.items():
        div_val = abs(k[0] * v[0] + k[1] * v[1] + k[2] * v[2])
        if div_val > raw_div_max:
            raw_div_max = div_val

    projected_complex: Dict[WaveVector3D, Tuple[complex, complex, complex]] = {}
    interval_modes: Dict[WaveVector3D, Vec3C] = {}
    post_div_max = 0.0

    for k, v in complex_modes.items():
        v_use = _project_complex_solenoidal(k, v) if project_solenoidal else v
        mag = math.sqrt(sum((c.real * c.real + c.imag * c.imag) for c in v_use))
        if mag < mode_threshold:
            continue
        projected_complex[k] = v_use
        div_val = abs(k[0] * v_use[0] + k[1] * v_use[1] + k[2] * v_use[2])
        if div_val > post_div_max:
            post_div_max = div_val

        vec_iv: Vec3C = (
            ComplexInterval.from_real_imag(Interval.exact(v_use[0].real), Interval.exact(v_use[0].imag)),
            ComplexInterval.from_real_imag(Interval.exact(v_use[1].real), Interval.exact(v_use[1].imag)),
            ComplexInterval.from_real_imag(Interval.exact(v_use[2].real), Interval.exact(v_use[2].imag)),
        )
        interval_modes[k] = leray_project_3d(k, vec_iv) if project_solenoidal else vec_iv

    # Compute Round-2..Round-6 spectral & Beltrami diagnostics
    f0 = 0.0
    m0 = 0.0
    enstrophy_d = 0.0
    palinstrophy_p = 0.0
    shells: Dict[int, int] = {}
    beltrami_num = 0.0
    beltrami_den = 0.0

    for k, v in projected_complex.items():
        ksq = k[0] * k[0] + k[1] * k[1] + k[2] * k[2]
        shells[ksq] = shells.get(ksq, 0) + 1
        e_k = sum((c.real * c.real + c.imag * c.imag) for c in v)
        norm_u = math.sqrt(e_k)
        f0 += norm_u
        m0 += e_k
        enstrophy_d += ksq * e_k
        palinstrophy_p += (ksq * ksq) * e_k

        # Vorticity Fourier mode: omega_hat(k) = i * (k x u_hat(k))
        cross = (
            k[1] * v[2] - k[2] * v[1],
            k[2] * v[0] - k[0] * v[2],
            k[0] * v[1] - k[1] * v[0],
        )
        omega = (1j * cross[0], 1j * cross[1], 1j * cross[2])
        norm_w = math.sqrt(sum((c.real * c.real + c.imag * c.imag) for c in omega))
        if norm_u > 0.0 and norm_w > 0.0:
            inner = sum(omega[idx] * v[idx].conjugate() for idx in range(3))
            beltrami_num += abs(inner)
            beltrami_den += norm_w * norm_u

    theta_disp = 0.0
    if m0 > 0.0 and palinstrophy_p > 0.0:
        theta_disp = max(0.0, 1.0 - (enstrophy_d * enstrophy_d) / (m0 * palinstrophy_p))

    beltrami_alignment = (beltrami_num / beltrami_den) if beltrami_den > 0.0 else 0.0

    # Check if the mode set breaks standard cyclic ABC/TG symmetry
    mode_keys = set(projected_complex.keys())
    cyclic_symmetric = all((k[1], k[2], k[0]) in mode_keys for k in mode_keys) if mode_keys else True
    invariants_dict = record.get("invariants") if isinstance(record.get("invariants"), Mapping) else {}
    non_sym_idx = float(invariants_dict.get("non_symmetry_parity_index", 0.0) or 0.0)
    is_non_symmetric = bool(
        record.get(
            "non_symmetric",
            payload.get("non_symmetric", non_sym_idx > 1e-6 or not cyclic_symmetric or len(shells) > 1),
        )
    )

    meta_keys = (
        "schema",
        "equilibrium_id",
        "name",
        "kind",
        "source",
        "domain",
        "grid_shape",
        "parameters",
        "invariants",
        "n_shells",
        "mu_values",
        "mach_values",
        "effective_mu",
        "bernoulli_jump_residual",
        "kam_admissible",
        "min_kam_diophantine_gap",
        "non_symmetric",
    )
    bmhd_metadata = dict(envelope_meta)
    for k in meta_keys:
        if k in record:
            bmhd_metadata[k] = record[k]
        elif k in payload and k not in bmhd_metadata:
            bmhd_metadata[k] = payload[k]
    if available_equilibria:
        bmhd_metadata["available_equilibria"] = available_equilibria
    if source_path is not None:
        bmhd_metadata["source_path"] = source_path

    return {
        "schema": "bsar.bmhd_beltrami_bridge.v1",
        "ingestion_mode": ingestion_mode,
        "modes": interval_modes,
        "complex_modes": projected_complex,
        "bmhd_metadata": bmhd_metadata,
        "payload_sha256": canonical_sha256(payload),
        "diagnostics": {
            "active_mode_count": len(interval_modes),
            "shells_k_sq": dict(sorted(shells.items())),
            "is_monochromatic": len(shells) == 1,
            "is_non_symmetric": is_non_symmetric,
            "raw_max_divergence_residual": raw_div_max,
            "post_projection_max_divergence_residual": post_div_max,
            "wiener_F0": f0,
            "energy_M0": m0,
            "enstrophy_D": enstrophy_d,
            "palinstrophy_P": palinstrophy_p,
            "spectral_dispersion_theta": theta_disp,
            "beltrami_alignment_ratio": beltrami_alignment,
        },
    }

#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Regression & Bridge 2 Integration Tests for `bsa-r`:
  - Guarded optional imports in `bsar/__init__.py`
  - Sound read-write dependency checking in `AlgebraicPipeline.optimize()` (`fp_coalgebra.py`)
  - Portable `chore_bench.py` defaults (no hardcoded Desktop / brain paths)
  - Standalone `navier_stokes/*.py` importability & Bridge 2 `load_bmhd_beltrami_equilibria`
  - Bridge 2 native C-ABI `PathionQ88` hook (`bsar.cd_q88_native`) & seamless fallback
  - Lean 4 Lake packaging metadata (`lean/lakefile.lean`, `lean/lean-toolchain`)
"""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import tempfile
import unittest

import bsar
from bsar import (
    AlgebraicPipeline,
    MutateStage,
    PathionQ88,
    cd_mult_q88,
    cd_mult_q88_batch,
    has_native_pathion_q88,
)
from bsar.cd_q88 import GLOBAL_S32_LUT, _trunc_div_256
from bsar.cd_q88_native import (
    NativePathionBackend,
    reset_native_backend_cache,
    set_native_backend,
)
from bsar import chore_bench
from navier_stokes import load_bmhd_beltrami_equilibria, seed_kida_pelz_3d
from navier_stokes.fourier_3d_navier_11d import evaluate_3d_convective_triads


REPO_ROOT = Path(__file__).resolve().parent.parent


class TestBsaRFixesAndBridge2(unittest.TestCase):
    def tearDown(self) -> None:
        set_native_backend(None)
        reset_native_backend_cache()

    def test_package_imports_and_all_exports_are_valid(self) -> None:
        for sym in bsar.__all__:
            self.assertTrue(hasattr(bsar, sym), f"Missing symbol in bsar.__all__: {sym}")

    def test_mutate_stage_fusion_respects_read_write_dependencies(self) -> None:
        # 1. RAW dependency: stage B reads column 'b' created by stage A -> MUST NOT fuse!
        dep_pipe = (
            AlgebraicPipeline()
            .then(MutateStage("make_b", {"b": lambda r: r["x"] + 1}))
            .then(MutateStage("use_b", {"c": lambda r: r["b"] * 2}))
        )
        opt_dep = dep_pipe.optimize()
        self.assertEqual(len(opt_dep.stages), 2)
        rows = [{"x": 3}, {"x": 10}]
        self.assertEqual(opt_dep.execute(rows), dep_pipe.execute(rows))
        self.assertEqual([r["c"] for r in opt_dep.execute(rows)], [8, 22])

        # 2. Overwrite-then-read RAW dependency: stage A updates 'x', stage B reads 'x' -> MUST NOT fuse!
        overwrite_pipe = (
            AlgebraicPipeline()
            .then(MutateStage("inc_x", {"x": lambda r: r["x"] + 5}))
            .then(MutateStage("double_x", {"y": lambda r: r["x"] * 2}))
        )
        opt_overwrite = overwrite_pipe.optimize()
        self.assertEqual(len(opt_overwrite.stages), 2)
        self.assertEqual(opt_overwrite.execute(rows), overwrite_pipe.execute(rows))
        self.assertEqual([r["y"] for r in opt_overwrite.execute(rows)], [16, 30])

        # 3. `.get("b", 0)` and `"b" in r` dependencies -> MUST NOT fuse!
        get_pipe = (
            AlgebraicPipeline()
            .then(MutateStage("make_b", {"b": lambda r: r["x"] + 1}))
            .then(MutateStage("get_b", {"c": lambda r: r.get("b", 0) * 3}))
        )
        self.assertEqual(len(get_pipe.optimize().stages), 2)
        self.assertEqual(get_pipe.optimize().execute(rows), get_pipe.execute(rows))

        in_pipe = (
            AlgebraicPipeline()
            .then(MutateStage("make_b", {"b": lambda r: r["x"] + 1}))
            .then(MutateStage("has_b", {"flag": lambda r: "b" in r}))
        )
        self.assertEqual(len(in_pipe.optimize().stages), 2)
        self.assertTrue(all(r["flag"] for r in in_pipe.optimize().execute(rows)))

        # 4. Opaque/dynamic reads conservatively refuse fusion unless `reads` is explicitly declared
        opaque_pipe = (
            AlgebraicPipeline()
            .then(MutateStage("make_b", {"b": lambda r: r["x"] + 1}))
            .then(MutateStage("sum_all", {"tot": lambda r: sum(r.values())}))
        )
        self.assertEqual(len(opaque_pipe.optimize().stages), 2)
        self.assertEqual(opaque_pipe.optimize().execute(rows), opaque_pipe.execute(rows))

        # 5. Independent stages STILL fuse into 1 MutateStage!
        indep_pipe = (
            AlgebraicPipeline()
            .then(MutateStage("sq", {"x2": lambda r: r["x"] * r["x"]}))
            .then(MutateStage("cube", {"x3": lambda r: r["x"] ** 3}))
        )
        opt_indep = indep_pipe.optimize()
        self.assertEqual(len(opt_indep.stages), 1)
        self.assertEqual(opt_indep.execute(rows), indep_pipe.execute(rows))

        # 6. Chained 3-stage pipeline: independent pair fuses, dependent third stage stays separate!
        chain_pipe = (
            AlgebraicPipeline()
            .then(MutateStage("m1", {"b": lambda r: r["x"] + 1}))
            .then(MutateStage("m2", {"c": lambda r: r["x"] * 10}))
            .then(MutateStage("m3", {"d": lambda r: r["b"] + r["c"]}))
        )
        opt_chain = chain_pipe.optimize()
        self.assertEqual(len(opt_chain.stages), 2)
        self.assertEqual(opt_chain.execute(rows), chain_pipe.execute(rows))

    def test_chore_bench_defaults_have_no_hardcoded_developer_paths(self) -> None:
        self.assertNotIn("Desktop", str(chore_bench.DEFAULT_TRENT_CORPUS))
        self.assertNotIn("Synoptics", str(chore_bench.DEFAULT_TRENT_CORPUS))
        self.assertNotIn("b70795b9", str(chore_bench.DEFAULT_TRANSCRIPT_JSONL))

    def test_navier_stokes_modules_import_standalone_and_kida_pelz_is_solenoidal(self) -> None:
        modules = [
            "navier_stokes.fourier_3d_navier_11d",
            "navier_stokes.bsar_navier_millennium",
            "navier_stokes.provenance_waterfall_11d",
            "navier_stokes.step3_arbitrary_data_round2",
            "navier_stokes.step4_uv_gevrey_round3",
            "navier_stokes.step5_spectral_variance_tao_round4",
            "navier_stokes.step6_biot_savart_commutator_round5",
            "navier_stokes.step7_vorticity_direction_pde_round6",
        ]
        for mod_name in modules:
            mod = __import__(mod_name, fromlist=["*"])
            self.assertIsNotNone(mod)

        kp = seed_kida_pelz_3d(1, 4)
        self.assertEqual(len(kp), 24)
        for k, v in kp.items():
            self.assertEqual(k[0] ** 2 + k[1] ** 2 + k[2] ** 2, 11)
            # Exact solenoidal condition k . u_hat(k) == 0
            dot_re = sum(k[idx] * v[idx].re.midpoint for idx in range(3))
            dot_im = sum(k[idx] * v[idx].im.midpoint for idx in range(3))
            self.assertAlmostEqual(dot_re, 0.0, places=12)
            self.assertAlmostEqual(dot_im, 0.0, places=12)

    def test_bridge2_load_bmhd_beltrami_equilibria_spectral_and_grid(self) -> None:
        # 1. Non-symmetric 3D Beltrami equilibrium exported in spectral JSON form
        bmhd_payload = {
            "schema": "bmhd.beltrami_equilibrium.v1",
            "equilibrium_id": "issan_nonsym_3d_001",
            "non_symmetric": True,
            "n_shells": 4,
            "mu_values": [1.2, 0.8, -0.5, 0.3],
            "mach_values": [0.12, 0.08, 0.05, 0.02],
            "bernoulli_jump_residual": 0.0,
            "kam_admissible": True,
            "modes": [
                {"k": [1, 0, 0], "u_hat_re": [0.0, 0.25, 0.0], "u_hat_im": [0.0, 0.0, -0.25]},
                {"k": [-1, 0, 0], "u_hat_re": [0.0, 0.25, 0.0], "u_hat_im": [0.0, 0.0, 0.25]},
                {"k": [1, 2, 0], "u_hat_re": [0.04, -0.02, 0.05], "u_hat_im": [-0.03, 0.015, 0.02]},
                {"k": [-1, -2, 0], "u_hat_re": [0.04, -0.02, 0.05], "u_hat_im": [0.03, -0.015, -0.02]},
            ],
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            json_path = Path(tmpdir) / "bmhd_beltrami.json"
            json_path.write_text(json.dumps(bmhd_payload), encoding="utf-8")
            loaded = load_bmhd_beltrami_equilibria(json_path)

        self.assertEqual(loaded["schema"], "bsar.bmhd_beltrami_bridge.v1")
        self.assertEqual(loaded["ingestion_mode"], "spectral_modes")
        self.assertEqual(loaded["diagnostics"]["active_mode_count"], 4)
        self.assertTrue(loaded["diagnostics"]["is_non_symmetric"])
        self.assertFalse(loaded["diagnostics"]["is_monochromatic"])
        self.assertLess(loaded["diagnostics"]["post_projection_max_divergence_residual"], 1e-14)
        self.assertGreater(loaded["diagnostics"]["spectral_dispersion_theta"], 0.0)
        self.assertTrue(loaded["bmhd_metadata"]["kam_admissible"])
        # Verify loaded modes plug straight into `evaluate_3d_convective_triads`
        in_box, spillover, gross_flux = evaluate_3d_convective_triads(loaded["modes"], k_galerkin=2)
        self.assertIsInstance(in_box, dict)
        self.assertGreaterEqual(spillover.lo, 0.0)
        self.assertGreaterEqual(gross_flux.lo, 0.0)

        # 2. Physical 3D grid payload `(3, Z, Y, X)` AND `bmhd.beltrami_equilibria.v1` envelope
        import numpy as np

        n = 4
        coords = np.linspace(0.0, 2.0 * np.pi, n, endpoint=False)
        zz, yy, xx = np.meshgrid(coords, coords, coords, indexing="ij")
        # Classic ABC Beltrami field on 4^3 grid
        u_x = np.sin(zz) + np.cos(yy)
        u_y = np.sin(xx) + np.cos(zz)
        u_z = np.sin(yy) + np.cos(xx)
        grid_payload = {
            "schema": "bmhd.beltrami_grid.v1",
            "B_grid": np.stack([u_x, u_y, u_z], axis=0).tolist(),
        }
        loaded_grid = load_bmhd_beltrami_equilibria(grid_payload, k_max=2)
        self.assertEqual(loaded_grid["ingestion_mode"], "grid_fft_3d")
        self.assertGreater(loaded_grid["diagnostics"]["active_mode_count"], 0)
        self.assertLess(loaded_grid["diagnostics"]["post_projection_max_divergence_residual"], 1e-13)
        self.assertAlmostEqual(loaded_grid["diagnostics"]["beltrami_alignment_ratio"], 1.0, places=6)

        # 3. `bmhd.beltrami_equilibria.v1` multi-equilibrium envelope (`fields.u` shape `(nx,ny,nz,3)`)
        X, Y, Z = np.meshgrid(coords, coords, coords, indexing="ij")
        u_xyz = np.stack([np.sin(Z) + np.cos(Y), np.sin(X) + np.cos(Z), np.sin(Y) + np.cos(X)], axis=-1)
        envelope = {
            "schema": "bmhd.beltrami_equilibria.v1",
            "license": "CC0-1.0",
            "source": "bmhd",
            "equilibria_count": 1,
            "equilibria": [
                {
                    "name": "abc_beltrami_3d",
                    "kind": "periodic_beltrami_eigenmode",
                    "grid_shape": [n, n, n],
                    "fields": {"u": u_xyz.tolist()},
                    "invariants": {"non_symmetry_parity_index": 0.42},
                }
            ],
        }
        loaded_env = load_bmhd_beltrami_equilibria(envelope, equilibrium_name="abc_beltrami_3d", k_max=2)
        self.assertEqual(loaded_env["bmhd_metadata"]["name"], "abc_beltrami_3d")
        self.assertTrue(loaded_env["diagnostics"]["is_non_symmetric"])
        self.assertAlmostEqual(loaded_env["diagnostics"]["beltrami_alignment_ratio"], 1.0, places=6)

    def test_bridge2_pathion_q88_native_hook_and_fallback(self) -> None:
        # 1. Default: no native library configured -> pure Python fallback
        orig_env = os.environ.pop("TRIAD_CORE_LIB", None)
        try:
            reset_native_backend_cache()
            self.assertFalse(has_native_pathion_q88())
            a = PathionQ88.basis(1) + PathionQ88.basis(18)
            b = PathionQ88.basis(4) - PathionQ88.basis(23)
            self.assertTrue(cd_mult_q88(a, b).is_exact_zero())

            # Invalid TRIAD_CORE_LIB path gracefully falls back to pure Python
            os.environ["TRIAD_CORE_LIB"] = str(REPO_ROOT / "nonexistent_triad_core.dll")
            reset_native_backend_cache()
            self.assertFalse(has_native_pathion_q88())
            self.assertTrue(cd_mult_q88(a, b).is_exact_zero())
        finally:
            if orig_env is not None:
                os.environ["TRIAD_CORE_LIB"] = orig_env
            else:
                os.environ.pop("TRIAD_CORE_LIB", None)
            reset_native_backend_cache()

        # 2. Mock C-ABI native backend exercising 64B-aligned single + batch dispatch (`triad_core.h` ABI)
        calls = {"mul": 0, "batch": 0}
        rows = GLOBAL_S32_LUT._fast_rows

        def _ref_mul(a_buf, b_buf, mode, out_buf) -> int:
            self.assertEqual(ctypes.addressof(a_buf) % 64, 0)
            self.assertEqual(ctypes.addressof(b_buf) % 64, 0)
            self.assertEqual(ctypes.addressof(out_buf) % 64, 0)
            self.assertEqual(int(mode.value if hasattr(mode, "value") else mode), 0)
            calls["mul"] += 1
            acc = [0] * 32
            for i in range(32):
                xi = int(a_buf[i])
                if xi == 0:
                    continue
                row_i = rows[i]
                for j in range(32):
                    yj = int(b_buf[j])
                    if yj != 0:
                        acc[i ^ j] += row_i[j] * xi * yj
            for k in range(32):
                out_buf[k] = ctypes.c_int16(_trunc_div_256(acc[k])).value
            return 0

        def _ref_batch_mul(a_buf, b_buf, count, mode, out_buf) -> int:
            self.assertEqual(ctypes.addressof(a_buf) % 64, 0)
            self.assertEqual(ctypes.addressof(b_buf) % 64, 0)
            self.assertEqual(ctypes.addressof(out_buf) % 64, 0)
            self.assertEqual(int(mode.value if hasattr(mode, "value") else mode), 0)
            calls["batch"] += 1
            n = int(count.value if hasattr(count, "value") else count)
            for idx in range(n):
                base = idx * 32
                acc = [0] * 32
                for i in range(32):
                    xi = int(a_buf[base + i])
                    if xi == 0:
                        continue
                    row_i = rows[i]
                    for j in range(32):
                        yj = int(b_buf[base + j])
                        if yj != 0:
                            acc[i ^ j] += row_i[j] * xi * yj
                for k in range(32):
                    out_buf[base + k] = ctypes.c_int16(_trunc_div_256(acc[k])).value
            return 0

        xs = [
            PathionQ88.basis(1) + PathionQ88.basis(10),
            PathionQ88.basis(1) + PathionQ88.basis(18),
            PathionQ88.from_floats([0.5, -1.25, 0.75] + [0.125] * 29),
        ]
        ys = [
            PathionQ88.basis(4) - PathionQ88.basis(15),
            PathionQ88.basis(4) - PathionQ88.basis(23),
            PathionQ88.from_floats([-0.75, 0.5, 1.5] + [-0.25] * 29),
        ]
        expected = [cd_mult_q88(x, y) for x, y in zip(xs, ys)]

        set_native_backend(
            NativePathionBackend(
                lib_path="<mock-triad-core>",
                mul_fn=_ref_mul,
                batch_mul_fn=_ref_batch_mul,
                mul_symbol="triad_pathion_q88_mul",
                batch_mul_symbol="triad_pathion_q88_batch_mul",
            )
        )
        self.assertTrue(has_native_pathion_q88())
        got_single = [cd_mult_q88(x, y) for x, y in zip(xs, ys)]
        self.assertEqual(calls["mul"], 3)
        self.assertEqual(got_single, expected)

        got_batch = cd_mult_q88_batch(xs, ys)
        self.assertEqual(calls["batch"], 1)
        self.assertEqual(got_batch, expected)

        # 3. Failing C-ABI return code (-1) seamlessly falls back to pure Python
        set_native_backend(
            NativePathionBackend(
                lib_path="<failing-mock>",
                mul_fn=lambda a, b, m, o: -1,
                batch_mul_fn=lambda a, b, n, m, o: -1,
            )
        )
        self.assertEqual(cd_mult_q88(xs[2], ys[2]), expected[2])
        self.assertEqual(cd_mult_q88_batch(xs, ys), expected)

    def test_lean4_packaging_files_and_zero_sorry(self) -> None:
        toolchain = (REPO_ROOT / "lean" / "lean-toolchain").read_text(encoding="utf-8").strip()
        self.assertEqual(toolchain, "leanprover/lean4:v4.34.0-rc2")
        lakefile = (REPO_ROOT / "lean" / "lakefile.lean").read_text(encoding="utf-8")
        lean_files = sorted((REPO_ROOT / "lean").glob("*.lean"))
        lean_modules = [p.stem for p in lean_files if p.name != "lakefile.lean"]
        self.assertEqual(len(lean_modules), 9)
        for mod in lean_modules:
            self.assertIn(f"`{mod}", lakefile)
            src = (REPO_ROOT / "lean" / f"{mod}.lean").read_text(encoding="utf-8")
            self.assertNotIn("sorry", src)


if __name__ == "__main__":
    unittest.main()

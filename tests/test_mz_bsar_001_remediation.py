#!/usr/bin/env python3
"""
Regression test suite verifying closure of MZ-BSAR-001 audit findings:
  - BSAR-MATH-01: Bijective N-D Skilling Hilbert curve (`hilbert_nd_to_d` & `hilbert_d_to_nd`)
  - BSAR-SEC-01 : Per-session Bearer/X-Muse-Token auth, CSRF Origin guard, & POST size limit
  - BSAR-SEC-02 : True `Path.is_relative_to` containment blocking sibling-prefix traversal
  - BSAR-SEC-03 & BSAR-COMP-02: Portable `HARNESS_ROOT` & `MUSE_ALLOWED_ROOTS` allowlist
  - BSAR-BENCH-04: Strict `--require-frozen-inputs` fail-closed mode + SHA-256 input metadata
  - BSAR-REPRO-03: Consistent version across `bsar.__version__`, `pyproject.toml`, and `README.md`
"""
from __future__ import annotations

from http.server import ThreadingHTTPServer
import itertools
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import bsar
from bsar.chore_bench import (
    benchmark_chore1_corpus_slicing,
    benchmark_chore2_transcript_audit,
)
from bsar.hypercube import hilbert_d_to_nd, hilbert_nd_to_d

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_DIR = REPO_ROOT / "muse_pc_harness"


class TestMZBsar001Remediation(unittest.TestCase):
    def test_bsar_math_01_hilbert_nd_bijection_and_unit_step_locality(self) -> None:
        # 2D 4x4 (16 points), 3D 4x4x4 (64 points — exact MZ-BSAR-001 probe!), 4D 4^4 (256 points)
        for dims, grid_n in ((2, 4), (3, 4), (4, 4), (3, 8)):
            expected_count = grid_n ** dims
            keys: dict[int, tuple[int, ...]] = {}
            for pt in itertools.product(range(grid_n), repeat=dims):
                d = hilbert_nd_to_d(pt, grid_n=grid_n)
                self.assertNotIn(d, keys, f"Hilbert collision at {pt} in {dims}D grid_n={grid_n}")
                keys[d] = pt
                self.assertEqual(hilbert_d_to_nd(d, dims=dims, grid_n=grid_n), pt)
            self.assertEqual(len(keys), expected_count)
            self.assertEqual(set(keys.keys()), set(range(expected_count)))
            # Consecutive Hilbert keys must differ by Manhattan distance exactly 1 (true Hilbert locality)
            for d in range(expected_count - 1):
                p1, p2 = keys[d], keys[d + 1]
                l1 = sum(abs(a - b) for a, b in zip(p1, p2))
                self.assertEqual(l1, 1, f"Broken locality between d={d} ({p1}) and d={d+1} ({p2})")

    def test_bsar_sec_02_sibling_prefix_and_traversal_blocked(self) -> None:
        if str(HARNESS_DIR) not in sys.path:
            sys.path.insert(0, str(HARNESS_DIR))
        import muse_pc_companion as mpc

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / "assets"
            sibling = root / "assets-secret"
            assets.mkdir()
            sibling.mkdir()
            legit = assets / "ok.png"
            secret = sibling / "private.png"
            script = assets / "evil.py"
            legit.write_bytes(b"PNG")
            secret.write_bytes(b"SECRET")
            script.write_text("print(1)", encoding="utf-8")

            self.assertEqual(
                mpc.resolve_contained_file(assets, "ok.png", allowed_suffixes=mpc.ALLOWED_ASSET_SUFFIXES),
                legit.resolve(),
            )
            # Exact MZ-BSAR-001 sibling-prefix counterexample MUST be rejected!
            self.assertIsNone(
                mpc.resolve_contained_file(
                    assets, "../assets-secret/private.png", allowed_suffixes=mpc.ALLOWED_ASSET_SUFFIXES
                )
            )
            # Percent-encoded traversal & disallowed extension MUST be rejected!
            self.assertIsNone(
                mpc.resolve_contained_file(
                    assets, "..%2fassets-secret%2fprivate.png", allowed_suffixes=mpc.ALLOWED_ASSET_SUFFIXES
                )
            )
            self.assertIsNone(
                mpc.resolve_contained_file(assets, "evil.py", allowed_suffixes=mpc.ALLOWED_ASSET_SUFFIXES)
            )

    def test_bsar_sec_01_http_gateway_requires_auth_and_loopback_origin(self) -> None:
        if str(HARNESS_DIR) not in sys.path:
            sys.path.insert(0, str(HARNESS_DIR))
        import muse_pc_companion as mpc

        test_token = "unit_test_random_token_9f2a7c"

        class _TestHandler(mpc.MuseCompanionHandler):
            session_token = test_token

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _TestHandler)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            def _req(method: str, path: str, headers: dict | None = None, data: bytes | None = None) -> int:
                req = urllib.request.Request(f"{base}{path}", data=data, headers=headers or {}, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status
                except urllib.error.HTTPError as err:
                    err.read()
                    err.close()
                    return err.code

            # Unauthenticated state-changing and sensitive endpoints MUST return 401
            self.assertEqual(_req("GET", "/api/state"), 401)
            self.assertEqual(_req("POST", "/api/snap", data=b"{}"), 401)
            self.assertEqual(_req("POST", "/api/chat", data=b'{"user_text":"hi"}'), 401)
            self.assertEqual(_req("GET", "/captures/nonexistent.png"), 401)
            # Old hardcoded public token MUST be rejected!
            self.assertEqual(
                _req("GET", "/api/state", headers={"Authorization": "Bearer sweetbrier-local-token"}),
                401,
            )
            # Cross-origin browser CSRF MUST return 403 even with valid token!
            self.assertEqual(
                _req(
                    "POST",
                    "/api/companion",
                    headers={
                        "Authorization": f"Bearer {test_token}",
                        "Origin": "https://evil.example",
                        "Content-Type": "application/json",
                    },
                    data=b'{"activity_code":"idle"}',
                ),
                403,
            )
            # Valid per-session Bearer token on loopback succeeds!
            self.assertEqual(
                _req("GET", "/api/state", headers={"Authorization": f"Bearer {test_token}"}),
                200,
            )
        finally:
            srv.shutdown()
            srv.server_close()

    def test_bsar_sec_03_and_comp_02_portable_root_and_allowlist(self) -> None:
        if str(HARNESS_DIR) not in sys.path:
            sys.path.insert(0, str(HARNESS_DIR))
        import endo_win32_engine as eng

        # HARNESS_ROOT must not be hardcoded to another user's Desktop path
        self.assertEqual(eng.HARNESS_ROOT, HARNESS_DIR.resolve())
        with tempfile.TemporaryDirectory() as tmp:
            allowed = Path(tmp) / "workspace"
            outside = Path(tmp) / "other"
            allowed.mkdir()
            outside.mkdir()
            ok_file = allowed / "note.txt"
            bad_file = outside / "note.txt"
            ok_file.write_text("ok", encoding="utf-8")
            bad_file.write_text("nope", encoding="utf-8")

            self.assertEqual(eng._expand_path(str(ok_file), allowed_roots=(allowed,)), ok_file.resolve())
            with self.assertRaises(PermissionError):
                eng._expand_path(str(bad_file), allowed_roots=(allowed,))

    def test_bsar_bench_04_require_frozen_inputs_fails_closed(self) -> None:
        missing = REPO_ROOT / "nonexistent_corpus_xyz.txt"
        with self.assertRaises(FileNotFoundError):
            benchmark_chore1_corpus_slicing(lambda s: len(s.split()), corpus_path=missing, require_frozen_inputs=True)
        with self.assertRaises(FileNotFoundError):
            benchmark_chore2_transcript_audit(lambda s: len(s.split()), transcript_path=missing, require_frozen_inputs=True)

        # Fallback mode records `is_synthetic_fallback: True` and input SHA-256
        res = benchmark_chore1_corpus_slicing(lambda s: len(s.split()), corpus_path=missing, require_frozen_inputs=False)
        self.assertTrue(res["is_synthetic_fallback"])
        self.assertEqual(len(res["input_sha256"]), 64)

    def test_bsar_repro_03_version_sync(self) -> None:
        toml_txt = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', toml_txt)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), bsar.__version__)
        readme_txt = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"`bsar` v{bsar.__version__}", readme_txt)

    def test_dec04_surgical_fixes_cow_rpipe_pass2_and_pure_int_q88(self) -> None:
        from fractions import Fraction
        from bsar.cd_q88 import PathionQ88, _div_round_half_to_even_int
        from bsar.hypercube import BsaRHypercubeCompiler, LuaDynamicRecord

        # 1. Explicit bits=10 support for mwl_scene 2D Hilbert calls
        for pt in ((0, 0), (17, 513), (1023, 1023)):
            d10 = hilbert_nd_to_d(pt, bits=10)
            self.assertEqual(hilbert_d_to_nd(d10, dims=2, bits=10), pt)

        # 2. Pure-integer round-half-to-even matches exact rational round(Fraction) with zero float
        for num in range(-25, 26):
            for den in (2, 3, 4, 5, 6, 8, 10):
                self.assertEqual(_div_round_half_to_even_int(num, den), round(Fraction(num, den)))
        vec = PathionQ88(tuple((i - 16) * 7 for i in range(32)))
        normed = vec.normalize_linf_q88(256)
        self.assertEqual(max(abs(v) for v in normed.lanes), 256)

        # 3. Genuine Pass-2 invariants (no fake 'lyapunov_contractive' key) & lazy COW RPipe
        comp = BsaRHypercubeCompiler(axes=("post", "premise", "status"), name="lw_audit_cube")
        for idx in range(12):
            rec = LuaDynamicRecord(f"ARG_{idx}")
            rec.add_cell({"post": f"P{idx % 3}", "premise": f"M{idx % 4}", "status": "1"}, weight=1.5)
            comp.register(rec)
        slab = comp.compile_three_pass()
        self.assertTrue(slab["pass2_invariants_verified"])
        self.assertEqual(slab["pass_drift"], 0)
        self.assertNotIn("lyapunov_contractive", slab)

        # Lazy COW view: opening a pipe does NOT deep-copy slab["cells"], yet external mutation is isolated
        pipe = BsaRHypercubeCompiler.pipe(slab)
        self.assertIs(pipe._rows, slab["cells"])
        sliced = pipe.filter_eq(post="P1")
        self.assertEqual(len(sliced), 4)
        ext_rows = sliced.rows
        ext_rows[0]["post"] = "MUTATED"
        self.assertEqual(slab["cells"][0]["post"] in {"P0", "P1", "P2"}, True)
        self.assertNotEqual(sliced.rows[0]["post"], "MUTATED")

        # Deterministic rollup_slice fallback when cluster_id is absent (no id() pointer leak)
        raw_no_cid = [{"topic": "orthogonality", "weight_q88": 256, "state": "1"}, {"topic": "orthogonality", "weight_q88": 512, "state": "1"}]
        r_a = bsar.RPipe(raw_no_cid).rollup_slice(("topic",)).rows
        r_b = bsar.RPipe(raw_no_cid).rollup_slice(("topic",)).rows
        self.assertEqual(r_a, r_b)
        self.assertEqual(r_a[0]["sum_q88"], 768)


if __name__ == "__main__":
    unittest.main()

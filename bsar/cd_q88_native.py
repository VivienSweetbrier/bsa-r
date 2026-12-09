#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
OPTIONAL NATIVE C-ABI SIMD BRIDGE FOR 32D PATHION Q8.8 (`bsar.cd_q88_native`)
Bridge 2 (DarkSnail `triad-core` CC0-1.0 -> `bsa-r` AGPL-3.0-or-later)
License: GNU AGPLv3-or-later
Attestation: probabilistic_structural

Provides a zero-dependency `ctypes` hook to an optional native SIMD library
(such as `triad-core`'s `#![no_std]` 64-byte-aligned `i16x32` Pathion Q8.8 kernel)
when the `TRIAD_CORE_LIB` environment variable points to a compiled shared library
(`.dll`, `.so`, or `.dylib`).

C-ABI entrypoints supported (exact `triad_core.h` ABI with 64-byte alignment):
    int32_t triad_pathion_q88_mul(
        const int16_t *a, const int16_t *b, uint32_t mode, int16_t *out
    );
    int32_t triad_pathion_q88_batch_mul(
        const int16_t *a_arr, const int16_t *b_arr, size_t count, uint32_t mode, int16_t *out_arr
    );

Also resolves `pathion_q88_mul` and `pathion_q88_batch_mul` (the canonical symbol names
exported by `triad_core_rs`), with `mode = 0` (`TRIAD_PATHION_Q88_SATURATING`).
When `TRIAD_CORE_LIB` is unset, missing, or returns non-zero, all helpers return `None`
so `bsar.cd_q88` seamlessly uses the exact pure-Python implementation.
"""

from __future__ import annotations

import ctypes
import os
import threading
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple

PATHION_LANES = 32
PATHION_ALIGN_BYTES = 64
TRIAD_PATHION_Q88_SATURATING = 0
TRIAD_PATHION_Q88_WRAPPING = 1

_I16Ptr = ctypes.POINTER(ctypes.c_int16)

_LOCK = threading.RLock()
_CACHED_LIB_PATH: Optional[str] = None
_CACHED_BACKEND: Optional["NativePathionBackend"] = None
_OVERRIDE_BACKEND: Optional["NativePathionBackend"] = None


def _alloc_aligned_i16(total_lanes: int) -> Tuple[ctypes.Array, Any]:
    """
    Allocate a 64-byte-aligned `c_int16 * total_lanes` view backed by a raw byte buffer.
    Returns `(backing_buffer, aligned_i16_array)`; caller MUST keep `backing_buffer` alive
    for the duration of the FFI call.
    """
    n_bytes = total_lanes * ctypes.sizeof(ctypes.c_int16)
    backing = (ctypes.c_uint8 * (n_bytes + PATHION_ALIGN_BYTES))()
    base_addr = ctypes.addressof(backing)
    offset = (PATHION_ALIGN_BYTES - (base_addr % PATHION_ALIGN_BYTES)) % PATHION_ALIGN_BYTES
    arr_type = ctypes.c_int16 * total_lanes
    aligned = arr_type.from_buffer(backing, offset)
    return backing, aligned


class NativePathionBackend:
    """Thin wrapper over a loaded `ctypes` CDLL (or test stub) exposing 64B-aligned Pathion Q8.8 ops."""

    def __init__(
        self,
        lib_path: str,
        mul_fn: Optional[Callable[[Any, Any, Any, Any], int]] = None,
        batch_mul_fn: Optional[Callable[[Any, Any, Any, Any, Any], int]] = None,
        *,
        mul_symbol: Optional[str] = None,
        batch_mul_symbol: Optional[str] = None,
        mode: int = TRIAD_PATHION_Q88_SATURATING,
    ) -> None:
        self.lib_path = lib_path
        self._mul_fn = mul_fn
        self._batch_mul_fn = batch_mul_fn
        self.mul_symbol = mul_symbol
        self.batch_mul_symbol = batch_mul_symbol
        self.mode = int(mode)

    @property
    def supports_mul(self) -> bool:
        return self._mul_fn is not None

    @property
    def supports_batch_mul(self) -> bool:
        return self._batch_mul_fn is not None

    def mul_lanes(self, x_lanes: Sequence[int], y_lanes: Sequence[int]) -> Optional[Tuple[int, ...]]:
        if self._mul_fn is None:
            return None
        if len(x_lanes) != PATHION_LANES or len(y_lanes) != PATHION_LANES:
            raise ValueError(f"PathionQ88 requires {PATHION_LANES} lanes")
        _ba, a_buf = _alloc_aligned_i16(PATHION_LANES)
        _bb, b_buf = _alloc_aligned_i16(PATHION_LANES)
        _bo, out_buf = _alloc_aligned_i16(PATHION_LANES)
        a_buf[:] = [int(v) for v in x_lanes]
        b_buf[:] = [int(v) for v in y_lanes]
        rc = int(self._mul_fn(a_buf, b_buf, ctypes.c_uint32(self.mode), out_buf))
        if rc != 0:
            return None
        return tuple(int(v) for v in out_buf)

    def batch_mul_lanes(
        self,
        xs: Sequence[Sequence[int]],
        ys: Sequence[Sequence[int]],
    ) -> Optional[List[Tuple[int, ...]]]:
        n = len(xs)
        if n != len(ys):
            raise ValueError(f"Batch length mismatch: {n} != {len(ys)}")
        if n == 0:
            return []

        if self._batch_mul_fn is not None:
            total = n * PATHION_LANES
            _ba, a_buf = _alloc_aligned_i16(total)
            _bb, b_buf = _alloc_aligned_i16(total)
            _bo, out_buf = _alloc_aligned_i16(total)
            flat_a: List[int] = []
            flat_b: List[int] = []
            for x_lanes, y_lanes in zip(xs, ys):
                if len(x_lanes) != PATHION_LANES or len(y_lanes) != PATHION_LANES:
                    raise ValueError(f"PathionQ88 requires {PATHION_LANES} lanes")
                flat_a.extend(int(v) for v in x_lanes)
                flat_b.extend(int(v) for v in y_lanes)
            a_buf[:] = flat_a
            b_buf[:] = flat_b
            rc = int(
                self._batch_mul_fn(
                    a_buf,
                    b_buf,
                    ctypes.c_size_t(n),
                    ctypes.c_uint32(self.mode),
                    out_buf,
                )
            )
            if rc != 0:
                return None
            return [
                tuple(int(out_buf[i * PATHION_LANES + k]) for k in range(PATHION_LANES))
                for i in range(n)
            ]

        if self._mul_fn is not None:
            results: List[Tuple[int, ...]] = []
            for x_lanes, y_lanes in zip(xs, ys):
                res = self.mul_lanes(x_lanes, y_lanes)
                if res is None:
                    return None
                results.append(res)
            return results

        return None


def _resolve_symbol(lib: ctypes.CDLL, names: Tuple[str, ...]) -> Tuple[Optional[Any], Optional[str]]:
    for name in names:
        fn = getattr(lib, name, None)
        if fn is not None:
            return fn, name
    return None, None


def load_native_pathion_lib(lib_path: str | Path) -> Optional[NativePathionBackend]:
    """Load a native shared library exposing `[triad_]pathion_q88[_batch]_mul`."""
    raw = str(lib_path).strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.exists():
        return None
    try:
        lib = ctypes.CDLL(str(p))
    except OSError:
        return None

    mul_fn, mul_sym = _resolve_symbol(lib, ("triad_pathion_q88_mul", "pathion_q88_mul"))
    batch_fn, batch_sym = _resolve_symbol(
        lib, ("triad_pathion_q88_batch_mul", "pathion_q88_batch_mul")
    )
    if mul_fn is None and batch_fn is None:
        return None

    if mul_fn is not None:
        mul_fn.argtypes = [_I16Ptr, _I16Ptr, ctypes.c_uint32, _I16Ptr]
        mul_fn.restype = ctypes.c_int32
    if batch_fn is not None:
        batch_fn.argtypes = [_I16Ptr, _I16Ptr, ctypes.c_size_t, ctypes.c_uint32, _I16Ptr]
        batch_fn.restype = ctypes.c_int32

    return NativePathionBackend(
        str(p),
        mul_fn=mul_fn,
        batch_mul_fn=batch_fn,
        mul_symbol=mul_sym,
        batch_mul_symbol=batch_sym,
    )


def set_native_backend(backend: Optional[NativePathionBackend]) -> None:
    """Install (or clear with `None`) an explicit native backend override (useful for testing)."""
    global _OVERRIDE_BACKEND
    with _LOCK:
        _OVERRIDE_BACKEND = backend


def reset_native_backend_cache() -> None:
    """Clear the cached `TRIAD_CORE_LIB` handle so subsequent calls re-read the environment."""
    global _CACHED_LIB_PATH, _CACHED_BACKEND
    with _LOCK:
        _CACHED_LIB_PATH = None
        _CACHED_BACKEND = None


def get_native_pathion_backend() -> Optional[NativePathionBackend]:
    """Return the active native backend if `TRIAD_CORE_LIB` (or an override) is available."""
    if _OVERRIDE_BACKEND is not None:
        return _OVERRIDE_BACKEND
    env_path = os.environ.get("TRIAD_CORE_LIB", "").strip()
    if not env_path:
        return None
    global _CACHED_LIB_PATH, _CACHED_BACKEND
    with _LOCK:
        if _OVERRIDE_BACKEND is not None:
            return _OVERRIDE_BACKEND
        if _CACHED_LIB_PATH == env_path:
            return _CACHED_BACKEND
        _CACHED_LIB_PATH = env_path
        _CACHED_BACKEND = load_native_pathion_lib(env_path)
        return _CACHED_BACKEND


def has_native_pathion_q88() -> bool:
    """Return True iff a native Pathion Q8.8 SIMD backend is currently active."""
    backend = get_native_pathion_backend()
    return backend is not None and (backend.supports_mul or backend.supports_batch_mul)


def native_cd_mult_q88_lanes(
    x_lanes: Sequence[int],
    y_lanes: Sequence[int],
) -> Optional[Tuple[int, ...]]:
    """Attempt native C-ABI single Pathion Q8.8 multiplication; return None to fall back."""
    backend = get_native_pathion_backend()
    if backend is None or not backend.supports_mul:
        return None
    return backend.mul_lanes(x_lanes, y_lanes)


def native_cd_mult_q88_batch_lanes(
    xs: Sequence[Sequence[int]],
    ys: Sequence[Sequence[int]],
) -> Optional[List[Tuple[int, ...]]]:
    """Attempt native C-ABI batched Pathion Q8.8 multiplication; return None to fall back."""
    backend = get_native_pathion_backend()
    if backend is None or not (backend.supports_batch_mul or backend.supports_mul):
        return None
    return backend.batch_mul_lanes(xs, ys)

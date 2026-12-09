-- SPDX-License-Identifier: AGPL-3.0-or-later
import Lake
open Lake DSL

package bsar_lean where
  -- Zero-Mathlib constructive Lean 4 suite (Classical.choice == False)

@[default_target]
lean_lib BsaR where
  roots := #[
    `CayleyDicksonBimodalRound4,
    `IxArenaRegions,
    `IxMonadProcessorFlags,
    `Step2ViscousCooldown,
    `Step3ArbitraryDataRound2,
    `Step4UltravioletGevreyRound3,
    `Step5SpectralVarianceTaoRound4,
    `Step6BiotSavartCommutatorRound5,
    `Step7VorticityDirectionPdeRound6
  ]

"""Recursive Self-Improvement (RSI) harness for Beiyang Workbench.

Provides an immutable synthetic benchmark evaluator, anti-reward-hacking
guardrails, an append-only experiment lineage ledger with lesson distillation,
and an isolated git-worktree evolution loop.
"""

__all__ = ["frozen_eval", "guardrails", "ledger", "loop"]

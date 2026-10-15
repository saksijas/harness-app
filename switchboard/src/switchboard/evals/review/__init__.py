"""Review evals (P3 Task 7, CC5): replay the M4 review step on a harvested
PR at its first-review head and measure it against the human review.

- `replay`: the review attempt in an eval instance (the runner's hook);
- `contamination`: the review-only ways to read the PR's later state;
- `match`: the findings, the references, the candidate pairs, the metrics;
- `judge`: the tool-less judge of each pair and its calibration gate.
"""

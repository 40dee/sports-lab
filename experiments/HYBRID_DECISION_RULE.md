# Hybrid AST decision rule

Prospective enrollment begins December 1, 2026 (America/Los_Angeles). Freeze predictions before tipoff. At 500 valid paired AST settlements, all four criteria must hold:

- Exact two-sided McNemar p < 0.05, favoring Hybrid.
- Analytical Brier minus calibrated Hybrid Brier > 0.001.
- Hybrid directional accuracy minus analytical accuracy >= 0.01 (+1 percentage point).
- Coverage (enrolled / eligible AST candidates) > 0.50.

Otherwise continue to 1,000 valid paired settlements, preserving the original cohort. Report raw Hybrid Brier separately. No automatic production deployment; explicit approval required. Shared players and games may violate McNemar independence. Repeated checkpoints are not independent significance tests.

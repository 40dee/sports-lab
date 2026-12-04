# Final model decision — 2026-12-03
Owner decision: observation phase. Production Analytical only; shadow MC V1, Ghost V2, MC V2-A, MC V2-B unchanged. Independent V2 rejected for production. No new experiments or MC V2 development until at least 500 settled matched prospective forecasts with genuine Pinnacle anchors. No automatic promotion. Preserve existing combo and grading rules.

## Proxy benchmark
2022–23 through 2024–25 SportsDataverse, original 211341, matched 184668 (PTS 61893, REB 61505, AST 61270). All three original input hashes matched. Rolling 15-game proxy, V2 30-game history, single-stat Gaussian adaptation, 10000 equivalent marginal draws. Accuracy here is selected-direction hit rate.

|Engine|Accuracy / hit rate|Wins|Brier|Log loss|
|---|---:|---:|---:|---:|
|Analytical|56.4673%|104277|.2441595023|.6813851408|
|MC V1 proxy|55.1969%|101931|.2469509713|.6874715674|
|V2-A inherited|56.4673%|104277|.2487288919|.6906007168|
|V2-B inherited|56.4673%|104277|.2489359351|.6910189309|
|V2 Independent|53.1814%|98209|.2489359351|.6910189309|

Independent lost 6068 net correct predictions, disagreed on 67920. All 184668 dates synthetic GAME_ID ordering: true chronology unverified. Not an untouched holdout, actual odds or live Fantasy Score implementation. No large-cohort confidence intervals. MC V1 is historical proxy implementation. Benchmark is definitive as a record of this experiment, not proof of universal superiority.

Input hashes:
3f7c28a526b1e77dd0dc5b328bbefdb2babcc2cc6745120b906f1a39ae828151
cd8abb9512e9c5d208aaae501973659868a1c5510b3d6808f8607845ce8d3276
b21624db301fb724a6aa4a13c96b26b0968ec2cf3c235b24e9c3cca65347ff88

Run: https://github.com/40dee/sports-lab/actions/runs/47273817046
Rows and JSON: https://github.com/40dee/sports-lab/actions/runs/47273817046/artifacts/15811994102
Research commit ec40992721b152235177009e92aa916fcf894790.

## Real-market-anchor benchmark
83 matched historical Fantasy Score forecasts, 28 players, 133485 quote rows, 13/13 matching tests, 30 prior appearances, real Pinnacle PTS/REB/AST anchors. Retrospective replay of frozen forecasts, not a prospective independent V2 trial.

|Engine|Hit rate|Threshold accuracy|Brier|Log loss|
|---|---:|---:|---:|---:|
|Analytical|68.6747%|68.6747%|.2287165046|.6501464246|
|MC V1|68.6747%|65.0602%|.2129307793|.6143118999|
|V2-A inherited|68.6747%|67.4699%|.1991214080|.5854743339|
|V2-B inherited|68.6747%|67.4699%|.1990750930|.5854400276|
|V2 Independent|67.4699%|67.4699%|.1990750930|.5854400276|

Analytical 57 wins, Independent 56. Independent Brier improved 12.96%; paired player-cluster bootstrap 95% CI for delta [-.0549071487,-.0020848155], 10000 draws. Independent failed joint promotion gate, NOT Brier on real anchors. Brier/log loss improvement is evidence of probability quality, not proof of calibration alone or directional superiority. Inherited hit rates identical by construction. Both experiments differ in market and implementation.

Run: https://github.com/40dee/sports-lab/actions/runs/47272858841
Research artifact: https://github.com/40dee/sports-lab/actions/runs/47272858841/artifacts/15811108543
Research commit c23aa2f21b33270ad7a177401b4e0e1de3da3d6c.

This document permanently records summary metrics and provenance; linked row-level Actions artifacts are subject to GitHub retention. No application code changes authorized.

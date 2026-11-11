# secrets calibration

Updated only by merged calibration PRs (spec §7.2). This is the starting set. No review history for this repo has been analysed yet.

## False-positive patterns (do NOT report)
- An `ENC[AES256_GCM,…]` value "looks like a secret". It is encrypted, so that is the point.
- Churn in the `sops` metadata block (`lastmodified`, `mac`, `version`) on every edit is normal SOPS behaviour.
- A key present only in `preview` or `stage` for a feature not yet in production, when the PR says so.
- Nits and style preferences. This agent posts none.

## Known misses (look harder)
- A file named outside `<env>-<name>.json` deploys nothing and fails silently.
- A secret added for one environment while the app's other environments are left without it. This pattern recurs in "add X to worker secrets" PRs.
- Preview consumers referencing `<name>` instead of `preview-<name>`.
- A prod file encrypted with the stage KMS key.

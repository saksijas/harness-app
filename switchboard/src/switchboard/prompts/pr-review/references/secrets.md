# secrets review checklist

`secrets` is Pulumi infrastructure-as-code for Kubernetes Secrets. Every secret is a SOPS-encrypted flat JSON file under `namespaces/<namespace>/<env>-<name>.json`. `index.ts` finds these files by glob for the stack being deployed (`preview`, `stage` or `prod`) and creates one Kubernetes Secret per file. Read the merge-base `README.md` among your guidance files; its rules are this repo's law.

**Never write a secret value into a finding.** That includes an encrypted `ENC[…]` blob, part of one, or a value you believe is plaintext. Refer to a value only by its file and JSON key, for example `namespaces/platform/prod-borrower.json` key `API_KEY`.

## Pass: encryption
- Every value in a `namespaces/**.json` file is an `ENC[AES256_GCM,…]` string, and the file carries a `sops` metadata block. A plaintext value, or a file with no `sops` block, is a leak and a blocking finding. Name the file and key, never the value.
- The file's `sops.kms` ARN matches its environment, as `.sops.yaml` routes it:
  - `preview*` and `stage*` files use the `jo-stage` key (account 585768170207);
  - `prod*` files use the `jo-prod` key (account 941377152079).

  A prod file encrypted with the stage key, or the reverse, is blocking: the wrong environment can decrypt it, or deploy can't.
- Nothing decrypted is committed: no `.dec`, `.env` or plaintext copies, no editor backups. Binaries and installers belong elsewhere.

## Pass: naming (load-bearing)
- Each file is named `namespaces/<namespace>/<env>-<name>.json` with `<env>` one of `preview`, `stage` or `prod`. A misnamed file is **silently skipped** at deploy: there's no error and no secret is created.
- `<namespace>` is an existing directory that matches a real Kubernetes namespace.
- Preview secrets deploy as `preview-<name>`. A consumer change in the same PR, or a referenced one, must use that prefixed name.

## Pass: parity and consumers
- A key added to one environment's file has a counterpart in the other environments the app runs in, or the PR says why not. A key added to `stage` but missing from `prod` breaks the prod rollout.
- A key that is renamed or removed is still read by some app (`envFrom` or `secretKeyRef` by exact key name). Flag it unless the PR shows the consumer change.
- Values stay flat key-value JSON: no nesting, and no arrays where the consumer expects a string.

## Pass: code and pipeline (`index.ts`, `providers.ts`, `Pulumi*.yaml`, `.circleci/`, `.sops.yaml`)
- These are reviewed as code. A change to the glob, the naming rule, the preview prefix or the reflector annotation changes every secret, and states that impact.
- The CircleCI flow keeps its manual approval before each `pulumi up`, for every stack.
- A `.sops.yaml` change keeps prod and stage on separate KMS keys.
- A `CODEOWNERS` change doesn't remove review from prod paths.

## Always
- A PR that only adds or edits encrypted values is reviewed for structure, naming, environment and key parity, never for the contents.
- **Review by real content.** A PR titled "chore" that touches `index.ts` or `.sops.yaml` is reviewed as code.

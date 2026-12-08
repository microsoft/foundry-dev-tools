# Catalog sync trust model

Maintainers invoke catalog generation through `workflow_dispatch` using the
repository's existing shared secrets. The generation helper is called explicitly
with only its three model secrets; it does not use `secrets: inherit`. Pull
requests affecting the channel catalog or its tooling only package and validate
the pinned snapshot with read-only access and no repository secrets.

## Trusted execution

[Manual dispatch requires repository write access](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow).
People authorized to edit and dispatch repository workflows are trusted to use
the configured credentials. Maintainers must inspect the selected workflow ref
before dispatching it; do not run unreviewed external workflow or script changes
with these credentials. PR validation never runs the dispatch-only jobs.

`github.sha` pins the selected execution revision for reproducibility. It is not
proof of approval and does not isolate credentials from a malicious repository
writer. If writers must be treated as untrusted, separately introduce approved
execution refs and server-enforced credential restrictions across all consumers.
A condition in editable workflow YAML alone cannot establish that boundary.

## Untrusted data

Sample source and generated catalog content are data, not executable workflow
code. CI scans a fixed source commit, generates template/card metadata, checks
catalog invariants and regression tests, and creates a Draft PR. It does not run
a post-publication editorial agent or append correction commits.

External actions are pinned to full commit SHAs. No source code from the sample
bundle or data PR is executed. No approval or merge is automated.

Card reuse and Details reviews may cite only the supplied sample paths and
README excerpt IDs. Placement, reuse and Details decisions are checked against
the same validators before accepting model output and before applying changes.
Invalid candidate IDs, missing candidate reviews, incomplete new-card metadata,
invalid evidence and Details contract violations (such as an action that
disagrees with its patch) are returned to the model with the exact
validation error, the unmodified response and the allowed references, for at most
three attempts per decision in total. Candidate-set errors identify the missing
and unexpected IDs; invalid entries are never silently dropped or filled in.
Quotes are resolved from the
pinned README, never trusted from model output. Exhausted review retries still
stop publication without writing the catalog; authentication errors and
incompatible-card decisions are not retried as review validation errors.

## Local acceptance

After Draft creation, use the
[review-sample-catalog skill](../skills/review-sample-catalog/SKILL.md) locally in
`review` mode, then `fix` confirmed findings when authorized. The generation
summary records the source SHA, generated PR head, workflow revision and skill
hash. Verify the actual current PR base/head and every affected implementation
at the catalog's pinned SHA; a green generation workflow is not semantic approval.

Keep accurate baseline Details, make natural minimal corrections, and judge
template descriptions by scenario accuracy rather than a 100-character limit.
Run tests and review the final diff before appending an authorized commit to the
existing upstream PR branch. Preserve unrelated content and never force-push,
approve or merge automatically. Do not execute sample code during prose review.

## Template ZIP publication

The validation job packages each distinct `templates[].path` from the catalog's
`repo` and pinned `commitSha`. It reads Git objects without checking out or
executing the samples. Each ZIP starts at the template root, preserves tracked
file paths and executable bits, and rejects symlinks, submodules, unsafe paths,
and templates over 64 MiB compressed or 256 MiB expanded. The source license
notice travels in the ZIP comment without adding files outside the template.
The catalog retains its upstream provenance for Markdown links and adds
`downloadUrl`, `sha256`, and `sizeBytes` to each template entry.

The scan compares Git tree IDs for selected templates and the root `LICENSE`.
Content-only changes advance the pin and refresh the ZIPs without running the AI
stages or altering reviewed metadata. Unrelated upstream changes keep the old
pin. Packaging also runs on a no-change scan, so an existing snapshot can
acquire the download fields without advancing its pin.

The read-only artifact contains `sample-catalog.json` and `assets/*.zip`.
It can also be generated locally with Git and Python 3.12:

```sh
python .github/scripts/package_sample_templates.py build samples/hosted-agent/sample-catalog.json /path/to/new-bundle
```

Only a non-validation maintainer dispatch on `template/dev`,
`template/pre-release`, or `template/stable` in `microsoft/foundry-dev-tools`
can publish. The job uploads assets to a draft versioned Release and verifies
their upload state, SHA-256 digests, and sizes. It then publishes the Release
and verifies the canonical download URLs before opening the existing
catalog-only draft PR. Versioned assets are shared
across channels: catalog promotion keeps the same URLs, and these Releases
never become the repository's Latest release. An identical verified release is
reused; assets are never overwritten. If an upload leaves an incomplete draft,
a maintainer must remove or repair that draft before rerunning. Keep published
assets available as long as any supported catalog can reference them.

## Credentials and validation

Keep the existing Repository secrets shared by other workflows. No Environment
migration is required for this model. Never print values or place them in source,
PR comments, logs or artifacts. A no-change `validation_only` run exercises the
unprivileged scan and checks; a changed-source run also exercises model jobs.
Human review is still required before merging either implementation or data PRs.
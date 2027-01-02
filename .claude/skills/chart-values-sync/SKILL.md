---
name: chart-values-sync
description: Sync an app's values.yaml in the ArgoCD repo with the upstream Helm chart's values.yaml (full upstream copy with the owner's customizations kept) and review those customizations against best practices, one app at a time. Use it when the user asks to "update the values.yaml the usual way", "sync values with upstream", "make my values.yaml in sync with the chart", after a Renovate chart bump (especially a major: "what do I need to check before I merge?"), or for a values review ("review my customizations", "anything you would change in values.yaml?"). Not for apps built on the owner's homelab-charts charts.
---

# Chart values sync and review

The owner keeps every upstream-chart app's `values.yaml` as a **full copy of the chart's own
values.yaml**, upstream comments included, with their customizations edited in. Renovate
bumps the chart version in `application.yaml` (or `kustomization.yaml`) but never touches the
values file, so it drifts: new keys and comments are missing, removed keys linger, and a
full copy freezes old defaults. This skill brings the file back in line and then reviews
what the owner changed.

## Ground rules (why they exist)

- **Never commit or push.** Edit, hand back, suggest a commit message (short subject, at most
  two plain sentences of why; no numbers or details). (`never-commit-or-push`, `commit-message-style`)
- **Sync and review are separate steps, each committed by the owner.** First the sync (no
  behavior change beyond upstream defaults), then the review. Mixing them makes the
  sync diff unreviewable.
- **Review findings are discussed, never fixed unasked.** Present them, recommend, and edit
  only what the owner approves, item by item. Architecture choices (replicas, HA, placement)
  are the owner's call: give options with a recommendation. (`architecture-decisions-are-owner-call`)
- **Options must be proven.** Render the chart to show a proposed change does what you say
  before proposing it. (`options-must-be-proven`)
- **Read only on the cluster.** kubectl get/describe/logs and Prometheus queries are fine;
  anything that changes the cluster waits for an explicit yes. (`never-change-cluster-without-consent`)
- **No new comments in values.yaml.** Upstream's comments come with the copy and the owner's
  existing comments are kept; reasoning for a change goes in the commit message.
  (`no-new-comments-in-values-and-application-yaml`)
- **Skip homelab-charts apps** (`path: charts/<name>` sources). Their values follow a
  different contract, documented in `../homelab-charts/CLAUDE.md`.

## The tool

`scripts/cvs.py` (Python stdlib + `yq`, `helm`, `git`; `kubectl` where a cluster is reachable). Put its cache in the
session scratchpad: `export CVS_WORK=<scratchpad>/cvs`. The first run of an app pulls up to
40 chart versions from its git history, so it takes a minute or two; later runs are cached.

```bash
CVS=.claude/skills/chart-values-sync/scripts/cvs.py
python3 -I ${CVS} charts  <app>                 # charts + values files of the app
python3 -I ${CVS} analyze <app> [--chart C]     # base version, customizations, upstream changes
python3 -I ${CVS} merge   <app> [--chart C] --write   # rewrite values.yaml from upstream + customizations
python3 -I ${CVS} verify  <app> [--chart C]     # git HEAD vs working tree: render + customizations
python3 -I ${CVS} render-diff <app> --from <old> --to <new> [--from-values <git-ref>]
python3 -I ${CVS} sync [<app>...] --out <dir>    # what CI runs; changes nothing in the repo
```

`config.json` holds the per-app modes (`trimmed`) and what to render with when no cluster is
reachable: the k3s version comes from the Ansible vars, the API list is refreshed with
`cvs.py api-versions --write` after installing something that brings new CRDs.

### The CI job

`.github/workflows/values-sync.yml` runs `cvs.py sync` for the apps whose chart version changed
on `main` (all apps every Saturday), and `scripts/open-sync-prs.sh` opens one PR per drifted
file (`values-sync/<app>-<chart>`). So step 1 below is usually waiting as a PR; **the review
stays manual**. Good to know when one of these PRs looks odd:

- It applies only what changed upstream between the base and the target version. Deliberate
  edits (a shortened comment, a key left out) stay, unless upstream changed the same lines.
- A draft needs a look first; its text says why.
- Closing a PR without merging means no: it comes back only with the next chart version.
- A branch somebody else committed to is never overwritten.
- A failed chart download fails the run. It is never treated as "nothing to do", because a
  missing base version would make old defaults look like customizations.

How it works, so its output can be trusted and its gaps known:

- **Base version.** The chart version the file was last synced to is the one, among the
  versions pinned in git history, whose upstream values explain the file with the fewest
  customizations; ties go to the version the file contains the most keys of.
- **Customizations** are the leaves of the owner's file that differ from the base or do not
  exist in it (lists and empty maps compare whole). Keys that exist in no upstream version
  are **not** carried over; they are listed for a decision (stale key, or a free-form
  addition the owner still wants). Empty ones (`""`, `{}`) are dropped.
- **Merge** starts from the target version's upstream text and copies each customized node
  from the owner's file *as text*: the owner's formatting, block comments and inline
  comments travel with it. `yq` is not used for writing because it reflows the whole file.
  The merge checks itself: the merged file's customizations against the target must equal
  the planned set exactly, or it prints `CHECK` lines.
- **The owner's own comments are kept.** Comment lines no scanned upstream version has
  are the owner's; Bitnami `## @param ...` doc lines never are (old upstream wording). A block
  of them goes back where it sat: above the key right below it; above a `# key:` the merge
  commented out; right after the node that ends just above it (`users: []` + commented
  examples, a list); else above the next key. A block that is only `# key: ...` next to the
  owner's real `key:` is a leftover copy of the default and is dropped (`NOTE dropped`).
  Blocks that fit none of these are reported as `own comment not re-placed`: place by hand.
- **Keys the owner commented out stay commented out.** When upstream sets a key the owner's
  file lacks, and the owner's file has its own `# <key>:` comment in the same block, the
  merge comments the key out too (`NOTE ... commented out`). For image tags, and when the
  owner's value is an old upstream default, the comment is upstream's current line; otherwise
  it is the owner's own line (`# repository: bitnamilegacy/redis` is an alternative they
  noted, not a stale default). The key was unset before, so the render cannot change.
- **Image versions are left to the chart.** Renovate bumps any version it finds next to an
  image repository, which can move an image past what the chart supports. So every
  `tag:`/`digest:` the owner did not customize that holds a version (a digit) or a digest is
  commented out (`NOTE image versions left to the chart`). `latest`, `""` and `null` stay
  as upstream has them: Renovate cannot bump them, and the diff to upstream stays minimal.
  Render-neutral: an absent key takes the chart's default, the same value.
- **Upstream examples under a customized key go.** The commented example below a key upstream
  leaves empty (`resources: {}` + `# requests:`) is replaced along with the value, and an
  example the owner deleted from their file does not come back. `##` and `# --` doc lines stay.
- **New keys go where upstream shows them.** A key upstream only has as a commented example
  (`# hostname: rancher.my.org`) replaces that line. A new child keeps its place relative to
  the upstream comments that follow it in the owner's file.
- **verify** renders the target chart with the old file and with the new one. Helm merges a
  values file over the chart defaults, so the two renders are identical *except* where a
  full copy had frozen an old default that upstream has since changed. Every difference must
  be explained by the analysis' "changed defaults" list.

## Workflow per app

### 0. Major bump pending? Check it first

When a Renovate PR bumps a chart major (or the owner asks what to check before merging):

1. Read the release notes in the PR (`env -u GH_TOKEN gh pr view <n> --json body`) and the
   project's migration/upgrade guide (`gh api -H 'Accept: application/vnd.github.raw'
   repos/<owner>/<repo>/contents/<path>?ref=<tag>`). List every `!` / BREAKING item.
2. Check each one against the repo (`grep` apps/ and `../homelab-charts`) and the cluster,
   read only: CRD `status.storedVersions` and served versions, deprecated API requests
   (`kubectl get --raw /metrics | grep apiserver_requested_deprecated_apis`), finalizers,
   RBAC bindings the change affects, metrics the app's PrometheusRules use.
3. `render-diff <app> --from <old> --to <new>` to see what actually changes in the cluster.
4. Report: each breaking item → affects us or not, with the evidence.

### 1. Sync

1. `analyze <app>`. Read it before merging:
   - **Customized keys whose upstream default changed or was removed**: check the new
     default/template; a removed key may have been renamed (search the target values).
   - **Not in upstream values**: decide per key (usually stale); keep one only on evidence
     that a template reads it.
   - **Your own comment lines**: the merge re-places them (see above); check the ones it
     reports as not re-placed, and skim the diff for the rest.
   - **full copy vs overrides only**: an overrides-only file is not the owner's convention;
     ask whether to convert it before syncing. A **trimmed** file is a third kind: the owner
     deliberately keeps only what one mode of the chart uses (loki: single-binary only, the
     other components dropped). Sync it with `merge --trimmed`: every key the file has is
     synced in full, blocks it doesn't have stay out at any depth, new keys come in only under
     sections kept whole. Apps synced this way: **loki**.
2. `merge <app> --write`, then fix any `NOTE manual:` / `CHECK` lines by hand.
3. `verify <app>`. The render must be IDENTICAL, or differ only where the analysis listed a
   changed default. Explain each difference to the owner (it is a real behavior change the
   sync brings in).
4. Hand back: what moved (base → target, number of customizations kept, keys dropped and
   why, default changes the owner now gets), plus a suggested commit message. The owner
   reviews and commits.

### 2. Review (after the owner committed the sync)

Go through every customization with `references/review-checklist.md`, using live data
(rendered manifests, Prometheus usage, cluster state) rather than opinion. Then screen the
keys upstream added since the base (`analyze` counts them; `new-keys <app> --values-ref <sync commit>^`
lists them with their doc comments) for features worth turning on here (checklist section 13). Present the
findings in a table: setting → finding → evidence → recommendation, most important first,
plus what you checked and would leave as is. Ask which to fix. Edit only those, re-run
`verify` (expect exactly the intended render changes) and hand back with a commit message.

### 3. Track progress

Multi-app runs keep a checklist (one line per app: chart, base → target, sync/review status)
outside the repo, in auto-memory (`values-review-todo`); the owner doesn't want it committed.
Update it as each step lands.

## Rendering notes

- The tool renders with `helm template` and the live cluster's kube version and API versions
  (cached in `${CVS_WORK}/cluster.json`, delete it after a k3s upgrade), like ArgoCD does.
- Kustomize-over-chart apps (`apps/metallb`, `apps/rancher`) are rendered straight from the
  chart with the `valuesFile`, release name and namespace of `kustomization.yaml`; their
  `patches:` are not applied, which is fine for a values sync. Never run
  `kustomize build --enable-helm` inside the repo (it drops the chart into apps/<name>/charts/).
- Hand-run shell is zsh: no word splitting of `${VAR}`; pass helm flags as an array.

## Tests

`tests/` holds offline tests (no helm, cluster or network; needs `yq` and `git`): fixtures for
the merge, unit tests for the sync, and the PR script against a local git remote. Run in CI by `.github/workflows/chart-values-sync-tests.yml` on every change
under this skill:

```bash
python3 -m unittest discover -s .claude/skills/chart-values-sync/tests
```

Each `tests/fixtures/<case>/` holds `base.yaml`, `target.yaml`, `mine.yaml` and the reviewed
`expected.yaml` (optional `notes.txt`, `templates.txt`). **When a merge goes wrong on a real
app, add a minimal fixture that reproduces it before fixing `cvs.py`**, then regenerate with
`CVS_UPDATE_GOLDEN=1` and review every changed `expected.yaml`. Also re-run the merge of the
apps already synced (`--values-ref <sync commit>^ --target <version>`) and compare with the
committed result.

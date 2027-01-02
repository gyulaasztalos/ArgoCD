# GitHub setup

What is configured by hand on GitHub for this repository. None of it is stored in Git, so
it has to be repeated when the repository is recreated or copied.

- [Repository settings](#repository-settings)
- [Branch protection](#branch-protection)
- [Renovate](#renovate)
- [GitHub App for the values sync](#github-app-for-the-values-sync)

## Repository settings

| Where (Settings → …) | Setting | Value | Why |
|---|---|---|---|
| General → Pull Requests | Automatically delete head branches | on | Renovate and the values sync reuse branch names |
| Actions → General → Workflow permissions | Default token permissions | Read repository contents | A workflow asks for more where it needs it |
| Actions → General → Workflow permissions | Allow GitHub Actions to create and approve pull requests | off | The values sync uses its own app instead |

## Branch protection

Two rulesets for `main` (Settings → Rules → Rulesets):

| Ruleset | Rules | Bypass |
|---|---|---|
| Restrict deletions, Block force pushes | as the name says | nobody |
| Require status checks to pass | `lint`, `pluto-scan`, `do-not-merge` | Repository admin, always |

- GitHub offers a check for selection only after it has run once, so open a first pull
  request before creating the second ruleset.
- Leave "Require branches to be up to date before merging" **off**. With it on, every merge
  makes all other Renovate pull requests outdated, and they merge one by one over hours.
- The admin bypass is what allows pushing to `main` directly.
- `do-not-merge` is also a label. Create it (Issues → Labels): Renovate puts it on pull
  requests that must not be merged as they are, and the check then fails.

## Renovate

The hosted Renovate app by Mend. Install it from the GitHub Marketplace and give it
access to this repository. It needs no secret; everything else is in [`renovate.json`](../renovate.json).

## GitHub App for the values sync

[`values-sync.yml`](../.github/workflows/values-sync.yml) opens a pull request when a chart
update leaves an app's `values.yaml` behind. It does so as a GitHub App, because GitHub
holds back the checks of a pull request opened with the built-in job token until someone
clicks "Approve workflows to run".

### 1. Create the app

Your profile picture → Settings → Developer settings → GitHub Apps → **New GitHub App**:

| Field | Value |
|---|---|
| GitHub App name | anything unique, e.g. `<user>-values-sync`; it is shown as the author |
| Homepage URL | the address of this repository |
| Webhook → Active | unticked |
| Repository permissions → Contents | Read and write |
| Repository permissions → Pull requests | Read and write |
| Where can this GitHub App be installed? | Only on this account |

Leave everything else as it is. "Metadata: Read-only" is added by GitHub.

### 2. Create its key

On the app's page:

1. Note the **Client ID** (not the App ID).
2. Private keys → **Generate a private key**. The browser downloads a `.pem` file.

### 3. Install the app

On the app's page: Install App → your account → **Only select repositories** → this
repository.

### 4. Give the workflow access

In this repository, Settings → Secrets and variables → Actions:

| Tab | Name | Value |
|---|---|---|
| Variables | `VALUES_SYNC_CLIENT_ID` | the Client ID |
| Secrets | `VALUES_SYNC_PRIVATE_KEY` | the whole content of the `.pem` file, including the `BEGIN` and `END` lines |

Save the key in 1Password, then delete the downloaded file.

### 5. Test it

```bash
gh workflow run values-sync.yml
```

The run passes when the login works, also when there is nothing to sync. The step "Get the
app's token" is the one that fails on a setup mistake:

| What it says | Cause |
|---|---|
| `The 'client-id' … input must be set to a non-empty string` | the variable is missing or its name is misspelled |
| `The 'private-key' input must be set to a non-empty string` | the secret is missing or its name is misspelled |
| an error about decoding or reading the key | the `.pem` content is incomplete |
| `Not Found` | the app is not installed on this repository |
| permissions that are not granted | the app lacks write access to Contents or Pull requests. After changing that, accept the new permissions under Settings → Applications → Installed GitHub Apps → the app |

### Replacing the key

App keys don't expire. To replace one, for example after a leak: generate a second key,
update the secret, run the workflow once, then delete the old key on the app's page.
Deleting the old key first stops the sync until the secret is updated.

### Replacing the app

The workflow never touches a sync branch that somebody else committed to, and the old app
counts as somebody else. Merge or close the open `values-sync/*` pull requests before
switching to a new app.

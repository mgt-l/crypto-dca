---
name: release
description: Prepare a crypto-dca release. Use when drafting release notes, bumping the package version, or creating a GitHub release for this repository.
---

# Release crypto-dca

Read `AGENTS.md` first. Its rules take precedence over this skill.

Publishing a GitHub release uploads the package to PyPI and cannot be undone.
Prepare the release up to the draft, then stop: only a maintainer publishes it.

## Before you start

- Drafting notes changes nothing and needs no approval. Ask before each of
  these unless the user already approved it: commit, push, pull request, merge,
  and draft release.
- Merge all intended changes to `main` first.
- Check the date and result of the last weekly dependency check with
  `gh run list --workflow dependencies.yml --limit 1`. GitHub stops the schedule
  after 60 days without repository activity.
- Choose the version from the changes since the last release:
  - **Patch:** fixes only.
  - **Minor:** new or changed behavior that works with existing strategy files.
  - **Major:** existing strategy files, commands or Python code need changes.

Use these variables in the commands below. Set them again in every new shell:

```bash
git fetch origin main --tags
release_tag="vX.Y.Z"
previous_tag="$(git describe --tags --abbrev=0 --match 'v[0-9]*' origin/main)"
notes_dir="${TMPDIR:-/tmp}/crypto-dca-release-${release_tag}"  # outside the repository
mkdir -p "${notes_dir}"
```

Check that the tag does not exist yet:

```bash
git ls-remote --tags origin "${release_tag}"
```

## 1. Write the release notes

Read what changed, not only the pull request titles:

```bash
git log --oneline "${previous_tag}..origin/main"
git diff "${previous_tag}" origin/main -- src/ pyproject.toml README.md examples/
```

Look for renamed, removed or newly required strategy fields, changed defaults,
order behavior, command options, Python API, supported Python versions and
dependencies.

Write the header to `${notes_dir}/header.md`:

```markdown
One or two sentences on what this release changes for users.

## Highlights

- **Area:** what users will notice, and why it matters (#PR).

## Upgrade steps

- What changed (#PR), and exactly what users need to do.

## Update

`python -m pip install --upgrade --upgrade-strategy eager crypto-dca` or `uv tool upgrade crypto-dca`
```

- Write for people who use the tool. Leave changes that only affect
  contributors to the generated list.
- Always mention changes to how orders are placed, sized or checked.
- Leave out "Upgrade steps" if users need to do nothing.
- The notes are public. Use generic coins and amounts, and never include
  personal strategies, balances or account details.
- Do not keep a separate `CHANGELOG.md`.

GitHub adds the list of merged pull requests below the header. Preview it:

```bash
gh api -X POST repos/mgt-l/crypto-dca/releases/generate-notes \
  -f tag_name="${release_tag}" -f target_commitish=main \
  -f previous_tag_name="${previous_tag}" --jq .body
```

Show the user the header and the list, and wait for their review.

## 2. Update the version

`main` changes only through pull requests, so create a branch from
`origin/main`, for example `release-X.Y.Z`. Set the version in both
`pyproject.toml` and `src/crypto_dca/__init__.py`, and run the checks listed in
`AGENTS.md`. Open a pull request titled `Release vX.Y.Z`.

## 3. Create the draft

After the version pull request is merged, find the release commit and check that
its tests passed:

```bash
git fetch origin main
release_commit="$(git rev-parse origin/main)"
git show "${release_commit}:pyproject.toml" | grep '^version'
git show "${release_commit}:src/crypto_dca/__init__.py" | grep '__version__ ='
gh run list --commit "${release_commit}" --workflow tests.yml --json url,status,conclusion
```

If `main` contains changes that the notes do not cover, update the notes and
have them reviewed again. Check with `gh release list` that no draft exists for
this version; if one does, update it with `gh release edit`. Otherwise, create
the draft:

```bash
gh release create "${release_tag}" --draft \
  --title "${release_tag}" \
  --target "${release_commit}" \
  --notes-start-tag "${previous_tag}" --generate-notes \
  --notes-file "${notes_dir}/header.md"
```

Do not create or push the tag yourself. GitHub creates it when the release is
published.

## 4. Hand over to the maintainer

Give the maintainer the draft link and these steps:

1. Check the notes, tag and target commit, then publish the release.
2. Approve the `pypi` deployment in the Publish workflow. It first checks that
   the tag matches both version numbers, and runs the tests.

Once it has finished, confirm the result:

```bash
gh release view "${release_tag}" --json url,isDraft,targetCommitish
gh run list --workflow publish.yml --limit 1
python -m pip index versions crypto-dca
```

If publishing fails, report the error and stop. PyPI never accepts the same
file twice, so a faulty published version needs a new version number.

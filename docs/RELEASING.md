# Releasing platen-document 0.2.0

Manual, owner-only steps. Nothing here is automated by agents: pushing, tagging,
dispatching the workflow and PyPI actions are done by the owner.

> **pdfnest-worker stays on 0.1.11.** The production worker pins
> `platen-document==0.1.11` from PyPI. Do not change that pin as part of this
> release. Bump the worker in a separate change, after 0.2.0 is on PyPI and the
> worker's own tests pass against it. 0.2.0 also changes the licence to
> AGPL-3.0-or-later, so check the worker's licence position before bumping.

## 0. Before you start: the release workflow only authorises 0.1.11

`.github/workflows/release.yml` deliberately allow-lists one version. Both gate
scripts fail closed unless the version is exactly `0.1.11`, and
`tests/test_release_workflow_security.py` asserts that `0.2.0` is rejected. With
`pyproject.toml` at `0.2.0`, a dispatch fails in the preflight step and publishes
nothing. The workflow allow-list and that test must be updated together, in a
reviewed change on `main`, before step 4. Either:

- (a) move the allow-list to one workflow-level constant (for example
  `env: AUTHORIZED_SDK_VERSION: "0.2.0"`) that both gate scripts and the
  manifest step read, and make the test read that constant instead of literal
  `0.1.11`; or
- (b) replace the literal `0.1.11` with `0.2.0` in the workflow and the test.

Deriving the version from `pyproject.toml` alone would remove the deliberate
"exact version must be authorised in the workflow" check, so it is not
recommended. As of this branch the workflow still says `0.1.11`.

## 1. Merge the PRs in order

Each branch is stacked on the previous one:

1. `feat/ocr-tesserocr-engine` (bundled tesserocr engine, TSV fix)
2. `feat/pd-open-facade` (`pd.open` / `pd.convert`, CLI `convert`)
3. `feat/pd-mixed-searchable` (PyMuPDF `<2` cap, mixed-document searchable PDFs)
4. The release-workflow allow-list change from step 0 (its own PR, or part of 5)
5. `chore/release-0.2.0` (version 0.2.0, changelog, this file)

Use merge commits, or rebase each later branch onto `main` after a squash merge.
Otherwise every later PR repeats the earlier commits. Wait for **SDK CI**
("Test and Qualify Distributions") to pass on every PR.

## 2. Verify `main` after the last merge

```bash
git switch main && git pull --ff-only
grep -n '^version' pyproject.toml          # version = "0.2.0"
grep -n 'pymupdf' pyproject.toml           # "pymupdf>=1.28.0,<2"
python -m venv /tmp/pd-main && /tmp/pd-main/bin/pip install -e ".[dev]"
/tmp/pd-main/bin/python -m pytest -q       # full suite green
rm -rf /tmp/pd-main
```

Also check that SDK CI succeeded on the merge commit of `main` itself, not only
on the PR. The release gate looks for a successful CI run for the exact `main`
commit, no older than 30 days, with the steps "Select the version-required raster
admission suite" and "Qualify a clean installed wheel" succeeding and "Run raster
security tests against the accepted candidate wheel" skipped.

## 3. Tag the reviewed commit

The workflow requires the tag `v0.2.0` to exist already and to point at the exact
`main` commit you will release:

```bash
git rev-parse main                  # the reviewed commit, 40 hex characters
git tag -a v0.2.0 -m "platen-document 0.2.0" <reviewed-commit>
git push origin v0.2.0
```

## 4. Dispatch the release workflow

GitHub → Actions → **Release** → *Run workflow* on branch `main`, with
`version` = `0.2.0` and `reviewed_commit` = the 40-character commit from step 3.
Only the owner account may dispatch or re-run it.

The `build` job re-checks everything before anything is uploaded:
- the dispatch identity;
- that `pyproject.toml` (local and on GitHub) says `0.2.0`;
- that `main` still points at the reviewed commit and the tag targets it;
- the CI evidence;
- that PyPI returns 404 for 0.2.0.

It then runs the full test suite, builds and `twine check`s the wheel and
sdist, qualifies the installed wheel in a clean venv, and uploads a
hash-manifested bundle.

The `publish` job runs in the `pypi` environment. It re-validates the same facts
and the bundle hashes, then uploads with PyPI **Trusted Publishing** (OIDC,
`id-token: write`, attestations on). No API token secret is used.

## 5. Check PyPI

- https://pypi.org/project/platen-document/0.2.0/ exists with one wheel
  (`platen_document-0.2.0-py3-none-any.whl`) and one sdist, plus attestations.
- `curl -s https://pypi.org/pypi/platen-document/json` reports
  `"version": "0.2.0"` and `license_expression` `AGPL-3.0-or-later`.
- The project page renders the README, including the licence section.

## 6. Verify a clean install

```bash
python3.12 -m venv /tmp/pd-check
/tmp/pd-check/bin/pip install --no-cache-dir platen-document==0.2.0
/tmp/pd-check/bin/python -c "import platen_document as pd; print(pd.__version__)"   # 0.2.0
/tmp/pd-check/bin/python -c "import importlib.metadata as m; print(m.version('pymupdf'))"  # 1.x
/tmp/pd-check/bin/platen-document --help
/tmp/pd-check/bin/platen-document doctor
# optional: OCR a scanned PDF without system Tesseract on PATH
env -i HOME="$HOME" PATH=/tmp/pd-check/bin /tmp/pd-check/bin/platen-document convert scan.pdf /tmp/scan.md
rm -rf /tmp/pd-check
```

## 7. Rollback

PyPI files cannot be replaced, and a version number can never be reused.

- If 0.2.0 is broken, **yank** it on PyPI (project → Manage → Releases → 0.2.0
  → Options → Yank) with a short reason. Do **not** delete it. Yanked releases
  stay installable when pinned exactly, but resolvers skip them for ranges.
- Fix the problem on `main` and release **0.2.1** with the same steps.
- Keep the `v0.2.0` tag; don't move or reuse it.
- The worker is unaffected as long as it stays pinned to 0.1.11.

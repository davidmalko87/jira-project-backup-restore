# Contributing

## Development setup

```bash
git clone https://github.com/davidmalko87/jira-project-backup-restore.git
cd jira-project-backup-restore
pip install -e ".[dev]"         # editable install + pytest + ruff
ruff check .                    # lint, as CI runs it
pytest -q                       # tests, as CI runs it
```

After the editable install, the `jira-backup` command runs your working copy; `python main.py` works too.

CI does this on Python 3.10 to 3.15 on Linux, and runs the tests on Windows as well. The lint rules are named in `pyproject.toml` (`[tool.ruff.lint]`), so every version of ruff checks the same ones. The tests need no network and no account: they run whole backups and restores against `tests/fake_jira.py`. Messages to the user are plain ASCII, which a test checks.

---

## Versioning

This project uses [Semantic Versioning](https://semver.org/) (`MAJOR.MINOR.PATCH`):

| Change type | Bump | Example |
|---|---|---|
| Backward-incompatible change | MAJOR | `1.x.x` → `2.0.0` |
| New backward-compatible feature | MINOR | `1.2.x` → `1.3.0` |
| Bug fix or small improvement | PATCH | `1.2.1` → `1.2.2` |

### How to bump the version

The version is stored in **two places that must always match**:

1. **Edit `jira_tool/__init__.py`**:
   ```python
   __version__ = "1.2.2"   # update this line
   ```
   The version is automatically picked up by the interactive menu header and every backup manifest (`tool_version` field in `manifest.json`).

2. **Edit `pyproject.toml`** — the static `version` field sets the version of the package that gets built and published to PyPI:
   ```toml
   version = "1.2.2"   # update this line
   ```

3. **Add an entry to `CHANGELOG.md`** at the top of the file:
   ```markdown
   ## [1.2.2] - YYYY-MM-DD

   ### Fixed
   - Short description of the change.
   ```

All three files must be updated together in the same commit as the change that warrants the bump, and so must the version in the README's sample menu banner. A test fails if they differ.

---

## Publishing a Release

Follow these steps in order every time a new version is ready:

### 1. Bump the version and update docs
- `jira_tool/__init__.py` — update `__version__`
- `pyproject.toml` — update `version` to the same value
- `CHANGELOG.md` — add a new entry at the top
- `README.md` — update the version in the sample menu banner (`Jira Backup & Restore Tool vX.Y.Z`); the badges update automatically from PyPI

### 2. Commit and push
```bash
git add jira_tool/__init__.py pyproject.toml CHANGELOG.md README.md
git commit -m "Bump version to X.Y.Z"
git push
```

### 3. Create a GitHub Release
- Go to **Releases → Create a new release**
- Tag: `vX.Y.Z`
- Title: `vX.Y.Z`
- Body: paste the new section from `CHANGELOG.md`
- Click **Publish release**

### 4. PyPI upload runs automatically
Pushing the `vX.Y.Z` tag (publishing the release creates it) triggers the **Publish to PyPI** workflow (`.github/workflows/publish.yml`). It stops if the tag isn't the version in the code or if lint or a test fails. Otherwise it builds the package and uploads it with PyPI trusted publishing — no API token is needed. Check that the run succeeded under **Actions**.

Do **not** also upload with `twine`: once the workflow has published, PyPI rejects the same version with `File already exists`. Only if the workflow cannot run, upload by hand as a fallback:

```bash
pip install --upgrade build twine
python -m build
python -m twine upload dist/*
```

> The PyPI version badge in the README updates automatically within a few minutes of upload.

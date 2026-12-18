# CI Caching & Cassette Migration Guide

This guide covers storing compressed Rerunner cassettes in CI, running deterministic offline replay + secret audits in GitHub Actions and GitLab CI, and migrating legacy VCR.py / `pytest-recording` YAML cassettes.

---

## 1. Storing & Caching Cassettes (`.zst`, Git LFS, S3/R2)

- **Small / medium test suites (< 10 MB total):** Commit `.jsonl.zst` (Zstandard-compressed) cassettes directly in Git under `tests/cassettes/`. Zstandard typically achieves 5–10x compression on LLM JSON payloads.
- **Large suites (10–250 MB):** Track `*.jsonl.zst` with Git LFS (`git lfs track "*.jsonl.zst"`), or store cassettes in an S3/Cloudflare R2 bucket and configure `RERUNNER_CASSETTE_DIR` + CI cache keys keyed on `hashFiles('tests/cassettes/**')`.
- **Integrity & Security:** Always run `rerunner doctor tests/cassettes/*.jsonl*` before committing or in CI to verify SHA-256 hashes and ensure no API keys or PII leaked.

---

## 2. GitHub Actions Example (Offline Replay + Doctor Audit)

```yaml
name: AI Agent Tests (Offline Replay)
on: [push, pull_request]

jobs:
  agent-tests:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Cache Rerunner cassettes
        uses: actions/cache@v4
        with:
          path: tests/cassettes
          key: cassettes-${{ hashFiles('tests/cassettes/**') }}

      - name: Install dependencies
        run: pip install -e ".[dev]"

      - name: Audit cassette integrity & secrets
        run: rerunner doctor tests/cassettes/*.jsonl* --summary-only

      - name: Run pytest in strict offline replay mode
        run: pytest --rerunner-mode=replay
```

---

## 3. GitLab CI Example

```yaml
agent-tests:
  image: python:3.12-slim
  cache:
    key:
      files:
        - tests/cassettes/**
    paths:
      - tests/cassettes/
  script:
    - pip install -e ".[dev]"
    - rerunner doctor tests/cassettes/*.jsonl* --summary-only
    - pytest --rerunner-mode=replay
```

---

## 4. Migrating from VCR.py / `pytest-recording` YAML

Legacy VCR.py YAML cassettes store HTTP interactions under `interactions:` with `request` (`method`, `uri`, `headers`, `body.string`) and `response` (`status.code`, `headers`, `body.string`). To convert them to Rerunner JSONL:

1. Parse each `interactions[i]` entry from the `.yaml` file.
2. Map each interaction to a `rerunner.models.CassetteEntry` (`entry_type="http"`, `step=i+1`, `RecordedRequest`, `RecordedResponse`) and append via `Cassette(out_path).append(...)` followed by `.save()`.
3. Run `rerunner doctor <out_path>` to scrub any legacy secrets and stamp SHA-256 integrity hashes.

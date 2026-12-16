# Release Build

## Wheel Build

```bash
uv build
```

Or:

```bash
python -m pip install build
python -m build
```

The build process runs the dashboard frontend build and bundles `web/dist/` into the wheel.

## Install Wheel

```bash
uv pip install dist/dojoagents-0.2.13-py3-none-any.whl
```

## OpenAI SDK and artifact validation

The supported range is `openai>=2.8,<3`; uv.lock pins the validated SDK to `2.54.0`. Keep pyproject.toml, requirements.txt and uv.lock aligned. `tests/test_openai_dependency_contract.py` rejects a drift back to 1.x or into unvalidated 3.x.

Service builds install the requirements embedded in wheel METADATA. Editing source or running Docker with `--no-cache` does not rebuild a stale file in dist. Two 0.2.13 artifacts can contain different requirements. Before release, verify `Requires-Dist: openai<3,>=2.8` and the artifact SHA-256.

Run Provider, SSE, tool-call, exception/retry and cancellation tests with the locked SDK. A Python SDK upgrade does not change model names, base_url or credential bindings. Frozen tasks validate runtime versions/fingerprints; use the existing upgrade procedure and never rewrite historical Releases automatically.

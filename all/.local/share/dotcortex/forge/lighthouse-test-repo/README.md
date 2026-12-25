# Caddy Lighthouse test repository

This fixture is the first private test repository for the Forgejo/Woodpecker pilot. Pin the WXT version in `package.json` and commit `package-lock.json` before the first push; the pipeline fails closed while `YOUR_PINNED_WXT_VERSION` or a missing lockfile remains. The pipeline builds one Chromium zip and one Mozilla xpi under `artifacts/` and records their SHA-256 sums.

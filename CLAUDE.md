# Antarctic Forecast Collator — project notes for Claude

**IMPORTANT: this repo is public. Never commit secrets, tokens, or anything private.**

## What this is
Side-by-side model forecasts for Antarctic sites (AMPS, plus ECMWF IFS and AIFS, GFS, ICON, UKMO and others via Open-Meteo) with the latest METAR/TAF, and a verification archive scoring the models against observations. One web page in `app/` serves both the browser version and the SwiftUI iPhone/iPad/Mac app in `ios/`. README.md has the full map of files.

## Commands
- Web version locally: `python3 serve.py`, then open http://localhost:8765 (it proxies METAR/TAF from aviationweather.gov).
- AMPS export: `python amps_export.py latest` (needs the venv: `pip install -r requirements.txt` for `eccodes` and `numpy`).
- Verification: `python verify.py` writes `verification/results.json` and the report tables.
- Mac app: see the Mac Catalyst `xcodebuild` command in README.md.

## Gotchas
- `.github/workflows/harvest.yml` runs every 3 hours and commits to `app/data/` and `archive/`. Always `git pull` before working, `git pull --rebase` before pushing, and don't hand-edit those folders.
- Web and app share `app/`; change the page there.
- AMPS GRIB has no gust or cloud cover fields, and AMPS visibility is estimated from falling snow only. BLSN is a derived risk, not a model output.
- NZFX METARs aren't on the feed, so NZCM is used for its observations.

# VoyageAI live destination discovery integration

## What changed

- Added `backend/india_discovery/` as an independent, source-aware discovery module.
- Added `GET /api/destinations/discover?destination=Jamkhandi&state=Karnataka&radius_m=10000`.
- The endpoint resolves the requested Indian destination with Geoapify, then queries Geoapify Places for tourism, heritage, museums, and natural-place categories.
- Results include provider provenance, locality, optional coordinates, raw category metadata, diagnostics, and explicit verification limitations.
- Deduplication uses provider record IDs and normalized name/coordinate keys.
- Missing keys, provider errors, and unresolved destinations return diagnostics and empty results; the endpoint never invents attractions or coordinates.
- Existing `POST /api/trips/preview`, `/api/destinations`, authentication, and frontend behavior are left in place.

## Configuration

Set `GEOAPIFY_API_KEY` in `backend/.env` (never commit that file). Optional:

```env
VOYAGEAI_GEOAPIFY_BASE_URL=https://api.geoapify.com
VOYAGEAI_DISCOVERY_TIMEOUT=12
```

## Run

From the project root in WSL:

```bash
cd /mnt/e/AI-Travel-Planner
source backend/.venv-linux/bin/activate
uvicorn backend.main:app --reload --host 0.0.0.0 --port 8000
```

Test the endpoint:

```bash
curl "http://127.0.0.1:8000/api/destinations/discover?destination=Jamkhandi&state=Karnataka&radius_m=10000"
```

## Tests

```bash
cd backend
pytest -q test_india_discovery.py
```

## Current limitations

This is the first integrated provider increment, not a nationwide-complete multi-provider system. It currently uses Geoapify geocoding and Places only. It does not claim that provider records prove public access, opening hours, or operating status. Further providers (for example official heritage sources, Wikidata, and licensed media sources) and frontend presentation are later increments. Coverage is limited by upstream data availability.

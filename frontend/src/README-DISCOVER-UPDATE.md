# VoyageAI Discover Page Refresh

This update changes only the Discover hero area and adds its styling. The existing Nature, Culture, Heritage cards and the rest of the application remain in place.

## Files to replace
Copy these complete files into `/mnt/e/AI-Travel-Planner/frontend/src/`:
- `App.jsx`
- `App.css`

Keep `index.css`, `ItineraryMap.jsx`, `ItineraryMap.css`, `.env`, package files, and the backend unchanged.

The new Discover destination field is connected to the existing `destination` React state and sends users to the existing planner section. It does not introduce a new API or fake destination data.

## Run in Ubuntu WSL
```bash
cd /mnt/e/AI-Travel-Planner/frontend
npm run build
npm run dev
```

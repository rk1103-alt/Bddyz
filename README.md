# Chicken House Planner

A Flask MVP for planning a small poultry house in Kenya. Farmers enter flock and
budget details, receive a Gemini-generated plan, then review it later from the
local SQLite database.

## Phase 1 behavior

- Captures breed, layers, roosters, county, chicken type, budget in KES, and
  housing system.
- Uses Gemini to generate a flock summary, specifications, bill of quantities,
  construction steps, and budget note.
- Enforces the 6 m × 4 m (24 m²) baseline, 2.4 m front wall, and 2.1 m back
  wall.
- Accepts only mabati, timber, murram, wire mesh, and nails in the BOQ, and
  checks the line-item arithmetic before saving.
- Includes a separately priced tools and equipment list, and lets farmers
  download each saved plan as a PDF with the summary, specifications, costs,
  and floor plan.
- Draws a dimensioned top-down floor plan with walls, a door, wire-mesh
  ventilation, nesting boxes, and feeders using Matplotlib.
- Saves valid plans in `instance/plans.sqlite3` and their floor plans as
  `static/plans/<project_id>.png`.

The app sends submitted farm details to Google Gemini to generate a plan.
Generated local material prices are estimates, not supplier quotes.

## Run locally

1. Create and activate a virtual environment:

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```
2. Install dependencies:

   ```powershell
   pip install -r requirements.txt
   ```

3. Set your Gemini API key in PowerShell:

   ```powershell
   $env:GEMINI_API_KEY = "your-key"
   ```

4. Start the app:

   ```powershell
   flask --app app run --debug
   ```

Open the local URL printed by Flask. You can also set `SECRET_KEY` before
launching; if omitted, a random development key is generated for that process.

## Tests

```powershell
.venv\Scripts\python -m unittest discover -s tests
```

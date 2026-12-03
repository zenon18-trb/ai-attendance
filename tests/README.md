# Verification

Run `python -m pip install -r requirements.txt pytest httpx` and `python -m pytest -q`.
API tests mock the Supabase repository and authentication verification: they exercise HTTP contracts, pagination, validation, isolation, exports and failure handling without modifying production data.

The browser audit was run with Playwright and axe-core against a local Uvicorn server, with mocked authenticated API fixtures. All seven views were exercised at 1440px and 390px, including pagination, ISO date filtering, authenticated downloads, literal rendering of HTML-like names, modal dismissal, zero-valued settings and theme switching. Real Supabase login, production database migration and physical face recognition require separate deployment verification.

For repeatable browser checks: run `npm install`, `npx playwright install chromium`, start `uvicorn app:app --port 8000`, then `npm run test:browser`. Results are saved to ignored `test-results/`.

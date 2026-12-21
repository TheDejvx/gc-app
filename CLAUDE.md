# GC App – Gentlemen Challenge

## Project
Flask + vanilla JS scoring app for annual 3-klan golf/shooting/dart competition.
- **Live:** https://gc-app-sascheckin.up.railway.app
- **Repo:** https://github.com/TheDejvx/gc-app
- **Local:** `C:\Users\David\Desktop\GC\gc-app\`
- **Run locally:** `python app.py` → http://localhost:5001

## Stack
- Backend: Python/Flask, served with Waitress on Railway
- Frontend: Single-page HTML/JS (templates/index.html), no build step
- Data: MongoDB Atlas (`gc_app` database, `gc_state` collection), fallback to `gc_data.json`
- Deploy: push to `main` → Railway auto-deploys

## GC1 – 2v2 Scramble Feature (2026+)

### Format
- Each klan plays against every other klan (3 matchups: Selander–Norrby, Selander–Lyrinder, Norrby–Lyrinder)
- Each matchup = 2 rounds of 9 holes
- Points per round (as coded in `scrambleRoundResult()`): Win = 2, Draw = 1 each, Loss = 0
- Scramble enabled/disabled per year via toggle (`scramble_enabled` flag in data)

### Course: Nässjö GK
- **The code uses slope 133 / CR 71.2 / par 72 (`NASSJO_GK`) and team HCP `lo×0.35 + hi×0.15` on HCP index, then converted with the slope — the numbers below are the original notes and are out of date.**
- Slope: 121 | Course Rating: 70.7 | Par 18: 72 | Par 9: 36
- For 9-hole rounds: slope = 121, course rating = 35.35 (half of 70.7), par = 36
- Spelhandicap formula: `round(HCP_index × (121 ÷ 113) + (CR − par))`
  - For 18h: `round(hcp × 1.0708 + (70.7 − 72))` = `round(hcp × 1.0708 − 1.3)`
  - For 9h use half CR and half par (same slope): `round(hcp × 1.0708 + (35.35 − 36))`

### SGF 2-Man Scramble Team HCP (confirmed SGF formula)
1. Calculate each player's spelhandicap using Nässjö slope
2. Team HCP = `round(lower_spelHCP × 0.5 + higher_spelHCP × 0.2)`
3. For 9-hole play: use half the team HCP (round to nearest 0.5 or whole)

### Data model additions (per year object)
```json
{
  "scramble_enabled": true,
  "scramble_course": "nassjo_gk",
  "scramble_matches": [
    {
      "id": "selander_norrby",
      "klanA": "selander",
      "klanB": "norrby",
      "playersA": ["David Selander", "Joacim Rustas"],
      "playersB": ["Magnus Norrby", "Christopher Eklund"],
      "rounds": [
        { "scoreA": null, "scoreB": null },
        { "scoreA": null, "scoreB": null }
      ]
    }
  ]
}
```

### UI additions
- Toggle "Aktivera Scramble" (stored per year, hidden if off)
- Scramble section below klan cards: one card per matchup
- Each card: player dropdowns (from klan roster), calculated team HCP, score inputs per round, auto-calculated points
- Scramble points added to klan total in rankings

### Other features (GC1)
- **Auto-save:** debounced (800ms) on every input change — no need to click Spara
- **Create new year:** button copies teams/players/settings, resets all scores
- **Delete year:** only allowed if year has zero manually entered data (all fields null/empty)

## Klaner
- Klan Selander – green (#2e7d32)
- Klan Norrby – blue (#1565c0)
- Klan Lyrinder – red (#b71c1c)

## Accounts, auth and permissions (2026-12)
Same design as StryketBoys (sister app) — read that app's CLAUDE.md "Auth" section for the background.
- **Accounts**: one per player, created by `ensure_fields()` (app.py) the first time a document has no `users`: username = first name with a capital first letter (`David`), starting password = surname with a capital first letter (`Selander`), `must_change_password: true`, `is_admin` for `David` and `Jonas` (`ADMIN_USERNAMES`; Jonas was added later by a once-only migration in `ensure_fields`, marker `migration:admin-jonas` in `_notified`). Admins can make others admin or take it back in Admin → Konton och push (`/api/admin/set-admin`, never your own); the client follows the flag from `state.users` on every load. Login matches the username case-insensitively. Login flow: the login modal opens by itself on the first visit of a browser session when logged out → forced password change → push step ("Slå på pushnotiser"; shown again on later visits until the browser has answered, iPhone needs the app on the home screen first). New players later: Admin → "Spelare utan konto" → Skapa konto. `user.player` links the account to a player's `namn`; a rename through `/api/save` follows into `users` and `bollar`.
- **Tokens**: `itsdangerous` signed bearer token (salt `gc-auth`), carries a fingerprint of the password hash, so a password change/reset logs out old sessions. Secret: `AUTH_SECRET` env var, else generated once and stored in Mongo `gc_meta` (`_id: auth_secret`; deleting it logs everyone out), else gitignored `auth_secret.txt` in file mode.
- **Client**: session in localStorage `gc_session_v1` (30 days). `apiFetch()` adds the header; a 401 clears the session and opens the login. The old shared password in the page is gone.
- **Who may do what** (all checked server-side; the UI only mirrors it via `applyPermissions()`, which disables inputs):
  - Anyone, no login: view everything (`GET /api/data`), minus golf-ID numbers and hidden holes.
  - Logged-in player: hole scores for themselves and their boll (`POST /api/score/hole`), Mat och Dryck (`POST /api/mat`), own push subscription.
  - 4-man scorer (`user.scramble_scorer`, Stefan — not admin): the 4-man scramble scorecard (`/api/score/scramble-hole`, `/scramble-hole-done`, `/scramble-drive`, checked by `_require_scramble_scorer(data, klan)`). **Only for their own klan** — admins too: David enters Selander, Jonas Norrby, Stefan Lyrinder; the scorecard has no klan picker and the grid is editable only for your own klan. Given once by the migration `migration:scramble-stefan` (`SCRAMBLE_SCORER_USERNAMES`), toggled in Admin → Konton ("Får fylla i 4-man", `/api/admin/set-scramble-scorer`). Client: `canScore4man()`.
  - Admin: everything else — `POST /api/save` (whole year), `/api/score/scramble-hole`, `/scramble-hole-done`, `/scramble-drive`, `/api/admin/*` (overview, create-user, reset-password, set-admin, push-broadcast, reveal, bollar, course-holes, new-year).
- **`/api/save` is admin-only and never trusts the client for**: `users`, push data, `_notified`/`_leader`, `bollar`, `holes_revealed`, `mat_och_dryck`, `course.holes`, and per-player `holes`/`slag`/`golf_id`, per-klan `scramble_holes`/`scramble_drives`/`klan_scramble_gross`/`klan_slag`. Those keep the server's copy, so an admin tab left open can't wipe hole scores players entered meanwhile. A save for another `year`, or with a different klan/player layout, is refused with 409.
- All read-modify-writes run under `_data_lock` (several players enter holes at once).
- `/api/login` and `/api/change-password` are throttled: 8 failures per username and per IP in 15 min → 429.
- Security headers (nosniff, no framing, same-origin referrer, `no-store` on /api), 2 MB request cap, Mat och Dryck values are HTML-escaped (`esc()`).

## Hole-by-hole scoring (2027+)
- `player.holes` and `klan.scramble_holes`: 18 entries, int or null. `slag` / `klan_scramble_gross` are derived server-side (sum once all 18 are in, else null) — the existing points formulas are unchanged.
- `course.holes`: `[{par, index}] ×18`, prefilled for Eksjö GK (gul tee) from public scorecards (GolfPass/Hole19) — editable in Admin → "Banans hål". Par decides birdie/eagle.
- **Bollar** (`data.bollar`, list of name lists): default = two cars from the start list per boll (Bil 1+2, 3+4 …, `default_bollar()`, a Python port of `computeStartlista()`); new players not on the start list go into an extra boll. Editable in Admin → "Bollar".
- **Golf tab**: scorecard for your own boll (admin: any boll) with a hole picker, +/− steppers and an 18-hole grid; each change POSTs right away (400 ms debounce per hole). Live leaderboard sorted on net to par (`netToPar()`: strokes − par − handicap strokes per hole, the spelhandicap `_shcp` spread by hole index via `hcpStrokesOnHole()`; a full round gives golf p = 36 − net, before the 20–40 cap), gross to par alongside and the bollar list. 4-Man tab (admins and 4-man scorers enter): a scorecard like the singel one (klan picker, hole picker, steppers, "Nästa hål"/"Runda klar") with "Vems utslag?" chips per hole (`klan.scramble_drives`: 18 × player `namn` or null, `POST /api/score/scramble-drive`, tap again to clear) and the drive count per player against the rule **at least 3 drives per player, more allowed** (`MIN_DRIVES`, `driveStatus()`: shows x/3, who still needs drives, a warning when every remaining hole must go to them and a red warning when it can no longer be reached; client-side only, the server doesn't refuse), also shown on every klan card. A hole with a score can't be left (Nästa hål, ◀/▶, hole picker, Runda klar) before a drive is picked (`s4MissingDrive()`/`blockIfNoDrive()`); a hole without a score can be browsed past; below it the 18-hole grid per klan, and a net livescore per klan at the bottom (`liveScrambleHtml()`, klan spelhandicap `_kslope` spread by index).
- **Hidden holes 15–18**: until the admin reveals them (`holes_revealed`, Admin → "Avslöja"), `public_view()` nulls holes 15–18 and the totals of every player outside the viewer's boll, and of every klan's 4-man scramble except the viewer's own klan. This includes the admin (who is also a player) unless they tick "Visa dolda hål för mig" (`/api/data?reveal=1`, honoured for admins only). Hidden players are marked `_hidden` / `_hidden_played` so the UI can show 🤫.
- New year (`/api/admin/new-year`, moved server-side) archives the year with its holes and bollar and recomputes bollar.

## Push notifications
- VAPID env vars `VAPID_PRIVATE_KEY` / `VAPID_PUBLIC_KEY` / `VAPID_CLAIM_EMAIL` (same format as StryketBoys). Without them every send is skipped and logged ("VAPID keys not configured").
- Subscribing needs a login (unlike StryketBoys) — otherwise anyone could register a browser under someone else's name and receive the boll's hidden-hole pushes. Asked right after login; `ensurePushSubscription()` re-sends an existing subscription on every load/foreground. Service worker served at `/service-worker.js` (root scope).
- Sending (`send_push()`): network part outside the data lock, on a single background worker; dead subscriptions (404/410) pruned; every send logged in `push_log` (last 50, Admin → Push-logg).
- Triggers, each once only via keys in `data._notified` (so corrections don't resend):
  - Birdie / eagle / albatross / hole in one — singel holes and 4-man holes. Singel hole pushes wait until the boll leaves the hole: the scorecard calls `POST /api/score/hole-done` (hole + boll players) on "Nästa hål", the hole picker, ◀/▶, a boll switch, or "Runda klar" on 18; entering a later hole for a player also sends that player's earlier holes (`_hole_pushes`). A finished card's "Inne i klubbhuset" also waits for hole-done. 4-man holes work the same way (`POST /api/score/scramble-hole-done`, `_scramble_hole_pushes`). The 4-man scramble also pushes bogey, dubbelbogey and trippelbogey (+3 or worse, the text gives the real strokes) — `score_label(..., bogeys=True)`; singel holes don't. On holes 15–18 while hidden: only the boll (singel) / only the klan (4-man).
  - Resultat inlagt: player finished 18 holes (no score while hidden), all 4 skytte rounds, dart, a 2v2 round, a klan's 4-man round.
  - Gren klar: golf, 4-man, skytte, dart, 2v2 — with standings (golf/4-man say "avslöjas på prisutdelningen" while hidden).
  - Ny ledare: klan total leader computed on the public view (hidden holes excluded); `_leader[year]`.
  - Reveal: "🏁 Resultatet är avslöjat!" with singel golf top 3.
  - Admin broadcast (Admin → Skicka push, per-person delivery result) and "testnotis till mig".
- First run of this version records everything already true as notified without sending (no burst of old news).

## Maraton tab
Top-level tab next to the years. Sums every archived year plus the current one (what the viewer can see) per player and per klan: golf, skytte, dart (and 4-man / 2v2 for klaner), total, wins, podiums, average. Columns sort on tap. Wins/podiums/last places count finished years only. `NAME_ALIASES` merges one person spelled differently across years (currently "Calle Norelius" → "Calle Norlelius"). "Honorable mentions" are computed from the same data (best/worst round, most birdies, HIO club, biggest jump/drop, most skytte zeros, träskeden …); ties list everyone.

## Datum
`GC_DATES` in templates/index.html holds the planned dates (Thursday–Sunday) for 2027–2031. The header shows the current year's dates with a countdown; the Maraton tab opens with a "Kommande Gentlemen Challenge" list. Add new years there.

## Testing locally
`python app.py` with no `MONGODB_URI` writes users (password hashes) and scores into `gc_data.json` — don't commit that. Copy the repo somewhere else to test.

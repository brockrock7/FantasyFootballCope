# Project handoff

Updated November 29, 2026. This is a compact summary of implementation decisions from the dashboard chat; verify current code and Git status before resuming work.

## Project and publishing

- Repository: `brockrock7/FantasyFootballCope`; working branch `main`.
- Live dashboard: https://brockrock7.github.io/FantasyFootballCope/
- `expected_wins.py` builds the payload and HTML. `index.html` is generated; changing only it is not durable. The publishing workflow rebuilds it from source and current league data.
- `.github/workflows/publish.yml` collects live snapshots, builds, and deploys GitHub Pages. Scheduled runs can add score-history commits. Fetch before publishing and preserve those commits through rebase. Verify workflow success and live content before claiming deployment.
- Update `docs/DASHBOARD_GUIDE.md` with every feature change, including mathematical definitions. Keep Planned Features empty. Preserve research artifacts with related changes.
- Existing unrelated user files must remain untouched and uncommitted. Inspect Git status and stage explicit paths.
- Original restyle backup: remote branch `codex/dashboard-before-restyle-2026-11-05` at `371d2cc`.

## Product decisions

- Preserve colors and fonts. Mobile layouts are compact, desktop layouts expand; bar charts are horizontal. Tables use content-sized columns and internal scrolling where necessary.
- Global team buttons synchronize team selections across charts. `dashboard_state.js` stores selections, chart state, filters, and calculator state in the URL for native history navigation.
- Power rankings now use four recent completed games (or available games if fewer) for recent record and PPG. Weights remain 30% overall record, 30% recent record, 10% overall PPG, 10% recent PPG, 20% quality rating. The quality rating is custom Elo-style, not conventional Elo. Standings retains its separate Last 3 column.
- Acquisition charts start at zero. Positional charts permit negatives only where the selected team's data requires them.
- Matchups use ascending weeks, mirrored starter tables with actual points at the center, and live current-week projections. Completed-week team projection cards are hidden.
- Rosters show mean delta, injury status, and participation-aware score distributions. Bye/nonparticipation weeks are excluded; partial games remain. Distribution popovers use the requested zero-to-50 bounds extended for observed extremes.
- Trade history sums raw points for multi-player trades with red/green shading. Sent portraits are orange; received portraits are blue.

## Trade model and suggestions

- `trade_calculator.js` optimizes weekly legal lineups jointly, including FLEX eligibility, remaining weeks, byes, and unavailable players. Vacant slots use available waiver replacements. Scheduled meetings incorporate the other team's point change into balance values.
- Calculator layout follows the supplied sketch: summary pair above, two projected rosters flanking weekly gains on desktop; compact paired rosters and week controls on phones. Before/After selection persists in the URL.
- `suggested_trades.js` evaluates every single-player exchange, then a bounded heuristic search up to four players per side. It is not exhaustive or guaranteed globally optimal. Results are cached per selected team.
- Single click/tap opens the requested alternate (decoy) view. Double click/tap opens real suggestions. No code prompt; mode is not persisted in URL. Real suggestions require both gains >=0.5 points/week. Decoy suggestions require actual losses of 0.1–3 points/week for both teams, then display `1.12 * abs(loss) + 0.1`. This is intentionally misleading presentation requested by the user, documented in the guide; it does not change the calculator or underlying projections.
- Position filters are exclusionary: every player on both sides must belong to a selected position. Partner filters allow multiple teams; All removes the corresponding restriction.
- Both views reject packages with unnecessary players. Remove each incoming player from the receiving post-trade roster, reoptimize including byes/bench/waiver replacements, and require positive marginal starter points over remaining weeks (>1e-6 tolerance). Tied alternatives and bench-only additions fail; useful bye coverage qualifies. Rejected candidates may seed larger searches but are not displayed.

## Validation and resuming

- Ranking regression tests: `tests/test_league_rankings.py` (four-game cutoff, early weeks, ties, weights, and unchanged standings).
- Trade model: `tests/test_trade_calculator.cjs`; packages/contributions: `tests/test_suggested_packages.cjs`.
- Full generated-dashboard browser checks: `tests/dashboard_browser.cjs`, including `dashboard_revision.cjs`, mobile layout and calculator checks. Uses Playwright/Chrome; `BROWSER_CHANNEL=chrome`.
- On this workstation Node/Python and Playwright have been available under `C:/Users/brock/.cache/codex-runtimes/codex-primary-runtime/dependencies/`; verify locations if unavailable. Set `NODE_PATH` to its `node/node_modules` for Playwright. Use explicit UTF-8 when reading/writing source on Windows.
- Current request: rename the bracket subtab to Playoffs and add live weekly clinch/elimination scenarios below the brackets, then push. The previous four-game power ranking and handoff changes are included because earlier publish attempts were blocked. Verify Git/workflow state for completion.
- `playoff_scenarios.py` enumerates this week’s outcomes from completed records and produces conservative, tiebreak-independent sufficient paths. `playoff_scenarios.js` renders OR/+ alternatives without tie-dependent alternatives or provisional live indicators. Tie outcomes remain in calculations; affected-team win/loss conditions are explicit, and irrelevant own results are labeled. Tests: `tests/test_playoff_scenarios.py` and `tests/playoff_scenarios_browser.cjs`. Full mathematical scope and limitations are in the dashboard guide.

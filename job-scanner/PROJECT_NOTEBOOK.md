# Job Finder — Project Notebook

> Architecture reference. Read this instead of scanning the tree; open a file only when you change it.
> Last updated **2026-08-19** (code state: 642 tests, released as 1.3.0).
> Rules that outlive the code live in `../CLAUDE.md`.

**Read the section you need, not the whole file** (`grep -n "^## " PROJECT_NOTEBOOK.md`, then Read with
`offset`/`limit`). Sections 1–3 are the map; the rest are independent.

| § | Read it before touching |
|---|---|
| 1–2 | anything — what the app is and where code lives |
| 3 | the database, a new column, anything that deletes rows |
| 4 | the scan loop, `/api/ingest`, scheduling, the digest |
| 5 | scoring, prompts, a new gate — **the most re-broken area** |
| 6 | models, API keys, cost, anything that calls a provider |
| 7 | job boards, a new source, "source X returns nothing" |
| 8 | routes, tabs, the Jobs list, application stages |
| 9 | templates, CSS, the AJAX refresh |
| 10 | cover letters, CV editing, PDFs |
| 11 | contacts and outreach |
| 12 | the Chrome extension |
| 13 | tests |
| 14 | packaging, releases, anything Windows |
| 15–16 | conventions, what is deliberately not built |

---

## 1. What it is

Local desktop app on the user's Mac (`127.0.0.1`, single user, no job-board login). Scans job boards on a
schedule, scores every posting against the user's profile cheapest-stage-first, then helps prepare the
application: cover letter, CV adjustments, HR answers, outreach to people at the company.

**Stack:** FastAPI + Jinja2 (server-rendered, no SPA) · aiosqlite · APScheduler · `AsyncOpenAI` (also used
for DeepSeek — same wire format) · httpx · WeasyPrint for PDF (`pydyf==0.11.0`, needs `brew install pango`) ·
vanilla JS. Entry `main.py`; `run-dev.sh` / `run-prod.sh`. Chrome MV3 extension in `../job-scanner-extension/`.

---

## 2. Layout

```
main.py 2064     FastAPI app, all 63 routes           providers.py      endpoints/models per role
config.py        frozen dataclass, built at IMPORT    pipeline.py       application stages
cv_content.py    CV css + cv_to_text()                letter_template.py letterhead + placeholders
paths.py         app_root() / user_data_dir()         extension_health.py what the extension reports
origins.py       who may talk to a server with no password on it
db/models.py     _SCHEMA, _MIGRATIONS, init_db()      db/queries.py 1386  ALL sql lives here
db/conn.py       the ONE way to open the database     db/usage.py       what each model call cost
matcher/  matcher.py (AIMatcher) generate.py (copilot) coverage.py (evidence) prompts/*.txt
          language.py seniority.py residency.py workplace.py audience.py   ← deterministic gates
scheduler/ jobs.py (scan loop, scheduler, digest)  screening.py (what is worth a model call)
scrapers/  base.py (JobListing + strip_html) api_sources.py linkedin_public.py ats.py national.py
           registry/eu_boards.json
scripts/   rescore_lost.py (repairs jobs buried at 0 by a failure)
templates/ base.html (ALL css + shared js) index job_detail profile search_form search_list
           settings statistic
telegram_bot/    digest notifier
```

`config.settings` is a **frozen dataclass built at import time** — set `DB_PATH` env var *before* importing
anything (that is what `tests/conftest.py` does).

---

## 3. Data model (SQLite)

Tables: `jobs · profile · searches · app_settings · cases · contacts · job_assets · model_usage · chats ·
chat_messages`.
**Columns are in `db/models.py`, each with a comment saying why it exists** — read them there rather than from a
copy that goes stale. What follows is only what the column names do not tell you.

**Two dedup layers.** `UNIQUE(source, external_id)` catches the same posting id. `dedup_key` catches the same
job re-posted under a new id — the common case (one opening advertised per city; the real DB had one job 17×).
`queries.dedup_key(title, company)` = de-accented, lowercased, punctuation-stripped `company|title` with
`(m/w/d)` asides removed. **Location is deliberately not in the key.** Returns `''` if either half is missing —
never dedup on title alone. Enforced in `insert_job` (covers `/api/ingest`) and pre-checked by
`duplicate_exists()` in the scan loop so a duplicate costs no tokens. `backfill_dedup_keys()` +
`purge_duplicates()` run once from `lifespan`; purge keeps applied/saved/pinned first, then highest score,
then oldest, and **never deletes a row the user acted on**.

**`profile`** and **`app_settings`** hold exactly one row each. In `profile`, `cv_html` is the single source of
truth and `resume_text` is derived from it via `cv_to_text()`; `cv_original_html` is the pristine baseline for
the compare view, never touched by per-bullet edits. **No default CV** — without an upload, CV features show an
"upload your CV" state. In `app_settings`, `copilot_min_score` (60) is the "To review" threshold, and
`scan_interval_minutes`/`openai_model` are legacy (always 0 / the fast model).

`searches.source` is a **CSV**, so one search can hit several boards. `job_assets` is a per-job key/value store
for generated text — anything not in `gen.KINDS` lives there without becoming a UI tab.

**`jobs.search_id`** (26 Oct 2026) is the search that found the job, so scoring can read that search's
`years_experience` / `years_margin` (§5). **Load a job for scoring through `get_job` / `get_new_jobs`**: both
select via `_JOB_WITH_SEARCH`, a LEFT JOIN adding `search_years` and `search_years_margin`. A `SELECT * FROM
jobs` hands the matcher a job with no years and the gate goes quietly off. NULL for extension jobs (it scans
its own URLs, not the app's searches) and for everything stored before the column; a job found again by a
second search is a duplicate and keeps its first finder.

**`model_usage`** (`db/usage.py`) is the only record of what the models charged: four numbers per call —
stage, model, prompt, cached, completion — written after the answer arrives and never allowed to raise. Read by
`/statistic`. Everything anyone said about cost before 18 Aug 2026 was arithmetic over measured prompts.

**Open the database through `db/conn.py`, never `aiosqlite.connect` directly.** It carries the 15-second busy
timeout, and `apply_pragmas()` puts the file in **WAL** at startup — a scan writing while the page polls
`/api/scan-status` is the normal state of this app, and under the default journal one of them loses. That cost
a whole LinkedIn search on 18 Aug 2026. `tests/test_db_locking.py` fails if a raw connect reappears.

**Migrations:** append `(table, column, decl)` to `_MIGRATIONS` in `db/models.py`; `_ensure_column` ALTERs on
startup. **Never rewrite an existing table.**

---

## 4. Scan pipeline — `scheduler/jobs.py` + `scheduler/screening.py`

Streaming: per enabled search, cards are fetched one at a time and stored immediately so results appear
progressively. Two roads lead in — the scheduled scan of public sources, and the extension posting what it read
in the user's own LinkedIn session (`/api/ingest`).

**`scheduler/screening.py` owns the policy for both roads; each caller keeps its own plumbing.** They used to
carry separate copies of this decision and drifted: the free gates and the batched title screen were added to
the scan only, and the extension path kept paying full price for 56% of jobs. What differs (a `JobListing` vs a
stored row) is real; what must never differ is which jobs are screened out.

Per card:
1. **Dedup** — id, then fingerprint. Never spend tokens on a known job.
2. **`free_reject()`** — seniority / office-abroad / residency, all in code, **zero cost**. These gates used to
   run at the *end* of scoring: on a real DB, 1273 of 5886 jobs reached a verdict the code already held.
3. **`title_screen_batch`** — 10 titles per call (`matcher.BATCH_SIZE`). Not plausible ⇒ stored with score ≤39,
   "Screened out on title", no description fetch.
4. **Description** (inline for API sources, `fetch_job_detail` for LinkedIn) + language gate.
5. **`quick_score`** — instructions + CV + description truncated to `_QUICK_DESC_CHARS=4500`. Sets `scored_at`.
   The CV (`AIMatcher(cv_text=…)`, from `scheduler.jobs.scan_cv()`) also reaches the title screen; see §5.
6. **`advanced`** — on demand only, adds CV + case bank → strengths/weaknesses, may move the score. The page
   runs it as two parallel halves so the verdict paints first: `POST /jobs/{id}/advanced/verdict` (returns the
   rendered `partials/_proscons.html`) and `POST /jobs/{id}/advanced/coverage` (returns JSON: legend,
   highlighted body, digest). `POST /jobs/{id}/advanced` is the combined **no-JS fallback**. See §6.

`_REQUEST_TIMEOUT=18.0`, `_MAX_RETRIES=4`. **Every stage degrades gracefully** — an API/parse error returns a
safe result and the job is still saved (score 0 + "Scoring failed — check OpenAI at /api/diag") rather than
vanishing. `_require_content()` raises a *named* error when a reasoning model spends its whole budget thinking
and writes nothing, instead of looking like an empty answer.

**Scan state** (module globals): `is_scanning()`, `get_scan_progress() -> (done, total)`.
`request_stop()` sets the event **and cancels the task**, so a hung network call stops instantly.

**Scheduling:** `parse_scan_times` / `parse_scan_days` → one CronTrigger per time. ⚠️ `configure_scan_jobs`
removes only `scan_at_*` jobs (12 Nov 2026): the scheduler also holds `companies_auto` (§7), and the old
`remove_all_jobs()` switched that off unseen every time Settings were saved.
**Fixed-interval scanning was removed** — a schedule with no UI is invisible background behaviour.
**No times set ⇒ no automatic scans**, only "Scan now". The extension obeys the same schedule via
`GET /api/scan-schedule`. `scan_timezone` (empty = the machine's clock) is resolved by
`resolve_timezone()`, which **falls back rather than raising** — an unknown zone must cost a surprising
hour, never the whole schedule. A name that will not resolve is not stored in the first place.

**Telegram digest:** `DIGEST_MIN_SCORE=80`, `MIN_DIGEST_JOBS=5`. The extension posts a batch every few seconds
and each batch runs the pipeline, so without that floor the phone gets one message per job.

---

## 5. Deterministic gates — "the model judges, the code decides"

The model is asked for a score *as if every hard constraint were satisfied*; `blocker` + `blocker_reason` come
back separately and `_apply_blocker()` caps at 25. Only **location/workplace, language, seniority, residency**
are hard. Role type, industry, tools, salary, work authorization are graded — they subtract points.

Each gate reads the user's **own instructions** and blocks nothing when the rule is unstated. **Nothing personal
belongs in a prompt or in code** — no thresholds, no country lists tied to this user.

| Module | Blocks on | The trap it is built around |
|---|---|---|
| `language.py` | **two halves.** `violates`: posting WRITTEN in a language the user did not list (stopword detection, 18 langs + Cyrillic; ≥40 words, ≥5 hits, 1.5× edge over English, else `None`). `required_language_missing`: English posting that DEMANDS a working language they lack ("fluent Hungarian required") — capitalised proper-noun match + a requirement cue, minus a "plus" cue. Both short-circuit **before** the quick API call (score 15) and cap the deep verdict at 25. `blocker(text, codes)` is both halves against a set of codes (the Companies page's languages); `detect_short` reads a register purpose too short for `detect`; `cv_languages` reads the CV's languages section. |
| `seniority.py` | title claims a level under the user's **Reject** heading | parenthetical asides stripped ("PM (Senior Stakeholders)" is not senior); "Lead Generation" is not a level. `required_years` must sit within 40 chars of "experience" and exclude company claims ("7 years on the market") — ⚠️ keep that exclusion list NARROW, an earlier one ate "We need 5+ years of experience". |
| `residency.py` | remote job that still demands you *live* somewhere | "a company based in Switzerland" ≠ "a candidate based in Switzerland" — patterns anchor on the person hired. A region is not a residency: "remote within Europe" does not make you a Swiss resident. Soft cap 55. |
| `workplace.py` | office requirement buried in the body | "United Kingdom (Remote)" with a hybrid model 3000 chars down. Of nine live matches for "hybrid", **seven** were methodology ("Agile, Waterfall, or hybrid"), travel, a gym, or an option the candidate may decline — hence the veto regexes and the ±130-char context window. |
| `screening.office_abroad` | Hybrid/on-site in a country the user does not live in | the card's chip and its location were never compared. Returns None on anything unknown. |
| `seniority.years_shortfall` | advert's `required_years` exceeds the search's `years_experience` by more than its `years_margin` | **soft cap 55** (`_YEARS_CAP`), the user's choice over 25: ads ask 5+ and hire 3. Off when the search states no years. The model is told the figure and told NOT to block or mark down for it, or jobs inside the margin get marked down anyway; the code adds the red flag / weakness that explains the cap. |

Each gate also writes a line into `_vacancy_block` (`Description language:`, `Title seniority:`,
`Experience required:`, `Candidate experience:`, `Office requirement in the body:`) so the model's own summary
agrees with the code.

⚠️ **A required language is not the same as the advert's language — the model will NOT catch it** (26 Aug
2026). Because the score is "as if every constraint were satisfied" and the model's only language blocker is a
posting *written* in a foreign tongue, an English advert that requires Hungarian sailed through the model at
**85%**: `blocker=false` (the text is English), so `_apply_blocker` never capped it, and `violates` saw
English. Both levers were blind to the *requirement*. The fix is deterministic, not a prompt tweak:
`language.required_language_missing`, wired into `quick_score` and `_verdict_from_data`. If you ever find a
blocker the model "should have caught", assume it will not and gate it in code — that is the whole point of
this section.

⚠️ **The scanning stages read the CV** (28 Oct 2026). Before, the title screen and quick score had only the
instructions — and on 22 real adverts with EMPTY instructions every one scored 80–100, accountants and inside
sales included. Now `AIMatcher(cv_text=…)` adds a `=== CANDIDATE CV` block after the instructions in the SYSTEM
message (cached prefix, ~1 100 tokens for a two-page CV); `scan_cv()` is the one source, and a structural test
fails if a scanning `AIMatcher(...)` is built without `cv_text`. **Never fold the CV into `instructions`**: the
gates parse those for languages and countries. The prompt treats the CV as evidence of what they have done,
never as a rule. Same 22 adverts with the CV: 13 in To review instead of 22, wrong-field roles at 10–30,
leadership/AI roles 85–95, a role in another city ~55–65 (soft). **3.1 Flash-Lite still turned the CV's city
into `blocker=true`** despite the prompt saying not to, so `_apply_blocker` now **ignores a model blocker when
the instructions are empty** — no rule was stated, none can be broken. With any instructions it caps as before.

⚠️ **Do not re-add a code-side seniority *verifier*.** One was built and removed the same day; it rested on the
belief the model confabulated a "ceiling of 4 years" — the user's instructions literally say that. The cure is a
capable model reading tiered instructions, not a second dumber opinion in Python.
The years gate (26 Oct 2026) is **not** that verifier: it never checks the model's claims. It compares two
numbers people wrote down — the advert's requirement and the years the user entered on the search — the way the
language gate compares the advert against the user's languages. Measured live the same day: asked to count
years off the CV, 3.5 Flash-Lite read eight years as short of "5+". Given the search's figure, a 7+ advert
against 4 years came back at 55 with the gap stated, and a 5+ advert inside the 1-year margin scored 95. The
model still echoes the gap as a second weakness despite the prompt — cosmetic, left alone.

⚠️ **`gpt-4o-mini` cannot do graded scoring — measured.** It zeroes anything it flags, so the softening is wasted
and four prompt rewrites did not fix it. Same jobs, same prompt: a mid-level PM asking 3 years scored 0 on
4o-mini and 50 on gpt-4.1-mini. The tell-tale signature was a live DB with 2180 jobs at 0–29, six above 60, and
**nothing in 30–59**. The fast model must be gpt-4.1-mini or better.

---

## 6. Providers — `providers.py`

Everything speaks the OpenAI wire format, so a provider is a base URL, a key and a model list. **Two roles, not
two models:**

- **SCAN** (`ai_provider`) — title screen, quick score. Thousands of calls; the answer is a
  number. Priced on cached input tokens.
- **WRITE** (`writer_provider`, defaults to **openai**) — cover letters, CV rewrites, HR answers, outreach,
  **and the advanced check** (`_ROLE_OF_STAGE["deep"] == WRITE`). A handful of calls a person waits for; the
  advanced check moved here when DeepSeek's reasoning ate its whole budget and it belongs where latency
  counts, not price.

Chosen independently in Settings, **service first and its models underneath** — a model list means nothing
until you know whose it is, and the page once read backwards. `Provider.leaves_eu` carries the warning, so it
is a property of the service and not of the template; both roles warn separately, because scanning sends
descriptions and writing sends the CV. One key when both roles share a provider.

**Three services** (28 Sep 2026): OpenAI (SDK default endpoint), DeepSeek, and **Google Gemini** through
Google's OpenAI-compatible endpoint (`generativelanguage.googleapis.com/v1beta/openai/`, key column
`gemini_api_key`, `leaves_eu=True` — only Vertex AI is EU-resident). Adding a service is one `Provider` entry
plus one `_MIGRATIONS` key column; storage, Settings and the model switcher are generic.

⚠️ **Only offer models that can scan with thinking down.** The scanning stages send `no_reasoning`
(`reasoning_effort: none`) on every job, and the model lists are shared by both roles. Gemini 2.5 **Pro** cannot
stop thinking and answers that with a 400 — offered as a scan model it would fail a whole day's scan. That is
why Gemini lists Flash-Lite and Flash only; `tests/test_providers.py` fails if a "pro" model is added.
Gemini prices checked against the live list 28 Sep 2026 (cache hit = a tenth of input; the from-memory draft
said a quarter).

**Per-model thinking floor** (26 Oct 2026). `Provider.least_reasoning` maps a model that cannot stop thinking to
the least it accepts; `providers.no_reasoning(settings, role)` resolves it against the role's model. The three
places a scanning client is built (`main._ai`, `scheduler.jobs._ai`, `scripts/rescore_lost.py`) all call it —
never `provider.no_reasoning` directly, or 3.5 Flash-Lite 400s in that path; a test guards all three. Measured
live with a fresh key: `3.5-flash-lite` still 400s on `none`, accepts `minimal` (also its default), and spent
**0 thinking tokens** on the real quick-score prompt (2043 in, 61 out). Offered, not default — $0.30 / $0.03 /
$2.50 against 3.1 Flash-Lite's $0.25 / $0.025 / $1.50. Same day, `3.1-flash-lite` returned 503 (high demand) and
took up to 80 s for a 63-token answer; the advanced verdict took 114 s with zero thinking — Google queueing, not
the app, but it sits close to the 180 s `write_timeout`.

⚠️ **The price list is not the availability list — test with a FRESH key** (12 Oct 2026). `gemini-2.5-flash-lite`
was still priced, yet answers new keys with 404 "no longer available to new users"; it was the default scan model,
so every new Gemini user scored nothing. Google's suggested replacement `3.5-flash-lite` rejects
`reasoning_effort: none` (400). Measured live: `3.1-flash-lite` (now default scan) and `2.5-flash` accept it — 2.5
Flash drops from 372 hidden thinking tokens to 0. The docs claim no 3.x model can stop thinking; 3.1 Flash-Lite and
3.5–3.8 Flash accepted `none` anyway, so **measure, don't trust the docs**. 3.8 Flash was returning 503 (high demand).
Google keys (`AIza…`) are masked in the log by `desktop/launcher._SecretsFilter`.

⚠️ **The Settings page switches services in the browser, never by re-rendering.** It used to navigate to
`/settings?provider=…` and `/settings?writer=…` — one parameter at a time, so each choice threw away the
other role's unsaved one. Picking a writer reverted the scanner, which read as "that combination is not
allowed", and every change jumped the reader to the top of the page. All services' model lists ship with the
page in `#service-data`. `resolve_model(settings, stage)`
maps `fast|deep|write` → role → column, falling back to the provider's own default if the stored name is not
one it offers. `reserve(settings, role)` gives the reasoning headroom.

Eval set of 32 jobs sampled evenly across all four score bands, reference = gpt-4.1-mini. Repriced against
the published lists on 17 Aug 2026 (the table this file shipped with was ~3x under on DeepSeek and 2x over
on OpenAI's cached rate):

| | $/job | $ per 1300/day | hours per 1300 | output tokens |
|---|---|---|---|---|
| OpenAI gpt-4.1-mini | 0.00050 | 0.65 | 0.6 | 2 106 |
| DeepSeek + reasoning, off-peak | 0.00086 | 1.12 | 4.6 | 33 058 |
| DeepSeek, reasoning off, off-peak | 0.00022 | 0.29 | 0.5 | 2 094 |
| DeepSeek, reasoning off, peak | 0.00045 | 0.59 | 0.5 | 2 094 |

**Validated against the live bill, 17 Aug 2026.** Measured on the real prompts: a quick score is 2 594 tokens
of cached prefix + 768 of job + 32 out; the title batch is 1 301 + 271 + 250 per ten. Real use is ~500 scores
and ~1.94M tokens per working day (scans run `mon-fri` only), $0.14/day, ~$3.03/month. DeepSeek's dashboard
for the same day: 3 363 tokens/request against 3 394 modelled, $0.15 against $0.140 — so **prefix caching is
confirmed working**, which is worth 3.5x. Nothing in the app records `usage`, so this is the only check there
is. DeepSeek bills 2x inside 01:00-04:00 and 06:00-10:00 UTC (from 16 Aug 2026): the 10:00 local scan sits in
it, which is +13% on a working day.

Reasoning is disabled on `title_screen`, `title_screen_batch` and `quick_score` via `extra_body` (the SDK
rejects it as a kwarg) and deliberately **left on for the advanced calls**.

**The advanced check is TWO calls, run in parallel** (25 Aug 2026). `advanced_verdict()` returns score +
pros/cons (`advanced_verdict.txt`, `_VERDICT_MAX_TOKENS`); `advanced_coverage()` returns the 6-12 cited
findings (`advanced_coverage.txt`, `_COVERAGE_MAX_TOKENS`). The verdict is small so it lands first and fills
the pros/cons region while the citations are still coming — the wait reads as progress, not dead air. Both
share `_advanced_user()` byte-for-byte so the provider caches the prefix and the second call pays little for
it. `_verdict_from_data()` applies the deterministic gates (blocker/language/residency/office) identically
for both the split verdict and the combined `advanced()`. The old combined `advanced()` (`advanced.txt`,
`_ADVANCED_MAX_TOKENS`) stays as the **no-JS fallback** for the plain form POST.

⚠️ **Any advanced budget must fit its answer on its own, not lean on the reserve** (fixed 25 Aug 2026). The
budget is `max_tokens + self.reserve` (added centrally in `_advanced_call`), and on OpenAI `reserve == 0`, so
the cap IS the whole budget. When the coverage block landed (19 Aug) the combined cap was 800: the JSON
truncated mid-array, `json.loads` raised, and every advanced check silently "produced no result" — the button
did nothing. A cap is a ceiling, not a charge; unused tokens are not billed. `tests/test_providers.py`
guards that the reserve is ADDED to every budget, combined and split.

⚠️ **Two latent bugs this split exposed — do not reintroduce.** Writing used to resolve its model from the
*scanning* provider, and the three streaming helpers in `generate.py` built their own `AsyncOpenAI` with **no
`base_url`**, so they always reached api.openai.com and would have been handed a DeepSeek model name.
`tests/test_providers.py` parses `main.py` with `ast` and **fails when a new writing call site takes the
scanning model** — that test is the guard, keep it passing rather than deleting it.

---

## 7. Sources — `scrapers/`

`SOURCE_FETCHERS` in `jobs.py` maps a source key to an async generator; `SOURCE_LABELS` +
`SEARCH_SOURCE_OPTIONS` (main.py) drive the UI. To add one: write `iter_*`, register in both maps.

`linkedin` (public guest endpoint, remote via JSON-LD `TELECOMMUTE`) · `remotive` · `remoteok` · `arbeitnow` ·
`jobicy` · `himalayas` · `workable` (the only probed ATS with a **global** search, honours a real location) ·
`weworkremotely` (RSS, 100 newest, **keywords filtered on TITLE only** — matching the description returned a
Head of Marketing for "product") · `eu_boards` · `arbeitsagentur` · `platsbanken`.

**A keyword must START a word** (6 Nov 2026). Every board that filters on our side uses one function,
`scrapers.base.kw_matches` (api_sources and ats import it; there were two copies). It was a plain substring test:
a skills search for "RPA" brought back an M&A internship ("ve**rpa**sst"), "BPM" a pain clinic ("(c**bpm**)"),
"LLM" an infrastructure job ("fu**llm**ent") — 4 of 13. Now `(?<!\w)` + the word: a prefix still matches
("engineer" finds "engineering"), punctuation is an edge ("(RPA)", "RPA-based"). **Remotive's own `search` is
fuzzy** ("Head of Engineering" → a freelance writer), so its results now pass the same test. Same searches
after: all 10 accidents gone, every real match kept. ⚠️ A whole-word rule would lose "engineering" for
"engineer" — `tests/test_keyword_matching.py` pins both directions.

**`eu_boards` (`ats.py` + `registry/eu_boards.json`)** — Greenhouse/Lever/Ashby/Personio/Teamtailor/Recruitee/
SmartRecruiters expose one key-free JSON per **company**, so coverage is a list of verified slugs, not a query.
The list call carries the full description (except SmartRecruiters, which needs one fetch per posting and is
capped), a structured workplace flag folded into the location string so `detect_workplace` reads it like
LinkedIn's chip, and a real posting date. Fetched once per scan cycle and cached.

**`national.py`** — Arbeitsagentur (DE, description costs one extra request) and Platsbanken (SE, inline).
**Expect the language gate to reject most of these** — that is the gate working. NAV (NO) was left out: its
search returns no posting body.

**Probed and rejected — do not re-attempt without new information:** Wellfound (403 Cloudflare) · Otta /
Welcome to the Jungle (postings need an authenticated session) · InfoJobs (OAuth) · Adzuna (needs a free key —
easy to add if the user registers) · CV.ee (no public JSON) · Domestika (HTML only).

**Swiss companies from the register — the hidden job market** (11 Nov 2026, `scrapers/swiss_register.py`,
`matcher/companies.py`, `scheduler/companies.py`, page `/companies`, table `companies`). Not a job source: it
finds EMPLOYERS by what they do, for the ones that never post on a board. Zefix (Federal Office of Justice) is
read through **LINDAS** — public SPARQL at `ld.admin.ch/query`, no login, ~797k organisations with their
registered purpose; the Zefix REST API wants credentials and searches by name only. Filters: AG/GmbH
(eCH-0097 `0106`/`0107`), not "in Liquidation", purpose REGEX over terms the WRITING model proposes from the CV
(`clean_terms` lets only words through — it is a SPARQL string). Ranking is SCANNING, 15 purposes per call,
CV in the system prefix; a failed batch stays `fit IS NULL`, never 0. **The register has no websites:** a domain
is guessed from the name and accepted only if a page shows the UID, or the exact legal name on a `.ch` site or
next to the registered town (a German namesake on `.com` is not them). Measured: 19/40 proven in a sample,
12/40 in the first real run; ATS slug probing found 2/40 and both may have been namesakes — not used. Careers
pages are read by the SCANNING model; openings become `source='company_site'` jobs and go through
`process_new_jobs`. "Approach" makes a `direct_approach` job titled "Speculative application", so letters,
contacts and the pipeline work unchanged. `add_companies` is INSERT OR IGNORE: a re-run never resets a
dismissal. Each run takes the next 200 matches (`company_offset`, reset when the terms change); calls are
paced 4.5 s for Gemini's free tier. No Brave/Google search API: Google's closes 1 Jan 2027, Brave bills a card
with no default cap — revisit only as an opt-in fallback with a monthly limit.

**Only companies in the user's languages** (11 Nov 2026). The page lists a company only when it works in one of
the languages ticked on it (`app_settings.company_languages`; NULL = never ticked → `language.cv_languages`, the
CV's own languages section minus A1/A2, plus any named in the instructions; a CV listing none of en/fr/de/it
means no filter). Evidence, **strongest source only** (`swiss_register.company_languages`): the careers page's
language (`careers_language`) › the site's own language plus the versions it links to (`site_languages`,
hreflang or `/en/`-style paths) › the register. ⚠️ **The register gives the canton's language, not the
office's:** every register writes in its official language, so all 200 purposes measured were de/fr/it and a
Zurich company that works in English reads German there. `detect_short` reads the purpose (197/200 decided),
the canton is the fallback. Read the page text before `<html lang>` — the attribute was wrong on 2 of 12 sites.
A careers page in none of the user's languages is not sent to the model; an advert that is written in or
demands one is not stored (`language.blocker`, the two halves of the job gate taking a set of codes). Hidden
companies are never dropped: `?show=all` lists them. An unknown language never hides a company. First real
data, two languages ticked: 32 of 200 shown (28 by register, 3 by website, 1 by careers page).

**Automatic company runs** (12 Nov 2026). Off / every day / every week on the Companies page
(`app_settings.company_auto`), shown there with the next and last run — never a schedule without UI. Not a
cron time: `companies_auto` is an IntervalTrigger every 30 min (first tick 2 min after start) calling
`run_if_due`, which runs when `company_last_run` + the period has passed, saved terms exist, and neither a
company run nor a job scan is in progress (two at once would double the calls a free-tier key allows). So a
run due while the desktop app was closed happens when it next opens. `run()` stamps `company_last_run` at
the start, manual runs included. **Past the end of the register list the walk restarts at offset 0** in the
same run: the list is in UID order and UIDs are not sequential, so new registrations land among the known
companies, and the known ones cost nothing (INSERT OR IGNORE, ranked once). Off by default, and nothing runs
when `JOBFINDER_NO_SCHEDULER=1` (the page says so).

**Austria and Benelux from OpenStreetMap** (12 Nov 2026, `scrapers/osm_offices.py`, `scrapers/company_language.py`).
No free register there can be searched by what a company does: Austria's BMJ "HVD" API is free but needs a
token granted to an ID Austria holder and searches by **name only**; the Dutch and Luxembourg registers are paid
and the free KvK dataset has no names; Belgium's KBO open data is complete but needs an account (offered, user
declined). WKO Firmen A-Z forbids systematic reading — not used. So: Overpass, named offices of kinds `it`,
`company`, `consulting`, `engineer`, `research`, `financial`, `telecommunication`, `advertising_agency` with a
`website` (counted that day: NL 7,206, AT ~3,200, BE 1,933, LU 175). One row per website host (a chain is one
target), fixed (type, id) order so `company_offsets` (JSON per country) walks it; 100 per country per run;
uid `osm-n123`. **The map says nothing about what a company does**, so `_describe` reads each homepage first
(office kind | map description | title | meta description | first text) into `purpose`, which the ranking
reads, and `site_languages` from the same page; a dead homepage is not stored. `website_proof='map'`: no
guessing or proving, and a homepage down at check time keeps the stored site and languages. Region language:
AT de, NL nl, LU fr+de, BE by postcode (1000-1299 fr+nl, 4700-4799 de, Wallonia fr, Flanders nl);
`language.OFFERED` gained `nl`. The service is shared and busy: on 12 Nov three countries asked straight after
a fourth got 502 within a second, mirrors were worse (504 after 2 min, timeout) — `_ask` retries at 0/30/90 s,
countries are 18 s apart, and a country that still fails keeps its offset for the next run. ODbL: the page names
the source. Countries are ticked on the run form (`company_countries`); Switzerland alone needs terms.

**Israel and Cyprus: Wikidata plus the map; Comeet boards** (17 Nov 2026, `scrapers/wikidata_companies.py`,
`scrapers/comeet.py`). The map is thin there (95 IL, 125 CY offices with a website), so `_find` merges
Wikidata's companies first (public SPARQL, CC0): items of company kinds or with an industry, an English label,
a website, not dissolved — 1,560 IL that day, query 47 s — tech-looking ones first (`_TECH` on description +
industries), then by QID; then the map's offices, one per website host. uid `wd-Q123`. Wikidata's entries
outlive companies (Cyota, sold 2005, still has its site listed); `_describe` drops any whose homepage does not
answer. Region languages IL `he`, CY `el`; `OFFERED` gained `he`, `el`, `ru`, and `hebrew`/`greek` joined
`_NAME_TO_CODE`, so "fluent Hebrew required" is caught by the job gate too. **Comeet**: most Israeli tech
companies' openings load by script — Rounds' careers page showed "View Openings" and nothing else while six
positions were open, so the careers-page model call found none. `comeet.board_of` finds the board in the
homepage, the careers page or one link past it (`_comeet_behind`, two links at most) — a hosted-page link or
the embed's `company-uid`/`company-name`, usually HTML-escaped — and the openings are read from Comeet's PUBLIC
hosted pages (`comeet.com/jobs/<name>/<uid>`, `COMPANY_POSITIONS_DATA`; each position's page,
`POSITION_DATA.custom_fields.details`), up to 15 per company, with their own location ("Poland, Remote") and
description, and no model call. ⚠️ Not Comeet's careers API: it needs the token embedded in the company's
page, and using that was refused as unauthorised access (17 Nov) — the hosted pages are what candidates browse.
Monaco and Malta (same day) take the same route: Wikidata had 39 and 105 companies (Malta's a third tech,
mostly online gaming and games studios); region languages MC `fr`, MT `mt`+`en`. First IL+CY run: 200 found,
168 new and ranked, 25 of 40 sites, 29 openings added, 2 left out for language.

**Website, careers page, job board, remote work — check version 2** (17-19 Nov 2026, `scrapers/careers.py`,
`swiss_register.find_website`, `scheduler/companies._check`). Measured first, on the dev database: 69 of 219
Swiss companies had a proven site; of 60 failures, 28 had no guessable domain, 9 a domain without the name, and
23 a domain WITH the brand on it but no proof — small firms write "klarITy Solutions, 6312 Steinhausen", never
"klarITy Solutions AG". So: `Sagl` stripped, umlauts tried both ways (ü→u, ü→ue), `www.` retried, the
homepage's own legal/contact links followed (incl. "Rechtliches") before the fixed imprint paths, the UID
matched however spaced or punctuated (`_UID_ANY`), and a third proof, **"name and town"**: the name without its
legal form AND the registered town's first word on the same page — never the name alone, so a namesake abroad
still fails. Re-checking 23 old failures found 5 (2 name and town, 2 name, 1 UID). Careers: of 170 sites, 86
had no careers link, 11 of those had a careers page at a usual path; `careers.find_careers` probes 16 paths and
careers./jobs. subdomains, skipping a "page not found" that answers 200 and a redirect back home; a link whose
ADDRESS says careers beats one whose text does. Boards: 15 sites linked a job system, 11 of them showed the app
no openings. `careers.board_of` finds Greenhouse (incl. the embed's `for=`), Lever, Ashby, Workable (new reader
`ats._fetch_workable`, the public widget with `telecommuting`), Recruitee, SmartRecruiters, Personio,
Teamtailor and Comeet on the homepage, the careers page or one link past it, and `_check_board` reads it
directly — no model call — storing 15 openings, remote ones first. Workday, SuccessFactors, Pinpoint, HiBob and
BambooHR (HTML only) are not read. **Remote work** (`companies.remote`, `remote_note`, `relocation`) is decided in
code by `careers.remote_policy`: any remote opening (`matcher.detect_workplace` on location/title/description)
-> remote; else the careers page's own words ("remote-first", "work from anywhere", "Télétravail", "home office"…)
-> remote; hybrid likewise; "on-site" only when EVERY opening says so. Relocation/visa help is a flag. The page
shows the label with its evidence and `?remote=1` lists only remote companies. `check_version` makes companies
checked by version 1 due again (new ones first, best fit first); a re-check keeps a site it already has.

**What kind of company, and would it hire you — check version 3** (19 Nov 2026, `scrapers/company_profile.py`,
`matcher/companies.read_profile`, `wikidata_companies.facts`, `scheduler/companies._profile`). Measured first, on
149 sites and 188 stored ads: 40 sites state a headcount but many are not the company's (a group's 3,400 or
115,000, a script counter reading "0 People", a year read as a count); "profitable" was on 11 sites and **all 11
meant the customer's profit**; one site said self-financed; ads say it in the company's voice ("founder led,
profitable and growing"). Wikidata: headcount for 42 of 541, founding year 444, exchange 61, net profit 6. No free
register gives a private company's accounts in CH, IL, CY, MT, MC or AT (Belgium's NBB API needs a subscription; the
Dutch KVK open dataset has no P&L for small firms) — so profit is inferred, never certain. One scanning-model call
per checked company in the user's languages reads homepage + up to 2 about/team pages + careers page + 3 job ads
(`assemble`, per-section caps) and returns headcount/founded/funding/business, each with a quote. **The code keeps a
fact only when** the quote is on the page (`on_page`: case, spacing, curly quotes, ellipsis tolerated), the number
or year is IN the quote, the kind is on the list, and "profitable" is the company speaking of itself
(`says_profitable`: a first-person/company subject, no customer/"help"/"make your" words in the 50 chars before,
and the word used predicatively — "wir liefern profitable Lösungen" fails) or self-funded wording
(`says_self_funded`). Counters drawn by script are read at their `data-target` (`page_text`). `merged` adds
Wikidata (by item, or by `P856` website for map/register companies; host and QID validated before entering the
SPARQL): its headcount over a site's group total, its latest positive net profit over "investors", never over what
the company says itself. `save_company_profile` writes only facts read THIS time — a failed read wipes nothing —
and a failed model call (`read_profile` -> None; 2 of the first 19 on the day, "Connection error") makes the
check due again (`check_again`: `check_version = NULL`), else the profile would wait for the next version.
**Would it hire you** needs no model: `queries.company_openings(threshold)` counts the company's stored openings
scoring ≥ `copilot_min_score` — every hard gate (location, residency, language, seniority, years) already applied —
and the newest posting date, now kept from the boards (`read_board`, Comeet `time_updated`). Page filters
(`company_filters` JSON, `parse_filters`/`passes`): people from/to, founded ≥ N years, business kinds — these hide
a company only on a KNOWN value; "only an opening that fits you" and "only profitable or self-funded" ask for
evidence. Order "Most likely to hire you" (`hire_order`): fitting opening (best score), then a door open otherwise
(open applications, remote, relocation), then fit. **Added by website** (`add_by_website`, uid `web-<host>`): for
companies in no register, map or Wikidata — Rounds. A host already listed is marked `added` instead of duplicated
(and un-dismissed); checked now in the background (`check_added`), whatever its fit, and again every run once 20 h
have passed. `companies_to_check` order: the user's own, then **known website before Swiss ones still without one**
(a known site yields openings and a profile; a Swiss site is found ~1 in 5), unchecked first, fit. Rounds on the
day: fit 90, Comeet board, 6 openings, remote; business "product"; size and funding unknown — its own pages state
neither.

**Companies hiring remotely where the user lives — Himalayas** (19 Nov 2026, `scrapers/remote_hiring.py`,
`scheduler/companies._remote`, table `remote_seen`). Rounds is in no register, map or Wikidata and Comeet publishes
no list of its customers (its sitemap is marketing pages; `/jobs/` is a 404). Remotive's API ignores its company
filter. Himalayas' public jobs search (`/jobs/api/search`) filters by `country=` (name or ISO code): 2,130 openings
open to Armenia, 114 for "product manager"; 20 a page, newest first after a few featured; ~30 quick requests earn a
429; company pages are behind a Cloudflare challenge, the jobs API is not. Rounds was NOT in the first 32 pages of the
country walk, but WAS on page 2 for "Full Stack Engineer" — a title from the user's own saved searches. So a run
(`company_remote_country` set on the page; blank = off) spends `REMOTE_BUDGET` 21 requests, 2 s apart: the newest
page; the saved-search titles (`_search_phrases`, one per keyword line) taking turns across runs
(`company_remote_title`), up to 3 pages each, 12 requests in all — a title cut short is searched first next time;
then the walk (`company_remote_offset`, kept when busy, 0 at the end). Himalayas gives no website: `domain_candidates`
tries a domain the ad names that carries the company's name (reduced to the registrable domain:
careers.rounds.com -> rounds.com), then name + .com/.io/.ai/.co/.app/.dev; `names_company` keeps it only when the
homepage's title or og:site_name holds the name's first two non-legal words (25 of 40 in a sample; a parked domain or
a namesake with another title fails). No job-system skip list: a domain must carry the company's name, which already
keeps out comeet.com or lever.co — and a list would have skipped greenhouse.io for Greenhouse. The company joins as
`web-<host>`, country '' (head office unknown — its site language decides), `found_via` 'Himalayas', `found_note`
"Remote openings open to <country>: <titles>"; a host already listed is not added twice. `remote_seen` keeps every
slug looked at: for good when it became a company, 30 days when no site was found. Then ranking, the check and the
profile treat it like any other company. Live on a copy of the dev DB (Armenia, Rounds removed): run 1 added 41
companies, run 2 added 36 and Rounds among them, through "Full Stack Engineer". It also took ww38.binance.dev - a
parked domain titled "binance.dev" - so `parked` now refuses a ww<digits> host, a title that is only the domain, or
one offering it for sale. A guessed domain can still be a namesake (alpaca.com for Alpaca): the proof is shown.

**France from its register; Canada from Wikidata** (19 Nov 2026, `scrapers/french_register.py`,
`wikidata_companies.LIGHT`). Both countries are too big for the existing paths: on the day the map's whole-country
query failed for both (502), per region it answered for Île-de-France (1,751 offices, 102 s) but not for
Auvergne-Rhône-Alpes or Ontario (502) and gave Quebec nothing after 245 s; Wikidata's company query timed out (504
at 65 s) for both. **France**: the government's "Recherche d'entreprises" API (INSEE Sirene + RNE, Licence Ouverte,
7 req/s, no key) answers in a second, filtered by NAF code (`ACTIVITIES`: software publishing 58.2x, IT 62.0x, data
63.1x — the app's scope, as `OFFICE_TYPES` is the map's) and INSEE staff band (`bands_for` the page's size filter,
default 50-249): 1,286 active companies. Each brings its band, its creation date and, for most, its latest accounts
(`finances`: revenue and net result) — `profile_of` turns them into headcount/headcount_max ("100-199 staff (French
register, 2024)"), founded, and funding "profitable" or **"loss"** with "Accounts 2024: net loss €1.2M on €41.9M
revenue". No website in the register: `find_website` tries each name (acronym, trade names, legal name minus SAS,
SARL, Groupe...) as .fr/.com, bare and www., and keeps a site only on the **SIREN** (`siren_on`: digits joined across
spaces, dots and NBSP; alone, as the head of a 14-digit SIRET or the tail of an 11-digit VAT number — not anywhere
inside a longer number, "Capital social 1 387 495 799 €" is not it) on the homepage, its legal links or the usual
mentions-légales paths, or the name next to the registered town. 19 of 40 in a sample; misses were mostly French
branches of big groups (Oracle, Equinix, T-Systems). An entry without a proven site is left out; `_find` now returns
(rows, entries READ) so the walk (`company_offsets["FR"]`, `FR_PAGE` 50 a run) moves past it. `_describe` keeps the
homepage already read and the proof ("SIREN", not "map"). The register's facts are saved at once, and on every check
`french_register.profiles` re-reads them by SIREN — newer accounts may have been filed — as `merged(..., official)`,
which **outweighs everything**: accounts showing a loss beat a page that says "profitable". A staff band hides a
company only when it lies wholly outside the size asked for (`passes` reads `headcount_max`). uid `FR<siren>`, link
to annuaire-entreprises.data.gouv.fr; region language French. **Canada**: Wikidata with the optimiser hint and item
kind first (`company_query` for `LIGHT`): 3,808 companies in 14 s; no industry labels or head-office town (they cost the
time), and the map is not asked. Region language English, French and English for Quebec postcodes (G, H, J).

**More checked per run, side by side; more Swiss endings** (26 Nov 2026). The first full run with every country
found 692 companies (446 new) but checked 40, one at a time: 1,700 good fits waited, ~40 days of daily runs - and
the check is the only place a website (for Swiss ones), a careers page, openings and remote work are found. Every
non-Swiss company has a website by construction (map, Wikidata, Himalayas, proven French register entries); of
1,794 Swiss ones, 87 did. Measured ways to get Swiss sites without guessing: Wikidata by Swiss UID (P4829: 3,298
items with UID and site) matched 3 of ours; the map's 8,376 Swiss offices/crafts with a site matched 13 by name; the
federal UID register's public web service (SOAP, `GetByUID`) gives address and VAT status but no website, and
refuses after ~10 requests a minute. None was worth building. Small Swiss IT firms are in none of them, so the site
must be guessed and proven - and `domain_candidates` now adds .swiss .io .ai .tech .digital .net for the three
likeliest names after every .ch/.com guess: 9 of 100 Swiss companies whose site .ch/.com had missed were found that
way, same proof (4 .ai, 2 .io). `CHECK_LIMIT` 150 (was 40), `CHECK_PARALLEL` 6 companies at once; model calls go
through `_model_turn` - one at a time, `_PACE` apart, across all of them (a lock rebuilt per event loop); one company
failing is logged and leaves the rest running. The map service failed again for AT, BE, MC that day; of the mirrors
only maps.mail.ru answered (others timed out at 240 s). Not used: it is not the user's decision yet.
That run, measured against the one before: careers pages found 139 -> 245, companies with openings 51 -> 89, remote
work known 35 -> 83 (52 remote), company openings scoring 60+ 107 -> 144.

**Norway from its registers; Denmark, Sweden and Germany from Wikidata** (27 Nov 2026,
`scrapers/norway_register.py`, `wikidata_companies.LIGHT` / `NO_MAP`). Measured first. Norway's Brønnøysund
Enhetsregisteret API (NLOD, no key) filters by industry and staff count and holds each company's EXACT staff count,
its website and its founding date: 252 active companies in 58.2/62/63.1 with 50-249 staff, 62 of the first 100 with
a website on record. Norway moved to SN2025 in 2025 - `naeringskode=62.010` finds nothing, `62.100` does - so the
filter names code starts both editions share. The Regnskapsregisteret API gives the yearly result: `accounts_of`
takes the latest year, the company's own (SELSKAP) over its group's (KONSERN). uid `NO<orgnr>`; a website on record
is kept with proof "Norwegian register" (`_describe` still drops one that does not answer); one without is found with
`french_register.find_website`, now taking forms, endings, the number's name and legal paths - the org. number is
nine digits like a SIREN, and "NO 987 493 348 MVA" holds it the way a VAT number holds a SIREN. `norway_register.
profiles` refreshes staff and accounts on each check, beside France's. Denmark: no open register (the CVR's
system-to-system access is free but needs an application and a signed declaration). Sweden: Bolagsverket's free
high-value data is said to need a registered client. Germany: no official API or bulk download, and the register's
terms cap automated lookups at 60 an hour and rule out bulk. Wikidata, read item kind first (`LIGHT`), answered for
all three: Denmark 1,613 (45 s with the full query, too close to the 60 s limit), Sweden 2,209 (39 s), Germany 10,714
(27 s). Denmark and Sweden take the map as well; Germany does not (`NO_MAP`, with Canada). Danish, Norwegian and
Swedish are now among the languages offered (detection already knew them); a site declaring nb or nn is Norwegian.

**Contracts: B2B, freelance, a sole trader's invoice** (14 Dec 2026, `matcher/contract.py`, `residency.contract_beyond`,
`api_sources.iter_djinni`). The user's way to remote-from-anywhere: contracting from their own registered business.
Measured on the 923 stored ads: the bare word "B2B" was in 128 and meant the MARKET in nearly all ("B2B SaaS"); a B2B
contract was offered in 2, a contractor/freelance arrangement in 4. So `contract.offered` counts only contract wording
- "B2B contract/agreement/basis/net", "UoP/B2B", "EUR net (B2B)", FOP / ФОП / private entrepreneur, "as a contractor",
"contract role", "on a freelance basis", "via Deel/Remote.com/Oyster" - or an employment type saying so; never "B2B"
alone, never "B2B contract structures" or "Independent Contractor engagement models" (skills asked of a legal counsel),
never a bare "Deel" (Dutch "deel te nemen"). **Residency**: `blocking_countries` no longer blocks (screening's free
reject) or caps (55) a posting that also offers a contract, unless the contract's OWN sentence names a country ("B2B
contract if you are based in Romania or Malta"); a first version looked 80 chars around and caught the neighbouring
"must be based in Poland" - the sentence is the unit. The model is told "Residency named ... but offers a contract -
do not mark down", and the deep check says "ask whether you can contract from where you live". Takes effect only when
the instructions have a LOCATION section. Companies: `company_openings` adds `contract` (any opening's evidence); the
page shows "Hires contractors" and filters `only_contract`; the job page shows "Contract possible". **Djinni** (RSS,
robots allow the job pages; mostly Ukrainian / Eastern European tech, where FOP is the norm): the feed ignores free
text but filters by `primary_keyword`, so a call reads the newest 100 plus that category's, dedups by link and keeps
titles matching the search line; items carry no company. Live: 60 Product Manager jobs, 4 CTO, 1 AI Engineer. Just
Join IT and No Fluff Jobs were NOT added: both disallow `/api/` in robots.txt. Research the same day (14 shortlist
companies): only Rounds (freelance, Europe/Ukraine, GMT+0..+4), Glorium (invoicing contractors in UA/PL/CY) and
Unlimit (occasional contractor roles in EU cities) showed contracting abroad.

⚠️ **Recency floor.** LinkedIn is filtered server-side by `f_TPR`; API sources are filtered locally by
`_too_old`. With `tpr_seconds=86400` one real scan dropped **1014 of 1014** remotive/jobicy/remoteok cards as
"too old" — those boards publish a handful of matching roles per *week*. `_API_MIN_WINDOW = 7*86400` floors the
window for non-LinkedIn sources. After: remotive 0→4, jobicy 6→50, remoteok 0→60.

⚠️ **Two databases — do not debug the wrong one.** `data/jobs.db` is DEV; the desktop app writes
`~/Library/Application Support/Job Finder/jobs.db` (+ `jobfinder.log`), the REAL one.
`grep "title-screened" jobfinder.log` gives the per-source kept/too-old/workplace breakdown.

⚠️ **The sandbox cannot reach LinkedIn, OpenAI or these APIs.** Those paths only work on the user's Mac. For
"0 jobs" / "not scoring", send the user to `/api/diag`.

---

## 8. Routes & pages (`main.py`, ~63 routes)

⚠️ **No route is authenticated, and that is deliberate — but `origins.py` decides who may ask.** A middleware
refuses any request carrying an Origin that is not the extension or this machine's own pages, *before* the
route runs: CORS only asks a browser not to read the answer, while a cross-site form POST is delivered and
acted on regardless. A request with no Origin at all (the desktop window, curl, the scheduler) is not
cross-site and passes. The old `allow_origins=["*"]` told every website in the browser it was welcome to read
the CV.

**Jobs `/`** — four tabs: `strong` (default, labelled **"To review"**: score ≥ `copilot_min_score` or pinned),
`all` (every not-yet-applied job), `saved`, `applied` (filterable by pipeline stage). The internal key
`strong` and `view=strong` were left alone when the label changed — only labels moved.
**Everything is newest first** (`_RECENT_FIRST = scraped_at DESC, id DESC`; Applied uses `applied_at`). The
score is a per-row label, not the sort key. ⚠️ This also decides which rows survive `LIST_LIMIT=150`.

Other pages: `/jobs/{id}` (detail + copilot tabs), `/profile` (tabs `instructions | advanced | letter` — **the
CV editor lives here now**, `#cv-mine`; `templates/cv.html` is gone), `/search*`, `/statistic` (the funnel),
`/settings`. `/favorites` is a 307 to `/?view=saved`. The full list is
`grep -n '^@app\.' main.py` — read it there, it moves.

**Searches from the CV** (28 Oct 2026): `POST /search/suggest` asks the WRITING model (`gen.suggest_searches`, in
the structural writers test) for one search per aspect of the CV, with the numbered entries that show each;
the years are counted in code (`cv_content.years_in`) from those entries' dates, and the page only shows them.
`POST /search/suggest/save` creates the ticked ones and never touches existing searches. Both are registered
**before** `/search/{search_id}`, which would take "suggest" as an id and answer 422.
Two kinds since 6 Nov 2026: `role` (titles, at least one the candidate has not held) and `skills` (distinctive
tools/platforms/regulations as keywords, so a search finds any advert asking for them whatever its title).
⚠️ **A skills search gets no years figure.** The years gate compares it with the years an advert asks for
OVERALL; a skills search came back set to 0, which would have held every "3+ years" role it found at 55.
Scoring needed no change for this: with the CV, other-titled roles using the candidate's skills already scored
85–95 on real adverts (measured before deciding).

The personal assistant tab (`/chat`, `assistant/`, `/api/transcribe`) was removed when the code was opened
(19 Oct 2026). It drove the local Claude CLI and never had a page; `/cv/chat` and `/jobs/{id}/letter/chat` are
unrelated — they rewrite the CV and the letter from a typed instruction.

**`/jobs/clear` clears ONE tab and nothing else.** `clear_jobs(keep_favorites/keep_applied/keep_pinned=True)` —
the tabs the user curates by hand are independent of the results list. It once deleted every scored row and
wiped **Applied** (the application history). Still missing: partial delete, undo, preview count.

**Pipeline stages** (`pipeline.py`): applied → assignment → hr_interview → tech_interview → final_interview →
offer, with rejected as an *outcome* reachable from anywhere. `stage` is what is true now; **`stage_best` only
moves forward**, because a funnel built on `stage` forgets every interview that ended in a rejection.
One field, not an event log — it answers "how far did this get", which is the whole question.

---

## 9. Frontend rules (easy to break)

**All CSS is in `templates/base.html`** inside one `<style>` block, tokens in `:root`. No stylesheet file.

- `.metrics` = full-bleed **dark dashboard band** (`100vw` + `margin-left: calc(50% - 50vw)`; body has
  `overflow-x:hidden`). **It must never be inside the AJAX-swapped node.**
- `#jobs-tabs` and `#list-tools` live **outside** the swapped region; `#jobs-list` is the only thing re-mounted.
- `loadArea` syncs `.metrics__inner`, tab labels/active class in place and `#list-tools`, then swaps the list —
  surgical, to avoid a white flash.
- **Rows never re-animate on scan refresh.** Only tab switches animate: opacity cross-fade (no translate → no
  layout jump) plus the sliding pill.
- `window.tabInk(root)` positions the `.tabs__ink` pill; call it after changing the active tab or the DOM.
- The **Stop** button is a plain form POST to `/stop` — no JS dependency, guaranteed to work.
- **Advanced check is progressive but degrades.** `job_detail.html` intercepts `form[data-advanced]`,
  fires the verdict + coverage halves in parallel and swaps `#proscons-area`, `#cov-legend`, `#desc-body`,
  `#cov-digest` in place (server-rendered `partials/`). The plain form POST to `/jobs/{id}/advanced` is the
  fallback, so the button still works with JS off. The base.html generation-spinner handler **skips
  `data-advanced`** — those forms own their own spinner.
- **No confirm on single-job delete** (the user removes jobs constantly); the row fades out with a toast.
  Bulk "Clear results" keeps its confirm.
- Design tokens: `--bg:#FAFAF8 --surface:#FFF --text:#1D1D1D --accent:#16A34A`, dark
  `--header-bg:#141313 --header-text:#F5F4F3 --header-line:#2A2A2A`. Score badges are soft tinted blocks, not
  solid. Topbar 64px, brand left in M PLUS 1; tabs are a segmented control with a white pill.
- Verify a template change with a quick Jinja render smoke test before claiming it works.

---

## 10. Writing: copilot, CV, letters

⚠️ **What the page shows is not what the AI reads** (28 Oct 2026). A CV PDF goes text (`pypdf`) → HTML (writing
model, `_CV_STRUCTURE_SYSTEM`, first 12 000 chars) → `profile.cv_html`, and every AI call reads
`cv_content.cv_to_text(cv_html)`, derived on read in `get_profile_full`. `cv_to_text` read only `h2`/`p`/`li`,
and each job's role, company, place and dates sit in `div.entry-head` — so the AI got every bullet as one
list with no title, employer or date, while the Profile page rendered the CV whole. Measured on a real
two-page CV: 26 of 60 facts reached the AI; after the fix 55, the other five being the name/contact line
(never sent) and a company-wide date span the per-role dates cover. Company one-liners now have a slot,
`p.entry-desc` (also named in `_CV_CHAT_SYSTEM`, or an edit strips it); without one the model dropped all
three. **A new class in either CV prompt must be read by `cv_to_text`**, or the AI silently loses it.
Each entry heading now also carries its length, "(1 yr 7 mos)", computed by `cv_content.date_span` — month
names, MM/YYYY, bare years, "Present". Years across roles go through `years_in`, which counts overlapping
months once and returns **None, never 0**, when no date can be read: a zero would mark every advert asking for
experience as out of reach through the years gate.

**Cover-letter brief** — a per-job note ("mention my Shopify work"), stored in `job_assets` under
`cl_brief`; not in `gen.KINDS`, so it never becomes a tab. Prepended to `_context()` as highest priority,
**before** the resume, with an explicit "do not invent evidence" clause so "say I led a 20-person team" cannot
manufacture experience. An empty brief on regenerate reuses the stored one.

**Conversational CV editing** — `POST /cv/chat` → `gen.stream_cv_edit()` returns a raw-text
`StreamingResponse`; the JS reads it with `response.body.getReader()` and assigns `innerHTML` per chunk, so the
document types itself (verified over real HTTP: 1223 chunks, 0.9s → 13.5s). Wired anywhere via
`.cv-chat[data-target]` + `window.initCvChat`. Nothing is persisted until Save; one-step Undo lives in JS.
⚠️ **`TestClient` buffers streaming responses** into one chunk — never conclude "streaming is broken" from it.

**CV adjustment** — structured whole-CV edits with Before→After + a short "Why" (red left border = before,
green = after, no strikethrough). `_snap_edits_to_cv` snaps `before` to a verbatim element at generation;
`_cv_similarity` (SequenceMatcher or word-containment, ~0.5) matches on apply.
`POST /jobs/{id}/cv/save-pdf` takes the live DOM in an `html` field, or edits typed seconds earlier are lost.
PDF via WeasyPrint with an **auto-fit loop** (12.5→9px until ≤1 page).

**Letterhead** (`letter_template.py`) — the cover-letter PDF was a bare body: a note, not a letter. The template
is HTML the user owns (Profile → Letter template) with `{{date}} {{company}} {{company_address}} {{job_title}}
{{body}}`. Everything but the body is escaped ("Smith & Sons"); an unknown token is left visible rather than
blanked.

---

## 11. Outreach — `matcher/audience.py`, `contacts`

Both answers are mechanical, so classifying ten contacts costs **zero model calls**: the audience comes from
the person's headline (`recruiter | leadership | hiring_manager | peer`), the route from the LinkedIn degree.

The route matters more than the tone: 1st = direct message, no limit; 2nd = invite first, note capped at 200
chars and free accounts get ~5 personalised ones per **month**; 3rd = nothing without Premium. So a draft
written without the degree is unsendable. **The recommended play for 2nd degree is an invite with no note**,
then the full message once accepted — it spends none of the monthly five and writes better than 200 chars can.

The app parks `people_target_job_id` in settings and the extension asks for it over the HTTP channel it already
uses, because the extension cannot read the app's page.

---

## 12. Chrome extension — `../job-scanner-extension/`

MV3, reads LinkedIn in the user's own logged-in session and posts to `/api/ingest`. Obeys the app's schedule
via `/api/scan-schedule`; also collects people for the outreach flow.

⚠️ **It pauses itself after two empty runs, and that state lives in `chrome.storage` where the app cannot see
it.** From outside it looks like a perfectly healthy Jobs page with nothing arriving for days. Two fixes, both
load-bearing:
- The state travels on the schedule poll and lands in `app_settings`. `extension_health.status()` renders one
  line on the Jobs page **only when something is wrong**; silence for 30 min (six missed heartbeats) outranks a
  stale "ok", and someone who never installed the extension is told nothing.
- The pause check used to sit **above** the poll, so pausing silenced the only channel that could report the
  pause. Poll first, then decide whether to run.

⚠️ **Popup width.** Chrome sizes the popup window to the widest element while `body` keeps its declared width,
so one unbreakable string (a LinkedIn search URL) opens a white gutter. Fixed by pinning `width` on **`html`**
as well as `body`, plus `overflow-x:hidden` and `overflow-wrap:anywhere`.

---

## 13. Tests — `.venv/bin/python -m pytest tests -q`

**~640 tests, ~6s, no network and no API calls.** `pytest.ini` sets `asyncio_mode = auto`, so async tests need
no marker. Deps in `requirements-dev.txt`. Filenames say what each file guards; the counts are in the run.

Scope is deliberately **the code that destroys data, hides data, or spends money**, not coverage. Two tests are
not what they look like: `test_providers.py` parses `main.py` with `ast` and fails on a *future* call site
(§6), and `test_scan_pipeline.py` asserts both ingest roads screen identically rather than testing either one.

`conftest.py` sets `DB_PATH` to a temp file **before importing anything** and asserts `jobfinder-tests` is in
the path, so a mis-resolved path fails loudly instead of deleting the real database. The `listing` factory gives
every job a **unique title** — the app dedups by company+title, so identical fixtures silently collapse to one row.

**Verified by mutation, not by going green.** Each guard was confirmed to fail with its bug reintroduced
(`keep_applied` removed → 1 fail; `dedup_key` returning `""` → 9; purge protection dropped → 1; score-first
ordering → 3; language gate defaulting to English → 1; the HTML fallback removed → 2; the silence banner put
back → 3). If you add a test, break the code once and check. A guard that survives its own mutation is not a
guard: `test_html_text.py` had one that patched `codecs.lookup`, which the decoder never consults, and it
passed happily with the fix taken out.

**A build is a different machine.** Two of the worst faults this suite has never seen were frozen-only: the
packaged app carried no `windows-1252` codec, so the HTML parser raised `LookupError` from inside a job
description and killed 84 whole searches over seven days. Codecs are resolved from a *string* at the moment
they are needed, so nothing imports them and PyInstaller cannot see them — `collect_submodules("encodings")`
in the spec is what ships them. When a test cannot reach the fault, pin the shipping condition instead.

---

## 14. Desktop build — `desktop/`

pywebview + PyInstaller (native WKWebView, no Chromium). `launcher.py` points `DB_PATH` at a writable user dir,
picks a free port, boots FastAPI in a thread, opens the window, checks for updates. `main.py` `BASE_DIR` and
`matcher._PROMPTS` both go through `paths.app_root()` so resources resolve when frozen.

**The full release sequence is `RELEASE.md`, and `./desktop/preflight.sh` refuses to pass unless all three
assets exist and are newer than the code.** Releases 1.2.0 to 1.2.3 all shipped macOS-only because the
instruction named one build; Windows users found out. Three assets, every time: `JobFinder-macOS.zip`,
`JobFinder.dmg`, `JobFinder-Setup.exe`.

Two things `desktop/README.md` does not say: the macOS build bundles pango/cairo via `macos_libs.py`, and the
Windows NSIS installer cross-built on a Mac is **untested by construction** — a Mac can build it but cannot
run it.

**Templates are listed one entry at a time in the spec.** A file maps to `templates/`, a subdirectory to
`templates/<name>`, so `{% include 'partials/_x.html' %}` resolves in the bundle as it does from source.

⚠️ **The macOS auto-update deletes the running bundle.** `updater.download_and_apply` writes a script that
waits ten seconds for the process to exit and then `rm -rf`s the app whether it has or not. Pages are read from
disk when first opened, so the next click after an update can be a 500 — it is in the user log four times.
Half of this was fixed on 12 Aug 2026 (module imports hoisted to startup); the templates half is open.

**Releases:** code is in `andrii424/JobFinder`; the unauthenticated updater reads the public
`andrii424/JobFinder-releases`. Bump `desktop/version.py`, rebuild, `gh release create v<x> … -R
andrii424/JobFinder-releases`. The update *swap* is macOS-only by design; on Windows the updater opens the
installer download, because an installer cannot replace the .exe running it. Both platforms are now offered
the update — `asset_for_platform()` picks the asset that belongs to the machine asking, and returning None is
a real answer ("no update for you") rather than a reason to hand back somebody else's build.

⚠️ Hard-won Windows rules, all still load-bearing:
- **`sys.stdout`/`sys.stderr` can be `None`** — the shortcut runs `pythonw.exe`. uvicorn's colour formatter did
  `sys.stdout.isatty()` and `dictConfig` re-raised it as `ValueError: Unable to configure formatter 'default'`;
  the server thread died before serving. `_ensure_std_streams()` runs before any other import, and
  `uvicorn.Config(log_config=None)`. Anything touching stdout must assume None.
- **Windows ships no tz database** — `tzdata` must stay in the wheel list and in `requirements.txt` behind
  `sys_platform == "win32"`. `create_scheduler()` wraps *construction* too, because APScheduler resolves the
  local zone itself and raised again after the first guard. A bad timezone must never take the app down.
- **A failed lifespan looks like a timeout** — uvicorn logs the traceback and exits cleanly, which is why that
  bug survived a release. `launcher._LastError` keeps the last ERROR line so the dialog names the real cause.
- Keep the 1.0.3 diagnostics: `_fatal()` → log + `MessageBoxW`, the **browser fallback** when webview fails
  (missing WebView2/pythonnet — the server thread is a daemon, so it must block the main thread), the WebView2
  registry check, and the "show errors" shortcut.
- **Don't let pywebview wipe the context menu** — its Cocoa backend calls `menu.removeAllItems()` unless debug
  is on, so right-click → Copy disappears. `launcher._enable_context_menu()` neutralises that one method.
- Unsigned: macOS needs right-click → Open once; Windows SmartScreen warns.

---

## 15. Conventions

- Keep `scheduler/__init__.py` re-exports in sync with new public functions in `jobs.py`.
- Write absolute dates in notes, never relative ones.
- Nothing personal in a prompt or in code — it belongs in the user's AI Instructions.
- The user iterates on design from reference images: match the image, don't invent.

## 16. Deferred

Employment type from Lever/Ashby · salary + seniority band from Himalayas · Greenhouse/Lever/Ashby *global*
search (needs a tracked-companies table + UI) · application autofill (fill-only, no submit) ·
splitting `main.py` (2006 lines, 61 routes) into routers.

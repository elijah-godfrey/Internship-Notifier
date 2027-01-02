# internship-notifier

A small notifier that watches new internships from
[`SimplifyJobs/Summer2027-Internships`](https://github.com/SimplifyJobs/Summer2027-Internships)
and the [quant-scraper](https://github.com/orgs/quant-scraper/repositories)
internship lists, and emails you only when a new listing appears.

## What this does

- Polls upstream `listings.json`
- Polls the quant-scraper quant, AI/ML, and big-tech internship READMEs
- Emails a quant-scraper role only when that apply URL is not already in SimplifyJobs
- Applies your filters from `notifier.toml`
- Optionally ranks company prestige and alerts only above your threshold
- Keeps state (`seen_ids` + `listings_sha`) so you do not get duplicates
- Optionally sends formatted HTML email via SMTP, with a plain-text fallback
- Labels a posting when it requires a master's, PhD, or MBA and does not accept a bachelor's or associate's degree
- Can skip those graduate-only postings so only bachelor's and associate's roles are emailed

Quant-scraper graduate roles and insight programmes are not tracked. The first
poll after this source is added marks the internships already in those READMEs
as seen, so the backlog is not emailed. Later polls email a role from those
READMEs only when it is new there and SimplifyJobs does not already list it.
Quant-scraper titles also have to look software-related, including software,
quant development, infrastructure, data engineering, and security. An AI
word alone does not keep a title. Marketing, account, strategy, scientific
modeling, hardware, support, researcher, research engineer, scientist, SRE,
machine learning, math libraries, QA, SDET, test development, software
validation, technical writer, data science, cybersecurity, and 16-month
titles are skipped.
SimplifyJobs keeps its own category filter.

## 1) Install

Requires Python 3.11+.

```bash
python -m pip install -e .
```

## 2) Configure filters (`notifier.toml`)

Set what you want to track:

- `source = "summer2027"`, `"offseason"`, or `"all"` for both
- `all_categories = true` to include all categories for that source
- `categories = [...]` only matters when `all_categories = false`
- `exclude_categories = [...]` drops those categories after the allow-list. A README name such as `"Hardware Engineering"` also matches the short tag stored on most listings, such as `"Hardware"`
- `countries = ["United States", "Canada"]` keeps a listing only when a location is in one of those countries. Quant-scraper roles use the country codes on quant-scraper.com. SimplifyJobs roles are matched from the city and state text. A role listed in more than one country stays if any of them is allowed.
- `include_graduate_degrees = false` sends a role only when a bachelor's or associate's degree is accepted. Master's, PhD, and MBA-only roles are skipped. Omit the setting, or set it to `true`, to keep those roles and label them in the email.
- Quant-scraper listings are also limited to software-related titles. That check does not apply to SimplifyJobs.

If you change filters later, run bootstrap again once.

### Optional company prestige filter

Choose exactly one threshold in `notifier.toml`.

Use a numeric score:

```toml
[prestige]
minimum_score = 75
```

Or use your current/baseline company:

```toml
[prestige]
benchmark_company = "Microsoft"
```

Scores range from 1 to 100 and measure only software-engineering career
prestige: technical reputation, selectivity, and career signal. Pay, work-life
balance, location, and return-offer odds are deliberately excluded.

The first time an unknown company appears, GPT-5.6 Terra searches the company's
site and public coverage, then ranks that one company and writes the result to
`.github/company-prestige-cache.json`. Later listings reuse the cached score
when it is still fresh. After four months, every automatic score is stale,
including scores from an older rubric. A new listing for a stale company
refreshes that company first, in batches of up to 10, and uses the new score.
If that refresh cannot finish in the current poll, the listing stays unseen
and is retried later. Quiet polls keep refreshing the rest of the stale cache
in the same batches, oldest first, until the ranking time budget runs out.
Entries with `"manual_override": true` are never refreshed automatically.

To rescore companies ranked before web search without waiting for the
four-month refresh, run the low-confidence pass until it selects nothing, then
the medium-confidence pass. High-confidence old-rubric scores are also picked
up by the automatic four-month refresh. Each manual rerank company is one
request, and the cache is saved after every success, so you can stop and
continue:

```bash
python -m internship_notifier.rerank_prestige --confidence low --limit 20
python -m internship_notifier.rerank_prestige --confidence medium --limit 20
```

The workflow generates two human-readable reports, both sorted by score:

- [`docs/company-prestige-rankings-top-500.md`](docs/company-prestige-rankings-top-500.md)
  contains the highest-scored 500 cached companies.
- [`docs/company-prestige-rankings-all.md`](docs/company-prestige-rankings-all.md)
  contains every cached company, including entries omitted from the top-500 view.
- [`docs/waterlooworks-winter-2027-companies.md`](docs/waterlooworks-winter-2027-companies.md)
  contains only organizations seen on the Winter 2027 WaterlooWorks board, reusing
  cached assessments and listing any names that are still awaiting ranking.

The JSON cache remains the source of truth.

### Seeding the cache deliberately

Do not send every company in the 2,000-plus upstream queue to the model in one
run. The repository provides two ordered seed queues:

- [`data/curated-prestige-companies.txt`](data/curated-prestige-companies.txt):
  a small, hand-curated high-signal set of quant firms, established tech
  companies, and notable AI/startup employers. Process this first.
- [`data/uncached-upstream-companies.txt`](data/uncached-upstream-companies.txt):
  all currently uncached names found in upstream `listings.json`. Use this
  later, in bounded runs.
- [`data/waterlooworks-winter-2027-companies.txt`](data/waterlooworks-winter-2027-companies.txt):
  the normalized, deduplicated Winter 2027 WaterlooWorks organization list. Cached
  names are skipped automatically; only missing names are sent for ranking.

The seed command sends one company per OpenAI request, saves the cache after
every completed company, and never sends email:

```bash
python -m internship_notifier.seed_prestige_cache \
  --input data/curated-prestige-companies.txt \
  --cache-path .github/company-prestige-cache.json \
  --max-companies 100
```

Run it again to continue: cached companies are skipped and the next uncached
names in the file are selected. Use `--dry-run` to inspect the next batch
without calling OpenAI. Multiple `--input` arguments are supported; their order
defines priority.

For GitHub Actions, run **Seed prestige cache** manually. Select `curated`
first, then `upstream`, and keep `max_companies` at about **100** unless you
have deliberately reviewed the cost and expected runtime. This workflow uses
the same write lock as the notifier, so cache commits cannot race.

## 3) Configure environment (`.env`)

Copy `env.example` to `.env` and fill in values.

```bash
cp env.example .env
```

### Gmail users

For Gmail, `SMTP_PASSWORD` is **not** your normal Gmail login password.
Use a Google **App Password** (16 characters).

1. Turn on **2-Step Verification** for the Gmail account.
2. Open Google Account -> Security -> **App passwords**.
3. Create a new app password.
4. Copy the 16-character password and save it in `.env` as `SMTP_PASSWORD`
   (no spaces).

Typical Gmail values:

- `SMTP_HOST=smtp.gmail.com`
- `SMTP_PORT=587`
- `SMTP_USER=yourgmail@gmail.com`
- `SMTP_FROM=yourgmail@gmail.com`
- `SMTP_TO=yourgmail@gmail.com`
- `SMTP_PASSWORD=16-char-app-password`

`SMTP_TO` can list several addresses, separated by commas. Set `SMTP_QUANT_TO`
to also receive a copy of the quant-scraper listings, including a role that
SimplifyJobs is sending in the same poll. `SMTP_TO` still receives the
combined email. Remove `SMTP_QUANT_TO` when that extra copy is no longer
needed. A role is marked seen once, so it is not sent again on a later poll.

### OpenAI API

Prestige filtering needs an OpenAI API key only when a company is not already
cached. API billing is separate from a ChatGPT subscription.

For local runs, set:

```text
OPENAI_API_KEY=sk-your-key
OPENAI_PRESTIGE_MODEL=gpt-5.6-terra
```

Never commit a real API key.

## 4) Bootstrap once

Marks all currently matching listings as already seen.

```bash
python -m internship_notifier --bootstrap
```

## 5) Run normally

```bash
python -m internship_notifier
```

Useful flags:

- `--dry-run` : preview without saving state
- `--help` : show all options

## GitHub Actions mode

This repo includes `.github/workflows/notifier.yml`.
One job stays running for about 5.5 hours and polls every **10 minutes**,
then starts the next job itself. A spare hourly schedule starts a new job
only when that chain has stopped. State is stored in
`.github/internship-notifier-state.json`.

Setup:

1. Push repo and enable Actions.
2. Add the `OPENAI_API_KEY` repository secret if prestige filtering is enabled.
3. Add the `OPENAI_PRESTIGE_MODEL` repository variable with
   `gpt-5.6-terra` (optional; this is the default).
4. Add email secrets: `SMTP_HOST`, `SMTP_FROM`, `SMTP_TO`, and usually
   `SMTP_USER`, `SMTP_PASSWORD`. Optional `SMTP_QUANT_TO` also receives a copy
   of the quant-scraper listings.
5. Run the workflow manually once with `bootstrap=true`.

### Run the workflow manually

1. Open the repository on GitHub.
2. Select **Actions**.
3. Select **Internship notifier** in the left sidebar.
4. Click **Run workflow**.
5. Select the `main` branch.
6. Choose whether to enable **bootstrap**.
7. Click **Run workflow** and open the new run to watch its logs.

Leave bootstrap **off** for a normal poll. Enable it when setting up the
notifier for the first time or after widening source/category filters.
Bootstrap marks all current matching listings as seen without ranking or
emailing the existing backlog.

Each poll emails companies that already have a score, then spends up to 8
minutes looking up new companies. A lookup that is still unfinished, or that
fails, stays unseen and is tried on the next poll. Only one old score is
refreshed, and only on a poll that found nothing new. Only active, visible
listings are eligible. Inactive or hidden listings are remembered without an
email, so the same id flipping back to active does not notify you again. The
first poll after this change records the closed listings already in the file.

### Common log messages

If logs say `No upstream change (listings.json blob sha unchanged).`,
upstream data has not changed since your saved SHA.

- `Prestige ranking: ... uncached ...` shows how many companies need OpenAI
  assessment. Each one is a separate request.
- `Prestige filter: ... met minimum score ...` shows how many new listings
  cleared the configured threshold.
- A failed ranking does not mark its listing as seen, so a later run can retry.

## Dev checks

```bash
python -m ruff check src tests
python -m pytest
```

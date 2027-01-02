"""Command-line entry: poll upstream, filter, diff against state, persist."""

from __future__ import annotations

import argparse
import os
import smtplib
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from internship_notifier import email_format, filters, github_listings, smtp_notify
from internship_notifier.config_toml import (
    NotifierTomlConfig,
    PrestigeTomlConfig,
    load_notifier_toml,
    resolve_config_path,
)
from internship_notifier.prestige import (
    PrestigeCache,
    assessment_is_stale,
    load_prestige_cache,
    meets_prestige_threshold,
    normalize_company_name,
    resolve_minimum_score,
    save_prestige_cache,
)
from internship_notifier.prestige_ranker import (
    DEFAULT_REFRESH_BATCH_SIZE,
    OpenAIPrestigeRanker,
    PrestigeRankingError,
    get_or_rank_companies,
    refresh_companies,
)
from internship_notifier.quant_scraper import (
    collect_url_keys,
    fetch_quant_scraper,
    keep_for_source,
    posted_is_later,
    url_keys,
)
from internship_notifier.state import NotifierState, load_state, save_state

# Leave room in the 10-minute poll gap for the email and the state commit.
DEFAULT_RANKING_BUDGET_SECONDS = 480
# A quant-scraper role can be emailed once when it is new, then once more when
# its posted date moves later. Further later dates are recorded and stay quiet.
MAX_QUANT_REPOSTS = 1


def _apply_source(
    listings: list[dict[str, Any]],
    source: str,
) -> list[dict[str, Any]]:
    if source == "summer2027":
        return filters.filter_summer(listings)
    if source == "offseason":
        return filters.filter_off_season(listings)
    if source == "all":
        return [
            *filters.filter_summer(listings),
            *filters.filter_off_season(listings),
        ]
    raise ValueError(f"unknown source: {source!r}")


def _merge_filter_options(
    ns: argparse.Namespace,
    file_cfg: NotifierTomlConfig | None,
) -> tuple[str, bool, list[str], list[str]]:
    """Combine TOML defaults with optional CLI overrides.

    CLI flags override the file when supplied: ``--source``, ``--all-categories``,
    or any ``--category`` (including an empty override list, which is invalid).
    ``exclude_categories`` always comes from the TOML file.
    """
    excluded = list(file_cfg.exclude_categories) if file_cfg is not None else []
    if file_cfg is None:
        if ns.source is None:
            raise ValueError(
                "Missing filter settings: add notifier.toml in the current directory, "
                "set NOTIFIER_CONFIG to a TOML path, or pass --source and "
                "--category / --all-categories."
            )
        source = ns.source
        if ns.all_categories:
            return source, True, [], excluded
        cats = list(ns.categories) if ns.categories else []
        if not cats:
            raise ValueError(
                "Pass --category (repeatable) or --all-categories when no notifier.toml is used."
            )
        return source, False, cats, excluded

    source = ns.source if ns.source is not None else file_cfg.source
    if ns.all_categories:
        return source, True, [], excluded
    if ns.categories is not None:
        cats = list(ns.categories)
        if not cats:
            raise ValueError("When using --category, pass at least one category name.")
        return source, False, cats, excluded
    if file_cfg.all_categories:
        return source, True, [], excluded
    return source, False, list(file_cfg.categories), excluded


def _seen_id_strings(listings: list[dict[str, Any]]) -> set[str]:
    """Stable string ids for listings that define ``id`` (skip null/missing)."""
    return {str(L["id"]) for L in listings if L.get("id") is not None}


def _closed_listing_ids(listings: list[dict[str, Any]]) -> set[str]:
    """Ids that are not an open, visible application.

    Simplify keeps closed roles in ``listings.json`` and sometimes flips
    ``active`` back on without changing the posting. Remembering those ids
    keeps a later reopen from being emailed as if it were new.
    """
    closed: set[str] = set()
    for listing in listings:
        listing_id = listing.get("id")
        if listing_id is None:
            continue
        if listing.get("active") and listing.get("is_visible"):
            continue
        closed.add(str(listing_id))
    return closed


def _format_listing_line(listing: dict[str, Any]) -> str:
    company = listing.get("company_name", "?")
    title = listing.get("title", "?")
    cat = listing.get("category", "?")
    url = listing.get("url", "")
    line = f"{company} | {title} | {cat} | {url}"
    degree_label = email_format.graduate_degree_label(listing)
    if degree_label:
        return f"{line} | {degree_label}"
    return line


def _company_name(row: dict[str, Any]) -> str:
    """Return a listing's company name, or raise when it is missing."""
    company = row.get("company_name")
    if not isinstance(company, str) or not company.strip():
        raise RuntimeError("new listing is missing a company_name for prestige ranking")
    return company.strip()


def _group_rows_by_company(
    rows: list[dict[str, Any]],
) -> tuple[list[str], dict[str, list[dict[str, Any]]]]:
    """Group listings by normalized company name, preserving first-seen order."""
    order: list[str] = []
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = normalize_company_name(_company_name(row))
        if key not in groups:
            order.append(key)
            groups[key] = []
        groups[key].append(row)
    return order, groups


def _eligible_rows(
    rows: list[dict[str, Any]],
    cache: PrestigeCache,
    threshold: int,
) -> list[dict[str, Any]]:
    """Keep rows whose cached company score meets ``threshold``."""
    eligible: list[dict[str, Any]] = []
    for row in rows:
        assessment = cache.get(_company_name(row))
        if assessment is None:
            continue
        if meets_prestige_threshold(assessment.prestige_score, threshold):
            eligible.append(row)
    return eligible


def _is_quant_scraper_listing(listing: dict[str, Any]) -> bool:
    """Return whether a row came from a quant-scraper README."""
    source = str(listing.get("source") or "")
    if source.startswith("quant-scraper/"):
        return True
    return str(listing.get("id") or "").startswith("qs:")


def _deliver_notifications(
    notify_rows: list[dict[str, Any]],
    *,
    state: NotifierState,
    prestige_config: PrestigeTomlConfig,
    prestige_cache: PrestigeCache,
    dry_run: bool,
) -> None:
    """Print eligible listings and email them when SMTP is configured.

    When ``SMTP_QUANT_TO`` is set, that address also receives the quant-scraper
    rows. ``SMTP_TO`` still receives the combined email. A quant-scraper repost
    in this batch counts toward its repost limit.
    """
    for row in notify_rows:
        print(_format_listing_line(row))
    if not dry_run:
        _count_quant_reposts(state, notify_rows)
    if not notify_rows:
        return

    settings = smtp_notify.settings_from_env()
    if not settings:
        return
    for rows, batch_settings, kind in _notification_batches(notify_rows, settings):
        _send_notification_batch(
            rows,
            settings=batch_settings,
            kind=kind,
            prestige_config=prestige_config,
            prestige_cache=prestige_cache,
            dry_run=dry_run,
        )


def _notification_batches(
    notify_rows: list[dict[str, Any]],
    settings: smtp_notify.SmtpSettings,
) -> list[tuple[list[dict[str, Any]], smtp_notify.SmtpSettings, str]]:
    """Build the group email, plus a quant-scraper copy when one is configured.

    Rows tagged ``_quant_preview_only`` are already represented in the group
    email by their SimplifyJobs listing, so they are left out of that message.
    """
    group_rows = [row for row in notify_rows if not row.get("_quant_preview_only")]
    if not settings.quant_mail_to:
        return [(group_rows, settings, "")] if group_rows else []
    quant_rows = [row for row in notify_rows if _is_quant_scraper_listing(row)]
    batches: list[tuple[list[dict[str, Any]], smtp_notify.SmtpSettings, str]] = []
    if group_rows:
        batches.append((group_rows, settings, ""))
    if quant_rows:
        batches.append(
            (quant_rows, replace(settings, mail_to=settings.quant_mail_to), "quant-scraper ")
        )
    return batches


def _send_notification_batch(
    notify_rows: list[dict[str, Any]],
    *,
    settings: smtp_notify.SmtpSettings,
    kind: str,
    prestige_config: PrestigeTomlConfig,
    prestige_cache: PrestigeCache,
    dry_run: bool,
) -> None:
    """Send one email for a source batch."""
    email_listings = email_format.sort_notification_listings(
        [
            email_format.NotificationListing.from_listing(
                row,
                prestige_cache.get(_company_name(row)) if prestige_config.enabled else None,
            )
            for row in notify_rows
        ]
    )
    prefix = (
        os.environ.get("SMTP_SUBJECT_PREFIX") or smtp_notify.DEFAULT_SUBJECT_PREFIX
    ).strip()
    subject = f"{prefix}: {len(notify_rows)} new {kind}listing(s)"
    plain_body = email_format.render_plaintext_email(email_listings)
    html_body = email_format.render_html_email(email_listings)
    if dry_run:
        print(
            f"Dry-run: would email {settings.mail_to} "
            f"({len(notify_rows)} listing(s)).",
            file=sys.stderr,
        )
        return
    smtp_notify.send_email(
        subject=subject,
        plain_body=plain_body,
        html_body=html_body,
        settings=settings,
    )
    print(f"Sent email to {settings.mail_to}.", file=sys.stderr)


def _remaining_budget(deadline: float) -> float:
    """Return seconds left before ``deadline``, or zero when it has passed."""
    return max(0.0, deadline - time.monotonic())


def _refresh_prestige_cache(
    config: PrestigeTomlConfig,
    cache: PrestigeCache,
    cache_path: Path | None,
    *,
    dry_run: bool,
    budget_seconds: float,
) -> None:
    """Refresh stale scores in batches while ranking time remains."""
    if (
        not config.enabled
        or dry_run
        or budget_seconds <= 0
        or not cache.stale_assessments(limit=1)
    ):
        return
    try:
        ranker = OpenAIPrestigeRanker()
    except RuntimeError as exc:
        print(f"Warning: prestige cache refresh skipped: {exc}", file=sys.stderr)
        return

    deadline = time.monotonic() + budget_seconds
    refreshed = 0
    failures: list[str] = []
    failed_keys: set[str] = set()
    while _remaining_budget(deadline) > 0:
        stale = [
            assessment
            for assessment in cache.stale_assessments(
                limit=DEFAULT_REFRESH_BATCH_SIZE + len(failed_keys)
            )
            if normalize_company_name(assessment.display_name) not in failed_keys
        ][:DEFAULT_REFRESH_BATCH_SIZE]
        if not stale:
            break
        result = refresh_companies(
            cache,
            ranker,
            [assessment.display_name for assessment in stale],
            on_cache_change=lambda changed_cache: save_prestige_cache(
                changed_cache,
                cache_path,
            ),
        )
        refreshed += result.refreshed
        failures.extend(result.failures)
        failed_keys.update(
            normalize_company_name(failure.split(":", 1)[0])
            for failure in result.failures
        )
        if result.refreshed == 0:
            break
    if refreshed or failures:
        print(
            f"Prestige cache refresh: {refreshed} updated, "
            f"{len(failures)} failed.",
            file=sys.stderr,
        )
    for failure in failures:
        print(f"Warning: prestige refresh failed for {failure}", file=sys.stderr)


def _rank_until_budget(
    order: list[str],
    groups: dict[str, list[dict[str, Any]]],
    cache: PrestigeCache,
    *,
    deadline: float,
    dry_run: bool,
    cache_path: Path | None,
) -> tuple[list[str], list[str]]:
    """Score unknown companies until the budget runs out.

    Returns the companies that now have a score, and the companies left unseen.
    A failed lookup stays in the deferred list so the next poll can retry it.
    """
    if not order or _remaining_budget(deadline) <= 0:
        return [], list(order)
    ranker = OpenAIPrestigeRanker()
    ranked: list[str] = []
    deferred: list[str] = []
    for index, key in enumerate(order):
        if time.monotonic() >= deadline:
            deferred.extend(order[index:])
            break
        company = _company_name(groups[key][0])
        try:
            get_or_rank_companies(
                [company],
                cache,
                ranker,
                on_cache_change=(
                    None
                    if dry_run
                    else lambda changed_cache: save_prestige_cache(
                        changed_cache,
                        cache_path,
                    )
                ),
            )
        except PrestigeRankingError as exc:
            print(f"Warning: prestige ranking failed for {company}: {exc}", file=sys.stderr)
            deferred.append(key)
            continue
        ranked.append(key)
    return ranked, deferred


def _refresh_listed_until_budget(
    order: list[str],
    groups: dict[str, list[dict[str, Any]]],
    cache: PrestigeCache,
    *,
    deadline: float,
    dry_run: bool,
    cache_path: Path | None,
) -> tuple[list[str], list[str]]:
    """Refresh stale listed companies in batches before they are filtered.

    Returns the companies that now have a fresh score, and the companies left
    unseen. A failed refresh stays deferred so the next poll can retry it.
    """
    if not order:
        return [], []
    if _remaining_budget(deadline) <= 0:
        return [], list(order)
    try:
        ranker = OpenAIPrestigeRanker()
    except RuntimeError as exc:
        print(f"Warning: prestige refresh skipped: {exc}", file=sys.stderr)
        return [], list(order)

    refreshed: list[str] = []
    deferred: list[str] = []
    for start in range(0, len(order), DEFAULT_REFRESH_BATCH_SIZE):
        batch = order[start : start + DEFAULT_REFRESH_BATCH_SIZE]
        if time.monotonic() >= deadline:
            deferred.extend(order[start:])
            break
        names = [_company_name(groups[key][0]) for key in batch]
        result = refresh_companies(
            cache,
            ranker,
            names,
            on_cache_change=(
                None
                if dry_run
                else lambda changed_cache: save_prestige_cache(
                    changed_cache,
                    cache_path,
                )
            ),
        )
        failed_names = {
            failure.split(":", 1)[0] for failure in result.failures
        }
        for key, name in zip(batch, names, strict=True):
            assessment = cache.get(name)
            if (
                assessment is None
                or assessment_is_stale(assessment)
                or name in failed_names
            ):
                print(
                    f"Warning: prestige refresh failed for {name}",
                    file=sys.stderr,
                )
                deferred.append(key)
                continue
            refreshed.append(key)
        for failure in result.failures:
            print(f"Warning: prestige refresh failed for {failure}", file=sys.stderr)
    return refreshed, deferred


def _ensure_prestige_threshold(
    config: PrestigeTomlConfig,
    cache: PrestigeCache,
    cache_path: Path | None,
    *,
    dry_run: bool,
) -> int | None:
    """Return the prestige cutoff, ranking the benchmark company when it is new."""
    benchmark = config.benchmark_company
    assessment = cache.get(benchmark) if benchmark is not None else None
    if benchmark is not None and (
        assessment is None or assessment_is_stale(assessment)
    ):
        try:
            ranker = OpenAIPrestigeRanker()
            if assessment is None:
                get_or_rank_companies(
                    [benchmark],
                    cache,
                    ranker,
                    on_cache_change=(
                        None
                        if dry_run
                        else lambda changed_cache: save_prestige_cache(
                            changed_cache, cache_path
                        )
                    ),
                )
            else:
                result = refresh_companies(
                    cache,
                    ranker,
                    [benchmark],
                    on_cache_change=(
                        None
                        if dry_run
                        else lambda changed_cache: save_prestige_cache(
                            changed_cache, cache_path
                        )
                    ),
                )
                refreshed = cache.get(benchmark)
                if result.failures or refreshed is None or assessment_is_stale(refreshed):
                    raise PrestigeRankingError(
                        f"could not refresh stale benchmark company {benchmark}"
                    )
        except (PrestigeRankingError, RuntimeError) as exc:
            print(f"Warning: could not rank benchmark company: {exc}", file=sys.stderr)
            return None
    threshold = resolve_minimum_score(config, cache)
    if threshold is None:
        print(
            "Warning: prestige filtering is enabled but has no score threshold",
            file=sys.stderr,
        )
    return threshold


def _stored_apply_keys(listing: dict[str, Any]) -> set[str]:
    """Return apply-URL keys stored on a quant-scraper row.

    A preview copy of a role SimplifyJobs is already sending keeps its id
    seen without recording the apply URL, so the group email is not suppressed.
    """
    if listing.get("_quant_preview_only"):
        return set()
    raw = listing.get("apply_keys")
    if not isinstance(raw, list):
        return set()
    return {key for key in raw if isinstance(key, str)}


def _posted_on(listing: dict[str, Any]) -> str:
    """Return the ISO posted date stored on a quant-scraper row."""
    posted = listing.get("posted_on")
    return posted if isinstance(posted, str) else ""


def _quant_already_seen(listing: dict[str, Any], state: NotifierState) -> bool:
    """Return whether this quant-scraper role was already notified or baselined."""
    listing_id = str(listing.get("id") or "")
    if not listing_id:
        return True
    if listing_id in state.seen_ids:
        return True
    return bool(_stored_apply_keys(listing) & state.seen_apply_keys)


def _quant_reposted(listing: dict[str, Any], state: NotifierState) -> bool:
    """Return whether a seen quant-scraper role has a later README posted date."""
    if not _quant_already_seen(listing, state):
        return False
    stored = state.quant_scraper_posted.get(str(listing.get("id") or ""), "")
    return posted_is_later(_posted_on(listing), stored)


def _remember_quant_posted(state: NotifierState, rows: list[dict[str, Any]]) -> None:
    """Store posted dates for quant-scraper rows that were decided."""
    for row in rows:
        listing_id = str(row.get("id") or "")
        posted = _posted_on(row)
        if listing_id.startswith("qs:") and posted:
            state.quant_scraper_posted[listing_id] = posted


def _count_quant_reposts(state: NotifierState, rows: list[dict[str, Any]]) -> None:
    """Count quant-scraper rows that are being notified as reposts."""
    for row in rows:
        if not row.get("_quant_repost"):
            continue
        listing_id = str(row.get("id") or "")
        if not listing_id.startswith("qs:"):
            continue
        state.quant_scraper_repost_counts[listing_id] = (
            state.quant_scraper_repost_counts.get(listing_id, 0) + 1
        )


def _baseline_quant_posted(state: NotifierState, listing: dict[str, Any]) -> None:
    """Record a seen role's current posted date when none is stored yet."""
    listing_id = str(listing.get("id") or "")
    posted = _posted_on(listing)
    if listing_id.startswith("qs:") and posted:
        state.quant_scraper_posted.setdefault(listing_id, posted)


def _mark_repost_title(listing: dict[str, Any]) -> None:
    """Append a repost note to the title shown in the console and the email."""
    title = str(listing.get("title") or "").strip()
    if title.casefold().endswith("(reposted)"):
        return
    listing["title"] = f"{title} (Reposted)" if title else "(Reposted)"


def _select_quant_notifications(
    rows: list[dict[str, Any]],
    state: NotifierState,
    *,
    dry_run: bool,
) -> list[dict[str, Any]]:
    """Return quant-scraper rows that should be emailed.

    A role already seen is emailed again only when its posted date is later
    than the stored date and it has been reposted fewer than
    ``MAX_QUANT_REPOSTS`` times. A later date past that limit is recorded and
    stays quiet. A seen role with no stored date keeps the current date and
    stays quiet, so roles recorded before dates were tracked are not resent.
    A repost's title gains ``(Reposted)`` for the notification only.
    """
    selected: list[dict[str, Any]] = []
    for row in rows:
        if _quant_reposted(row, state):
            listing_id = str(row.get("id") or "")
            already = state.quant_scraper_repost_counts.get(listing_id, 0)
            if already >= MAX_QUANT_REPOSTS:
                if not dry_run:
                    _remember_quant_posted(state, [row])
                continue
            row["_quant_repost"] = True
            _mark_repost_title(row)
            selected.append(row)
            continue
        if not _quant_already_seen(row, state):
            selected.append(row)
            continue
        if not dry_run:
            _baseline_quant_posted(state, row)
    return selected


def _select_quant_rows(
    listings: list[dict[str, Any]],
    *,
    source: str,
    all_categories: bool,
    categories: list[str],
    exclude_categories: list[str],
    countries: list[str],
    include_graduate_degrees: bool,
) -> list[dict[str, Any]]:
    """Apply season, software-title, category, country, and degree filters.

    Quant-scraper rows also have to look like software-related work. SimplifyJobs
    rows keep their existing category filter only.
    """
    rows = [row for row in listings if keep_for_source(row, source)]
    rows = filters.filter_software_related_quant_listings(rows)
    if not all_categories:
        rows = filters.filter_by_categories(rows, set(categories))
    if exclude_categories:
        rows = filters.filter_excluding_categories(rows, set(exclude_categories))
    if countries:
        rows = filters.filter_by_countries(rows, set(countries))
    if not include_graduate_degrees:
        rows = filters.filter_undergraduate_only(rows)
    return rows


def _finish_poll(
    state: NotifierState,
    state_path: Path | None,
    *,
    new_sha: str,
    decided_rows: list[dict[str, Any]],
    dry_run: bool,
    complete: bool,
    closed_ids: set[str] | None = None,
    quant_shas: dict[str, str] | None = None,
) -> int:
    """Save decided listing ids. The upstream SHA changes only when none remain.

    Closed ids are remembered on every save. They are not emailed, and they
    do not count as newly decided listings. Quant-scraper README SHAs are
    stored only when this poll finished every new company.
    """
    if dry_run:
        return 0
    closed = closed_ids or set()
    newly_closed = closed - state.seen_ids
    state.seen_ids |= _seen_id_strings(decided_rows)
    state.seen_ids |= closed
    for row in decided_rows:
        state.seen_apply_keys |= _stored_apply_keys(row)
    _remember_quant_posted(state, decided_rows)
    if complete:
        state.listings_sha = new_sha
        state.closed_ids_sha = new_sha
        if quant_shas is not None:
            state.quant_scraper_shas = dict(quant_shas)
            state.quant_scraper_bootstrapped = True
    save_state(state, state_path)
    if newly_closed:
        print(
            f"Remembered {len(newly_closed)} closed listing(s) without emailing.",
            file=sys.stderr,
        )
    print(
        f"Saved state ({len(decided_rows)} new id(s), sha={state.listings_sha[:12]}...).",
        file=sys.stderr,
    )
    return 0


def run(argv: list[str] | None = None) -> int:
    """Parse CLI args, run one poll cycle, return process exit code.

    Args:
        argv: Arguments (defaults to ``sys.argv[1:]``).

    Returns:
        ``0`` on success, ``1`` on usage/runtime errors, ``2`` when the user must
        run ``--bootstrap`` first.
    """
    parser = argparse.ArgumentParser(
        description="Poll SimplifyJobs Summer2027-Internships listings.json and "
        "quant-scraper internship READMEs, filter by README rules, and track "
        "new IDs in local state.",
        epilog="Filter defaults: notifier.toml in the current directory, or "
        "NOTIFIER_CONFIG, unless --no-config-file. Override with --source / "
        "--category / --all-categories. Email: SMTP_HOST, SMTP_FROM, SMTP_TO; "
        "optional SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD, SMTP_SUBJECT_PREFIX, "
        "SMTP_QUANT_TO.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        metavar="PATH",
        help="TOML file with source and categories (default: NOTIFIER_CONFIG or "
        "./notifier.toml when that file exists).",
    )
    parser.add_argument(
        "--no-config-file",
        action="store_true",
        help="Ignore notifier.toml and NOTIFIER_CONFIG even if they exist.",
    )
    parser.add_argument(
        "--source",
        choices=("summer2027", "offseason", "all"),
        default=None,
        help="Which upstream README logic to mirror (overrides notifier.toml).",
    )
    parser.add_argument(
        "--category",
        action="append",
        dest="categories",
        default=None,
        metavar="NAME",
        help="Restrict to this category (repeatable); overrides notifier.toml.",
    )
    parser.add_argument(
        "--all-categories",
        action="store_true",
        help="Include every category for the chosen source (overrides notifier.toml).",
    )
    parser.add_argument(
        "--state-path",
        type=Path,
        default=None,
        help="JSON state file (default: per-OS app data path).",
    )
    parser.add_argument(
        "--prestige-cache-path",
        type=Path,
        default=None,
        help="Company prestige JSON cache (default: beside the local state file).",
    )
    parser.add_argument(
        "--ref",
        default=github_listings.DEFAULT_REF,
        help="Upstream git ref (branch/tag/commit). Default: %(default)s.",
    )
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        help="Mark all current filtered listings as seen (no 'new' output). "
        "Use once before normal polling.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print actions but do not write state.",
    )
    parser.add_argument(
        "--ranking-budget-seconds",
        type=float,
        default=DEFAULT_RANKING_BUDGET_SECONDS,
        help="Stop starting new company lookups or refreshes after this many seconds "
        "(default: %(default)s). Companies with a fresh cached score are still emailed.",
    )
    ns = parser.parse_args(argv)
    if ns.ranking_budget_seconds < 0:
        print("error: --ranking-budget-seconds must be zero or greater", file=sys.stderr)
        return 1

    try:
        cfg_path = None if ns.no_config_file else resolve_config_path(ns.config)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    file_cfg: NotifierTomlConfig | None = None
    if cfg_path is not None:
        file_cfg = load_notifier_toml(cfg_path)
        print(f"Using notifier config: {cfg_path.resolve()}", file=sys.stderr)

    try:
        source, all_categories, categories, exclude_categories = _merge_filter_options(
            ns, file_cfg
        )
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    state_path: Path | None = ns.state_path
    state = load_state(state_path)
    prestige_cache_path: Path | None = ns.prestige_cache_path
    if prestige_cache_path is None and state_path is not None:
        prestige_cache_path = state_path.with_name("company-prestige-cache.json")
    prestige_config = (
        file_cfg.prestige if file_cfg is not None else PrestigeTomlConfig()
    )
    countries = list(file_cfg.countries) if file_cfg is not None else []
    include_graduate_degrees = (
        file_cfg.include_graduate_degrees if file_cfg is not None else True
    )
    prestige_cache = (
        load_prestige_cache(prestige_cache_path)
        if prestige_config.enabled
        else PrestigeCache()
    )

    meta = github_listings.get_listings_metadata(ref=ns.ref)
    new_sha: str = meta["sha"]
    quant_poll = fetch_quant_scraper(
        state.quant_scraper_shas,
        force=(
            not state.quant_scraper_bootstrapped
            or not state.quant_scraper_posted_baselined
        ),
        annotate_countries=bool(countries),
    )

    sha_unchanged = bool(state.listings_sha) and new_sha == state.listings_sha
    closed_recorded = state.closed_ids_sha == new_sha
    if not ns.bootstrap and sha_unchanged and closed_recorded and not quant_poll.changed:
        print("No upstream change (listings.json blob sha unchanged).", file=sys.stderr)
        _refresh_prestige_cache(
            prestige_config,
            prestige_cache,
            prestige_cache_path,
            dry_run=ns.dry_run,
            budget_seconds=ns.ranking_budget_seconds,
        )
        return 0

    raw = github_listings.fetch_listings_json(meta["download_url"])
    closed_ids = _closed_listing_ids(raw)
    if not ns.bootstrap and sha_unchanged and not quant_poll.changed:
        print(
            "No upstream change (listings.json blob sha unchanged). "
            f"Remembering {len(closed_ids)} closed listing(s).",
            file=sys.stderr,
        )
        if not ns.dry_run:
            state.seen_ids |= closed_ids
            state.closed_ids_sha = new_sha
            save_state(state, state_path)
        _refresh_prestige_cache(
            prestige_config,
            prestige_cache,
            prestige_cache_path,
            dry_run=ns.dry_run,
            budget_seconds=ns.ranking_budget_seconds,
        )
        return 0

    filtered = _apply_source(raw, source)
    if not all_categories:
        filtered = filters.filter_by_categories(filtered, set(categories))
    if exclude_categories:
        filtered = filters.filter_excluding_categories(filtered, set(exclude_categories))
    if countries:
        filtered = filters.filter_by_countries(filtered, set(countries))
    if not include_graduate_degrees:
        filtered = filters.filter_undergraduate_only(filtered)

    simplify_url_keys = collect_url_keys(raw)
    quant_rows = _select_quant_rows(
        quant_poll.listings,
        source=source,
        all_categories=all_categories,
        categories=categories,
        exclude_categories=exclude_categories,
        countries=countries,
        include_graduate_degrees=include_graduate_degrees,
    )
    fresh_quant: list[dict[str, Any]] = []
    listed_in_simplify: list[dict[str, Any]] = []
    already_listed = 0
    for row in quant_rows:
        if _stored_apply_keys(row) & simplify_url_keys:
            already_listed += 1
            listed_in_simplify.append(row)
            continue
        fresh_quant.append(row)
    if quant_poll.changed:
        print(
            f"Quant scraper: {len(fresh_quant)} internship(s) are not in "
            f"SimplifyJobs ({already_listed} already listed there).",
            file=sys.stderr,
        )

    if ns.bootstrap:
        ids = _seen_id_strings(filtered) | closed_ids | _seen_id_strings(fresh_quant)
        if not ns.dry_run:
            state.seen_ids |= ids
            for row in fresh_quant:
                state.seen_apply_keys |= _stored_apply_keys(row)
            _remember_quant_posted(state, fresh_quant)
            state.listings_sha = new_sha
            state.closed_ids_sha = new_sha
            state.quant_scraper_shas = dict(quant_poll.shas)
            state.quant_scraper_bootstrapped = True
            state.quant_scraper_posted_baselined = True
            save_state(state, state_path)
        print(
            f"Bootstrap: marked {len(ids)} listing(s) as seen "
            f"({'dry-run, not saved' if ns.dry_run else 'saved'}).",
            file=sys.stderr,
        )
        return 0

    if not state.seen_ids and not ns.dry_run:
        print(
            "State has no seen_ids yet. Run once with --bootstrap, then poll without it.",
            file=sys.stderr,
        )
        return 2

    quant_shas_when_complete: dict[str, str] | None = None
    if not state.quant_scraper_bootstrapped and quant_poll.changed:
        print(
            f"Quant scraper: first poll, marking {len(fresh_quant)} current "
            "internship(s) as seen without emailing.",
            file=sys.stderr,
        )
        if not ns.dry_run:
            state.seen_ids |= _seen_id_strings(fresh_quant)
            for row in fresh_quant:
                state.seen_apply_keys |= _stored_apply_keys(row)
            _remember_quant_posted(state, fresh_quant)
            state.quant_scraper_shas = dict(quant_poll.shas)
            state.quant_scraper_bootstrapped = True
            state.quant_scraper_posted_baselined = True
        fresh_quant = []
    elif quant_poll.changed:
        quant_shas_when_complete = dict(quant_poll.shas)

    fresh_quant = _select_quant_notifications(
        fresh_quant,
        state,
        dry_run=ns.dry_run,
    )
    reposts = [row for row in fresh_quant if row.get("_quant_repost")]
    if reposts:
        print(
            f"Quant scraper: {len(reposts)} reposted internship(s) with a later posted date.",
            file=sys.stderr,
        )
    if quant_poll.changed and not ns.dry_run:
        state.quant_scraper_posted_baselined = True

    covered: list[str] = []
    simplify_new: list[dict[str, Any]] = []
    for listing in filtered:
        listing_id = str(listing.get("id") or "")
        if not listing_id or listing_id in state.seen_ids:
            continue
        if url_keys(str(listing.get("url") or "")) & state.seen_apply_keys:
            covered.append(listing_id)
            continue
        simplify_new.append(listing)
    if covered and not ns.dry_run:
        state.seen_ids.update(covered)
        print(
            f"Skipped {len(covered)} SimplifyJobs listing(s) already sent from "
            "quant-scraper.",
            file=sys.stderr,
        )

    quant_new = list(fresh_quant)
    new_rows = [*simplify_new, *quant_new]
    if (os.environ.get("SMTP_QUANT_TO") or "").strip():
        simplify_new_keys = collect_url_keys(simplify_new)
        for row in listed_in_simplify:
            listing_id = str(row.get("id") or "")
            if not listing_id or listing_id in state.seen_ids:
                continue
            if not (_stored_apply_keys(row) & simplify_new_keys):
                continue
            row["_quant_preview_only"] = True
            new_rows.append(row)
    if not new_rows:
        _refresh_prestige_cache(
            prestige_config,
            prestige_cache,
            prestige_cache_path,
            dry_run=ns.dry_run,
            budget_seconds=ns.ranking_budget_seconds,
        )
        return _finish_poll(
            state,
            state_path,
            new_sha=new_sha,
            decided_rows=[],
            dry_run=ns.dry_run,
            complete=True,
            closed_ids=closed_ids,
            quant_shas=quant_shas_when_complete,
        )

    if not prestige_config.enabled:
        _deliver_notifications(
            new_rows,
            state=state,
            prestige_config=prestige_config,
            prestige_cache=prestige_cache,
            dry_run=ns.dry_run,
        )
        if ns.dry_run:
            print(
                f"Dry-run: {len(new_rows)} new listing(s), {len(new_rows)} eligible "
                "(state and prestige cache not saved).",
                file=sys.stderr,
            )
            return 0
        return _finish_poll(
            state,
            state_path,
            new_sha=new_sha,
            decided_rows=new_rows,
            dry_run=False,
            complete=True,
            closed_ids=closed_ids,
            quant_shas=quant_shas_when_complete,
        )

    threshold = _ensure_prestige_threshold(
        prestige_config,
        prestige_cache,
        prestige_cache_path,
        dry_run=ns.dry_run,
    )
    if threshold is None:
        return _finish_poll(
            state,
            state_path,
            new_sha=new_sha,
            decided_rows=[],
            dry_run=ns.dry_run,
            complete=False,
            closed_ids=closed_ids,
            quant_shas=quant_shas_when_complete,
        )

    order, groups = _group_rows_by_company(new_rows)
    fresh_known: list[str] = []
    stale_known: list[str] = []
    unknown: list[str] = []
    for key in order:
        assessment = prestige_cache.get(_company_name(groups[key][0]))
        if assessment is None:
            unknown.append(key)
        elif assessment_is_stale(assessment):
            stale_known.append(key)
        else:
            fresh_known.append(key)

    deadline = time.monotonic() + ns.ranking_budget_seconds
    known_rows = [row for key in fresh_known for row in groups[key]]
    known_eligible = _eligible_rows(known_rows, prestige_cache, threshold)
    _deliver_notifications(
        known_eligible,
        state=state,
        prestige_config=prestige_config,
        prestige_cache=prestige_cache,
        dry_run=ns.dry_run,
    )
    if not ns.dry_run and known_rows:
        _finish_poll(
            state,
            state_path,
            new_sha=new_sha,
            decided_rows=known_rows,
            dry_run=False,
            complete=False,
            closed_ids=closed_ids,
            quant_shas=quant_shas_when_complete,
        )

    refreshed: list[str] = []
    deferred: list[str] = []
    if stale_known:
        print(
            f"Prestige refresh: {len(stale_known)} stale listed company or companies, "
            f"up to {DEFAULT_REFRESH_BATCH_SIZE} per request.",
            file=sys.stderr,
        )
        refreshed, deferred = _refresh_listed_until_budget(
            stale_known,
            groups,
            prestige_cache,
            deadline=deadline,
            dry_run=ns.dry_run,
            cache_path=prestige_cache_path,
        )
    refreshed_rows = [row for key in refreshed for row in groups[key]]
    refreshed_eligible = _eligible_rows(refreshed_rows, prestige_cache, threshold)
    _deliver_notifications(
        refreshed_eligible,
        state=state,
        prestige_config=prestige_config,
        prestige_cache=prestige_cache,
        dry_run=ns.dry_run,
    )
    if not ns.dry_run and refreshed_rows:
        _finish_poll(
            state,
            state_path,
            new_sha=new_sha,
            decided_rows=refreshed_rows,
            dry_run=False,
            complete=False,
            closed_ids=closed_ids,
            quant_shas=quant_shas_when_complete,
        )

    ranked: list[str] = []
    if unknown:
        print(
            f"Prestige ranking: {len(unknown)} uncached company or companies, "
            "one company per request.",
            file=sys.stderr,
        )
        try:
            ranked, unknown_deferred = _rank_until_budget(
                unknown,
                groups,
                prestige_cache,
                deadline=deadline,
                dry_run=ns.dry_run,
                cache_path=prestige_cache_path,
            )
            deferred.extend(unknown_deferred)
        except RuntimeError as exc:
            print(f"Warning: prestige ranking skipped: {exc}", file=sys.stderr)
            deferred.extend(unknown)

    ranked_rows = [row for key in ranked for row in groups[key]]
    ranked_eligible = _eligible_rows(ranked_rows, prestige_cache, threshold)
    _deliver_notifications(
        ranked_eligible,
        state=state,
        prestige_config=prestige_config,
        prestige_cache=prestige_cache,
        dry_run=ns.dry_run,
    )
    decided = [*known_rows, *refreshed_rows, *ranked_rows]
    print(
        "Prestige filter: "
        f"{len(known_eligible) + len(refreshed_eligible) + len(ranked_eligible)} of "
        f"{len(decided)} decided listing(s) met minimum score {threshold}.",
        file=sys.stderr,
    )
    if deferred:
        print(
            f"Prestige ranking deferred {len(deferred)} company or companies "
            "to the next poll.",
            file=sys.stderr,
        )
    if ns.dry_run:
        print(
            f"Dry-run: {len(new_rows)} new listing(s), "
            f"{len(known_eligible) + len(refreshed_eligible) + len(ranked_eligible)} "
            "eligible "
            "(state and prestige cache not saved).",
            file=sys.stderr,
        )
        return 0
    if not ns.dry_run and ranked_rows:
        _finish_poll(
            state,
            state_path,
            new_sha=new_sha,
            decided_rows=ranked_rows,
            dry_run=False,
            complete=False,
            closed_ids=closed_ids,
            quant_shas=quant_shas_when_complete,
        )
    remaining = _remaining_budget(deadline)
    if remaining > 0:
        _refresh_prestige_cache(
            prestige_config,
            prestige_cache,
            prestige_cache_path,
            dry_run=ns.dry_run,
            budget_seconds=remaining,
        )
    return _finish_poll(
        state,
        state_path,
        new_sha=new_sha,
        decided_rows=[],
        dry_run=False,
        complete=not deferred,
        closed_ids=closed_ids,
        quant_shas=quant_shas_when_complete,
    )


def main() -> None:
    """Entry point for ``python -m internship_notifier`` / console script."""
    load_dotenv(override=False)
    alt = (os.environ.get("DOTENV_PATH") or "").strip()
    if alt:
        load_dotenv(dotenv_path=Path(alt), override=False)
    try:
        raise SystemExit(run())
    except (RuntimeError, ValueError, OSError, smtplib.SMTPException) as e:
        print(f"error: {e}", file=sys.stderr)
        raise SystemExit(1) from e

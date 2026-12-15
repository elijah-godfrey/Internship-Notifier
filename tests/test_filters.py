"""Unit tests for internship_notifier.filters."""

from __future__ import annotations

import pytest

from internship_notifier.filters import (
    DEFAULT_SUMMER_EARLIEST_DATE_POSTED,
    filter_by_categories,
    filter_by_countries,
    filter_excluding_categories,
    filter_off_season,
    filter_summer,
    filter_undergraduate_only,
    infer_country_codes,
)


def _summer_listing(
    *,
    visible: bool = True,
    active: bool = True,
    terms: list[str] | None = None,
    date_posted: int = DEFAULT_SUMMER_EARLIEST_DATE_POSTED + 1,
    company_url: str = "https://example.com",
    listing_id: str = "1",
) -> dict:
    return {
        "id": listing_id,
        "is_visible": visible,
        "active": active,
        "terms": terms or ["Summer 2027"],
        "date_posted": date_posted,
        "company_url": company_url,
        "category": "Software Engineering",
    }


class TestFilterSummer:
    def test_keeps_visible_summer_after_cutoff_not_blocked(self) -> None:
        row = _summer_listing()
        assert filter_summer([row]) == [row]

    def test_drops_not_visible(self) -> None:
        row = _summer_listing(visible=False)
        assert filter_summer([row]) == []

    def test_drops_inactive(self) -> None:
        row = _summer_listing(active=False)
        assert filter_summer([row]) == []

    def test_drops_without_summer_year_term(self) -> None:
        row = _summer_listing(terms=["Fall 2025"])
        assert filter_summer([row]) == []

    def test_drops_previous_summer_year(self) -> None:
        row = _summer_listing(terms=["Summer 2026"])
        assert filter_summer([row]) == []

    def test_drops_on_or_before_earliest_date(self) -> None:
        row = _summer_listing(date_posted=DEFAULT_SUMMER_EARLIEST_DATE_POSTED)
        assert filter_summer([row]) == []

    def test_drops_blocked_company_url(self) -> None:
        row = _summer_listing(company_url="https://simplify.jobs/c/Jerry/about")
        assert filter_summer([row]) == []

    def test_custom_blocked_override_can_allow_default_blocked(self) -> None:
        row = _summer_listing(company_url="https://simplify.jobs/c/Jerry/about")
        out = filter_summer([row], blocked_companies=frozenset())
        assert out == [row]


class TestFilterOffSeason:
    def test_keeps_visible_off_season_without_summer(self) -> None:
        row = {
            "id": "a",
            "is_visible": True,
            "active": True,
            "terms": ["Fall 2025"],
            "category": "Software Engineering",
        }
        assert filter_off_season([row]) == [row]

    def test_drops_not_visible(self) -> None:
        row = {
            "id": "a",
            "is_visible": False,
            "active": True,
            "terms": ["Fall 2025"],
        }
        assert filter_off_season([row]) == []

    def test_drops_inactive(self) -> None:
        row = {
            "id": "a",
            "is_visible": True,
            "active": False,
            "terms": ["Fall 2025"],
        }
        assert filter_off_season([row]) == []

    def test_drops_when_no_fall_winter_spring_in_terms(self) -> None:
        row = {
            "id": "a",
            "is_visible": True,
            "active": True,
            "terms": ["Co-op"],
        }
        assert filter_off_season([row]) == []

    def test_drops_when_any_term_contains_summer(self) -> None:
        row = {
            "id": "a",
            "is_visible": True,
            "active": True,
            "terms": ["Fall 2025", "Summer 2026"],
        }
        assert filter_off_season([row]) == []


class TestFilterByCategories:
    def test_empty_categories_raises(self) -> None:
        with pytest.raises(ValueError, match="categories must be non-empty"):
            filter_by_categories([], set())

    def test_keeps_only_allowed_categories(self) -> None:
        rows = [
            {"id": "1", "category": "Software Engineering"},
            {"id": "2", "category": "Data Science"},
        ]
        out = filter_by_categories(rows, {"Software Engineering"})
        assert out == [rows[0]]

    def test_short_tag_matches_readme_name(self) -> None:
        rows = [
            {"id": "1", "category": "Software"},
            {"id": "2", "category": "Software Engineering"},
            {"id": "3", "category": "Hardware"},
        ]
        out = filter_by_categories(rows, {"Software Engineering"})
        assert out == rows[:2]
        assert filter_by_categories(rows, {"Software"}) == rows[:2]

    def test_drops_missing_category(self) -> None:
        rows = [{"id": "1"}]
        assert filter_by_categories(rows, {"Software Engineering"}) == []


class TestFilterExcludingCategories:
    def test_empty_exclusion_keeps_every_listing(self) -> None:
        rows = [{"id": "1", "category": "Hardware Engineering"}]
        assert filter_excluding_categories(rows, set()) == rows

    def test_drops_only_named_categories(self) -> None:
        rows = [
            {"id": "1", "category": "Hardware Engineering"},
            {"id": "2", "category": "Software Engineering"},
            {"id": "3"},
        ]
        assert filter_excluding_categories(rows, {"Hardware Engineering"}) == rows[1:]

    def test_readme_name_also_drops_short_tag(self) -> None:
        rows = [
            {"id": "1", "category": "Hardware"},
            {"id": "2", "category": "hardware engineering"},
            {"id": "3", "category": "Software"},
            {"id": "4", "category": "Product Management"},
            {"id": "5"},
        ]
        kept = filter_excluding_categories(
            rows,
            {"Hardware Engineering", "Product"},
        )
        assert kept == [rows[2], rows[4]]

    def test_quantitative_finance_name_also_drops_quant_tag(self) -> None:
        rows = [
            {"id": "1", "category": "Quant"},
            {"id": "2", "category": "Quantitative Finance"},
            {"id": "3", "category": "Software"},
        ]
        kept = filter_excluding_categories(rows, {"Quantitative Finance"})
        assert kept == [rows[2]]


class TestUndergraduateOnly:
    def test_keeps_roles_a_bachelors_student_can_apply_to(self) -> None:
        rows = [
            {"id": "bs", "title": "Software Engineer Intern", "degrees": ["Bachelor's"]},
            {
                "id": "both",
                "title": "Software Engineer Intern",
                "degrees": ["Bachelor's", "Master's"],
            },
            {"id": "blank", "title": "Software Engineer Intern"},
            {"id": "data", "title": "Master Data Management Intern"},
        ]
        assert filter_undergraduate_only(rows) == rows

    def test_drops_graduate_only_roles(self) -> None:
        rows = [
            {"id": "ms", "title": "Software Engineer Intern", "degrees": ["Master's"]},
            {"id": "phd", "title": "Research Intern", "degrees": ["PhD"]},
            {"id": "mba", "title": "Finance Intern", "degrees": ["MBA"]},
            {"id": "title", "title": "PhD Research Intern"},
        ]
        assert filter_undergraduate_only(rows) == []


class TestCountryFilter:
    def test_reads_state_province_and_country_text(self) -> None:
        assert infer_country_codes(
            [
                "Santa Clara, CA",
                "Montreal, QC, Canada",
                "London, UK",
                "Remote in USA",
                "Remote in US",
                "NYC",
                "Paris, TX",
                "London, ON",
                "Edinburgh, Scotland",
                "United States (anywhere)",
            ]
        ) == {"US", "CA", "GB"}

    def test_ignores_other_countries_and_blank_text(self) -> None:
        assert infer_country_codes(["Singapore", "Dublin, Ireland", "", "—"]) == set()

    def test_keeps_a_listing_when_any_location_is_allowed(self) -> None:
        rows = [
            {"id": "us", "locations": ["New York, NY", "Singapore"]},
            {"id": "uk", "locations": ["London, UK"]},
            {"id": "sg", "locations": ["Singapore"]},
            {"id": "blank", "locations": []},
        ]
        kept = filter_by_countries(rows, {"US", "CA", "GB"})
        assert [row["id"] for row in kept] == ["us", "uk"]

    def test_quant_scraper_codes_are_not_guessed_from_the_city(self) -> None:
        rows = [
            {"id": "labeled", "locations": ["New York"], "countries": ["SG"]},
            {"id": "missing", "locations": ["New York"], "countries": []},
            {"id": "mixed", "locations": ["London"], "countries": ["GB", "SG"]},
        ]
        kept = filter_by_countries(rows, {"US", "GB"})
        assert [row["id"] for row in kept] == ["mixed"]

    def test_empty_allow_list_keeps_every_listing(self) -> None:
        rows = [{"id": "sg", "locations": ["Singapore"]}]
        assert filter_by_countries(rows, set()) == rows

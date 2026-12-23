"""Unit tests for internship_notifier.filters."""

from __future__ import annotations

import pytest

from internship_notifier.filters import (
    DEFAULT_SUMMER_EARLIEST_DATE_POSTED,
    filter_by_categories,
    filter_by_countries,
    filter_excluding_categories,
    filter_off_season,
    filter_software_related_quant_listings,
    filter_summer,
    filter_undergraduate_only,
    infer_country_codes,
    is_software_related_quant_listing,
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


class TestSoftwareRelatedQuantTitles:
    def test_keeps_software_ml_and_infra_titles(self) -> None:
        titles = [
            "Software Engineer Intern",
            "Quantitative Developer Intern",
            "System Dev Engineer Internship 2027",
            "Campus Systems Engineer (Intern)",
            "Software Engineering Intern - AI Tools for Hardware Engineering",
            "Security Engineer Intern",
            "Data Engineer Intern",
            "AI Software Engineer Intern",
            "Software Engineering Intern, AI Inference Systems - Summer 2027",
            "FY27 Intern - GPU Compiler Development Internship - Canada (4 months)",
        ]
        for title in titles:
            assert is_software_related_quant_listing(
                {"title": title, "category": "Software Engineering"}
            ), title

    def test_drops_marketing_support_science_and_hardware_titles(self) -> None:
        rows = [
            {
                "title": "Technical Marketing Engineer Intern, Physical AI",
                "category": "Software Engineering",
            },
            {
                "title": "Account Cloud Engineer (ACE) Intern",
                "category": "Software Engineering",
            },
            {
                "title": "Cloud Service Centre Site Reliability Developer Intern",
                "category": "Software Engineering",
            },
            {
                "title": "Surrogate Modeling Intern, AI Thermals, Fluids and Materials",
                "category": "Software Engineering",
            },
            {
                "title": "AI Platform & Strategy Intern",
                "category": "Software Engineering",
            },
            {
                "title": "2027 Intern - Design Research",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Hardware Engineer Internship - Summer 2027",
                "category": "Software Engineering",
            },
            {
                "title": (
                    "Associate Engagement Manager Intern- National Security, "
                    "AWS Professional Services"
                ),
                "category": "Software Engineering",
            },
            {
                "title": "Developer Relationship Management Intern, NVIDIA DRIVE Automotive",
                "category": "Software Engineering",
            },
            {
                "title": "Applied Scientist Intern, Prime Air Flight Sciences - Vehicle Design",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "2027 Intern - Experience Researcher",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Research Scientist Intern, Image Sensor Design and Characterization",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Intern Hardware Engineer (Embedded Systems and Python)",
                "category": "Hardware Engineering",
            },
            {
                "title": "NVIDIA 2027 Internships: Autonomous Vehicles and Robotics",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Formal Methods Research and Development",
                "category": "Software Engineering",
            },
            {
                "title": "Software Solutions Engineering Intern",
                "category": "Software Engineering",
            },
            {
                "title": "ASIC Firmware / Embedded Intern",
                "category": "Software Engineering",
            },
            {
                "title": "Machine Learning Researcher",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Quantitative Research Intern (NLP)",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Research Intern 2027",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "AI Research Scientist - Intern",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Research Engineer Intern",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Intern Conversion - Applied Scientist",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Deep Learning Scientist Intern, LLM, Multimodal and Agentic AI",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "2027 Applied Science Internship",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Internship - Site Reliability Engineer",
                "category": "Software Engineering",
            },
            {
                "title": "Machine Learning Engineer Intern",
                "category": "Software Engineering",
            },
            {
                "title": "Deep Learning Software Engineering Intern",
                "category": "Software Engineering",
            },
            {
                "title": "Reinforcement Learning Intern",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Math Libraries Intern, cuEST",
                "category": "Software Engineering",
            },
            {
                "title": "Sparse Linear Algebra Libraries Intern",
                "category": "Software Engineering",
            },
            {
                "title": "Cyber Security Intern",
                "category": "Software Engineering",
            },
            {
                "title": "Cybersecurity Intern - Summer 2027",
                "category": "Software Engineering",
            },
            {
                "title": "Cybersecurity Engineer",
                "category": "Software Engineering",
            },
            {
                "title": "Quality Assurance Engineer, Summer US 2027",
                "category": "Software Engineering",
            },
            {
                "title": "Intern, QA Engineer (Javascript) - 12 months",
                "category": "Software Engineering",
            },
            {
                "title": "Software QA Developer Intern - 2027",
                "category": "Software Engineering",
            },
            {
                "title": "SWQA Test Development Intern, GPU Communications Libraries - 2027",
                "category": "Software Engineering",
            },
            {
                "title": (
                    "Software Development Engineer in Test Intern"
                    "(TikTok-Testing)- 2027 Summer"
                ),
                "category": "Software Engineering",
            },
            {
                "title": "SDET Intern",
                "category": "Software Engineering",
            },
            {
                "title": "Technical Writer Intern, Developer Experience (Summer 2027)",
                "category": "Software Engineering",
            },
            {
                "title": "Data Science Intern (2027 Start)",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Data Science Analyst II (Intern) - Untied States",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "Software Engineering Intern, Test Development - 2027",
                "category": "Software Engineering",
            },
            {
                "title": "Test Development Software Engineering Intern - 2027",
                "category": "Software Engineering",
            },
            {
                "title": "CUDA Full Stack & AI Test Dev Intern - 2027",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": (
                    "FY27 Intern - Software Validation Engineering Internship "
                    "- Canada (16 months)"
                ),
                "category": "Software Engineering",
            },
            {
                "title": (
                    "Software Development Engineer Intern "
                    "(Global E-Commerce - Quality Platform & AI Test Automation)"
                ),
                "category": "Software Engineering",
            },
            {
                "title": "AI Demand Intelligence Intern, 2027 Summer U.S.",
                "category": "Software Engineering",
            },
            {
                "title": (
                    "Technical Learning Content Development Intern, "
                    "Physical AI - Summer 2027"
                ),
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "2027 Intern - AI & Architecture",
                "category": "Software Engineering",
            },
            {
                "title": "2027 Applied AI Engineer Intern, New York",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "MLOps Physical AI Data Intern - 2027",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": "AI-Driven BOM Generation & Management",
                "category": "Data Science, AI & Machine Learning",
            },
            {
                "title": (
                    "FY27 Intern - Embedded Software Engineering Intern "
                    "- Canada (16 months)"
                ),
                "category": "Software Engineering",
            },
            {
                "title": (
                    "FY27 Intern - Firmware/Embedded Software Engineering "
                    "Internship - Canada (12 or 16 months)"
                ),
                "category": "Software Engineering",
            },
        ]
        assert filter_software_related_quant_listings(rows) == []

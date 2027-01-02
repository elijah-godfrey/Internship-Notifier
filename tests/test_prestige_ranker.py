"""Unit tests for cached, LLM-backed company prestige ranking."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from internship_notifier.config_toml import PrestigeTomlConfig
from internship_notifier.prestige import CompanyPrestige, PrestigeCache
from internship_notifier.prestige_ranker import (
    DEFAULT_PRESTIGE_MODEL,
    OpenAIPrestigeRanker,
    PrestigeAssessmentOutput,
    PrestigeBatchOutput,
    PrestigeRankingError,
    get_or_rank_companies,
    get_or_rank_company,
    refresh_stale_companies,
    resolve_or_rank_minimum_score,
)


def _assessment(
    *,
    display_name: str = "Microsoft",
    score: int = 88,
    aliases: tuple[str, ...] = ("MSFT",),
) -> CompanyPrestige:
    return CompanyPrestige(
        display_name=display_name,
        prestige_score=score,
        confidence="high",
        reason="Strong software engineering reputation and career signal.",
        reviewed_at=date(2026, 7, 17),
        model="test-model",
        aliases=aliases,
    )


class StubRanker:
    def __init__(self, assessment: CompanyPrestige) -> None:
        self.assessment = assessment
        self.calls: list[str] = []
        self.batch_calls: list[list[str]] = []

    def rank_company(
        self,
        company_name: str,
        *,
        reviewed_at: date | None = None,
    ) -> CompanyPrestige:
        self.calls.append(company_name)
        return self.assessment

    def rank_companies(
        self,
        company_names: list[str],
        *,
        reviewed_at: date | None = None,
    ) -> list[CompanyPrestige]:
        self.batch_calls.append(company_names)
        self.calls.extend(company_names)
        return [self.assessment for _ in company_names]


class EchoRanker:
    def __init__(self) -> None:
        self.batch_calls: list[list[str]] = []

    def rank_company(
        self,
        company_name: str,
        *,
        reviewed_at: date | None = None,
    ) -> CompanyPrestige:
        return _assessment(display_name=company_name, aliases=())

    def rank_companies(
        self,
        company_names: list[str],
        *,
        reviewed_at: date | None = None,
    ) -> list[CompanyPrestige]:
        self.batch_calls.append(company_names)
        return [
            _assessment(display_name=company_name, aliases=())
            for company_name in company_names
        ]


class TestPrestigeAssessmentOutput:
    def test_rejects_score_outside_1_to_100(self) -> None:
        with pytest.raises(ValidationError):
            PrestigeAssessmentOutput(
                request_id="company_0",
                display_name="Example",
                prestige_score=101,
                confidence="high",
                reason="Example",
                aliases=[],
            )

    def test_rejects_unknown_fields(self) -> None:
        with pytest.raises(ValidationError):
            PrestigeAssessmentOutput.model_validate(
                {
                    "display_name": "Example",
                    "request_id": "company_0",
                    "prestige_score": 70,
                    "confidence": "medium",
                    "reason": "Example",
                    "aliases": [],
                    "unrequested": "value",
                }
            )

    def test_rejects_empty_aliases(self) -> None:
        with pytest.raises(ValidationError, match="aliases"):
            PrestigeAssessmentOutput(
                request_id="company_0",
                display_name="Example",
                prestige_score=70,
                confidence="medium",
                reason="Example",
                aliases=[""],
            )


class TestOpenAIPrestigeRanker:
    def test_structured_response_becomes_cache_assessment(self) -> None:
        client = MagicMock()
        client.responses.parse.return_value = SimpleNamespace(
            output_parsed=PrestigeBatchOutput(
                assessments=[
                    PrestigeAssessmentOutput(
                        request_id="company_0",
                        display_name="Meta",
                        prestige_score=94,
                        confidence="high",
                        reason="Exceptional global software engineering career signal.",
                        aliases=["Meta Platforms"],
                    )
                ]
            )
        )
        ranker = OpenAIPrestigeRanker(client=client)

        result = ranker.rank_company(
            "Facebook",
            reviewed_at=date(2026, 7, 17),
        )

        assert result.display_name == "Meta"
        assert result.prestige_score == 94
        assert result.reviewed_at == date(2026, 7, 17)
        assert result.model == DEFAULT_PRESTIGE_MODEL
        assert "Facebook" in result.aliases
        kwargs = client.responses.parse.call_args.kwargs
        assert kwargs["text_format"] is PrestigeBatchOutput
        assert kwargs["tools"] == [{"type": "web_search"}]
        assert "Facebook" in kwargs["input"]
        assert "identify the real company" in kwargs["instructions"]
        assert "display_name must be only the company's common name" in kwargs["instructions"]
        assert (
            "The reason must be concise and must not claim facts you do not know."
            in kwargs["instructions"]
        )

    def test_each_company_uses_its_own_api_call(self) -> None:
        client = MagicMock()
        ranker = OpenAIPrestigeRanker(client=client)

        with pytest.raises(ValueError, match="at most 10"):
            ranker.rank_companies([f"Company {index}" for index in range(11)])
        client.responses.parse.assert_not_called()

        client.responses.parse.side_effect = [
            SimpleNamespace(
                output_parsed=PrestigeBatchOutput(
                    assessments=[
                        PrestigeAssessmentOutput(
                            request_id="company_0",
                            display_name=name,
                            prestige_score=80,
                            confidence="high",
                            reason="Strong software engineering career signal.",
                            aliases=[],
                        )
                    ]
                )
            )
            for name in ("Acme", "Beta")
        ]
        assert ranker.rank_company("Acme").display_name == "Acme"
        assert ranker.rank_company("Beta").display_name == "Beta"
        assert client.responses.parse.call_count == 2

    def test_request_id_mapping_tolerates_malformed_echoed_unicode(self) -> None:
        client = MagicMock()
        client.responses.parse.return_value = SimpleNamespace(
            output_parsed=PrestigeBatchOutput(
                assessments=[
                    PrestigeAssessmentOutput(
                        request_id="company_0",
                        display_name="AtkinsR\x00e9alis",
                        prestige_score=65,
                        confidence="medium",
                        reason="Established engineering employer.",
                        aliases=[],
                    )
                ]
            )
        )
        ranker = OpenAIPrestigeRanker(client=client)

        result = ranker.rank_company("AtkinsRéalis")

        assert result.display_name == "AtkinsRéalis"

    def test_missing_company_in_batch_response_is_rejected(self) -> None:
        client = MagicMock()
        client.responses.parse.return_value = SimpleNamespace(
            output_parsed=PrestigeBatchOutput(
                assessments=[
                    PrestigeAssessmentOutput(
                        request_id="company_0",
                        display_name="Acme",
                        prestige_score=80,
                        confidence="high",
                        reason="Strong software engineering career signal.",
                        aliases=[],
                    )
                ]
            )
        )
        ranker = OpenAIPrestigeRanker(client=client)

        with pytest.raises(PrestigeRankingError, match="omitted"):
            ranker.rank_companies(["Acme", "Beta"])
        client.responses.parse.assert_called_once()

    def test_model_can_be_overridden(self) -> None:
        client = MagicMock()
        ranker = OpenAIPrestigeRanker(client=client, model="custom-model")
        assert ranker.model == "custom-model"

    def test_missing_api_key_raises_clear_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        with pytest.raises(PrestigeRankingError, match="OPENAI_API_KEY"):
            OpenAIPrestigeRanker()

    def test_refusal_or_missing_parse_raises(self) -> None:
        client = MagicMock()
        client.responses.parse.return_value = SimpleNamespace(output_parsed=None)
        ranker = OpenAIPrestigeRanker(client=client)

        with pytest.raises(PrestigeRankingError, match="refused"):
            ranker.rank_company("Example")

    def test_client_error_is_wrapped(self) -> None:
        client = MagicMock()
        client.responses.parse.side_effect = RuntimeError("network unavailable")
        ranker = OpenAIPrestigeRanker(client=client)

        with pytest.raises(PrestigeRankingError, match="network unavailable"):
            ranker.rank_company("Example")


class TestCachedRanking:
    def test_cached_company_skips_ranker(self) -> None:
        cache = PrestigeCache()
        cached = _assessment()
        cache.put(cached)
        ranker = StubRanker(_assessment(score=50))

        result, changed = get_or_rank_company("MSFT", cache, ranker)

        assert result == cached
        assert changed is False
        assert ranker.calls == []

    def test_unknown_companies_are_ranked_one_at_a_time(self) -> None:
        companies = [f"Company {index}" for index in range(45)]
        ranker = EchoRanker()

        results, changed = get_or_rank_companies(
            companies,
            PrestigeCache(),
            ranker,
        )

        assert changed is True
        assert len(results) == 45
        assert [len(batch) for batch in ranker.batch_calls] == [1] * 45

    def test_successful_company_is_cached_before_later_failure(self) -> None:
        cache = PrestigeCache()
        ranker = MagicMock()
        ranker.rank_companies.side_effect = [
            [_assessment(display_name="Acme", aliases=())],
            PrestigeRankingError("invalid result"),
        ]
        on_change = MagicMock()

        with pytest.raises(PrestigeRankingError, match="Bad Company"):
            get_or_rank_companies(
                ["Acme", "Bad Company"],
                cache,
                ranker,
                on_cache_change=on_change,
            )

        assert cache.get("Acme") is not None
        assert cache.get("Bad Company") is None
        on_change.assert_called_once_with(cache)


class TestStaleRefresh:
    def test_refreshes_stale_company_and_preserves_old_names(self) -> None:
        cache = PrestigeCache()
        existing = CompanyPrestige(
            display_name="Facebook",
            prestige_score=90,
            confidence="high",
            reason="Old assessment.",
            reviewed_at=date(2025, 1, 1),
            model="old-model",
            aliases=("FB",),
        )
        cache.put(existing)
        ranker = MagicMock()
        ranker.rank_company.return_value = CompanyPrestige(
            display_name="Meta",
            prestige_score=94,
            confidence="high",
            reason="Refreshed assessment.",
            reviewed_at=date(2026, 7, 17),
            model="new-model",
            aliases=("Meta Platforms",),
        )
        ranker.rank_companies.return_value = [ranker.rank_company.return_value]

        result = refresh_stale_companies(
            cache,
            ranker,
            as_of=date(2026, 7, 17),
        )

        assert result.refreshed == 1
        assert result.failures == ()
        refreshed = cache.get("Facebook")
        assert refreshed is not None
        assert refreshed.display_name == "Meta"
        assert refreshed.prestige_score == 94
        assert cache.get("FB") == refreshed
        ranker.rank_companies.assert_called_once_with(
            ["Facebook"],
            reviewed_at=date(2026, 7, 17),
        )

    def test_refresh_batches_stale_companies_together(self) -> None:
        cache = PrestigeCache()
        cache.put(
            CompanyPrestige(
                display_name="First",
                prestige_score=60,
                confidence="low",
                reason="Old assessment.",
                reviewed_at=date(2025, 1, 1),
                model="old-model",
            )
        )
        cache.put(
            CompanyPrestige(
                display_name="Second",
                prestige_score=70,
                confidence="medium",
                reason="Old assessment.",
                reviewed_at=date(2025, 2, 1),
                model="old-model",
            )
        )
        ranker = MagicMock()
        ranker.rank_companies.return_value = [
            CompanyPrestige(
                display_name="First",
                prestige_score=61,
                confidence="high",
                reason="Refreshed assessment.",
                reviewed_at=date(2026, 7, 17),
                model="new-model",
            ),
            CompanyPrestige(
                display_name="Second",
                prestige_score=71,
                confidence="high",
                reason="Refreshed assessment.",
                reviewed_at=date(2026, 7, 17),
                model="new-model",
            ),
        ]

        result = refresh_stale_companies(
            cache,
            ranker,
            as_of=date(2026, 7, 17),
        )

        assert result.refreshed == 2
        ranker.rank_companies.assert_called_once_with(
            ["First", "Second"],
            reviewed_at=date(2026, 7, 17),
        )

    def test_refresh_failure_is_reported_and_other_entries_continue(self) -> None:
        cache = PrestigeCache()
        first = CompanyPrestige(
            display_name="First",
            prestige_score=60,
            confidence="low",
            reason="Old assessment.",
            reviewed_at=date(2025, 1, 1),
            model="old-model",
        )
        second = CompanyPrestige(
            display_name="Second",
            prestige_score=70,
            confidence="medium",
            reason="Old assessment.",
            reviewed_at=date(2025, 2, 1),
            model="old-model",
        )
        cache.put(first)
        cache.put(second)
        ranker = MagicMock()
        ranker.rank_companies.side_effect = PrestigeRankingError(
            "temporary API failure"
        )
        ranker.rank_company.side_effect = [
            PrestigeRankingError("temporary API failure"),
            CompanyPrestige(
                display_name="Second",
                prestige_score=75,
                confidence="high",
                reason="Refreshed assessment.",
                reviewed_at=date(2026, 7, 17),
                model="new-model",
            ),
        ]

        result = refresh_stale_companies(
            cache,
            ranker,
            as_of=date(2026, 7, 17),
        )

        assert result.refreshed == 1
        assert len(result.failures) == 1
        assert "First" in result.failures[0]
        assert cache.get("First") == first
        refreshed_second = cache.get("Second")
        assert refreshed_second is not None
        assert refreshed_second.prestige_score == 75


class TestUncachedRanking:
    def test_unknown_company_is_ranked_and_cached_once(self) -> None:
        cache = PrestigeCache()
        assessment = _assessment(display_name="Stripe", score=91)
        ranker = StubRanker(assessment)

        first, first_changed = get_or_rank_company("Stripe", cache, ranker)
        second, second_changed = get_or_rank_company("Stripe Inc.", cache, ranker)

        assert first == second == assessment
        assert first_changed is True
        assert second_changed is False
        assert ranker.calls == ["Stripe"]

    def test_unknown_company_without_ranker_fails_safely(self) -> None:
        with pytest.raises(PrestigeRankingError, match="no ranker"):
            get_or_rank_company("Unknown", PrestigeCache(), None)

    def test_benchmark_is_ranked_and_becomes_threshold(self) -> None:
        cache = PrestigeCache()
        ranker = StubRanker(_assessment(display_name="Stripe", score=91))
        config = PrestigeTomlConfig(benchmark_company="Stripe")

        threshold, changed = resolve_or_rank_minimum_score(config, cache, ranker)

        assert threshold == 91
        assert changed is True
        assert cache.get("Stripe") is not None

    def test_numeric_threshold_does_not_call_ranker(self) -> None:
        ranker = StubRanker(_assessment())
        threshold, changed = resolve_or_rank_minimum_score(
            PrestigeTomlConfig(minimum_score=75),
            PrestigeCache(),
            ranker,
        )
        assert threshold == 75
        assert changed is False
        assert ranker.calls == []

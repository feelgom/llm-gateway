"""Period usage is separate from the current UTC-month budget ledger."""

from datetime import date
from typing import Annotated

from pydantic import AwareDatetime, Field

from llm_gateway.dsql_models import Counter, Tokens
from llm_gateway.entities import Identifier, Record


class UsageMetrics(Record):
    """Known sums are partial when their corresponding unknown count is nonzero."""

    request_count: Counter
    unknown_count: Counter
    known_cost_microdollars: Counter | None
    error_count: Counter
    error_rate: Annotated[float, Field(ge=0, le=1)] | None
    tokens: Tokens
    unknown_tokens: Tokens
    latency_sample_count: Counter
    latency_p50_ms: Annotated[float, Field(ge=0)] | None
    latency_p95_ms: Annotated[float, Field(ge=0)] | None
    as_of: AwareDatetime | None


class DailyUsage(UsageMetrics):
    """Only dates with observations are returned; date boundaries use Asia/Seoul."""

    date: date


class UsageAggregate(UsageMetrics):
    """SQL result over current attempt revisions, without pagination."""

    daily: tuple[DailyUsage, ...]


class UsageSummary(UsageAggregate):
    """Authorized half-open period and read time accompany the data timestamp."""

    org_id: Identifier
    start: AwareDatetime = Field(serialization_alias="from")
    end: AwareDatetime = Field(serialization_alias="to")
    team_id: Identifier | None
    key_id: Identifier | None
    queried_at: AwareDatetime

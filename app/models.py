from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


Severity = Literal["critical", "high", "medium", "low"]
Category = Literal["security", "correctness", "performance", "style"]
JobStatus = Literal["queued", "running", "done", "failed"]


class Finding(BaseModel):
    id: str
    ruleId: str
    path: str
    line: int
    severity: Severity
    category: Category
    title: str
    evidence: str


class Usage(BaseModel):
    inputBytes: int
    chunks: int
    cacheHit: bool


class ReviewOptions(BaseModel):
    provider: Literal["mock", "llm"] = "mock"
    maxFindings: int = Field(default=100, ge=0)
    model_config = ConfigDict(extra="ignore")


class ReviewRequest(BaseModel):
    diff: str
    options: ReviewOptions = Field(default_factory=ReviewOptions)
    model_config = ConfigDict(extra="ignore")


class ErrorBody(BaseModel):
    code: str
    message: str


class ErrorEnvelope(BaseModel):
    error: ErrorBody


@dataclass(slots=True)
class StreamEvent:
    event: str
    data: dict[str, Any]


@dataclass(slots=True)
class JobRecord:
    job_id: str
    status: JobStatus
    diff: str
    provider: str
    max_findings: int
    work_key: str
    body_hash: str
    input_bytes: int
    chunks: int
    cache_hit: bool = False
    findings: list[Finding] = field(default_factory=list)
    full_findings: list[Finding] = field(default_factory=list)
    error: str | None = None
    events: list[StreamEvent] = field(default_factory=list)

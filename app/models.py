"""Pydantic request / response models."""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class PoolSwapRequest(BaseModel):
    blocks: list[str] = Field(..., min_length=1, description="IPv6 CIDRs of the new pool")
    note: str | None = None

    @field_validator("blocks")
    @classmethod
    def _strip(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item and item.strip()]


class LeaseRequest(BaseModel):
    site_id: str = Field(..., min_length=1, max_length=128)
    # Only meaningful on first allocation ("领用"); renewals keep the length
    # recorded on the existing lease and ignore this field.
    prefix_len: int | None = Field(default=None, ge=0, le=128)


class ReturnRequest(BaseModel):
    site_id: str = Field(..., min_length=1, max_length=128)
    lease_id: int = Field(..., ge=1)
    # The strict sub-prefix handed back to the pool.
    cidr: str = Field(..., min_length=1)


class LeaseView(BaseModel):
    lease_id: int
    # The segment originally handed out at allocation time, kept for
    # reference. The addresses the lease still actually holds are ``cidrs``.
    cidr: str
    cidrs: list[str]
    prefix_len: int
    pool_id: int
    expires_at: str
    current: bool


class LeaseResponse(BaseModel):
    site_id: str
    allocated: LeaseView | None = None
    legacy: list[LeaseView]
    renewed_in_place: bool
    note: str | None = None


class PoolView(BaseModel):
    pool_id: int
    created_at: str
    note: str | None
    blocks: list[str]
    active: bool


class ErrorResponse(BaseModel):
    detail: str

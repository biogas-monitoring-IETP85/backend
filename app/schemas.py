"""Pydantic models for dashboard, manual logs, configuration, and responses."""

from __future__ import annotations

from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


DataSource = Literal["real", "simulated", "replay"]
DemoSource = Literal["simulated", "replay"]


class SimulatedDemoRequest(BaseModel):
    scenario: Literal[
        "normal",
        "warmup",
        "sensor_disconnect",
        "dropout_backlog",
        "out_of_range",
    ] = "normal"
    count: int = Field(default=36, ge=5, le=200)
    replace: bool = True


class FeedEventCreate(BaseModel):
    event_time: Optional[str] = None
    event_type: Literal["seeding", "feeding", "stage_change", "maintenance"] = "feeding"
    feed_mass_kg: Optional[float] = Field(default=None, ge=0.0)
    description: Optional[str] = Field(default=None, max_length=500)
    operator: str = Field(min_length=1, max_length=100)


class ManualReadingCreate(BaseModel):
    recorded_at: Optional[str] = None
    reading_type: Literal["gas_bag_volume", "manual_temp", "manual_ph", "daily_log"]
    value: Optional[float] = None
    unit: Optional[str] = Field(default=None, max_length=32)
    operator: str = Field(min_length=1, max_length=100)
    notes: Optional[str] = Field(default=None, max_length=1000)


class ConfigUpdateRequest(BaseModel):
    updated_by: str = Field(min_length=1, max_length=100)
    updates: dict[str, Any]


class RegisterRequest(BaseModel):
    full_name: str = Field(min_length=2, max_length=100)
    email: str = Field(min_length=5, max_length=160)
    password: str = Field(min_length=8, max_length=128)
    confirm_password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=160)
    password: str = Field(min_length=1, max_length=128)


class DeviceConfigUpdateRequest(BaseModel):
    esp32_url: Optional[str] = Field(default=None, min_length=1, max_length=256)
    polling_enabled: Optional[bool] = None
    poll_interval_seconds: Optional[int] = Field(default=None, ge=5, le=86400)
    timeout_seconds: Optional[float] = Field(default=None, ge=1.0, le=60.0)
    device_id: Optional[str] = Field(default=None, min_length=1, max_length=64)

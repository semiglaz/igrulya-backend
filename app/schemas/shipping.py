from datetime import datetime
from decimal import Decimal
from pydantic import BaseModel, Field, ConfigDict
from app.models.entities import ShipmentStatus


class ShipmentCreate(BaseModel):
    provider: str = Field(pattern="^(cdek|ozon|5post)$")
    provider_shipment_id: str | None = Field(default=None, max_length=150)
    tracking_number: str | None = Field(default=None, max_length=120)
    cost: Decimal | None = Field(default=None, ge=0)
    recipient_snapshot: dict | None = None
    # Snapshot of the carrier's handover pickup point (not the customer's destination PVZ).
    sender_pickup_point_snapshot: dict | None = None


class ShipmentStatusUpdate(BaseModel):
    status: ShipmentStatus
    provider_status: str | None = Field(default=None, max_length=100)
    provider_event_id: str | None = Field(default=None, max_length=180)
    description: str | None = Field(default=None, max_length=2000)
    location: str | None = Field(default=None, max_length=250)
    event_time: datetime | None = None
    payload: dict | None = None


class ShipmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    order_id: str
    provider: str
    provider_shipment_id: str | None
    tracking_number: str | None
    status: ShipmentStatus
    cost: Decimal | None


class CDEKCreateRequest(BaseModel):
    """CDEK API v2 order payload. Required fields are validated by CDEK's current API schema."""
    cdek_payload: dict
    tracking_number: str | None = Field(default=None, max_length=120)
    sender_pickup_point_snapshot: dict | None = None

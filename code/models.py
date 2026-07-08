"""Plain data holders returned by the service (so callers don't touch raw rows)."""
from dataclasses import dataclass
from typing import Optional


@dataclass
class Slot:
    id: int
    provider_id: int
    provider_name: str
    specialty: str
    start_utc: str
    end_utc: str
    status: str


@dataclass
class Appointment:
    id: int
    slot_id: int
    patient_id: int
    provider_name: str
    start_utc: str
    status: str
    reason: Optional[str] = None
    idempotency_key: Optional[str] = None
    replayed: bool = False        # True if returned via idempotency (no new booking created)

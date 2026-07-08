"""Typed errors for the booking domain. Callers (and the agent's tools) branch on these."""


class BookingError(Exception):
    """Base class."""


class SlotUnavailable(BookingError):
    """The slot was already taken / held by someone else / not bookable. The #1 concurrency outcome:
    the loser of a race gets this, not a corrupted double-booking."""
    def __init__(self, slot_id):
        super().__init__(f"slot {slot_id} is no longer available")
        self.slot_id = slot_id


class SlotNotFound(BookingError):
    pass


class AppointmentNotFound(BookingError):
    pass


class InvalidRequest(BookingError):
    pass

"""Typed domain errors for the in-memory demo sandbox."""


class DemoRestrictedError(Exception):
    """Account-level action not available in demo mode (403 demo_restricted)."""

    def __init__(self, message: str = "This action is not available in demo mode"):
        super().__init__(message)


class DemoOnlyError(Exception):
    """Endpoint only available to an active demo session (403 demo_only)."""

    def __init__(self, message: str = "This endpoint is only available in demo mode"):
        super().__init__(message)


class DemoRecordLimitError(Exception):
    """Demo sandbox reached its per-session record cap (403 demo_record_limit_reached)."""

    def __init__(self, max_records: int):
        super().__init__(f"Demo session is limited to {max_records} records")
        self.max_records = max_records


class DemoSampleNotFoundError(Exception):
    """Unknown demo sample id (404 demo_sample_not_found)."""

    def __init__(self, sample_id: str):
        super().__init__(f"Demo sample not found: {sample_id}")
        self.sample_id = sample_id

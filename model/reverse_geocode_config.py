from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ReverseGeocodeConfig(BaseModel):
    """Settings of the shared Nominatim reverse-geocoding lookup (``config.json`` → ``reverse_geocode``).

    The defaults mirror the shipped ``config.json`` block, so direct downloader
    construction and tests work without loading the file, while ``run_download``
    injects the configured instance into every downloader and ``stamp_geocode``.

    Attributes:
        api_url: Nominatim reverse-geocode endpoint.
        file: Cached lookup CSV (``latitude,longitude,country_code,state_province``).
        user_agent: HTTP User-Agent identifying this application to Nominatim.
        key_decimals: Decimal places coordinates are keyed at (4 ≈ 11 m).
        request_timeout_seconds: Socket timeout of one reverse-geocode request.
        request_delay_seconds: Pause before every request (Nominatim 1 req/s policy).
        max_fetch_attempts: Attempts per coordinate before failing it.
        retry_backoff_seconds: Initial doubling delay after a transient failure.
        retry_backoff_max_seconds: Cap for backoff and a `Retry-After` hint.
        transient_http_status: HTTP statuses retried with backoff (rate limit, gateway).
        rate_limit_http_status: HTTP statuses that stop the remaining coordinates of the run.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    api_url: str = "https://nominatim.openstreetmap.org/reverse"
    file: str = "data/reverse_geocode.csv"
    user_agent: str = "GEO_Download/1.0"
    key_decimals: int = Field(default=4, ge=0)
    request_timeout_seconds: float = Field(default=30.0, gt=0)
    request_delay_seconds: float = Field(default=1.1, ge=0)
    max_fetch_attempts: int = Field(default=5, ge=1)
    retry_backoff_seconds: float = Field(default=2.0, gt=0)
    retry_backoff_max_seconds: float = Field(default=60.0, gt=0)
    transient_http_status: frozenset[int] = frozenset({429, 500, 502, 503, 504, 509, 629})
    rate_limit_http_status: frozenset[int] = frozenset({403, 429, 509, 629})

    @model_validator(mode="after")
    def _validate_backoff_cap(self) -> Self:
        if self.retry_backoff_max_seconds < self.retry_backoff_seconds:
            raise ValueError("retry_backoff_max_seconds must be >= retry_backoff_seconds")
        return self

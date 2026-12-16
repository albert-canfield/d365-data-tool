"""Finance & Operations OData client (`https://<env>.operations.dynamics.com/data/`)."""

from __future__ import annotations

from typing import Any

from d365tool.config import Profile, ProfileKind
from d365tool.connectors.odata import MultipartBatchMixin, ODataClient

DATA_PATH = "/data/"
# F&O serves at most 10,000 records per page.
MAX_PAGE_SIZE = 10_000


class FOClient(MultipartBatchMixin, ODataClient):
    kind = ProfileKind.FO
    max_batch = 100

    def __init__(self, profile: Profile, **kw: Any):
        page = min(int(kw.pop("page_size", MAX_PAGE_SIZE)), MAX_PAGE_SIZE)
        params = {"cross-company": "true"} if profile.cross_company else None
        super().__init__(
            profile,
            profile.url.rstrip("/") + DATA_PATH,
            page_size=page,
            default_params=params,
            **kw,
        )

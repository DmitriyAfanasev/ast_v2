from collections.abc import Awaitable, Callable
from enum import StrEnum


class OfferStage(StrEnum):
    CLASSIFYING = "classifying"
    EXTRACTING_REQUEST = "extracting_request"
    SEARCHING = "searching"
    LOADING_LISTINGS = "loading_listings"
    ANALYZING_LISTINGS = "analyzing_listings"
    PREPARING_PHOTOS = "preparing_photos"
    CREATING_PDF = "creating_pdf"
    PREPARING_REPLY = "preparing_reply"


class ProviderSearchStatus(StrEnum):
    SEARCHING = "searching"
    DONE = "done"
    FAILED = "failed"


ProviderProgress = dict[str, ProviderSearchStatus]
ReportProgress = Callable[[OfferStage, ProviderProgress | None], Awaitable[None]]

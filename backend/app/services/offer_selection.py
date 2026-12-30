"""Совместимые импорты правил подбора для существующих клиентов."""

from app.domain.offer_calculation import VatStatus as VatStatus
from app.offers.models import OfferCandidate as OfferCandidate
from app.offers.search.attempts import PREVIOUS_PRODUCTION_YEARS as PREVIOUS_PRODUCTION_YEARS
from app.offers.search.attempts import offer_search_attempts as offer_search_attempts
from app.offers.search.mileage import INITIAL_MILEAGE_KM as INITIAL_MILEAGE_KM
from app.offers.search.mileage import NEW_CAR_MAX_MILEAGE_KM as NEW_CAR_MAX_MILEAGE_KM
from app.offers.search.mileage import USED_CAR_MAX_MILEAGE_KM as USED_CAR_MAX_MILEAGE_KM
from app.offers.search.mileage import apply_mileage_default as apply_mileage_default
from app.offers.search.mileage import explicit_mileage_limit as explicit_mileage_limit
from app.offers.search.mileage import mileage_limits as mileage_limits
from app.offers.selection.eligibility import listing_rejections as listing_rejections
from app.offers.selection.eligibility import matches_required_evidence as matches_required_evidence
from app.offers.selection.model_matching import matches_mercedes_diesel as matches_mercedes_diesel
from app.offers.selection.model_matching import model_rejections as model_rejections
from app.offers.selection.pricing import final_price as final_price
from app.offers.selection.pricing import select_candidate as select_candidate
from app.offers.selection.ranking import preference_score as preference_score
from app.offers.selection.ranking import score_listing as score_listing
from app.offers.selection.specifications import (
    specification_rejections as specification_rejections,
)
from app.offers.selection.vat import explicit_price_vat as explicit_price_vat
from app.offers.selection.vat import listing_vat as listing_vat

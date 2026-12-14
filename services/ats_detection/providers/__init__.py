"""Provider-specific declarations for the shared ATS evidence detector."""

from services.ats_detection.providers.adp_recruiting import ADP_RECRUITING_ADAPTER
from services.ats_detection.providers.applicantpro import APPLICANTPRO_ADAPTER
from services.ats_detection.providers.ashby import ASHBY_ADAPTER
from services.ats_detection.providers.bamboohr import BAMBOOHR_ADAPTER
from services.ats_detection.providers.breezy import BREEZY_ADAPTER
from services.ats_detection.providers.dayforce import DAYFORCE_ADAPTER
from services.ats_detection.providers.declaration import ProviderDetectionAdapter
from services.ats_detection.providers.greenhouse import GREENHOUSE_ADAPTER
from services.ats_detection.providers.icims import ICIMS_ADAPTER
from services.ats_detection.providers.jazzhr import JAZZHR_ADAPTER
from services.ats_detection.providers.jobvite import JOBVITE_ADAPTER
from services.ats_detection.providers.lever import LEVER_ADAPTER
from services.ats_detection.providers.neogov import NEOGOV_ADAPTER, NeogovDetectionAdapter
from services.ats_detection.providers.oracle_taleo import ORACLE_TALEO_ADAPTER
from services.ats_detection.providers.paycom import PAYCOM_ADAPTER
from services.ats_detection.providers.paylocity import PAYLOCITY_ADAPTER
from services.ats_detection.providers.recruitee import RECRUITEE_ADAPTER
from services.ats_detection.providers.smartrecruiters import SMARTRECRUITERS_ADAPTER
from services.ats_detection.providers.successfactors import SUCCESSFACTORS_ADAPTER
from services.ats_detection.providers.teamtailor import TEAMTAILOR_ADAPTER
from services.ats_detection.providers.ukg import UKG_ADAPTER
from services.ats_detection.providers.workable import WORKABLE_ADAPTER
from services.ats_detection.providers.workday import WORKDAY_ADAPTER

__all__ = [
    "ADP_RECRUITING_ADAPTER",
    "APPLICANTPRO_ADAPTER",
    "ASHBY_ADAPTER",
    "BAMBOOHR_ADAPTER",
    "BREEZY_ADAPTER",
    "DAYFORCE_ADAPTER",
    "GREENHOUSE_ADAPTER",
    "ICIMS_ADAPTER",
    "JAZZHR_ADAPTER",
    "JOBVITE_ADAPTER",
    "LEVER_ADAPTER",
    "NEOGOV_ADAPTER",
    "NeogovDetectionAdapter",
    "ORACLE_TALEO_ADAPTER",
    "PAYCOM_ADAPTER",
    "PAYLOCITY_ADAPTER",
    "ProviderDetectionAdapter",
    "RECRUITEE_ADAPTER",
    "SMARTRECRUITERS_ADAPTER",
    "SUCCESSFACTORS_ADAPTER",
    "TEAMTAILOR_ADAPTER",
    "UKG_ADAPTER",
    "WORKABLE_ADAPTER",
    "WORKDAY_ADAPTER",
]

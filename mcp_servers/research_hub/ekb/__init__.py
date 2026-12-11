"""Egyptian Knowledge Bank (EKB) -> Scopus session recording, replay, and publisher downloading."""

from .publisher_downloader import DownloadResult, classify_failure, download_paper_with_diagnostics
from .scopus_client import check_ekb_session_status, ekb_scopus_search

__all__ = [
    "DownloadResult",
    "classify_failure",
    "download_paper_with_diagnostics",
    "check_ekb_session_status",
    "ekb_scopus_search",
]

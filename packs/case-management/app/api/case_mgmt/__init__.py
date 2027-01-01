"""Case Management pack (pack id `case-management`): the case-core domain.

Public surface for the other streams and the web app:

    from case_mgmt import CaseCore, PackConfig, Actor, Ingester, TransitionRefused
    from case_mgmt.statemachine import ALERT_MACHINE, CASE_MACHINE
    from case_mgmt.api import create_app
"""
from .config import PackConfig
from .ingest import Ingester
from .service import CaseCore
from .statemachine import Actor, TransitionRefused

__all__ = ["Actor", "CaseCore", "Ingester", "PackConfig", "TransitionRefused"]

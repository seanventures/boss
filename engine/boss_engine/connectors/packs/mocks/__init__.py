"""The built-in deterministic mocks (G12). Importing this package registers every one with
``boss_engine.connectors.packs.REGISTRY``; each is seeded, reproducible and in-process, and
answers the same contract a real connector would."""
from __future__ import annotations

from .card_network import CardNetworkMock
from .core_banking import CoreBankingMock
from .file_drop import FileDropMock
from .insurance import InsurancePolicyAdminMock
from .payments import PaymentsSandboxMock
from .rest import GenericRestMock
from .screening import SanctionsScreeningMock

__all__ = ["CardNetworkMock", "CoreBankingMock", "FileDropMock", "GenericRestMock",
           "InsurancePolicyAdminMock", "PaymentsSandboxMock", "SanctionsScreeningMock"]

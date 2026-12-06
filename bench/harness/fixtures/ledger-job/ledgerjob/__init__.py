"""The nightly ledger job: the bank's transaction files in, the finance team's daily totals out."""
from .job import run

__all__ = ["run"]

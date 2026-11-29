"""Fake-first load generator for the TidalAgent control plane (US-020).

Pure domain modules (``model``/``generator``/``collector``/``report``) have no
I/O and no third-party dependencies; ``fake_launcher`` and ``sim`` provide a
deterministic accelerated clock, while ``submitter``/``collector`` contain the
thin HTTP/DB adapters used in real-cluster mode.
"""

from loadgen.model import ArrivalPlan, LoadProfile, LoadTask, RunResult

__all__ = ["ArrivalPlan", "LoadProfile", "LoadTask", "RunResult"]
__version__ = "0.1.0"
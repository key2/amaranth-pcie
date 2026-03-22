"""PCIe PHY layer interfaces.

Provides common datapath modules (CDC, width conversion, alignment),
vendor-specific PHY wrappers, a simulation PHY for testing, and
abstract base classes for multi-vendor PHY support.
"""

from .common import (
    PCIeConfig,
    PCIePHY,
    PCIeCreditInterface,
    PCIeMSIInterface,
    PCIeConfigAccess,
    PCIeResource,
    PHYTXDatapath,
    PHYRXDatapath,
    PHYRX128BAligner,
    LTSSMTracer,
)
from .sim import SimPCIePHY
from .s7pciephy import S7PCIEPHY
from .gowin import GW5ASTPCIePHY, GowinTLPAdapter

__all__ = [
    # Config interface
    "PCIeConfig",
    # Abstract base / interfaces
    "PCIePHY",
    "PCIeCreditInterface",
    "PCIeMSIInterface",
    "PCIeConfigAccess",
    "PCIeResource",
    # Common datapath
    "PHYTXDatapath",
    "PHYRXDatapath",
    "PHYRX128BAligner",
    "LTSSMTracer",
    # Simulation
    "SimPCIePHY",
    # Vendor PHYs
    "S7PCIEPHY",
    "GW5ASTPCIePHY",
    "GowinTLPAdapter",
]

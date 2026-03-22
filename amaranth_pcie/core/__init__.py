"""PCIe core components (crossbar, endpoint, MSI).

Submodules
----------
common
    Port type definitions (slave/master internal/user ports).
crossbar
    Central routing fabric connecting frontend ports to the TLP layer.
endpoint
    Top-level assembly connecting PHY ↔ TLP ↔ Crossbar.
msi
    MSI/MSI-X interrupt controllers.
"""

from .common import (
    PCIeSlaveInternalPort,
    PCIeMasterInternalPort,
    PCIeSlavePort,
    PCIeMasterPort,
)
from .crossbar import PCIeCrossbar
from .endpoint import PCIeEndpoint
from .msi import PCIeMSI, PCIeMSIMultiVector, PCIeMSIX

__all__ = [
    # Port types
    "PCIeSlaveInternalPort",
    "PCIeMasterInternalPort",
    "PCIeSlavePort",
    "PCIeMasterPort",
    # Core modules
    "PCIeCrossbar",
    "PCIeEndpoint",
    "PCIeMSI",
    "PCIeMSIMultiVector",
    "PCIeMSIX",
]

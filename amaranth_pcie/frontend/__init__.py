"""PCIe frontend components (DMA, Wishbone bridge, AXI bridge).

- :mod:`.dma` — PCIe DMA with scatter-gather, reader/writer adapters, plugins.
- :mod:`.wishbone` — PCIe ↔ Wishbone bridges (master and slave).
- :mod:`.axi` — PCIe ↔ AXI bridge (AXI slave for DMA).
"""

from .dma import (
    PCIeDMAReaderAdapter,
    PCIeDMAWriterAdapter,
    PCIeDMAReader,
    PCIeDMAWriter,
    PCIeDMA,
)
from .wishbone import (
    PCIeWishboneMaster,
    PCIeWishboneSlave,
)
from .axi import (
    PCIeAXISlave,
)

__all__ = [
    # DMA
    "PCIeDMAReaderAdapter",
    "PCIeDMAWriterAdapter",
    "PCIeDMAReader",
    "PCIeDMAWriter",
    "PCIeDMA",
    # Wishbone
    "PCIeWishboneMaster",
    "PCIeWishboneSlave",
    # AXI
    "PCIeAXISlave",
]

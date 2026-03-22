"""TLP (Transaction Layer Packet) processing for PCIe.

Submodules
----------
common
    TLP header definitions, stream signatures, and helpers.
depacketizer
    Converts raw PHY streams into typed request/completion streams.
packetizer
    Converts typed request/completion streams into raw PHY streams.
controller
    Manages tag allocation and completion reordering.
"""

from .common import *
from .depacketizer import TLPHeaderExtracter64b, TLPHeaderExtracter, TLPDepacketizer
from .packetizer import (
    TLPHeaderInserter64b3DWs,
    TLPHeaderInserter64b4DWs,
    TLPHeaderInserter64b,
    TLPHeaderInserterNDWs,
    TLPHeaderInserter3DWs4DWs,
    TLPPacketizer,
)
from .controller import TLPController

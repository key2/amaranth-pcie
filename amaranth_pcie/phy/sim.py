"""Simulation PCIe PHY model.

Provides :class:`SimPCIePHY`, a simulation-only PHY that implements the
same interface as a real PHY (e.g. :class:`S7PCIEPHY`) but uses simple
logic for testing without vendor IP.

This is essential for running the rest of the PCIe stack in simulation.
"""

from amaranth import *
from amaranth.lib import wiring
from amaranth.lib.wiring import In, Out, connect

from amaranth_stream import Signature as StreamSignature, StreamFIFO

from ..common import (
    phy_layout, phy_signature, msi_layout, msi_signature,
    get_bar_mask, MB,
)
from .common import PCIePHY, PCIeConfig

__all__ = ["SimPCIePHY"]


class SimPCIePHY(PCIePHY):
    """Simulation-only PCIe PHY.

    Implements the same interface as a real PHY but without any vendor IP.
    In simulation, the ``sink`` (TX) data is looped back to ``source`` (RX)
    through a FIFO, or can be driven externally by testbench code.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits (default 64).  Supports 64, 128, and 256.
    bar0_size : :class:`int`
        BAR0 region size in bytes (default 1 MB).
    max_request_size : :class:`int`
        Simulated max request size in bytes (default 512).
        This Python int is preserved as ``max_request_size_bytes`` for
        construction-time arithmetic (FIFO depths, etc.).
    max_payload_size : :class:`int`
        Simulated max payload size in bytes (default 128).
        This Python int is preserved as ``max_payload_size_bytes`` for
        construction-time arithmetic.
    with_loopback : :class:`bool`
        If ``True`` (default), TX data is looped back to RX through a FIFO.
        If ``False``, TX and RX are independent (for external testbench driving).

    Attributes
    ----------
    data_width : :class:`int`
        Data bus width.
    endianness : :class:`str`
        Always ``"big"`` (matching real PHYs).
    config : :class:`PCIeConfig`
        Standardized config interface with runtime Signals.
    id : :class:`Signal`
        16-bit PCIe device ID (via ``config.id``).
    bar0_size : :class:`int`
        BAR0 region size.
    bar0_mask : :class:`int`
        BAR0 mask value.
    max_request_size : :class:`Signal`
        Max request size Signal (via ``config.max_request_size``).
    max_payload_size : :class:`Signal`
        Max payload size Signal (via ``config.max_payload_size``).
    max_request_size_bytes : :class:`int`
        Max request size as Python int (for construction-time arithmetic).
    max_payload_size_bytes : :class:`int`
        Max payload size as Python int (for construction-time arithmetic).
    sink : stream interface
        TX stream (core → "host").
    source : stream interface
        RX stream ("host" → core).
    msi : stream interface
        MSI interrupt stream.
    link_up : :class:`Signal`
        Link-up status (always 1 in simulation).
    """

    endianness = "big"
    qword_aligned = False

    def __init__(self, data_width=64, bar0_size=1 * MB,
                 max_request_size=512, max_payload_size=128,
                 with_loopback=True):
        assert data_width in (64, 128, 256), \
            f"SimPCIePHY data_width must be 64, 128, or 256, got {data_width}"

        self.data_width = data_width
        self.bar0_size = bar0_size
        self.bar0_mask = get_bar_mask(bar0_size)
        self._with_loopback = with_loopback

        # Python-int versions for use in __init__-time calculations
        # (e.g. PCIeDMAReader/Writer need these as plain ints for FIFO depths)
        self.max_request_size_bytes = max_request_size
        self.max_payload_size_bytes = max_payload_size

        # Standardized config interface (C1)
        self.config = PCIeConfig()
        # Pre-initialize config Signals with simulation defaults
        self.config.max_request_size = Signal(16, init=max_request_size,
                                              name="cfg_max_request_size")
        self.config.max_payload_size = Signal(16, init=max_payload_size,
                                              name="cfg_max_payload_size")

        # Legacy signal aliases (for backward compatibility)
        self.max_request_size_sig = self.config.max_request_size
        self.max_payload_size_sig = self.config.max_payload_size

        self.link_up = Signal(init=1)

        # Streams
        self._sink_sig = phy_signature(data_width)
        self._source_sig = phy_signature(data_width)
        self._msi_sig = msi_signature()

        self.sink = self._sink_sig.create(path=("sink",))
        self.source = self._source_sig.create(path=("source",))
        self.msi = self._msi_sig.create(path=("msi",))

    def elaborate(self, platform):
        m = Module()

        if self._with_loopback:
            # Loopback: TX → FIFO → RX
            fifo = StreamFIFO(self._sink_sig, depth=64, buffered=True)
            m.submodules.loopback_fifo = fifo

            # sink → FIFO input
            m.d.comb += [
                fifo.i_stream.payload.eq(self.sink.payload),
                fifo.i_stream.valid.eq(self.sink.valid),
                self.sink.ready.eq(fifo.i_stream.ready),
                fifo.i_stream.first.eq(self.sink.first),
                fifo.i_stream.last.eq(self.sink.last),
            ]

            # FIFO output → source
            m.d.comb += [
                self.source.payload.eq(fifo.o_stream.payload),
                self.source.valid.eq(fifo.o_stream.valid),
                fifo.o_stream.ready.eq(self.source.ready),
                self.source.first.eq(fifo.o_stream.first),
                self.source.last.eq(fifo.o_stream.last),
            ]
        else:
            # No loopback: sink just drops data, source is idle
            m.d.comb += [
                self.sink.ready.eq(1),  # Always accept TX
                self.source.valid.eq(0),  # No RX data
            ]

        # MSI: always accept (simulation)
        m.d.comb += self.msi.ready.eq(1)

        return m

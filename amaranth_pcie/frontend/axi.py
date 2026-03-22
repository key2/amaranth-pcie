"""PCIe AXI bridge — FPGA → Host DMA via AXI4 interface.

Ported from ``litepcie/litepcie/frontend/axi.py``.

:class:`PCIeAXISlave` exposes an AXI4 slave interface that converts AXI
transactions into PCIe DMA operations.  Unlike the full :class:`PCIeDMA`,
this module directly creates DMA reader/writer without scatter-gather
tables — AXI transactions provide the address and length directly.
"""

from amaranth import *
from amaranth.lib.data import StructLayout

from amaranth_stream import Signature as StreamSignature, StreamFIFO

from amaranth_pcie.common import (
    request_signature,
    completion_signature,
)
from amaranth_lib.dma import (
    DMAReader,
    DMAWriter,
    DMADescriptorSplitter,
    descriptor_layout,
    split_descriptor_layout,
    dma_data_signature,
)
from amaranth_pcie.frontend.dma import (
    PCIeDMAReaderAdapter,
    PCIeDMAWriterAdapter,
)


__all__ = [
    "PCIeAXISlave",
]


# -- Helpers ---------------------------------------------------------------

def _connect_stream(m, src, dst):
    """Connect two stream interfaces."""
    m.d.comb += [
        dst.valid.eq(src.valid),
        src.ready.eq(dst.ready),
        dst.payload.eq(src.payload),
    ]
    if hasattr(src, "first") and hasattr(dst, "first"):
        m.d.comb += [
            dst.first.eq(src.first),
            dst.last.eq(src.last),
        ]


# -- PCIeAXISlave ----------------------------------------------------------

class PCIeAXISlave(Elaboratable):
    """AXI4 slave interface for PCIe DMA.

    Converts AXI4 read/write transactions into PCIe DMA operations.
    Simpler than the full :class:`PCIeDMA` — no scatter-gather tables,
    AXI transactions directly provide address and length.

    Parameters
    ----------
    endpoint : :class:`~amaranth_pcie.core.endpoint.PCIeEndpoint`
        PCIe endpoint instance.
    data_width : :class:`int`
        AXI data width (default 32).
    address_width : :class:`int`
        AXI address width (default 32).
    id_width : :class:`int`
        AXI ID width (default 1).
    """

    def __init__(self, endpoint, data_width=32, address_width=32, id_width=1):
        self.endpoint = endpoint
        self._data_width = data_width
        self._address_width = address_width
        self._id_width = id_width
        self._phy_data_width = endpoint.phy.data_width

        # Get crossbar ports
        self._port_rd = endpoint.crossbar.get_master_port(read_only=True)
        self._port_wr = endpoint.crossbar.get_master_port(write_only=True)

        # DMA components
        self.splitter_rd = DMADescriptorSplitter(
            max_size=endpoint.phy.max_request_size,
            address_width=address_width,
        )
        self.splitter_wr = DMADescriptorSplitter(
            max_size=endpoint.phy.max_payload_size,
            address_width=address_width,
        )

        max_rd_words = endpoint.phy.max_request_size // (self._phy_data_width // 8)
        self.reader = DMAReader(
            data_width=self._phy_data_width,
            address_width=address_width,
            max_request_size=endpoint.phy.max_request_size,
            data_fifo_depth=max(256, 4 * max_rd_words),
        )
        self.reader_adapter = PCIeDMAReaderAdapter(
            data_width=self._phy_data_width,
            address_width=address_width,
            phy_id=endpoint.phy.id,
            port=self._port_rd,
            reader=self.reader,
        )

        max_wr_words = endpoint.phy.max_payload_size // (self._phy_data_width // 8)
        self.writer = DMAWriter(
            data_width=self._phy_data_width,
            address_width=address_width,
            max_request_size=endpoint.phy.max_payload_size,
            data_fifo_depth=max(256, 4 * max_wr_words),
        )
        self.writer_adapter = PCIeDMAWriterAdapter(
            data_width=self._phy_data_width,
            address_width=address_width,
            phy_id=endpoint.phy.id,
            port=self._port_wr,
            writer=self.writer,
        )

        # AXI4 interface signals (manual, not using amaranth-soc AXI yet)
        # Write address channel
        self.aw_valid = Signal()
        self.aw_ready = Signal()
        self.aw_addr = Signal(address_width)
        self.aw_len = Signal(8)
        self.aw_id = Signal(id_width)

        # Write data channel
        self.w_valid = Signal()
        self.w_ready = Signal()
        self.w_data = Signal(data_width)
        self.w_last = Signal()

        # Write response channel
        self.b_valid = Signal()
        self.b_ready = Signal()
        self.b_id = Signal(id_width)
        self.b_resp = Signal(2)

        # Read address channel
        self.ar_valid = Signal()
        self.ar_ready = Signal()
        self.ar_addr = Signal(address_width)
        self.ar_len = Signal(8)
        self.ar_id = Signal(id_width)

        # Read data channel
        self.r_valid = Signal()
        self.r_ready = Signal()
        self.r_data = Signal(data_width)
        self.r_last = Signal()
        self.r_id = Signal(id_width)
        self.r_resp = Signal(2)

    def elaborate(self, platform):
        m = Module()

        data_width = self._data_width
        phy_data_width = self._phy_data_width
        id_width = self._id_width

        # Submodules
        m.submodules.splitter_rd = self.splitter_rd
        m.submodules.splitter_wr = self.splitter_wr
        m.submodules.reader = self.reader
        m.submodules.reader_adapter = self.reader_adapter
        m.submodules.writer = self.writer
        m.submodules.writer_adapter = self.writer_adapter

        # Descriptor FIFOs (buffer AXI requests before DMA processing)
        desc_sig = StreamSignature(
            descriptor_layout(address_width=self._address_width),
            has_first_last=True,
        )
        desc_fifo_rd = StreamFIFO(desc_sig, 16)
        desc_fifo_wr = StreamFIFO(desc_sig, 16)
        m.submodules.desc_fifo_rd = desc_fifo_rd
        m.submodules.desc_fifo_wr = desc_fifo_wr

        # ================================================================
        # AXI Write Path
        # ================================================================

        aw_id_saved = Signal(id_width)

        # Descriptor: address from AW, length from AW.len
        desc_wr_valid = Signal()
        desc_wr_ready = Signal()

        m.d.comb += [
            desc_fifo_wr.i_stream.payload.address.eq(self.aw_addr),
            desc_fifo_wr.i_stream.payload.length.eq(
                (self.aw_len + 1) * (data_width // 8)
            ),
            desc_fifo_wr.i_stream.payload.irq_disable.eq(0),
            desc_fifo_wr.i_stream.payload.last_disable.eq(0),
            desc_fifo_wr.i_stream.first.eq(1),
            desc_fifo_wr.i_stream.last.eq(1),
            desc_fifo_wr.i_stream.valid.eq(desc_wr_valid),
            desc_wr_ready.eq(desc_fifo_wr.i_stream.ready),
        ]

        # Connect descriptor FIFO → splitter → writer
        _connect_stream(m, desc_fifo_wr.o_stream, self.splitter_wr.sink)
        _connect_stream(m, self.splitter_wr.source, self.writer.desc_sink)

        # Write data path
        # AXI W channel → writer data_sink
        wr_data_sig = dma_data_signature(phy_data_width)
        # For simplicity, connect directly (assumes data_width == phy_data_width)
        # TODO: Add width converter if they differ

        # Write FSM
        with m.FSM(name="wr_fsm"):
            with m.State("WRITE-IDLE"):
                m.d.comb += [
                    self.aw_ready.eq(desc_wr_ready),
                    desc_wr_valid.eq(self.aw_valid),
                ]
                with m.If(self.aw_valid & self.aw_ready):
                    m.d.sync += aw_id_saved.eq(self.aw_id)
                    m.next = "WRITE-MONITOR"

            with m.State("WRITE-MONITOR"):
                m.d.comb += [
                    self.writer.data_sink.payload.eq(self.w_data),
                    self.writer.data_sink.valid.eq(self.w_valid),
                    self.writer.data_sink.last.eq(self.w_last),
                    self.writer.data_sink.first.eq(0),
                    self.w_ready.eq(self.writer.data_sink.ready),
                ]
                with m.If(self.w_valid & self.w_ready & self.w_last):
                    m.next = "WRITE-RESP"

            with m.State("WRITE-RESP"):
                m.d.comb += [
                    self.b_valid.eq(1),
                    self.b_id.eq(aw_id_saved),
                    self.b_resp.eq(0),
                ]
                with m.If(self.b_ready):
                    m.next = "WRITE-IDLE"

        # ================================================================
        # AXI Read Path
        # ================================================================

        ar_id_saved = Signal(id_width)
        r_len = Signal(8)

        desc_rd_valid = Signal()
        desc_rd_ready = Signal()

        m.d.comb += [
            desc_fifo_rd.i_stream.payload.address.eq(self.ar_addr),
            desc_fifo_rd.i_stream.payload.length.eq(
                (self.ar_len + 1) * (data_width // 8)
            ),
            desc_fifo_rd.i_stream.payload.irq_disable.eq(0),
            desc_fifo_rd.i_stream.payload.last_disable.eq(0),
            desc_fifo_rd.i_stream.first.eq(1),
            desc_fifo_rd.i_stream.last.eq(1),
            desc_fifo_rd.i_stream.valid.eq(desc_rd_valid),
            desc_rd_ready.eq(desc_fifo_rd.i_stream.ready),
        ]

        # Connect descriptor FIFO → splitter → reader
        _connect_stream(m, desc_fifo_rd.o_stream, self.splitter_rd.sink)
        _connect_stream(m, self.splitter_rd.source, self.reader.desc_sink)

        # Read FSM
        with m.FSM(name="rd_fsm"):
            with m.State("READ-IDLE"):
                m.d.comb += [
                    self.ar_ready.eq(desc_rd_ready),
                    desc_rd_valid.eq(self.ar_valid),
                ]
                with m.If(self.ar_valid & self.ar_ready):
                    m.d.sync += [
                        ar_id_saved.eq(self.ar_id),
                        r_len.eq(self.ar_len),
                    ]
                    m.next = "READ-MONITOR"

            with m.State("READ-MONITOR"):
                m.d.comb += [
                    self.r_data.eq(self.reader.data_source.payload),
                    self.r_last.eq(r_len == 0),
                    self.r_id.eq(ar_id_saved),
                    self.r_resp.eq(0),
                    self.r_valid.eq(self.reader.data_source.valid),
                    self.reader.data_source.ready.eq(self.r_ready),
                ]
                with m.If(self.r_ready & self.r_valid):
                    m.d.sync += r_len.eq(r_len - 1)
                    with m.If(self.r_last):
                        m.next = "READ-IDLE"

        return m

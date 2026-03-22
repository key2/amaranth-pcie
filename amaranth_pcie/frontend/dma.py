"""PCIe DMA frontend — Scatter-Gather bi-directional DMA over PCIe.

Ported from ``litepcie/litepcie/frontend/dma.py``.

Architecture
------------

The PCIe DMA wraps the generic DMA library cores with PCIe-specific
adaptation.  The key challenge is bridging between the generic DMA
reader/writer's bus interfaces and the PCIe crossbar's
``request_signature``/``completion_signature`` streams.

**Reader path** (Host → FPGA)::

    ScatterGather → Splitter → DMAReader ←→ ReaderAdapter ←→ CrossbarMasterPort(read_only)
                                   ↓
                              data_source → [plugins] → user source

**Writer path** (FPGA → Host)::

    user sink → [plugins] → data_sink
                                ↓
    ScatterGather → Splitter → DMAWriter ←→ WriterAdapter ←→ CrossbarMasterPort(write_only)
"""

from amaranth import *
from amaranth.lib.data import StructLayout

from amaranth_stream import Signature as StreamSignature

from amaranth_pcie.common import (
    request_signature,
    completion_signature,
    dma_signature,
)
from amaranth_lib.dma import (
    DMAScatterGather,
    DMADescriptorSplitter,
    DMAReader,
    DMAWriter,
    DMALoopback,
    DMASynchronizer,
    DMABuffering,
    dma_data_signature,
)


__all__ = [
    "PCIeDMAReaderAdapter",
    "PCIeDMAWriterAdapter",
    "PCIeDMAReader",
    "PCIeDMAWriter",
    "PCIeDMA",
]


# -- Helpers ---------------------------------------------------------------

def _connect_stream(m, src, dst):
    """Connect two stream interfaces (payload, valid, ready, first, last)."""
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


# -- PCIe DMA Reader Adapter -----------------------------------------------

class PCIeDMAReaderAdapter(Elaboratable):
    """Adapts the generic DMA Reader's bus interface to a PCIe crossbar master port.

    Translates:

    - ``bus_req_source`` (read requests from DMAReader) → PCIe request stream
      (``port.source``, requests to host)
    - PCIe completion stream (``port.sink``, completions from host) →
      ``bus_cmp_sink`` (read completions to DMAReader)

    Parameters
    ----------
    data_width : :class:`int`
        PHY data width in bits.
    address_width : :class:`int`
        Address width (default 32).
    phy_id : :class:`int`
        PCIe device ID for the ``req_id`` field.
    port : :class:`~amaranth_pcie.core.common.PCIeMasterPort`
        Crossbar master port (read_only).
    reader : :class:`~amaranth_lib.dma.reader.DMAReader`
        Generic DMA reader instance.
    """

    def __init__(self, data_width, address_width, phy_id, port, reader):
        self._data_width = data_width
        self._address_width = address_width
        self._phy_id = phy_id
        self._port = port
        self._reader = reader

    def elaborate(self, platform):
        m = Module()

        port = self._port
        reader = self._reader

        # -- DMA Reader bus_req_source → PCIe request (port.source) --
        # port.source is a request_signature stream (user → crossbar)
        m.d.comb += [
            port.source.valid.eq(reader.bus_req_source.valid),
            reader.bus_req_source.ready.eq(port.source.ready),
            port.source.payload.channel.eq(port.channel),
            port.source.payload.user_id.eq(reader.bus_req_source.payload.user_id),
            port.source.first.eq(1),
            port.source.last.eq(1),
            port.source.payload.we.eq(0),  # Read request
            port.source.payload.adr.eq(reader.bus_req_source.payload.address),
            port.source.payload.len.eq(reader.bus_req_source.payload.length[2:]),  # bytes → DWords
            port.source.payload.req_id.eq(self._phy_id),
            port.source.payload.tag.eq(0),
            port.source.payload.dat.eq(0),
        ]

        # -- PCIe completion (port.sink) → DMA Reader bus_cmp_sink --
        # port.sink is a completion_signature stream (crossbar → user)
        m.d.comb += [
            reader.bus_cmp_sink.valid.eq(port.sink.valid),
            port.sink.ready.eq(reader.bus_cmp_sink.ready),
            reader.bus_cmp_sink.payload.data.eq(port.sink.payload.dat),
            reader.bus_cmp_sink.payload.user_id.eq(port.sink.payload.user_id),
            reader.bus_cmp_sink.first.eq(port.sink.first),
            reader.bus_cmp_sink.last.eq(port.sink.last),
        ]

        return m


# -- PCIe DMA Writer Adapter -----------------------------------------------

class PCIeDMAWriterAdapter(Elaboratable):
    """Adapts the generic DMA Writer's bus interface to a PCIe crossbar master port.

    Translates:

    - ``bus_req_source`` (write requests from DMAWriter) → PCIe request stream
      (``port.source``, requests to host)

    Write-only ports don't receive completions, so ``port.sink`` is just accepted.

    Parameters
    ----------
    data_width : :class:`int`
        PHY data width in bits.
    address_width : :class:`int`
        Address width (default 32).
    phy_id : :class:`int`
        PCIe device ID for the ``req_id`` field.
    port : :class:`~amaranth_pcie.core.common.PCIeMasterPort`
        Crossbar master port (write_only).
    writer : :class:`~amaranth_lib.dma.writer.DMAWriter`
        Generic DMA writer instance.
    """

    def __init__(self, data_width, address_width, phy_id, port, writer):
        self._data_width = data_width
        self._address_width = address_width
        self._phy_id = phy_id
        self._port = port
        self._writer = writer

    def elaborate(self, platform):
        m = Module()

        port = self._port
        writer = self._writer

        # -- DMA Writer bus_req_source → PCIe request (port.source) --
        m.d.comb += [
            port.source.valid.eq(writer.bus_req_source.valid),
            writer.bus_req_source.ready.eq(port.source.ready),
            port.source.payload.channel.eq(port.channel),
            port.source.payload.user_id.eq(writer.bus_req_source.payload.user_id),
            port.source.first.eq(writer.bus_req_source.first),
            port.source.last.eq(writer.bus_req_source.last),
            port.source.payload.we.eq(1),  # Write request
            port.source.payload.adr.eq(writer.bus_req_source.payload.address),
            port.source.payload.len.eq(writer.bus_req_source.payload.length[2:]),  # bytes → DWords
            port.source.payload.req_id.eq(self._phy_id),
            port.source.payload.tag.eq(0),
            port.source.payload.dat.eq(writer.bus_req_source.payload.data),
        ]

        # Write-only port: accept and discard any completions
        m.d.comb += port.sink.ready.eq(1)

        return m


# -- PCIe DMA Reader (with scatter-gather + splitter) ----------------------

class PCIeDMAReader(Elaboratable):
    """PCIe DMA Reader — generates a data stream from Host memory.

    Combines:

    - :class:`~amaranth_lib.dma.DMAScatterGather` — descriptor table
    - :class:`~amaranth_lib.dma.DMADescriptorSplitter` — splits descriptors
    - :class:`~amaranth_lib.dma.DMAReader` — generic DMA reader with data FIFO
    - :class:`PCIeDMAReaderAdapter` — PCIe crossbar adaptation

    Parameters
    ----------
    endpoint : :class:`~amaranth_pcie.core.endpoint.PCIeEndpoint`
        PCIe endpoint (provides PHY config and crossbar).
    port : :class:`~amaranth_pcie.core.common.PCIeMasterPort`
        Crossbar master port (read_only=True).
    table_depth : :class:`int`
        Scatter-gather table depth (default 256).
    address_width : :class:`int`
        Address width (default 32).
    data_width : :class:`int` or ``None``
        User data width (defaults to PHY data width).
    """

    def __init__(self, endpoint, port, table_depth=256, address_width=32,
                 data_width=None):
        self.endpoint = endpoint
        self.port = port
        self._table_depth = table_depth
        self._address_width = address_width
        self._data_width = data_width or endpoint.phy.data_width
        self._phy_data_width = endpoint.phy.data_width

        # Get Python-int max sizes for construction-time arithmetic.
        # Prefer max_request_size_bytes (new convention), fall back to
        # max_request_size for backward compatibility with plain-int PHYs.
        phy = endpoint.phy
        max_req = getattr(phy, "max_request_size_bytes",
                          getattr(phy, "_max_request_size", phy.max_request_size))
        if not isinstance(max_req, int):
            max_req = 512  # fallback default

        # Sub-components (created eagerly for CSR access)
        self.table = DMAScatterGather(
            depth=table_depth,
            address_width=address_width,
        )
        self.splitter = DMADescriptorSplitter(
            max_size=max_req,
            address_width=address_width,
        )

        max_words_per_request = max_req // (self._phy_data_width // 8)
        max_pending_words = 4 * max_words_per_request
        self.reader = DMAReader(
            data_width=self._phy_data_width,
            address_width=address_width,
            max_request_size=max_req,
            data_fifo_depth=max(256, max_pending_words),
        )
        self.adapter = PCIeDMAReaderAdapter(
            data_width=self._phy_data_width,
            address_width=address_width,
            phy_id=phy.id,
            port=port,
            reader=self.reader,
        )

        # User-facing data stream
        data_sig = dma_data_signature(self._data_width)
        self.source = data_sig.create(path=["reader", "source"])

        # IRQ
        self.irq = Signal()

        # Enable signal (for plugin chain)
        self.enable = self.reader.enable_reg

    def elaborate(self, platform):
        m = Module()

        m.submodules.table = self.table
        m.submodules.splitter = self.splitter
        m.submodules.reader = self.reader
        m.submodules.adapter = self.adapter

        # Table → Splitter
        _connect_stream(m, self.table.source, self.splitter.sink)

        # Splitter → Reader (descriptor sink)
        _connect_stream(m, self.splitter.source, self.reader.desc_sink)

        # Adapter handles Reader ↔ PCIe port connections internally

        # Reader data_source → user source
        _connect_stream(m, self.reader.data_source, self.source)

        # IRQ
        m.d.comb += self.irq.eq(self.reader.irq)

        return m


# -- PCIe DMA Writer (with scatter-gather + splitter) ----------------------

class PCIeDMAWriter(Elaboratable):
    """PCIe DMA Writer — stores a data stream to Host memory.

    Combines:

    - :class:`~amaranth_lib.dma.DMAScatterGather` — descriptor table
    - :class:`~amaranth_lib.dma.DMADescriptorSplitter` — splits descriptors
    - :class:`~amaranth_lib.dma.DMAWriter` — generic DMA writer with data FIFO
    - :class:`PCIeDMAWriterAdapter` — PCIe crossbar adaptation

    Parameters
    ----------
    endpoint : :class:`~amaranth_pcie.core.endpoint.PCIeEndpoint`
        PCIe endpoint (provides PHY config and crossbar).
    port : :class:`~amaranth_pcie.core.common.PCIeMasterPort`
        Crossbar master port (write_only=True).
    table_depth : :class:`int`
        Scatter-gather table depth (default 256).
    address_width : :class:`int`
        Address width (default 32).
    data_width : :class:`int` or ``None``
        User data width (defaults to PHY data width).
    """

    def __init__(self, endpoint, port, table_depth=256, address_width=32,
                 data_width=None):
        self.endpoint = endpoint
        self.port = port
        self._table_depth = table_depth
        self._address_width = address_width
        self._data_width = data_width or endpoint.phy.data_width
        self._phy_data_width = endpoint.phy.data_width

        # Get Python-int max sizes for construction-time arithmetic.
        phy = endpoint.phy
        max_pay = getattr(phy, "max_payload_size_bytes",
                          getattr(phy, "_max_payload_size", phy.max_payload_size))
        if not isinstance(max_pay, int):
            max_pay = 128  # fallback default

        # Sub-components
        self.table = DMAScatterGather(
            depth=table_depth,
            address_width=address_width,
        )
        self.splitter = DMADescriptorSplitter(
            max_size=max_pay,
            address_width=address_width,
        )

        max_words_per_request = max_pay // (self._phy_data_width // 8)
        self.writer = DMAWriter(
            data_width=self._phy_data_width,
            address_width=address_width,
            max_request_size=max_pay,
            data_fifo_depth=max(256, 4 * max_words_per_request),
        )
        self.adapter = PCIeDMAWriterAdapter(
            data_width=self._phy_data_width,
            address_width=address_width,
            phy_id=phy.id,
            port=port,
            writer=self.writer,
        )

        # User-facing data stream
        data_sig = dma_data_signature(self._data_width)
        self.sink = data_sig.create(path=["writer", "sink"])

        # IRQ
        self.irq = Signal()

        # Enable signal (for plugin chain)
        self.enable = self.writer.enable_reg

    def elaborate(self, platform):
        m = Module()

        m.submodules.table = self.table
        m.submodules.splitter = self.splitter
        m.submodules.writer = self.writer
        m.submodules.adapter = self.adapter

        # Table → Splitter
        _connect_stream(m, self.table.source, self.splitter.sink)

        # Splitter → Writer (descriptor sink)
        _connect_stream(m, self.splitter.source, self.writer.desc_sink)

        # User sink → Writer data_sink
        _connect_stream(m, self.sink, self.writer.data_sink)

        # Adapter handles Writer ↔ PCIe port connections internally

        # IRQ
        m.d.comb += self.irq.eq(self.writer.irq)

        return m


# -- PCIe DMA (top-level) --------------------------------------------------

class PCIeDMA(Elaboratable):
    """PCIe DMA — Scatter-Gather bi-directional DMA.

    Generates a data stream from Host memory (reader) and stores a data
    stream to Host memory (writer).  Optional loopback, synchronization,
    and buffering plugins.

    Parameters
    ----------
    endpoint : :class:`~amaranth_pcie.core.endpoint.PCIeEndpoint`
        PCIe endpoint instance.
    data_width : :class:`int` or ``None``
        User data width (defaults to PHY data width).
    table_depth : :class:`int`
        Scatter-gather table depth (default 256).
    address_width : :class:`int`
        Address width (default 32).
    with_loopback : :class:`bool`
        Enable loopback plugin (default ``False``).
    with_synchronizer : :class:`bool`
        Enable synchronizer plugin (default ``False``).
    with_buffering : :class:`bool`
        Enable buffering plugin (default ``False``).
    buffering_depth : :class:`int`
        Depth for buffering FIFOs in bytes (default 2048).
    with_reader : :class:`bool`
        Enable DMA reader (default ``True``).
    with_writer : :class:`bool`
        Enable DMA writer (default ``True``).
    """

    def __init__(self, endpoint, data_width=None, table_depth=256,
                 address_width=32,
                 with_loopback=False, with_synchronizer=False,
                 with_buffering=False, buffering_depth=2048,
                 writer_buffering_depth=None, reader_buffering_depth=None,
                 with_reader=True, with_writer=True):
        self.endpoint = endpoint
        self.data_width = data_width or endpoint.phy.data_width
        self._table_depth = table_depth
        self._address_width = address_width
        self._with_loopback = with_loopback
        self._with_synchronizer = with_synchronizer
        self._with_buffering = with_buffering
        self._buffering_depth = buffering_depth
        self._writer_buffering_depth = writer_buffering_depth
        self._reader_buffering_depth = reader_buffering_depth
        self._with_reader = with_reader
        self._with_writer = with_writer

        # Create user-facing data streams
        data_sig = dma_data_signature(self.data_width)
        self.sink = data_sig.create(path=["dma", "sink"])      # FPGA → Host (to writer)
        self.source = data_sig.create(path=["dma", "source"])   # Host → FPGA (from reader)

        # IRQ
        self.irq = Signal()

        # Create DMA reader/writer with crossbar ports
        if with_writer:
            self.writer = PCIeDMAWriter(
                endpoint=endpoint,
                port=endpoint.crossbar.get_master_port(write_only=True),
                table_depth=table_depth,
                address_width=address_width,
                data_width=self.data_width,
            )

        if with_reader:
            self.reader = PCIeDMAReader(
                endpoint=endpoint,
                port=endpoint.crossbar.get_master_port(read_only=True),
                table_depth=table_depth,
                address_width=address_width,
                data_width=self.data_width,
            )

        # Plugin modules
        self._plugins = []

        if with_loopback:
            if not (with_writer and with_reader):
                raise ValueError("Loopback requires both DMA writer and reader")
            self.loopback = DMALoopback(self.data_width)
            self._plugins.append(self.loopback)

        if with_synchronizer:
            if not (with_writer and with_reader):
                raise ValueError("Synchronizer requires both DMA writer and reader")
            self.synchronizer = DMASynchronizer(self.data_width)
            self._plugins.append(self.synchronizer)

        if with_buffering:
            writer_depth = writer_buffering_depth if writer_buffering_depth is not None else buffering_depth
            reader_depth = reader_buffering_depth if reader_buffering_depth is not None else buffering_depth
            self.buffering = DMABuffering(
                data_width=self.data_width,
                with_reader=with_reader,
                with_writer=with_writer,
                reader_depth=reader_depth,
                writer_depth=writer_depth,
            )
            self._plugins.append(self.buffering)

    def elaborate(self, platform):
        m = Module()

        # Instantiate DMA reader/writer
        if self._with_writer:
            m.submodules.writer = self.writer
        if self._with_reader:
            m.submodules.reader = self.reader

        # Instantiate plugin modules
        for i, plugin in enumerate(self._plugins):
            m.submodules[f"plugin_{i}"] = plugin

        if not self._plugins:
            # No plugins: direct connections
            if self._with_writer:
                _connect_stream(m, self.sink, self.writer.sink)
            if self._with_reader:
                _connect_stream(m, self.reader.source, self.source)
        else:
            # With plugins: build the plugin chain.
            #
            # LitePCIe's add_plugin_module pattern:
            #   self.source.connect(plugin.sink)     # reader output → plugin
            #   plugin.source.connect(self.sink)     # plugin → writer input
            #   self.sink, self.source = plugin.next_sink, plugin.next_source
            #
            # After all plugins:
            #   self.sink = last_plugin.next_sink     (user writes here)
            #   self.source = last_plugin.next_source (user reads from here)
            #
            # The chain is:
            #   reader.source → plugin[0].sink
            #   plugin[0].source → writer.sink
            #   plugin[0].next_source → plugin[1].sink  (if more plugins)
            #   plugin[1].source → plugin[0].next_sink  (if more plugins)
            #   ...
            #   last_plugin.next_source → user source
            #   user sink → last_plugin.next_sink

            # Start with reader/writer internal streams
            cur_reader_out = self.reader.source if self._with_reader else None
            cur_writer_in = self.writer.sink if self._with_writer else None

            for plugin in self._plugins:
                if cur_reader_out is not None:
                    _connect_stream(m, cur_reader_out, plugin.sink)
                if cur_writer_in is not None:
                    _connect_stream(m, plugin.source, cur_writer_in)
                cur_reader_out = plugin.next_source
                cur_writer_in = plugin.next_sink

            # Connect final chain endpoints to user-facing ports
            if self._with_reader and cur_reader_out is not None:
                _connect_stream(m, cur_reader_out, self.source)
            if self._with_writer and cur_writer_in is not None:
                _connect_stream(m, self.sink, cur_writer_in)

        # Connect buffering enable signals
        if self._with_buffering:
            if self._with_writer:
                m.d.comb += self.buffering.writer_enable.eq(
                    self.writer.writer.enable_reg.f.enable.data
                )
            if self._with_reader:
                m.d.comb += self.buffering.reader_enable.eq(
                    self.reader.reader.enable_reg.f.enable.data
                )

        # IRQ
        irq_parts = []
        if self._with_writer:
            irq_parts.append(self.writer.irq)
        if self._with_reader:
            irq_parts.append(self.reader.irq)
        if irq_parts:
            m.d.comb += self.irq.eq(Cat(*irq_parts).any())

        return m

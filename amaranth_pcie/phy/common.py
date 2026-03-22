"""Common PHY datapath modules — CDC, width conversion, alignment.

Ported from ``litepcie/litepcie/phy/common.py``.  Uses
:mod:`amaranth_stream` primitives for pipeline buffering, clock-domain
crossing, and width conversion.

Components
----------
PHYTXDatapath
    Core → PCIe TX path: PipeValid → CDC (sync→pcie) → StrideConverter → PipeReady
PHYRXDatapath
    PCIe → Core RX path: [Aligner] → PipeReady → StrideConverter → CDC (pcie→sync) → PipeValid
PHYRX128BAligner
    Handles 128-bit alignment when TLPs start at DWORD2.
LTSSMTracer
    Debug module tracking LTSSM state transitions via a FIFO.
"""

from amaranth import *
from amaranth.lib import wiring
from amaranth.lib.wiring import In, Out, connect
from amaranth.lib.fifo import SyncFIFO

from amaranth_stream import (
    Signature as StreamSignature,
    PipeValid,
    PipeReady,
    StreamCDC,
    StrideConverter,
)

from ..common import phy_layout, phy_signature, get_bar_mask

__all__ = [
    "PCIeConfig",
    "PCIePHY",
    "PCIeCreditInterface",
    "PCIeMSIInterface",
    "PCIeConfigAccess",
    "PCIeResource",
    "PHYTXDatapath",
    "PHYRXDatapath",
    "PHYRX128BAligner",
    "LTSSMTracer",
]


# -- TX Datapath -----------------------------------------------------------

class PHYTXDatapath(wiring.Component):
    """Core → PCIe TX datapath with CDC and optional width conversion.

    When ``clock_domain == "pcie"`` and widths match, this is a simple
    wire-through.  Otherwise the pipeline is::

        sink → PipeValid → StreamCDC(sync→pcie) → StrideConverter → PipeReady → source

    Parameters
    ----------
    phy_data_width : :class:`int`
        PHY-side (PCIe) data width in bits.
    core_data_width : :class:`int`
        Core-side data width in bits.
    clock_domain : :class:`str`
        Clock domain of the core side (default ``"sync"``).

    Ports
    -----
    sink : In(phy_signature(core_data_width))
        Input from core.
    source : Out(phy_signature(phy_data_width))
        Output to PCIe hard IP.
    """

    def __init__(self, phy_data_width, core_data_width, clock_domain="sync"):
        self._phy_data_width = phy_data_width
        self._core_data_width = core_data_width
        self._clock_domain = clock_domain

        super().__init__({
            "sink":   In(phy_signature(core_data_width)),
            "source": Out(phy_signature(phy_data_width)),
        })

    def elaborate(self, platform):
        m = Module()

        core_w = self._core_data_width
        phy_w = self._phy_data_width
        cd = self._clock_domain

        core_sig = phy_signature(core_w)
        phy_sig = phy_signature(phy_w)

        if cd == "pcie" and core_w == phy_w:
            # Direct wire-through: same domain, same width
            m.d.comb += [
                self.source.payload.eq(self.sink.payload),
                self.source.valid.eq(self.sink.valid),
                self.sink.ready.eq(self.source.ready),
                self.source.first.eq(self.sink.first),
                self.source.last.eq(self.sink.last),
            ]
        else:
            # Build pipeline: PipeValid → CDC → StrideConverter → PipeReady
            pipe_valid = PipeValid(core_sig)
            m.submodules.pipe_valid = pipe_valid

            cdc = StreamCDC(core_sig, depth=16,
                            w_domain=cd, r_domain="pcie")
            m.submodules.cdc = cdc

            if core_w != phy_w:
                converter = StrideConverter(core_sig, phy_sig)
                m.submodules.converter = converter
            else:
                converter = None

            pipe_ready = PipeReady(phy_sig)
            m.submodules.pipe_ready = pipe_ready

            # Connect: sink → pipe_valid
            connect(m, wiring.flipped(self.sink), pipe_valid.i_stream)

            # pipe_valid → cdc
            connect(m, pipe_valid.o_stream, cdc.i_stream)

            if converter is not None:
                # cdc → converter → pipe_ready
                connect(m, cdc.o_stream, converter.i_stream)
                connect(m, converter.o_stream, pipe_ready.i_stream)
            else:
                # cdc → pipe_ready
                connect(m, cdc.o_stream, pipe_ready.i_stream)

            # pipe_ready → source
            connect(m, pipe_ready.o_stream, wiring.flipped(self.source))

        return m


# -- 128-bit RX Aligner ---------------------------------------------------

class PHYRX128BAligner(wiring.Component):
    """Handles 128-bit alignment when TLPs start at DWORD2.

    Some PCIe hard IPs (e.g. Xilinx 7-Series in 128-bit mode) can deliver
    the start of a TLP at DWORD2 (bits [127:64]) instead of DWORD0.  This
    module realigns the data so that TLPs always start at DWORD0.

    The ``first_dword`` input indicates where the first DWORD of a new
    packet is located (0 = DWORD0, 2 = DWORD2).

    Ports
    -----
    sink : In(phy_signature(128))
        Input from PCIe hard IP.
    source : Out(phy_signature(128))
        Aligned output.
    first_dword : In(2)
        DWORD position of the first DWORD in the current packet.
    """

    def __init__(self):
        super().__init__({
            "sink":        In(phy_signature(128)),
            "source":      Out(phy_signature(128)),
            "first_dword": In(2),
        })

    def elaborate(self, platform):
        m = Module()

        sink = self.sink
        source = self.source

        # Store upper half of previous beat for realignment
        dat_last = Signal(64)
        be_last = Signal(8)

        with m.If(sink.valid & sink.ready):
            m.d.sync += [
                dat_last.eq(sink.payload.dat[64:128]),
                be_last.eq(sink.payload.be[8:16]),
            ]

        with m.FSM() as fsm:
            with m.State("ALIGNED"):
                # Pass through, but watch for misaligned start
                m.d.comb += [
                    source.payload.eq(sink.payload),
                    source.valid.eq(sink.valid),
                    sink.ready.eq(source.ready),
                    source.last.eq(sink.last),
                ]

                # If "first" on DWORD2 and "last" on the same cycle,
                # mask upper byte enables and switch to UNALIGNED
                with m.If(sink.valid & sink.last & sink.first
                          & (self.first_dword == 2)):
                    m.d.comb += source.payload.be[8:16].eq(0)
                    with m.If(source.ready):
                        m.next = "UNALIGNED"

            with m.State("UNALIGNED"):
                # Realign: combine previous upper half with current lower half
                m.d.comb += [
                    source.payload.dat.eq(Cat(dat_last, sink.payload.dat[:64])),
                    source.payload.be.eq(Cat(be_last, sink.payload.be[:8])),
                    source.valid.eq(sink.valid),
                    sink.ready.eq(source.ready),
                    source.last.eq(sink.last),
                ]

                # If "last" and not "first" on the same cycle, switch back
                with m.If(sink.valid & sink.last & ~sink.first):
                    m.d.comb += source.payload.be[8:16].eq(0)
                    with m.If(source.ready):
                        m.next = "ALIGNED"

        return m


# -- RX Datapath -----------------------------------------------------------

class PHYRXDatapath(wiring.Component):
    """PCIe → Core RX datapath with optional alignment, CDC, and width conversion.

    When ``clock_domain == "pcie"`` and widths match, this is a simple
    wire-through.  Otherwise the pipeline is::

        sink → [PHYRX128BAligner] → PipeReady → StrideConverter → CDC(pcie→sync) → PipeValid → source

    Parameters
    ----------
    phy_data_width : :class:`int`
        PHY-side (PCIe) data width in bits.
    core_data_width : :class:`int`
        Core-side data width in bits.
    clock_domain : :class:`str`
        Clock domain of the core side (default ``"sync"``).
    with_aligner : :class:`bool`
        If ``True`` and ``phy_data_width == 128``, include the 128-bit
        aligner at the front of the pipeline.

    Ports
    -----
    sink : In(phy_signature(phy_data_width))
        Input from PCIe hard IP.
    source : Out(phy_signature(core_data_width))
        Output to core.
    """

    def __init__(self, phy_data_width, core_data_width, clock_domain="sync",
                 with_aligner=False):
        self._phy_data_width = phy_data_width
        self._core_data_width = core_data_width
        self._clock_domain = clock_domain
        self._with_aligner = with_aligner

        super().__init__({
            "sink":   In(phy_signature(phy_data_width)),
            "source": Out(phy_signature(core_data_width)),
        })

    def elaborate(self, platform):
        m = Module()

        phy_w = self._phy_data_width
        core_w = self._core_data_width
        cd = self._clock_domain

        phy_sig = phy_signature(phy_w)
        core_sig = phy_signature(core_w)

        # Optional 128-bit aligner at the front
        if phy_w == 128 and self._with_aligner:
            self.aligner = aligner = PHYRX128BAligner()
            m.submodules.aligner = aligner
            connect(m, wiring.flipped(self.sink), aligner.sink)
            # Use aligner output as the effective sink
            aligner_out = aligner.source
        else:
            aligner_out = None

        if cd == "pcie" and core_w == phy_w:
            # Direct wire-through
            if aligner_out is not None:
                connect(m, aligner_out, wiring.flipped(self.source))
            else:
                m.d.comb += [
                    self.source.payload.eq(self.sink.payload),
                    self.source.valid.eq(self.sink.valid),
                    self.sink.ready.eq(self.source.ready),
                    self.source.first.eq(self.sink.first),
                    self.source.last.eq(self.sink.last),
                ]
        else:
            # Build pipeline: PipeReady → StrideConverter → CDC → PipeValid
            pipe_ready = PipeReady(phy_sig)
            m.submodules.pipe_ready = pipe_ready

            if core_w != phy_w:
                converter = StrideConverter(phy_sig, core_sig)
                m.submodules.converter = converter
            else:
                converter = None

            cdc = StreamCDC(core_sig, depth=16,
                            w_domain="pcie", r_domain=cd)
            m.submodules.cdc = cdc

            pipe_valid = PipeValid(core_sig)
            m.submodules.pipe_valid = pipe_valid

            # Connect: sink (or aligner output) → pipe_ready
            if aligner_out is not None:
                connect(m, aligner_out, pipe_ready.i_stream)
            else:
                connect(m, wiring.flipped(self.sink), pipe_ready.i_stream)

            if converter is not None:
                # pipe_ready → converter → cdc
                connect(m, pipe_ready.o_stream, converter.i_stream)
                connect(m, converter.o_stream, cdc.i_stream)
            else:
                # pipe_ready → cdc
                connect(m, pipe_ready.o_stream, cdc.i_stream)

            # cdc → pipe_valid → source
            connect(m, cdc.o_stream, pipe_valid.i_stream)
            connect(m, pipe_valid.o_stream, wiring.flipped(self.source))

        return m


# -- LTSSM Tracer ----------------------------------------------------------

class LTSSMTracer(wiring.Component):
    """Debug module tracking LTSSM state transitions via a FIFO.

    Samples the LTSSM state signal in the ``sync`` domain and records
    transitions into a synchronous FIFO.  The FIFO output can be read
    by software to trace link training.

    The LTSSM signal is sampled directly (no async CDC) because the PCIe
    clock domain is held in reset during most of the initial LTSSM
    negotiation, which would defeat an AsyncFIFO.

    Parameters
    ----------
    ltssm : :class:`Signal` or ``None``
        LTSSM state signal (already in ``sync`` domain).  When ``None``,
        a standalone tracer is created (useful for testing).
    ltssm_width : :class:`int`
        Width of the LTSSM state signal (default 6).

    Ports
    -----
    history_new : Out(ltssm_width)
        New LTSSM state from the FIFO.
    history_old : Out(ltssm_width)
        Previous LTSSM state from the FIFO.
    history_ovfl : Out(1)
        Overflow flag.
    history_valid : Out(1)
        Whether the FIFO output is valid.
    history_re : In(1)
        Read-enable to pop the FIFO entry.
    """

    def __init__(self, ltssm=None, ltssm_width=6):
        self._ltssm_width = ltssm_width
        if ltssm is None:
            self._ltssm = Signal(ltssm_width, name="ltssm_in")
        else:
            self._ltssm = ltssm
        super().__init__({
            "history_new":   Out(ltssm_width),
            "history_old":   Out(ltssm_width),
            "history_ovfl":  Out(1),
            "history_valid": Out(1),
            "history_re":    In(1),
        })

    def elaborate(self, platform):
        m = Module()

        w = self._ltssm_width

        # FIFO stores: new(w) + old(w) + ovfl(1)
        fifo_width = 2 * w + 1
        fifo = SyncFIFO(width=fifo_width, depth=128)
        m.submodules.fifo = fifo

        ltssm_cur = Signal(w)
        ltssm_d1 = Signal(w)
        ltssm_d2 = Signal(w)

        overflow = Signal()
        change = Signal()

        m.d.comb += ltssm_cur.eq(self._ltssm)

        m.d.sync += [
            ltssm_d1.eq(ltssm_cur),
            change.eq((ltssm_cur != ltssm_d1) & ~change),
            overflow.eq((overflow | change) & ~fifo.w_rdy),
        ]

        # Only update ltssm_d2 when FIFO accepted the write
        with m.If(fifo.w_rdy):
            m.d.sync += ltssm_d2.eq(ltssm_d1)

        # FIFO write
        m.d.comb += [
            fifo.w_data.eq(Cat(ltssm_cur, ltssm_d2, overflow)),
            fifo.w_en.eq(overflow | change),
        ]

        # FIFO read
        m.d.comb += [
            self.history_new.eq(fifo.r_data[0:w]),
            self.history_old.eq(fifo.r_data[w:2*w]),
            self.history_ovfl.eq(fifo.r_data[2*w]),
            self.history_valid.eq(fifo.r_rdy),
            fifo.r_en.eq(self.history_re),
        ]

        return m


# -- PCIe Credit Interface -------------------------------------------------

class PCIeCreditInterface:
    """Credit-based TX flow control interface.

    Tracks available credits for Posted, Non-Posted, and Completion
    header/data channels.  When attached to a PHY, the packetizer can
    gate TX based on credit availability.

    Parameters
    ----------
    extended : :class:`bool`
        If ``True``, include per-channel credit count signals in
        addition to the boolean availability flags (default ``False``).

    Attributes
    ----------
    posted_header_available : :class:`Signal`
        Posted header credits available.
    posted_data_available : :class:`Signal`
        Posted data credits available.
    non_posted_header_available : :class:`Signal`
        Non-Posted header credits available.
    non_posted_data_available : :class:`Signal`
        Non-Posted data credits available.
    completion_header_available : :class:`Signal`
        Completion header credits available.
    completion_data_available : :class:`Signal`
        Completion data credits available.
    """

    def __init__(self, extended=False):
        self.extended = extended

        # Boolean availability flags
        self.posted_header_available = Signal(name="ph_avail")
        self.posted_data_available = Signal(name="pd_avail")
        self.non_posted_header_available = Signal(name="nph_avail")
        self.non_posted_data_available = Signal(name="npd_avail")
        self.completion_header_available = Signal(name="cplh_avail")
        self.completion_data_available = Signal(name="cpld_avail")

        if extended:
            # Credit count signals
            self.posted_header_count = Signal(8, name="ph_count")
            self.posted_data_count = Signal(12, name="pd_count")
            self.non_posted_header_count = Signal(8, name="nph_count")
            self.non_posted_data_count = Signal(12, name="npd_count")
            self.completion_header_count = Signal(8, name="cplh_count")
            self.completion_data_count = Signal(12, name="cpld_count")


# -- PCIe MSI Interface ----------------------------------------------------

class PCIeMSIInterface:
    """MSI PHY interface — basic or extended mode.

    Basic mode provides the Xilinx-compatible ``valid``/``ready``/``dat``
    handshake.  Extended mode adds ``ack``, ``status``, and ``msinum``
    signals for Gowin-compatible PHYs.

    Parameters
    ----------
    extended : :class:`bool`
        If ``True``, include extended signals (default ``False``).

    Attributes
    ----------
    valid : :class:`Signal`
        MSI request valid.
    ready : :class:`Signal`
        MSI request accepted.
    dat : :class:`Signal`
        MSI data (8-bit vector number).
    ack : :class:`Signal`
        MSI acknowledge (extended mode only).
    status : :class:`Signal`
        MSI status (extended mode only).
    msinum : :class:`Signal`
        MSI vector number (extended mode only).
    """

    def __init__(self, extended=False):
        self.extended = extended

        # Basic mode signals (Xilinx-compatible)
        self.valid = Signal(name="msi_valid")
        self.ready = Signal(name="msi_ready")
        self.dat = Signal(8, name="msi_dat")

        if extended:
            # Extended mode signals (Gowin-compatible)
            self.ack = Signal(name="msi_ack")
            self.status = Signal(3, name="msi_status")
            self.msinum = Signal(5, name="msi_msinum")


# -- PCIe Config Access Port -----------------------------------------------

class PCIeConfigAccess:
    """Optional configuration space read/write access port.

    Provides a register-level interface for reading and writing the
    PCIe configuration space, useful for PHYs that expose this
    capability (e.g. Gowin GW5A).

    Attributes
    ----------
    read_en : :class:`Signal`
        Read enable.
    read_addr : :class:`Signal`
        Read address (12-bit, DWORD-aligned).
    read_data : :class:`Signal`
        Read data (32-bit).
    read_valid : :class:`Signal`
        Read data valid.
    write_en : :class:`Signal`
        Write enable.
    write_addr : :class:`Signal`
        Write address (12-bit, DWORD-aligned).
    write_data : :class:`Signal`
        Write data (32-bit).
    write_be : :class:`Signal`
        Write byte enables (4-bit).
    write_done : :class:`Signal`
        Write completion acknowledge.
    """

    def __init__(self):
        # Read port
        self.read_en = Signal(name="cfg_rd_en")
        self.read_addr = Signal(12, name="cfg_rd_addr")
        self.read_data = Signal(32, name="cfg_rd_data")
        self.read_valid = Signal(name="cfg_rd_valid")

        # Write port
        self.write_en = Signal(name="cfg_wr_en")
        self.write_addr = Signal(12, name="cfg_wr_addr")
        self.write_data = Signal(32, name="cfg_wr_data")
        self.write_be = Signal(4, name="cfg_wr_be")
        self.write_done = Signal(name="cfg_wr_done")


# -- PCIe Board Resource ---------------------------------------------------

class PCIeResource:
    """Board-level PCIe resource descriptor.

    Captures the physical parameters of a PCIe slot/connector on a
    board, independent of the FPGA vendor.

    Parameters
    ----------
    number : :class:`int`
        Resource index (for boards with multiple PCIe slots).
    lanes : :class:`int`
        Number of PCIe lanes (1, 2, 4, 8, 16).
    refclk_freq : :class:`float`
        Reference clock frequency in Hz (typically 100e6).
    refclk : object or ``None``
        Platform-specific reference clock resource/pin.
    perst : object or ``None``
        Platform-specific PERST# (reset) pin.
    wake : object or ``None``
        Platform-specific WAKE# pin.
    extras : :class:`dict` or ``None``
        Additional platform-specific parameters.

    Attributes
    ----------
    number : :class:`int`
    lanes : :class:`int`
    refclk_freq : :class:`float`
    refclk : object
    perst : object
    wake : object
    extras : :class:`dict`
    """

    def __init__(self, number, *, lanes, refclk_freq, refclk=None,
                 perst=None, wake=None, extras=None):
        self.number = number
        self.lanes = lanes
        self.refclk_freq = refclk_freq
        self.refclk = refclk
        self.perst = perst
        self.wake = wake
        self.extras = extras or {}


# -- LTSSM State Names -----------------------------------------------------

#: Human-readable LTSSM state names (PCIe Gen1/2/3 standard encoding).
ltssm_state_names = {
    0x00: "Detect.Quiet",
    0x01: "Detect.Active",
    0x02: "Polling.Active",
    0x03: "Polling.Compliance",
    0x04: "Polling.Configuration",
    0x05: "Polling.Speed",
    0x06: "Config.LinkWidthStart",
    0x07: "Config.LinkWidthAccept",
    0x08: "Config.LaneNumWait",
    0x09: "Config.LaneNumAccept",
    0x0A: "Config.Complete",
    0x0B: "Config.Idle",
    0x10: "L0",
    0x11: "L0s",
    0x12: "L1.Entry",
    0x13: "L1.Idle",
    0x14: "L2.Idle",
    0x15: "L2.TransmitWake",
    0x18: "Disabled",
    0x19: "Loopback.Entry",
    0x1A: "Loopback.Active",
    0x1B: "Loopback.Exit",
    0x20: "Recovery.RcvrLock",
    0x21: "Recovery.RcvrCfg",
    0x22: "Recovery.Speed",
    0x23: "Recovery.Idle",
    0x24: "HotReset",
}


# -- Standardized Config Interface ----------------------------------------

class PCIeConfig:
    """Standardized config space interface exposed by every PHY.

    Provides a uniform set of :class:`~amaranth.hdl.Signal` attributes
    for runtime access to negotiated PCIe configuration values.  All
    PHY implementations create a ``PCIeConfig`` instance as
    ``self.config``, and the base class provides legacy property
    accessors that delegate to it.

    Attributes
    ----------
    bus_number : :class:`Signal`
        8-bit bus number.
    device_number : :class:`Signal`
        5-bit device number.
    function_number : :class:`Signal`
        3-bit function number.
    max_payload_size : :class:`Signal`
        16-bit max payload size in bytes (runtime-negotiated).
    max_request_size : :class:`Signal`
        16-bit max request size in bytes (runtime-negotiated).
    command : :class:`Signal`
        16-bit PCI command register.
    status : :class:`Signal`
        16-bit PCI status register.
    """

    def __init__(self):
        self.bus_number      = Signal(8, name="cfg_bus_number")
        self.device_number   = Signal(5, name="cfg_device_number")
        self.function_number = Signal(3, name="cfg_function_number")
        self.max_payload_size  = Signal(16, name="cfg_max_payload_size")
        self.max_request_size  = Signal(16, name="cfg_max_request_size")
        self.command           = Signal(16, name="cfg_command")
        self.status            = Signal(16, name="cfg_status")

    @property
    def id(self):
        """16-bit PCIe device ID: ``Cat(function, device, bus)``."""
        return Cat(self.function_number, self.device_number, self.bus_number)


# -- Abstract PHY Base Class -----------------------------------------------

class PCIePHY(Elaboratable):
    """Abstract base class for PCIe PHY implementations.

    Defines the formal contract that all PHY implementations must satisfy.
    Subclasses must set the required attributes (``data_width``,
    ``endianness``, ``sink``, ``source``, ``msi``, ``link_up``,
    ``bar0_size``) in their ``__init__`` method.

    Every PHY creates a :class:`PCIeConfig` instance as ``self.config``
    which provides runtime-negotiated configuration values as Signals.
    Legacy property accessors (``id``, ``max_request_size``,
    ``max_payload_size``) delegate to ``self.config`` for backward
    compatibility.

    **Endianness contract**: The ``endianness`` attribute declares the
    byte order within each DWORD on the PHY's data bus.  ``"big"``
    means the most-significant byte of each DWORD is at the lowest
    bit position (Xilinx convention).  ``"little"`` means natural
    byte order.  ``"native"`` means no swap is needed (data is
    already in the host's native byte order).

    Optional attributes have defaults provided by this base class:

    - ``shared_channel`` — ``False`` (single shared TX/RX channel).
    - ``ltssm_width`` — ``6`` (LTSSM state signal width).

    Helper methods allow the endpoint and packetizer to query PHY
    capabilities at construction time without ``hasattr()`` checks.

    Attributes
    ----------
    config : :class:`PCIeConfig`
        Standardized config space interface with runtime Signals.
    shared_channel : :class:`bool`
        Whether the PHY uses a single shared TX/RX channel (default
        ``False``).  Set to ``True`` for PHYs like Xilinx 7-Series
        that multiplex requests and completions on one stream pair.
    ltssm_width : :class:`int`
        Width of the LTSSM state signal (default 6).
    """

    # -- Optional attributes with defaults ----------------------------------

    shared_channel = False
    ltssm_width = 6

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

    # -- Capability query helpers -------------------------------------------

    def has_bar_hit(self):
        """Return ``True`` if this PHY provides a BAR hit interface."""
        return hasattr(self, "bar_hit")

    def has_credits(self):
        """Return ``True`` if this PHY provides a credit-based flow control interface."""
        return hasattr(self, "credits") and isinstance(self.credits, PCIeCreditInterface)

    def has_config_access(self):
        """Return ``True`` if this PHY provides a configuration space access port."""
        return hasattr(self, "config_access") and isinstance(self.config_access, PCIeConfigAccess)

    # -- Legacy property accessors delegating to self.config ----------------

    @property
    def id(self):
        """16-bit PCIe device ID — delegates to ``self.config.id``.

        Falls back to ``self._id`` if ``self.config`` is not yet set
        (e.g. during ``__init__`` before ``config`` is created).
        """
        if hasattr(self, "config") and isinstance(self.config, PCIeConfig):
            return self.config.id
        return self._id

    @id.setter
    def id(self, value):
        self._id = value

    @property
    def max_request_size(self):
        """Max request size — delegates to ``self.config.max_request_size``.

        Falls back to ``self._max_request_size`` for backward
        compatibility with code that sets this as a plain int.
        """
        if hasattr(self, "config") and isinstance(self.config, PCIeConfig):
            return self.config.max_request_size
        return self._max_request_size

    @max_request_size.setter
    def max_request_size(self, value):
        self._max_request_size = value

    @property
    def max_payload_size(self):
        """Max payload size — delegates to ``self.config.max_payload_size``.

        Falls back to ``self._max_payload_size`` for backward
        compatibility with code that sets this as a plain int.
        """
        if hasattr(self, "config") and isinstance(self.config, PCIeConfig):
            return self.config.max_payload_size
        return self._max_payload_size

    @max_payload_size.setter
    def max_payload_size(self, value):
        self._max_payload_size = value

    @property
    def bar0_mask(self):
        """Compute BAR0 mask from ``bar0_size``.

        Subclasses that store the mask directly as an instance attribute
        will shadow this property automatically.
        """
        if "_bar0_mask" in self.__dict__:
            return self.__dict__["_bar0_mask"]
        return get_bar_mask(self.bar0_size)

    @bar0_mask.setter
    def bar0_mask(self, value):
        self._bar0_mask = value

    @property
    def ltssm_state_names(self):
        """Return the LTSSM state name dictionary."""
        return ltssm_state_names

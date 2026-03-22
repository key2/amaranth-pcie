"""PCIe Crossbar — central routing fabric connecting frontend ports to the TLP layer.

Ported from ``litepcie/litepcie/core/crossbar.py``.

Architecture
------------

**Slave path** (Host → FPGA — host reads/writes to FPGA's BAR0)::

    PHY slave sink (requests from host) → Dispatcher (by address_decoder) → user slave sources
    user slave sinks (completions to host) → Arbiter → PHY slave source

**Master path** (FPGA → Host — FPGA reads/writes to host memory)::

                    ┌─────────┐
      RD ports ────►│ Arb/Disp├──► TLPController ──┐
      RW ports ────►│         │                     │
                    └─────────┘                     ├──► Arb/Disp ──► PHY master
                    ┌─────────┐                     │
      WR ports ────►│ Arb/Disp├─────────────────────┘
                    └─────────┘

Write-only ports bypass the TLPController to avoid blocking writes when
reads are throttled.
"""

from amaranth import *
from amaranth.lib.wiring import Component, In, Out

from amaranth_stream import (
    Signature as StreamSignature,
    StreamArbiter,
    StreamDispatcher,
)

from amaranth_pcie.common import (
    request_signature,
    completion_signature,
)
from amaranth_pcie.core.common import (
    PCIeSlaveInternalPort,
    PCIeMasterInternalPort,
    PCIeSlavePort,
    PCIeMasterPort,
)
from amaranth_pcie.tlp.controller import TLPController


__all__ = [
    "PCIeCrossbar",
]


def _connect_streams(m, src, dst, sig):
    """Generate combinational connections between two stream interfaces.

    Connects valid, ready, payload, and optionally first/last.
    """
    m.d.comb += [
        dst.valid.eq(src.valid),
        src.ready.eq(dst.ready),
        dst.payload.eq(src.payload),
    ]
    if sig.has_first_last:
        m.d.comb += [
            dst.first.eq(src.first),
            dst.last.eq(src.last),
        ]


class PCIeCrossbar(Elaboratable):
    """PCIe Crossbar — central routing fabric.

    Connects multiple frontend ports (slave and master) to the TLP layer
    through arbitration and dispatch logic.

    Unlike Amaranth's :class:`~amaranth.lib.wiring.Component`, this is a
    plain :class:`~amaranth.hdl.Elaboratable` that uses a builder pattern:
    ports are registered via :meth:`get_slave_port` / :meth:`get_master_port`
    before elaboration, and the routing fabric is built in :meth:`elaborate`.

    Parameters
    ----------
    data_width : :class:`int`
        PHY data width in bits.
    address_width : :class:`int`
        Address width (32 or 64).
    max_pending_requests : :class:`int`
        Maximum outstanding read requests for the TLP controller.
    cmp_bufs_buffered : :class:`bool`
        Whether completion buffers use buffered FIFOs (default ``True``).
    with_configuration : :class:`bool`
        Whether to support configuration TLPs (default ``False``).
    """

    def __init__(self, data_width, address_width=32, max_pending_requests=4,
                 cmp_bufs_buffered=True, with_configuration=False):
        self.data_width = data_width
        self.address_width = address_width
        self.max_pending_requests = max_pending_requests
        self.cmp_bufs_buffered = cmp_bufs_buffered
        self.with_configuration = with_configuration

        # PHY-facing stream signatures
        self._req_sig = request_signature(data_width, address_width)
        self._cmp_sig = completion_signature(data_width, address_width)

        # PHY-facing stream interfaces (created eagerly so endpoint can connect)
        # Slave path: PHY → crossbar (requests) and crossbar → PHY (completions)
        self.phy_slave_sink = self._req_sig.create(path=["phy_slave", "sink"])
        self.phy_slave_source = self._cmp_sig.create(path=["phy_slave", "source"])
        # Master path: PHY → crossbar (completions) and crossbar → PHY (requests)
        self.phy_master_sink = self._cmp_sig.create(path=["phy_master", "sink"])
        self.phy_master_source = self._req_sig.create(path=["phy_master", "source"])

        # TLP controller reset
        self.tlp_ctrl_rst = Signal(name="tlp_ctrl_rst")

        # Port registration lists (populated before elaborate)
        self._slave_ports = []
        self._master_ports = []
        self._master_channel_counter = 0

    def get_slave_port(self, address_decoder):
        """Register and return a new slave port with address-based routing.

        Parameters
        ----------
        address_decoder : callable
            Function that takes an address signal and returns a 1-bit
            signal indicating whether this port should handle the request.

        Returns
        -------
        :class:`PCIeSlavePort`
            User-facing slave port.
        """
        port = PCIeSlaveInternalPort(
            data_width=self.data_width,
            address_width=self.address_width,
            address_decoder=address_decoder,
        )
        self._slave_ports.append(port)
        return PCIeSlavePort(port)

    def get_master_port(self, write_only=False, read_only=False):
        """Register and return a new master port with auto-assigned channel ID.

        Parameters
        ----------
        write_only : :class:`bool`
            If ``True``, this port only issues write requests (bypasses
            TLP controller).
        read_only : :class:`bool`
            If ``True``, this port only issues read requests.

        Returns
        -------
        :class:`PCIeMasterPort`
            User-facing master port.
        """
        port = PCIeMasterInternalPort(
            data_width=self.data_width,
            address_width=self.address_width,
            channel=self._master_channel_counter,
            write_only=write_only,
            read_only=read_only,
        )
        self._master_channel_counter += 1
        self._master_ports.append(port)
        return PCIeMasterPort(port)

    def _filter_masters(self, write_only, read_only):
        """Return master ports matching the given write_only/read_only flags."""
        return [m for m in self._master_ports
                if m.write_only == write_only and m.read_only == read_only]

    def elaborate(self, platform):
        m = Module()

        data_width = self.data_width
        address_width = self.address_width
        req_sig = self._req_sig
        cmp_sig = self._cmp_sig

        # -- Use eagerly-created stream interfaces from each port ----------

        # For each slave port, use the interfaces created in __init__
        slave_sinks = []    # completion streams (from user → arbiter → PHY)
        slave_sources = []  # request streams (from PHY → dispatcher → user)
        for i, port in enumerate(self._slave_ports):
            slave_sinks.append(port.sink)
            slave_sources.append(port.source)

        # For each master port, use the interfaces created in __init__
        master_sinks = []   # request streams (from user → arbiter → PHY)
        master_sources = [] # completion streams (from PHY → dispatcher → user)
        for i, port in enumerate(self._master_ports):
            master_sinks.append(port.sink)
            master_sources.append(port.source)

        # ================================================================
        # SLAVE PATH
        # ================================================================

        if self._slave_ports:
            n_slaves = len(self._slave_ports)

            # -- Dispatch: PHY slave sink → user slave sources (by address or bar_hit) --
            if n_slaves == 1:
                # Single slave: direct connection
                _connect_streams(m, self.phy_slave_sink, slave_sources[0], req_sig)
            else:
                s_dispatcher = StreamDispatcher(req_sig, n_slaves)
                m.submodules.slave_dispatcher = s_dispatcher

                # Connect PHY slave sink → dispatcher input
                _connect_streams(m, self.phy_slave_sink, s_dispatcher.i_stream, req_sig)

                # Dispatch selection: use bar_hit when available in the
                # stream payload, otherwise fall back to address-based matching.
                # bar_hit is a 6-bit one-hot vector from the PHY's hardware
                # BAR decoder (E1: BAR decode passthrough).
                has_bar_hit = hasattr(self.phy_slave_sink.payload, "bar_hit")

                # Default to port 0
                m.d.comb += s_dispatcher.sel.eq(0)

                if has_bar_hit:
                    # Use hardware BAR hit for dispatch
                    bar_hit = self.phy_slave_sink.payload.bar_hit
                    for i in range(min(n_slaves, 6)):
                        with m.If(bar_hit[i]):
                            m.d.comb += s_dispatcher.sel.eq(i)
                else:
                    # Fall back to address-based dispatch
                    for i, port in enumerate(self._slave_ports):
                        if port.address_decoder is not None:
                            with m.If(port.address_decoder(self.phy_slave_sink.payload.adr)):
                                m.d.comb += s_dispatcher.sel.eq(i)

                # Connect dispatcher outputs → user slave sources
                for i in range(n_slaves):
                    disp_out = s_dispatcher.get_output(i)
                    _connect_streams(m, disp_out, slave_sources[i], req_sig)

            # -- Arbitrate: user slave sinks → PHY slave source (completions) --
            if n_slaves == 1:
                _connect_streams(m, slave_sinks[0], self.phy_slave_source, cmp_sig)
            else:
                s_arbiter = StreamArbiter(cmp_sig, n_slaves, round_robin=True)
                m.submodules.slave_arbiter = s_arbiter

                for i in range(n_slaves):
                    arb_in = s_arbiter.get_input(i)
                    _connect_streams(m, slave_sinks[i], arb_in, cmp_sig)

                _connect_streams(m, s_arbiter.o_stream, self.phy_slave_source, cmp_sig)

        # ================================================================
        # MASTER PATH
        # ================================================================

        if self._master_ports:
            # Separate ports by type
            rd_rw_ports = []  # read-only + read-write ports
            rd_rw_indices = []
            wr_ports = []     # write-only ports
            wr_indices = []

            for i, port in enumerate(self._master_ports):
                if port.write_only:
                    wr_ports.append(port)
                    wr_indices.append(i)
                else:
                    rd_rw_ports.append(port)
                    rd_rw_indices.append(i)

            # Intermediate master ports that feed into the final arbiter
            final_req_streams = []  # request streams → final arbiter → PHY
            final_cmp_streams = []  # completion streams ← final dispatcher ← PHY

            # -- Read/ReadWrite ports → TLP Controller ----------------------

            if rd_rw_ports:
                n_rd_rw = len(rd_rw_ports)

                # Create intermediate streams for controller input/output
                ctrl_req_in = req_sig.create(path=["ctrl", "req_in"])
                ctrl_cmp_out = cmp_sig.create(path=["ctrl", "cmp_out"])

                # Arbitrate rd/rw port sinks → controller req input
                if n_rd_rw == 1:
                    _connect_streams(m, master_sinks[rd_rw_indices[0]], ctrl_req_in, req_sig)
                else:
                    rd_rw_arbiter = StreamArbiter(req_sig, n_rd_rw, round_robin=True)
                    m.submodules.rd_rw_arbiter = rd_rw_arbiter

                    for j, idx in enumerate(rd_rw_indices):
                        arb_in = rd_rw_arbiter.get_input(j)
                        _connect_streams(m, master_sinks[idx], arb_in, req_sig)

                    _connect_streams(m, rd_rw_arbiter.o_stream, ctrl_req_in, req_sig)

                # Dispatch controller cmp output → rd/rw port sources (by channel)
                if n_rd_rw == 1:
                    _connect_streams(m, ctrl_cmp_out, master_sources[rd_rw_indices[0]], cmp_sig)
                else:
                    rd_rw_dispatcher = StreamDispatcher(cmp_sig, n_rd_rw)
                    m.submodules.rd_rw_dispatcher = rd_rw_dispatcher

                    _connect_streams(m, ctrl_cmp_out, rd_rw_dispatcher.i_stream, cmp_sig)

                    # Dispatch by channel
                    m.d.comb += rd_rw_dispatcher.sel.eq(0)
                    for j, idx in enumerate(rd_rw_indices):
                        port = self._master_ports[idx]
                        if port.channel is not None:
                            with m.If(ctrl_cmp_out.payload.channel == port.channel):
                                m.d.comb += rd_rw_dispatcher.sel.eq(j)

                    for j, idx in enumerate(rd_rw_indices):
                        disp_out = rd_rw_dispatcher.get_output(j)
                        _connect_streams(m, disp_out, master_sources[idx], cmp_sig)

                # TLP Controller
                controller = TLPController(
                    data_width=data_width,
                    max_pending_requests=self.max_pending_requests,
                    cmp_bufs_buffered=self.cmp_bufs_buffered,
                    address_width=address_width,
                )
                m.submodules.controller = controller

                m.d.comb += controller.ctrl_rst.eq(self.tlp_ctrl_rst)

                # Connect ctrl_req_in → controller.req_sink
                _connect_streams(m, ctrl_req_in, controller.req_sink, req_sig)

                # Connect controller.cmp_source → ctrl_cmp_out
                _connect_streams(m, controller.cmp_source, ctrl_cmp_out, cmp_sig)

                # Controller output feeds into final stage
                final_req_streams.append(controller.req_source)
                final_cmp_streams.append(controller.cmp_sink)

            # -- Write-only ports (bypass controller) -----------------------

            if wr_ports:
                n_wr = len(wr_ports)

                # Create intermediate streams
                wr_req_out = req_sig.create(path=["wr", "req_out"])
                wr_cmp_in = cmp_sig.create(path=["wr", "cmp_in"])

                # Arbitrate wr port sinks → wr_req_out
                if n_wr == 1:
                    _connect_streams(m, master_sinks[wr_indices[0]], wr_req_out, req_sig)
                else:
                    wr_arbiter = StreamArbiter(req_sig, n_wr, round_robin=True)
                    m.submodules.wr_arbiter = wr_arbiter

                    for j, idx in enumerate(wr_indices):
                        arb_in = wr_arbiter.get_input(j)
                        _connect_streams(m, master_sinks[idx], arb_in, req_sig)

                    _connect_streams(m, wr_arbiter.o_stream, wr_req_out, req_sig)

                # Dispatch wr_cmp_in → wr port sources (by channel)
                if n_wr == 1:
                    _connect_streams(m, wr_cmp_in, master_sources[wr_indices[0]], cmp_sig)
                else:
                    wr_dispatcher = StreamDispatcher(cmp_sig, n_wr)
                    m.submodules.wr_dispatcher = wr_dispatcher

                    _connect_streams(m, wr_cmp_in, wr_dispatcher.i_stream, cmp_sig)

                    m.d.comb += wr_dispatcher.sel.eq(0)
                    for j, idx in enumerate(wr_indices):
                        port = self._master_ports[idx]
                        if port.channel is not None:
                            with m.If(wr_cmp_in.payload.channel == port.channel):
                                m.d.comb += wr_dispatcher.sel.eq(j)

                    for j, idx in enumerate(wr_indices):
                        disp_out = wr_dispatcher.get_output(j)
                        _connect_streams(m, disp_out, master_sources[idx], cmp_sig)

                final_req_streams.append(wr_req_out)
                final_cmp_streams.append(wr_cmp_in)

            # -- Final arbitrate/dispatch stage → PHY master ----------------

            n_final = len(final_req_streams)
            assert n_final >= 1

            if n_final == 1:
                # Single path: direct connection
                _connect_streams(m, final_req_streams[0], self.phy_master_source, req_sig)
                _connect_streams(m, self.phy_master_sink, final_cmp_streams[0], cmp_sig)
            else:
                # Arbitrate requests → PHY master source
                final_arbiter = StreamArbiter(req_sig, n_final, round_robin=True)
                m.submodules.final_arbiter = final_arbiter

                for i, req_stream in enumerate(final_req_streams):
                    arb_in = final_arbiter.get_input(i)
                    _connect_streams(m, req_stream, arb_in, req_sig)

                _connect_streams(m, final_arbiter.o_stream, self.phy_master_source, req_sig)

                # Dispatch completions from PHY master sink → final_cmp_streams
                # In LitePCIe, the final stage uses dispatch=False (connects to first),
                # but we need to route completions to the right path.
                # Since write-only ports don't expect completions, we can route
                # all completions to the controller path (first stream).
                _connect_streams(m, self.phy_master_sink, final_cmp_streams[0], cmp_sig)

        return m

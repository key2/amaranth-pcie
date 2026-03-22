"""PCIe Wishbone bridges — Host ↔ FPGA Wishbone bus access over PCIe.

Ported from ``litepcie/litepcie/frontend/wishbone.py``.

Two bridge directions:

- :class:`PCIeWishboneMaster` — Host accesses FPGA's Wishbone bus via PCIe BAR.
  Gets a **slave port** from the crossbar.
- :class:`PCIeWishboneSlave` — FPGA accesses Host memory via Wishbone interface.
  Gets a **master port** from the crossbar.
"""

from amaranth import *
from amaranth.lib.wiring import Component, In, Out

from amaranth_soc.wishbone import Signature as WishboneSignature

from amaranth_pcie.common import (
    request_signature,
    completion_signature,
)
from amaranth_lib.wait_timer import WaitTimer


__all__ = [
    "PCIeWishboneMaster",
    "PCIeWishboneSlave",
]


# -- PCIeWishboneMaster ----------------------------------------------------

class PCIeWishboneMaster(Elaboratable):
    """Host accesses FPGA's Wishbone bus via PCIe BAR.

    Gets a **slave port** from the crossbar (with address decoder).
    Translates PCIe memory read/write requests into Wishbone bus cycles.

    FSM: ``IDLE`` → ``DO-WRITE`` / ``DO-READ`` → ``ISSUE-READ-COMPLETION``

    Parameters
    ----------
    endpoint : :class:`~amaranth_pcie.core.endpoint.PCIeEndpoint`
        PCIe endpoint instance.
    address_decoder : callable
        Function ``f(address_signal) → 1-bit signal`` that returns 1
        when the address matches this port.
    base_address : :class:`int`
        Base address offset for Wishbone (default 0).
    qword_aligned : :class:`bool`
        If ``True``, handle 64-bit aligned access (default ``False``).
    wb_addr_width : :class:`int`
        Wishbone address width (default 32).
    wb_data_width : :class:`int`
        Wishbone data width (default 32).
    """

    def __init__(self, endpoint, address_decoder=None, base_address=0x00000000,
                 qword_aligned=False, wb_addr_width=32, wb_data_width=32):
        self.endpoint = endpoint
        self._base_address = base_address
        self._qword_aligned = qword_aligned
        self._wb_addr_width = wb_addr_width
        self._wb_data_width = wb_data_width

        if address_decoder is None:
            address_decoder = lambda a: Const(1)

        # Get slave port from crossbar
        self.port = endpoint.crossbar.get_slave_port(address_decoder)

        # Wishbone master interface
        self.wb = WishboneSignature(
            addr_width=wb_addr_width,
            data_width=wb_data_width,
        ).create(path=["wb"])

    def elaborate(self, platform):
        m = Module()

        port = self.port
        wb = self.wb
        base_address = self._base_address
        qword_aligned = self._qword_aligned

        # port.sink = request stream (requests from host)
        # port.source = completion stream (completions to host)

        # Latched signals for Wishbone and completion
        update_dat = Signal()

        # Latch Wishbone address and write data from PCIe request (always, outside FSM)
        m.d.sync += wb.sel.eq(0xF)
        m.d.sync += wb.adr.eq(port.sink.payload.adr[2:self._wb_addr_width + 2] + (base_address >> 2))

        if qword_aligned:
            with m.If(port.sink.payload.adr[2]):
                m.d.sync += wb.dat_w.eq(port.sink.payload.dat[:32])
            with m.Else():
                m.d.sync += wb.dat_w.eq(port.sink.payload.dat[32:])
        else:
            m.d.sync += wb.dat_w.eq(port.sink.payload.dat[:32])

        # Latch completion fields from PCIe request (always, outside FSM)
        m.d.sync += [
            port.source.first.eq(1),
            port.source.last.eq(1),
            port.source.payload.len.eq(1),
            port.source.payload.err.eq(0),
            port.source.payload.tag.eq(port.sink.payload.tag),
            port.source.payload.adr.eq(port.sink.payload.adr),
            port.source.payload.cmp_id.eq(self.endpoint.phy.id),
            port.source.payload.req_id.eq(port.sink.payload.req_id),
        ]

        # Capture read data when signaled
        with m.If(update_dat):
            m.d.sync += port.source.payload.dat.eq(wb.dat_r)

        # Wishbone Master FSM
        with m.FSM(name="wb_master"):
            with m.State("IDLE"):
                with m.If(port.sink.valid & port.sink.first):
                    with m.If(port.sink.payload.we):
                        m.next = "DO-WRITE"
                    with m.Else():
                        m.next = "DO-READ"
                with m.Else():
                    # Accept and discard non-first beats
                    m.d.comb += port.sink.ready.eq(1)

            with m.State("DO-WRITE"):
                m.d.comb += [
                    wb.stb.eq(1),
                    wb.we.eq(1),
                    wb.cyc.eq(1),
                ]
                with m.If(wb.ack):
                    m.d.comb += port.sink.ready.eq(1)
                    m.next = "IDLE"

            with m.State("DO-READ"):
                m.d.comb += [
                    wb.stb.eq(1),
                    wb.we.eq(0),
                    wb.cyc.eq(1),
                ]
                with m.If(wb.ack):
                    m.d.comb += update_dat.eq(1)
                    m.next = "ISSUE-READ-COMPLETION"

            with m.State("ISSUE-READ-COMPLETION"):
                m.d.comb += port.source.valid.eq(1)
                with m.If(port.source.ready):
                    m.d.comb += port.sink.ready.eq(1)
                    m.next = "IDLE"

        return m


# -- PCIeWishboneSlave -----------------------------------------------------

class PCIeWishboneSlave(Elaboratable):
    """FPGA accesses Host memory via Wishbone interface.

    Gets a **master port** from the crossbar.  Translates Wishbone bus
    cycles into PCIe memory read/write requests.

    FSM: ``IDLE`` → ``ISSUE-WRITE`` / ``ISSUE-READ`` → ``RECEIVE-READ-COMPLETION``

    Includes a :class:`~amaranth_lib.wait_timer.WaitTimer` for timeout/error
    handling.

    Parameters
    ----------
    endpoint : :class:`~amaranth_pcie.core.endpoint.PCIeEndpoint`
        PCIe endpoint instance.
    wb_addr_width : :class:`int`
        Wishbone address width (default 32).
    wb_data_width : :class:`int`
        Wishbone data width (default 32).
    qword_aligned : :class:`bool`
        If ``True``, handle 64-bit aligned access (default ``False``).
    """

    def __init__(self, endpoint, wb_addr_width=32, wb_data_width=32,
                 qword_aligned=False):
        self.endpoint = endpoint
        self._wb_addr_width = wb_addr_width
        self._wb_data_width = wb_data_width
        self._qword_aligned = qword_aligned

        # Get master port from crossbar
        self.port = endpoint.crossbar.get_master_port()

        # Wishbone slave interface (with error feature for timeout reporting)
        self.wb = WishboneSignature(
            addr_width=wb_addr_width,
            data_width=wb_data_width,
            features={"err"},
        ).create(path=["wb"])

    def elaborate(self, platform):
        m = Module()

        port = self.port
        wb = self.wb
        qword_aligned = self._qword_aligned

        # port.source = request stream (requests to host)
        # port.sink = completion stream (completions from host)

        # Timeout timer
        m.submodules.timeout = timeout = WaitTimer(2**16)

        # Request data path (always driven, outside FSM)
        m.d.comb += [
            port.source.payload.channel.eq(port.channel),
            port.source.first.eq(1),
            port.source.last.eq(1),
            port.source.payload.adr.eq(wb.adr << 2),  # word → byte address
            port.source.payload.req_id.eq(self.endpoint.phy.id),
            port.source.payload.tag.eq(0),
            port.source.payload.len.eq(1),
            port.source.payload.dat.eq(wb.dat_w),
        ]

        # Wishbone Slave FSM
        with m.FSM(name="wb_slave"):
            with m.State("IDLE"):
                with m.If(wb.stb & wb.cyc):
                    with m.If(wb.we):
                        m.next = "ISSUE-WRITE"
                    with m.Else():
                        m.next = "ISSUE-READ"

            with m.State("ISSUE-WRITE"):
                m.d.comb += [
                    timeout.wait.eq(1),
                    port.source.valid.eq(1),
                    port.source.payload.we.eq(1),
                ]
                with m.If(port.source.ready | timeout.done):
                    m.d.comb += [
                        wb.ack.eq(1),
                        wb.err.eq(timeout.done),
                    ]
                    m.next = "IDLE"

            with m.State("ISSUE-READ"):
                m.d.comb += [
                    timeout.wait.eq(1),
                    port.source.valid.eq(1),
                    port.source.payload.we.eq(0),
                ]
                with m.If(port.source.ready | timeout.done):
                    m.next = "RECEIVE-READ-COMPLETION"

            with m.State("RECEIVE-READ-COMPLETION"):
                m.d.comb += [
                    timeout.wait.eq(1),
                    port.sink.ready.eq(1),
                ]
                with m.If((port.sink.valid & port.sink.first) | timeout.done):
                    if qword_aligned:
                        with m.If(port.sink.payload.adr[2]):
                            m.d.comb += wb.dat_r.eq(port.sink.payload.dat[:32])
                        with m.Else():
                            m.d.comb += wb.dat_r.eq(port.sink.payload.dat[32:])
                    else:
                        m.d.comb += wb.dat_r.eq(port.sink.payload.dat[:32])
                    m.d.comb += [
                        wb.ack.eq(1),
                        wb.err.eq(timeout.done),
                    ]
                    m.next = "IDLE"

        return m

"""TLP Packetizer — converts typed request/completion streams into raw PHY streams.

Ported from ``litepcie/litepcie/tlp/packetizer.py``.

Architecture::

    request_signature(req_sink) ──→ encode to tlp_raw ──→ Arbiter → Buffer → HeaderInserter → phy_signature(source)
    completion_signature(cmp_sink) → encode to tlp_raw ──↗
    ptm_signature(ptm_sink) ──────→ encode to tlp_raw ──↗
"""

from amaranth import *
from amaranth.lib.wiring import Component, In, Out, connect
from amaranth.lib.data import StructLayout

from amaranth_stream import (
    Signature as StreamSignature,
    StreamArbiter,
    Buffer,
)

from amaranth_pcie.common import (
    phy_signature,
    request_signature,
    completion_signature,
    configuration_signature,
    ptm_signature,
)
from amaranth_pcie.tlp.common import (
    fmt_dict,
    type_dict,
    fmt_type_dict,
    cpl_dict,
    tlp_raw_signature,
    tlp_request_header_layout,
    tlp_completion_header_layout,
    tlp_configuration_header_layout,
    tlp_ptm_header_layout,
    dword_endianness_swap,
)


__all__ = [
    "TLPHeaderInserter64b3DWs",
    "TLPHeaderInserter64b4DWs",
    "TLPHeaderInserter64b",
    "TLPHeaderInserterNDWs",
    "TLPHeaderInserter3DWs4DWs",
    "TLPPacketizer",
]


# -- TLP Header Inserter (64-bit, 3DW header) -------------------------

class TLPHeaderInserter64b3DWs(Component):
    """Insert a 3DW TLP header into a 64-bit data stream.

    Emits 2 beats for the header (DW0-1, then DW2 + first payload DW),
    then shifts remaining payload by 1 DW.

    Ports
    -----
    sink : In(tlp_raw_signature(64))
        Raw TLP input with header and payload.
    source : Out(phy_signature(64))
        PHY output with header inserted.
    """

    def __init__(self):
        sig_in = tlp_raw_signature(64)
        sig_out = phy_signature(64)
        super().__init__({
            "sink":   In(sig_in),
            "source": Out(sig_out),
        })

    def elaborate(self, platform):
        m = Module()

        sink = self.sink
        source = self.source

        count = Signal()
        dat = Signal(64, init=0)
        be = Signal(64 // 8, init=0)
        last = Signal(init=0)

        with m.If(sink.valid & sink.ready):
            m.d.sync += [
                dat.eq(sink.payload.dat),
                be.eq(sink.payload.be),
                last.eq(sink.last),
            ]

        with m.FSM(name="ins3") as fsm:
            with m.State("HEADER"):
                m.d.comb += sink.ready.eq(1)
                with m.If(sink.valid & sink.first):
                    m.d.comb += sink.ready.eq(0)
                    m.d.comb += source.valid.eq(1)
                    m.d.comb += source.first.eq((count == 0) & sink.first)
                    m.d.comb += source.last.eq(
                        (count == 1) & sink.last & (sink.payload.be[4:] == 0))

                    with m.If(count == 0):
                        m.d.comb += [
                            source.payload.dat[0:32].eq(sink.payload.header[0:32]),
                            source.payload.dat[32:64].eq(sink.payload.header[32:64]),
                            source.payload.be[0:4].eq(0xf),
                            source.payload.be[4:8].eq(0xf),
                        ]
                    with m.If(count == 1):
                        m.d.comb += [
                            source.payload.dat[0:32].eq(sink.payload.header[64:96]),
                            source.payload.dat[32:64].eq(sink.payload.dat[0:32]),
                            source.payload.be[0:4].eq(0xf),
                            source.payload.be[4:8].eq(sink.payload.be[0:4]),
                        ]

                    with m.If(source.valid & source.ready):
                        m.d.sync += count.eq(count + 1)
                        with m.If(count == 1):
                            m.d.comb += sink.ready.eq(1)
                            with m.If(~source.last):
                                m.next = "DATA"

            with m.State("DATA"):
                m.d.comb += [
                    source.valid.eq(sink.valid | last),
                    source.last.eq(last),
                    source.payload.dat[0:32].eq(dat[32:64]),
                    source.payload.be[0:4].eq(be[4:8]),
                ]
                with m.If(last):
                    m.d.comb += [
                        source.payload.dat[32:64].eq(0),
                        source.payload.be[4:8].eq(0),
                    ]
                with m.Else():
                    m.d.comb += [
                        source.payload.dat[32:64].eq(sink.payload.dat[0:32]),
                        source.payload.be[4:8].eq(sink.payload.be[0:4]),
                    ]

                with m.If(source.valid & source.ready):
                    m.d.comb += sink.ready.eq(~last)
                    with m.If(source.last):
                        m.next = "HEADER"

        return m


# -- TLP Header Inserter (64-bit, 4DW header) -------------------------

class TLPHeaderInserter64b4DWs(Component):
    """Insert a 4DW TLP header into a 64-bit data stream.

    Emits 2 beats for the header (DW0-1, then DW2-3), then passes
    payload data through directly.

    Ports
    -----
    sink : In(tlp_raw_signature(64))
        Raw TLP input with header and payload.
    source : Out(phy_signature(64))
        PHY output with header inserted.
    """

    def __init__(self):
        sig_in = tlp_raw_signature(64)
        sig_out = phy_signature(64)
        super().__init__({
            "sink":   In(sig_in),
            "source": Out(sig_out),
        })

    def elaborate(self, platform):
        m = Module()

        sink = self.sink
        source = self.source

        count = Signal()

        with m.FSM(name="ins4") as fsm:
            with m.State("HEADER"):
                m.d.comb += sink.ready.eq(1)
                with m.If(sink.valid & sink.first):
                    m.d.comb += sink.ready.eq(0)
                    m.d.comb += source.valid.eq(1)
                    m.d.comb += source.first.eq((count == 0) & sink.first)
                    m.d.comb += source.last.eq(
                        (count == 1) & sink.last & (sink.payload.be == 0))

                    with m.If(count == 0):
                        m.d.comb += [
                            source.payload.dat[0:32].eq(sink.payload.header[0:32]),
                            source.payload.dat[32:64].eq(sink.payload.header[32:64]),
                            source.payload.be[0:4].eq(0xf),
                            source.payload.be[4:8].eq(0xf),
                        ]
                    with m.If(count == 1):
                        m.d.comb += [
                            source.payload.dat[0:32].eq(sink.payload.header[64:96]),
                            source.payload.dat[32:64].eq(sink.payload.header[96:128]),
                            source.payload.be[0:4].eq(0xf),
                            source.payload.be[4:8].eq(0xf),
                        ]

                    with m.If(source.valid & source.ready):
                        m.d.sync += count.eq(count + 1)
                        with m.If(count == 1):
                            m.d.comb += sink.ready.eq(1)
                            with m.If(~source.last):
                                m.d.comb += sink.ready.eq(0)
                                m.next = "DATA"

            with m.State("DATA"):
                m.d.comb += [
                    source.valid.eq(sink.valid),
                    source.last.eq(sink.last),
                    source.payload.dat[0:32].eq(sink.payload.dat[0:32]),
                    source.payload.dat[32:64].eq(sink.payload.dat[32:64]),
                    source.payload.be[0:4].eq(sink.payload.be[0:4]),
                    source.payload.be[4:8].eq(sink.payload.be[4:8]),
                ]

                with m.If(source.valid & source.ready):
                    m.d.comb += sink.ready.eq(1)
                    with m.If(source.last):
                        m.next = "HEADER"

        return m


# -- TLP Header Inserter (64-bit, 3DW/4DW mux) ------------------------

class TLPHeaderInserter64b(Component):
    """Mux between 3DW and 4DW header inserters for 64-bit data width.

    Selects between 3DW and 4DW header insertion based on the ``fmt``
    field of the incoming TLP.

    Parameters
    ----------
    fmt : :class:`~amaranth.hdl.Signal`
        Format signal used to select 3DW vs 4DW.

    Ports
    -----
    sink : In(tlp_raw_signature(64))
        Raw TLP input.
    source : Out(phy_signature(64))
        PHY output.
    fmt : In(2)
        Format field for 3DW/4DW selection.
    """

    def __init__(self):
        sig_in = tlp_raw_signature(64)
        sig_out = phy_signature(64)
        super().__init__({
            "sink":   In(sig_in),
            "source": Out(sig_out),
            "fmt":    In(2),
        })

    def elaborate(self, platform):
        m = Module()

        sink = self.sink
        source = self.source

        ins3 = TLPHeaderInserter64b3DWs()
        ins4 = TLPHeaderInserter64b4DWs()
        m.submodules.ins3 = ins3
        m.submodules.ins4 = ins4

        # Select based on fmt
        _3DWS_SEL = 0
        _4DWS_SEL = 1
        header_sel = Signal()

        with m.Switch(self.fmt):
            with m.Case(fmt_dict["mem_rd32"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["mem_rd64"]):
                m.d.comb += header_sel.eq(_4DWS_SEL)
            with m.Case(fmt_dict["mem_wr32"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["mem_wr64"]):
                m.d.comb += header_sel.eq(_4DWS_SEL)
            with m.Case(fmt_dict["cfg_rd0"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["cfg_wr0"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["cpld"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["cpl"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["ptm_req"]):
                m.d.comb += header_sel.eq(_4DWS_SEL)
            with m.Case(fmt_dict["ptm_res"]):
                m.d.comb += header_sel.eq(_4DWS_SEL)

        # Mux
        with m.If(header_sel == _3DWS_SEL):
            # Connect sink → ins3 → source
            m.d.comb += [
                ins3.sink.valid.eq(sink.valid),
                sink.ready.eq(ins3.sink.ready),
                ins3.sink.first.eq(sink.first),
                ins3.sink.last.eq(sink.last),
                ins3.sink.payload.fmt.eq(sink.payload.fmt),
                ins3.sink.payload.header.eq(sink.payload.header),
                ins3.sink.payload.dat.eq(sink.payload.dat),
                ins3.sink.payload.be.eq(sink.payload.be),
            ]
            m.d.comb += [
                source.valid.eq(ins3.source.valid),
                ins3.source.ready.eq(source.ready),
                source.first.eq(ins3.source.first),
                source.last.eq(ins3.source.last),
                source.payload.dat.eq(ins3.source.payload.dat),
                source.payload.be.eq(ins3.source.payload.be),
            ]
        with m.Else():
            # Connect sink → ins4 → source
            m.d.comb += [
                ins4.sink.valid.eq(sink.valid),
                sink.ready.eq(ins4.sink.ready),
                ins4.sink.first.eq(sink.first),
                ins4.sink.last.eq(sink.last),
                ins4.sink.payload.fmt.eq(sink.payload.fmt),
                ins4.sink.payload.header.eq(sink.payload.header),
                ins4.sink.payload.dat.eq(sink.payload.dat),
                ins4.sink.payload.be.eq(sink.payload.be),
            ]
            m.d.comb += [
                source.valid.eq(ins4.source.valid),
                ins4.source.ready.eq(source.ready),
                source.first.eq(ins4.source.first),
                source.last.eq(ins4.source.last),
                source.payload.dat.eq(ins4.source.payload.dat),
                source.payload.be.eq(ins4.source.payload.be),
            ]

        return m


# -- TLP Header Inserter (>=128-bit, N DWs) ---------------------------

class TLPHeaderInserterNDWs(Component):
    """Insert a 3DW or 4DW header into a >=128-bit data stream.

    The header fits in a single beat. Payload is shifted by
    ``header_dws`` DWs.

    Parameters
    ----------
    data_width : :class:`int`
        PHY data width (128, 256, or 512).
    header_dws : :class:`int`
        Number of header DWs (3 or 4).

    Ports
    -----
    sink : In(tlp_raw_signature(data_width))
        Raw TLP input.
    source : Out(phy_signature(data_width))
        PHY output.
    """

    def __init__(self, data_width, header_dws):
        assert data_width in (128, 256, 512)
        assert header_dws in (3, 4)
        self._data_width = data_width
        self._header_dws = header_dws

        sig_in = tlp_raw_signature(data_width)
        sig_out = phy_signature(data_width)
        super().__init__({
            "sink":   In(sig_in),
            "source": Out(sig_out),
        })

    def elaborate(self, platform):
        m = Module()

        data_width = self._data_width
        header_dws = self._header_dws
        dws_per_beat = data_width // 32
        spill_dws = dws_per_beat - header_dws

        sink = self.sink
        source = self.source

        # State for shift/flush
        dat_r = Signal(data_width, init=0)
        be_r = Signal(data_width // 8, init=0)
        last_r = Signal(init=0)

        with m.If(sink.valid & sink.ready):
            m.d.sync += [
                dat_r.eq(sink.payload.dat),
                be_r.eq(sink.payload.be),
                last_r.eq(sink.last),
            ]

        replay_first = Signal(init=0)

        def _dw(sig, i):
            return sig[32*i:32*(i+1)]

        def _be(sig, i):
            return sig[4*i:4*(i+1)]

        with m.FSM(name="insN") as fsm:
            with m.State("HEADER"):
                m.d.comb += [
                    sink.ready.eq(source.ready),
                    source.valid.eq(sink.valid),
                    source.first.eq(sink.first),
                ]

                # Emit header + first payload DWs
                for lane in range(header_dws):
                    m.d.comb += [
                        _dw(source.payload.dat, lane).eq(
                            sink.payload.header[32*lane:32*(lane+1)]),
                        _be(source.payload.be, lane).eq(0xf),
                    ]
                for out_lane in range(header_dws, dws_per_beat):
                    in_lane = out_lane - header_dws
                    m.d.comb += [
                        _dw(source.payload.dat, out_lane).eq(
                            _dw(sink.payload.dat, in_lane)),
                        _be(source.payload.be, out_lane).eq(
                            _be(sink.payload.be, in_lane)),
                    ]

                # Detect header-only termination
                if spill_dws == 0:
                    m.d.comb += source.last.eq(
                        sink.last & (sink.payload.be == 0))
                else:
                    m.d.comb += source.last.eq(
                        sink.last & (sink.payload.be[4*spill_dws:] == 0))

                with m.If(source.valid & source.ready):
                    with m.If(~source.last & (spill_dws == 0)):
                        m.d.sync += replay_first.eq(1)
                    with m.If(~source.last):
                        m.next = "DATA"

            if spill_dws == 0:
                # 4DW header on 128-bit: header fills entire first beat
                with m.State("DATA"):
                    with m.If(replay_first):
                        m.d.comb += [
                            source.valid.eq(1),
                            source.first.eq(0),
                            source.last.eq(last_r),
                            source.payload.dat.eq(dat_r),
                            source.payload.be.eq(be_r),
                            sink.ready.eq(0),
                        ]
                        with m.If(source.ready):
                            m.d.sync += replay_first.eq(0)
                            with m.If(last_r):
                                m.next = "HEADER"
                    with m.Else():
                        m.d.comb += [
                            source.valid.eq(sink.valid),
                            source.first.eq(0),
                            source.last.eq(sink.last),
                            source.payload.dat.eq(sink.payload.dat),
                            source.payload.be.eq(sink.payload.be),
                            sink.ready.eq(source.ready),
                        ]
                        with m.If(source.valid & source.ready & source.last):
                            m.next = "HEADER"
            else:
                # 3DW header on >=128-bit: need to shift payload
                with m.State("DATA"):
                    m.d.comb += [
                        source.valid.eq(sink.valid | last_r),
                        source.first.eq(0),
                        source.last.eq(last_r),
                    ]

                    # Shifted data: prev[spill_dws:] + curr[:spill_dws]
                    left_lanes = dws_per_beat - spill_dws
                    for lane in range(left_lanes):
                        m.d.comb += [
                            _dw(source.payload.dat, lane).eq(
                                _dw(dat_r, spill_dws + lane)),
                            _be(source.payload.be, lane).eq(
                                _be(be_r, spill_dws + lane)),
                        ]
                    for lane in range(left_lanes, dws_per_beat):
                        in_lane = lane - left_lanes
                        m.d.comb += [
                            _dw(source.payload.dat, lane).eq(
                                _dw(sink.payload.dat, in_lane)),
                        ]
                        with m.If(last_r):
                            m.d.comb += _be(source.payload.be, lane).eq(0)
                        with m.Else():
                            m.d.comb += _be(source.payload.be, lane).eq(
                                _be(sink.payload.be, in_lane))

                    with m.If(source.valid & source.ready):
                        m.d.comb += sink.ready.eq(~last_r)
                        with m.If(source.last):
                            m.next = "HEADER"

        return m


# -- TLP Header Inserter (>=128-bit, 3DW/4DW mux) ---------------------

class TLPHeaderInserter3DWs4DWs(Component):
    """Mux between 3DW and 4DW header inserters for >=128-bit data width.

    Parameters
    ----------
    data_width : :class:`int`
        PHY data width (128, 256, or 512).

    Ports
    -----
    sink : In(tlp_raw_signature(data_width))
        Raw TLP input.
    source : Out(phy_signature(data_width))
        PHY output.
    fmt : In(2)
        Format field for 3DW/4DW selection.
    """

    def __init__(self, data_width):
        assert data_width in (128, 256, 512)
        self._data_width = data_width

        sig_in = tlp_raw_signature(data_width)
        sig_out = phy_signature(data_width)
        super().__init__({
            "sink":   In(sig_in),
            "source": Out(sig_out),
            "fmt":    In(2),
        })

    def elaborate(self, platform):
        m = Module()

        data_width = self._data_width
        sink = self.sink
        source = self.source

        ins3 = TLPHeaderInserterNDWs(data_width, header_dws=3)
        ins4 = TLPHeaderInserterNDWs(data_width, header_dws=4)
        m.submodules.ins3 = ins3
        m.submodules.ins4 = ins4

        _3DWS_SEL = 0
        _4DWS_SEL = 1
        header_sel = Signal()

        with m.Switch(self.fmt):
            with m.Case(fmt_dict["mem_rd32"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["mem_rd64"]):
                m.d.comb += header_sel.eq(_4DWS_SEL)
            with m.Case(fmt_dict["mem_wr32"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["mem_wr64"]):
                m.d.comb += header_sel.eq(_4DWS_SEL)
            with m.Case(fmt_dict["cfg_rd0"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["cfg_wr0"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["cpld"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["cpl"]):
                m.d.comb += header_sel.eq(_3DWS_SEL)
            with m.Case(fmt_dict["ptm_req"]):
                m.d.comb += header_sel.eq(_4DWS_SEL)
            with m.Case(fmt_dict["ptm_res"]):
                m.d.comb += header_sel.eq(_4DWS_SEL)

        # Mux between 3DW and 4DW inserters
        with m.If(header_sel == _3DWS_SEL):
            m.d.comb += [
                ins3.sink.valid.eq(sink.valid),
                sink.ready.eq(ins3.sink.ready),
                ins3.sink.first.eq(sink.first),
                ins3.sink.last.eq(sink.last),
                ins3.sink.payload.fmt.eq(sink.payload.fmt),
                ins3.sink.payload.header.eq(sink.payload.header),
                ins3.sink.payload.dat.eq(sink.payload.dat),
                ins3.sink.payload.be.eq(sink.payload.be),
            ]
            m.d.comb += [
                source.valid.eq(ins3.source.valid),
                ins3.source.ready.eq(source.ready),
                source.first.eq(ins3.source.first),
                source.last.eq(ins3.source.last),
                source.payload.dat.eq(ins3.source.payload.dat),
                source.payload.be.eq(ins3.source.payload.be),
            ]
        with m.Else():
            m.d.comb += [
                ins4.sink.valid.eq(sink.valid),
                sink.ready.eq(ins4.sink.ready),
                ins4.sink.first.eq(sink.first),
                ins4.sink.last.eq(sink.last),
                ins4.sink.payload.fmt.eq(sink.payload.fmt),
                ins4.sink.payload.header.eq(sink.payload.header),
                ins4.sink.payload.dat.eq(sink.payload.dat),
                ins4.sink.payload.be.eq(sink.payload.be),
            ]
            m.d.comb += [
                source.valid.eq(ins4.source.valid),
                ins4.source.ready.eq(source.ready),
                source.first.eq(ins4.source.first),
                source.last.eq(ins4.source.last),
                source.payload.dat.eq(ins4.source.payload.dat),
                source.payload.be.eq(ins4.source.payload.be),
            ]

        return m


# -- Helper: encode request header into raw 128-bit header -------------

def _encode_request_header(m, req_fields, header_out, endianness, data_width):
    """Encode request fields into a 128-bit raw header with endianness swap.

    Parameters
    ----------
    m : Module
    req_fields : dict-like with .fmt, .type, .tc, .td, .ep, .attr, .length,
                 .requester_id, .tag, .last_be, .first_be, .address
    header_out : Signal(128)
        Output header signal.
    endianness : str
    data_width : int
    """
    raw_header = Signal(128, name="raw_req_hdr")

    # DW0: fmt[31:30], type[28:24], tc[22:20], td[15], ep[14], attr[13:12], length[9:0]
    m.d.comb += [
        raw_header[29:31].eq(req_fields["fmt"]),
        raw_header[24:29].eq(req_fields["type"]),
        raw_header[20:23].eq(req_fields["tc"]),
        raw_header[15].eq(req_fields["td"]),
        raw_header[14].eq(req_fields["ep"]),
        raw_header[12:14].eq(req_fields["attr"]),
        raw_header[0:10].eq(req_fields["length"]),
    ]
    # DW1: requester_id[31:16], tag[15:8], last_be[7:4], first_be[3:0]
    m.d.comb += [
        raw_header[32+16:32+32].eq(req_fields["requester_id"]),
        raw_header[32+8:32+16].eq(req_fields["tag"]),
        raw_header[32+4:32+8].eq(req_fields["last_be"]),
        raw_header[32+0:32+4].eq(req_fields["first_be"]),
    ]
    # DW2-3: address[63:0]
    m.d.comb += raw_header[64:128].eq(req_fields["address"])

    # Endianness swap
    m.d.comb += dword_endianness_swap(
        src=raw_header,
        dst=header_out,
        data_width=data_width,
        endianness=endianness,
        mode="dat",
        ndwords=4,
    )


def _encode_completion_header(m, cmp_fields, header_out, endianness, data_width):
    """Encode completion fields into a 128-bit raw header with endianness swap."""
    raw_header = Signal(128, name="raw_cmp_hdr")

    # DW0
    m.d.comb += [
        raw_header[29:31].eq(cmp_fields["fmt"]),
        raw_header[24:29].eq(cmp_fields["type"]),
        raw_header[20:23].eq(cmp_fields["tc"]),
        raw_header[15].eq(cmp_fields["td"]),
        raw_header[14].eq(cmp_fields["ep"]),
        raw_header[12:14].eq(cmp_fields["attr"]),
        raw_header[0:10].eq(cmp_fields["length"]),
    ]
    # DW1: completer_id[31:16], status[15:13], bcm[12], byte_count[11:0]
    m.d.comb += [
        raw_header[32+16:32+32].eq(cmp_fields["completer_id"]),
        raw_header[32+13:32+16].eq(cmp_fields["status"]),
        raw_header[32+12].eq(cmp_fields["bcm"]),
        raw_header[32+0:32+12].eq(cmp_fields["byte_count"]),
    ]
    # DW2: requester_id[31:16], tag[15:8], lower_address[6:0]
    m.d.comb += [
        raw_header[64+16:64+32].eq(cmp_fields["requester_id"]),
        raw_header[64+8:64+16].eq(cmp_fields["tag"]),
        raw_header[64+0:64+7].eq(cmp_fields["lower_address"]),
    ]

    m.d.comb += dword_endianness_swap(
        src=raw_header,
        dst=header_out,
        data_width=data_width,
        endianness=endianness,
        mode="dat",
        ndwords=4,
    )


def _encode_ptm_header(m, ptm_fields, header_out, endianness, data_width):
    """Encode PTM fields into a 128-bit raw header with endianness swap."""
    raw_header = Signal(128, name="raw_ptm_hdr")

    # DW0
    m.d.comb += [
        raw_header[29:31].eq(ptm_fields["fmt"]),
        raw_header[24:29].eq(ptm_fields["type"]),
        raw_header[20:23].eq(ptm_fields["tc"]),
        raw_header[15].eq(ptm_fields["td"]),
        raw_header[14].eq(ptm_fields["ep"]),
        raw_header[12:14].eq(ptm_fields["attr"]),
        raw_header[0:10].eq(ptm_fields["length"]),
    ]
    # DW1: requester_id[31:16], message_code[7:0]
    m.d.comb += [
        raw_header[32+16:32+32].eq(ptm_fields["requester_id"]),
        raw_header[32+0:32+8].eq(ptm_fields["message_code"]),
    ]
    # DW2-3: master_time[63:0]
    m.d.comb += raw_header[64:128].eq(ptm_fields["master_time"])

    m.d.comb += dword_endianness_swap(
        src=raw_header,
        dst=header_out,
        data_width=data_width,
        endianness=endianness,
        mode="dat",
        ndwords=4,
    )


# -- TLP Packetizer ---------------------------------------------------

class TLPPacketizer(Component):
    """TLP Packetizer — converts typed request/completion streams into raw PHY streams.

    Ported from ``LitePCIeTLPPacketizer``.

    Parameters
    ----------
    data_width : :class:`int`
        PHY data width (64, 128, 256, or 512).
    endianness : ``"big"`` or ``"little"``
        Byte order within each DWORD.
    address_width : :class:`int`
        Address width (32 or 64, default 32).
    capabilities : list of str
        Supported TLP types. Subset of ``["REQUEST", "COMPLETION", "CONFIGURATION", "PTM"]``.
    phy : object or ``None``
        Optional PHY instance.  When provided and ``phy.has_credits()``
        returns ``True``, TX is gated by credit availability.

    Ports
    -----
    req_sink : In(request_signature(data_width))
        Request input (if "REQUEST" in capabilities).
    cmp_sink : In(completion_signature(data_width))
        Completion input (if "COMPLETION" in capabilities).
    ptm_sink : In(ptm_signature(data_width))
        PTM input (if "PTM" in capabilities).
    source : Out(phy_signature(data_width))
        Raw PHY data output.
    """

    def __init__(self, data_width, endianness, address_width=32,
                 capabilities=None, phy=None):
        assert data_width in (64, 128, 256, 512)
        assert data_width % 32 == 0
        assert endianness in ("big", "little", "native")
        assert address_width in (32, 64)
        if capabilities is None:
            capabilities = ["REQUEST", "COMPLETION"]
        for c in capabilities:
            assert c in ("REQUEST", "COMPLETION", "CONFIGURATION", "PTM")

        self._data_width = data_width
        self._endianness = endianness
        self._address_width = address_width
        self._capabilities = list(capabilities)
        self._phy = phy

        members = {}
        if "REQUEST" in capabilities:
            members["req_sink"] = In(request_signature(data_width, address_width))
        if "COMPLETION" in capabilities:
            members["cmp_sink"] = In(completion_signature(data_width))
        if "PTM" in capabilities:
            members["ptm_sink"] = In(ptm_signature(data_width))
        members["source"] = Out(phy_signature(data_width))

        super().__init__(members)

    def elaborate(self, platform):
        m = Module()

        data_width = self._data_width
        endianness = self._endianness
        address_width = self._address_width
        capabilities = self._capabilities

        raw_sig = tlp_raw_signature(data_width)
        raw_streams = []  # List of (name, interface) for arbiter inputs

        # -- Format and Encode TLP Requests --------------------------------

        if "REQUEST" in capabilities:
            req_sink = self.req_sink

            # Create raw TLP stream for request
            tlp_raw_req = raw_sig.create(path=["tlp_raw_req"])

            # Encode request fields
            req_fmt = Signal(2, name="req_fmt")
            req_type = Signal(5, name="req_type")
            req_last_be = Signal(4, name="req_last_be")

            m.d.comb += req_type.eq(0b00000)  # Memory request type

            with m.If(req_sink.payload.we):
                m.d.comb += req_fmt.eq(fmt_dict["mem_wr32"])
            with m.Else():
                m.d.comb += req_fmt.eq(fmt_dict["mem_rd32"])

            # 64-bit addressing support
            if address_width == 64:
                with m.If(req_sink.payload.adr[32:] != 0):
                    # Use 64-bit addressing
                    with m.If(req_sink.payload.we):
                        m.d.comb += req_fmt.eq(fmt_dict["mem_wr64"])
                    with m.Else():
                        m.d.comb += req_fmt.eq(fmt_dict["mem_rd64"])

            with m.If(req_sink.payload.len > 1):
                m.d.comb += req_last_be.eq(0xf)
            with m.Else():
                m.d.comb += req_last_be.eq(0x0)

            # Build header
            req_header = Signal(128, name="req_header")
            req_address = Signal(64, name="req_address")
            m.d.comb += req_address.eq(req_sink.payload.adr)

            if address_width == 64:
                # For 64-bit: swap MSB/LSB for header encoding
                req_address_swapped = Signal(64, name="req_addr_swap")
                with m.If(req_sink.payload.adr[32:] != 0):
                    m.d.comb += [
                        req_address_swapped[0:32].eq(req_sink.payload.adr[32:64]),
                        req_address_swapped[32:64].eq(req_sink.payload.adr[0:32]),
                    ]
                with m.Else():
                    m.d.comb += req_address_swapped.eq(req_sink.payload.adr)
                _encode_request_header(m, {
                    "fmt": req_fmt,
                    "type": req_type,
                    "tc": Const(0, 3),
                    "td": Const(0, 1),
                    "ep": Const(0, 1),
                    "attr": Const(0, 2),
                    "length": req_sink.payload.len,
                    "requester_id": req_sink.payload.req_id,
                    "tag": req_sink.payload.tag,
                    "last_be": req_last_be,
                    "first_be": Const(0xf, 4),
                    "address": req_address_swapped,
                }, req_header, endianness, data_width)
            else:
                _encode_request_header(m, {
                    "fmt": req_fmt,
                    "type": req_type,
                    "tc": Const(0, 3),
                    "td": Const(0, 1),
                    "ep": Const(0, 1),
                    "attr": Const(0, 2),
                    "length": req_sink.payload.len,
                    "requester_id": req_sink.payload.req_id,
                    "tag": req_sink.payload.tag,
                    "last_be": req_last_be,
                    "first_be": Const(0xf, 4),
                    "address": req_address,
                }, req_header, endianness, data_width)

            # Compute BE
            req_be = Signal(data_width // 8, name="req_be")
            with m.If(req_sink.payload.we):
                with m.If(req_sink.payload.len == 1):
                    m.d.comb += req_be.eq(0xf)
                with m.Else():
                    m.d.comb += req_be.eq((1 << (data_width // 8)) - 1)
            with m.Else():
                m.d.comb += req_be.eq(0)

            m.d.comb += [
                tlp_raw_req.valid.eq(req_sink.valid),
                req_sink.ready.eq(tlp_raw_req.ready),
                tlp_raw_req.first.eq(req_sink.first),
                tlp_raw_req.last.eq(req_sink.last),
                tlp_raw_req.payload.fmt.eq(req_fmt),
                tlp_raw_req.payload.header.eq(req_header),
                tlp_raw_req.payload.dat.eq(req_sink.payload.dat),
                tlp_raw_req.payload.be.eq(req_be),
            ]
            raw_streams.append(tlp_raw_req)

        # -- Format and Encode TLP Completions -----------------------------

        if "COMPLETION" in capabilities:
            cmp_sink = self.cmp_sink

            tlp_raw_cmp = raw_sig.create(path=["tlp_raw_cmp"])

            cmp_fmt = Signal(2, name="cmp_fmt")
            cmp_type = Signal(5, name="cmp_type")
            cmp_status = Signal(3, name="cmp_status")

            with m.If(cmp_sink.payload.err):
                m.d.comb += [
                    cmp_type.eq(type_dict["cpl"]),
                    cmp_fmt.eq(fmt_dict["cpl"]),
                    cmp_status.eq(cpl_dict["ur"]),
                ]
            with m.Else():
                m.d.comb += [
                    cmp_type.eq(type_dict["cpld"]),
                    cmp_fmt.eq(fmt_dict["cpld"]),
                    cmp_status.eq(cpl_dict["sc"]),
                ]

            cmp_header = Signal(128, name="cmp_header")
            _encode_completion_header(m, {
                "fmt": cmp_fmt,
                "type": cmp_type,
                "tc": Const(0, 3),
                "td": Const(0, 1),
                "ep": Const(0, 1),
                "attr": Const(0, 2),
                "length": cmp_sink.payload.len,
                "completer_id": cmp_sink.payload.cmp_id,
                "status": cmp_status,
                "bcm": Const(0, 1),
                "byte_count": cmp_sink.payload.len << 2,  # len * 4
                "requester_id": cmp_sink.payload.req_id,
                "tag": cmp_sink.payload.tag,
                "lower_address": cmp_sink.payload.adr,
            }, cmp_header, endianness, data_width)

            cmp_be = Signal(data_width // 8, name="cmp_be")
            with m.If(cmp_sink.last & cmp_sink.first):
                m.d.comb += cmp_be.eq(0xf)
            with m.Else():
                m.d.comb += cmp_be.eq((1 << (data_width // 8)) - 1)

            m.d.comb += [
                tlp_raw_cmp.valid.eq(cmp_sink.valid),
                cmp_sink.ready.eq(tlp_raw_cmp.ready),
                tlp_raw_cmp.first.eq(cmp_sink.first),
                tlp_raw_cmp.last.eq(cmp_sink.last),
                tlp_raw_cmp.payload.fmt.eq(cmp_fmt),
                tlp_raw_cmp.payload.header.eq(cmp_header),
                tlp_raw_cmp.payload.dat.eq(cmp_sink.payload.dat),
                tlp_raw_cmp.payload.be.eq(cmp_be),
            ]
            raw_streams.append(tlp_raw_cmp)

        # -- Format and Encode TLP PTM -------------------------------------

        if "PTM" in capabilities:
            ptm_sink = self.ptm_sink

            tlp_raw_ptm = raw_sig.create(path=["tlp_raw_ptm"])

            ptm_fmt = Signal(2, name="ptm_fmt")
            ptm_type = Signal(5, name="ptm_type")

            with m.If(ptm_sink.payload.request):
                m.d.comb += [
                    ptm_type.eq(type_dict["ptm_req"]),
                    ptm_fmt.eq(fmt_dict["ptm_req"]),
                ]
            with m.If(ptm_sink.payload.response):
                m.d.comb += [
                    ptm_type.eq(type_dict["ptm_res"]),
                    ptm_fmt.eq(fmt_dict["ptm_res"]),
                ]

            ptm_header = Signal(128, name="ptm_header")
            _encode_ptm_header(m, {
                "fmt": ptm_fmt,
                "type": ptm_type,
                "tc": Const(0, 3),
                "td": Const(0, 1),
                "ep": Const(0, 1),
                "attr": Const(0, 2),
                "length": ptm_sink.payload.length,
                "requester_id": ptm_sink.payload.requester_id,
                "message_code": ptm_sink.payload.message_code,
                "master_time": ptm_sink.payload.master_time,
            }, ptm_header, endianness, data_width)

            ptm_be = Signal(data_width // 8, name="ptm_be")
            with m.If(ptm_sink.payload.response):
                m.d.comb += ptm_be.eq((1 << (data_width // 8)) - 1)

            m.d.comb += [
                tlp_raw_ptm.valid.eq(ptm_sink.valid),
                ptm_sink.ready.eq(tlp_raw_ptm.ready),
                tlp_raw_ptm.first.eq(ptm_sink.first),
                tlp_raw_ptm.last.eq(ptm_sink.last),
                tlp_raw_ptm.payload.fmt.eq(ptm_fmt),
                tlp_raw_ptm.payload.header.eq(ptm_header),
                tlp_raw_ptm.payload.dat.eq(ptm_sink.payload.dat),
                tlp_raw_ptm.payload.be.eq(ptm_be),
            ]
            raw_streams.append(tlp_raw_ptm)

        # -- Arbitrate -----------------------------------------------------

        n_streams = len(raw_streams)
        assert n_streams >= 1

        arbiter = StreamArbiter(raw_sig, n_streams, round_robin=True)
        m.submodules.arbiter = arbiter

        for i, raw_stream in enumerate(raw_streams):
            arb_in = arbiter.get_input(i)
            m.d.comb += [
                arb_in.valid.eq(raw_stream.valid),
                raw_stream.ready.eq(arb_in.ready),
                arb_in.first.eq(raw_stream.first),
                arb_in.last.eq(raw_stream.last),
                arb_in.payload.eq(raw_stream.payload),
            ]

        # -- Buffer --------------------------------------------------------

        buf = Buffer(raw_sig)
        m.submodules.buf = buf

        m.d.comb += [
            buf.i_stream.valid.eq(arbiter.o_stream.valid),
            arbiter.o_stream.ready.eq(buf.i_stream.ready),
            buf.i_stream.first.eq(arbiter.o_stream.first),
            buf.i_stream.last.eq(arbiter.o_stream.last),
            buf.i_stream.payload.eq(arbiter.o_stream.payload),
        ]

        # -- Header Inserter -----------------------------------------------

        if data_width == 64:
            inserter = TLPHeaderInserter64b()
        else:
            inserter = TLPHeaderInserter3DWs4DWs(data_width)
        m.submodules.inserter = inserter

        # Connect buffer output → inserter
        m.d.comb += [
            inserter.sink.valid.eq(buf.o_stream.valid),
            buf.o_stream.ready.eq(inserter.sink.ready),
            inserter.sink.first.eq(buf.o_stream.first),
            inserter.sink.last.eq(buf.o_stream.last),
            inserter.sink.payload.fmt.eq(buf.o_stream.payload.fmt),
            inserter.sink.payload.header.eq(buf.o_stream.payload.header),
            inserter.sink.payload.dat.eq(buf.o_stream.payload.dat),
            inserter.sink.payload.be.eq(buf.o_stream.payload.be),
            inserter.fmt.eq(buf.o_stream.payload.fmt),
        ]

        # -- Credit gating (when PHY provides credit interface) -----------

        # When the PHY has a credit interface, gate the inserter output
        # so that TLPs are only emitted when credits are available.
        # When no credit interface exists, credits_ok is always 1
        # (infinite credits — backward-compatible).
        credits_ok = Signal(init=1, name="credits_ok")
        if (self._phy is not None
                and hasattr(self._phy, 'has_credits')
                and self._phy.has_credits()):
            cred = self._phy.credits
            m.d.comb += credits_ok.eq(
                (cred.posted_header_available | cred.non_posted_header_available
                 | cred.completion_header_available)
            )

        # Connect inserter → source with endianness swap on dat/be
        source = self.source
        m.d.comb += [
            source.valid.eq(inserter.source.valid & credits_ok),
            inserter.source.ready.eq(source.ready & credits_ok),
            source.first.eq(inserter.source.first),
            source.last.eq(inserter.source.last),
        ]
        m.d.comb += dword_endianness_swap(
            src=inserter.source.payload.dat,
            dst=source.payload.dat,
            data_width=data_width,
            endianness=endianness,
            mode="dat",
        )
        m.d.comb += dword_endianness_swap(
            src=inserter.source.payload.be,
            dst=source.payload.be,
            data_width=data_width,
            endianness=endianness,
            mode="be",
        )

        return m

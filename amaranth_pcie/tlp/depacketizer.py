"""TLP Depacketizer — converts raw PHY streams into typed request/completion streams.

Ported from ``litepcie/litepcie/tlp/depacketizer.py``.

Architecture::

    phy_signature(sink) → HeaderExtracter → tlp_raw_signature
                            → Dispatcher → {REQUEST, COMPLETION, CONFIGURATION, PTM, DISCARD}
                                             ↓ decode header fields
                                          request_signature / completion_signature / etc.
"""

from amaranth import *
from amaranth.lib.wiring import Component, In, Out, connect
from amaranth.lib.data import StructLayout

from amaranth_stream import (
    Signature as StreamSignature,
    StreamDispatcher,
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
    "TLPHeaderExtracter64b",
    "TLPHeaderExtracter",
    "TLPDepacketizer",
]


# -- Helper: common TLP signature for dispatch (fmt + type + dat + be) -----

def _tlp_common_signature(data_width):
    """Common TLP stream signature used for dispatch (fmt, type, dat, be)."""
    return StreamSignature(
        StructLayout({
            "fmt":  2,
            "type": 5,
            "dat":  data_width,
            "be":   data_width // 8,
        }),
        has_first_last=True,
    )


# -- TLP Header Extracter (64-bit) ----------------------------------------

class TLPHeaderExtracter64b(Component):
    """Extract 128-bit TLP header from a 64-bit PHY stream.

    Needs 2 beats to capture the full 128-bit header, then shifts
    payload data by 1 DW (the 4th header DW overlaps with first payload DW
    in the 3DW case).

    Ports
    -----
    sink : In(phy_signature(64))
        Raw PHY data input.
    source : Out(tlp_raw_signature(64))
        Raw TLP output with extracted header.
    """

    def __init__(self):
        sig_in = phy_signature(64)
        sig_out = tlp_raw_signature(64)
        super().__init__({
            "sink":   In(sig_in),
            "source": Out(sig_out),
        })

    def elaborate(self, platform):
        m = Module()

        sink = self.sink
        source = self.source

        first = Signal()
        last = Signal()
        count = Signal()
        dat = Signal(64, init=0)
        be = Signal(64 // 8, init=0)

        # Register previous beat's data
        with m.If(sink.valid & sink.ready):
            m.d.sync += [
                dat.eq(sink.payload.dat),
                be.eq(sink.payload.be),
            ]

        with m.FSM(name="extr") as fsm:
            with m.State("IDLE"):
                m.d.sync += first.eq(1)
                m.d.sync += last.eq(0)
                m.d.sync += count.eq(0)
                with m.If(sink.valid):
                    m.next = "HEADER"

            with m.State("HEADER"):
                m.d.comb += sink.ready.eq(1)
                with m.If(sink.valid):
                    m.d.sync += count.eq(count + 1)
                    # Shift header: move DW2-3 to DW0-1, load new data into DW2-3
                    m.d.sync += [
                        source.payload.header[32*0:32*1].eq(source.payload.header[32*2:32*3]),
                        source.payload.header[32*1:32*2].eq(source.payload.header[32*3:32*4]),
                        source.payload.header[32*2:32*3].eq(sink.payload.dat[0:32]),
                        source.payload.header[32*3:32*4].eq(sink.payload.dat[32:64]),
                    ]
                    with m.If(count):
                        with m.If(sink.last):
                            m.d.sync += last.eq(1)
                        m.next = "COPY"

            with m.State("COPY"):
                m.d.comb += [
                    source.valid.eq(sink.valid | last),
                    source.first.eq(first),
                    source.last.eq(sink.last | last),
                ]
                with m.If(source.valid & source.ready):
                    m.d.sync += first.eq(0)
                    m.d.comb += sink.ready.eq(~last)
                    with m.If(source.last):
                        m.next = "IDLE"

                # Shifted data: prev[DW1] | curr[DW0]
                m.d.comb += [
                    source.payload.dat[0:32].eq(dat[32:64]),
                ]
                with m.If(last):
                    m.d.comb += source.payload.dat[32:64].eq(0)
                with m.Else():
                    m.d.comb += source.payload.dat[32:64].eq(sink.payload.dat[0:32])

                m.d.comb += source.payload.be[0:4].eq(be[4:8])
                with m.If(last):
                    m.d.comb += source.payload.be[4:8].eq(0)
                with m.Else():
                    m.d.comb += source.payload.be[4:8].eq(sink.payload.be[0:4])

        return m


# -- TLP Header Extracter (>=128-bit) -------------------------------------

class TLPHeaderExtracter(Component):
    """Extract 128-bit TLP header from a >=128-bit PHY stream.

    Captures the full header in a single beat, then shifts payload data
    by 3 DWs (header occupies DW0-DW3, payload starts at DW3 of the
    first beat).

    Parameters
    ----------
    data_width : :class:`int`
        PHY data width (128, 256, or 512).

    Ports
    -----
    sink : In(phy_signature(data_width))
        Raw PHY data input.
    source : Out(tlp_raw_signature(data_width))
        Raw TLP output with extracted header.
    """

    def __init__(self, data_width):
        assert data_width in (128, 256, 512)
        self._data_width = data_width
        sig_in = phy_signature(data_width)
        sig_out = tlp_raw_signature(data_width)
        super().__init__({
            "sink":   In(sig_in),
            "source": Out(sig_out),
        })

    def elaborate(self, platform):
        m = Module()

        data_width = self._data_width
        dws_per_beat = data_width // 32
        shift_dws = 3  # Header occupies 4 DWs, payload starts at DW3

        sink = self.sink
        source = self.source

        # Hold last accepted beat for COPY shifting
        dat_r = Signal(data_width, init=0)
        be_r = Signal(data_width // 8, init=0)
        with m.If(sink.valid & sink.ready):
            m.d.sync += [
                dat_r.eq(sink.payload.dat),
                be_r.eq(sink.payload.be),
            ]

        first = Signal()
        last = Signal()  # "flush pending"

        def _dw(sig, i):
            return sig[32*i:32*(i+1)]

        def _be(sig, i):
            return sig[4*i:4*(i+1)]

        with m.FSM(name="extr") as fsm:
            with m.State("IDLE"):
                m.d.sync += first.eq(1)
                m.d.sync += last.eq(0)
                with m.If(sink.valid):
                    m.next = "HEADER"

            with m.State("HEADER"):
                m.d.comb += sink.ready.eq(1)
                with m.If(sink.valid):
                    # Capture all 4 header DWs
                    for i in range(4):
                        m.d.sync += source.payload.header[32*i:32*(i+1)].eq(
                            sink.payload.dat[32*i:32*(i+1)])
                    with m.If(sink.last):
                        m.d.sync += last.eq(1)
                    m.next = "COPY"

            with m.State("COPY"):
                m.d.comb += [
                    source.valid.eq(sink.valid | last),
                    source.first.eq(first),
                    source.last.eq(sink.last | last),
                ]

                # Emit shifted data: prev[shift_dws:] + curr[:shift_dws]
                left_lanes = dws_per_beat - shift_dws
                for lane in range(left_lanes):
                    m.d.comb += [
                        _dw(source.payload.dat, lane).eq(_dw(dat_r, shift_dws + lane)),
                        _be(source.payload.be, lane).eq(_be(be_r, shift_dws + lane)),
                    ]
                for lane in range(left_lanes, dws_per_beat):
                    in_lane = lane - left_lanes
                    with m.If(last):
                        m.d.comb += [
                            _dw(source.payload.dat, lane).eq(0),
                            _be(source.payload.be, lane).eq(0),
                        ]
                    with m.Else():
                        m.d.comb += [
                            _dw(source.payload.dat, lane).eq(_dw(sink.payload.dat, in_lane)),
                            _be(source.payload.be, lane).eq(_be(sink.payload.be, in_lane)),
                        ]

                with m.If(source.valid & source.ready):
                    m.d.sync += first.eq(0)
                    m.d.comb += sink.ready.eq(~last)
                    with m.If(source.last):
                        m.next = "IDLE"

        return m


# -- TLP Depacketizer -----------------------------------------------------

class TLPDepacketizer(Component):
    """TLP Depacketizer — converts raw PHY streams into typed request/completion streams.

    Ported from ``LitePCIeTLPDepacketizer``.

    Parameters
    ----------
    data_width : :class:`int`
        PHY data width (64, 128, 256, or 512).
    endianness : ``"big"`` or ``"little"``
        Byte order within each DWORD.
    address_mask : :class:`int`
        BAR0 address mask (default 0).
    capabilities : list of str
        Supported TLP types. Subset of ``["REQUEST", "COMPLETION", "CONFIGURATION", "PTM"]``.

    Ports
    -----
    sink : In(phy_signature(data_width))
        Raw PHY data input.
    req_source : Out(request_signature(data_width))
        Decoded request output (if "REQUEST" in capabilities).
    cmp_source : Out(completion_signature(data_width))
        Decoded completion output (if "COMPLETION" in capabilities).
    cfg_source : Out(configuration_signature(data_width))
        Decoded configuration output (if "CONFIGURATION" in capabilities).
    ptm_source : Out(ptm_signature(data_width))
        Decoded PTM output (if "PTM" in capabilities).
    """

    def __init__(self, data_width, endianness, address_mask=0,
                 capabilities=None):
        assert data_width in (64, 128, 256, 512)
        assert endianness in ("big", "little", "native")
        if capabilities is None:
            capabilities = ["REQUEST", "COMPLETION"]
        for c in capabilities:
            assert c in ("REQUEST", "COMPLETION", "CONFIGURATION", "PTM")

        self._data_width = data_width
        self._endianness = endianness
        self._address_mask = address_mask
        self._capabilities = list(capabilities)

        members = {
            "sink": In(phy_signature(data_width)),
        }
        if "REQUEST" in capabilities:
            members["req_source"] = Out(request_signature(data_width))
        if "COMPLETION" in capabilities:
            members["cmp_source"] = Out(completion_signature(data_width))
        if "CONFIGURATION" in capabilities:
            members["cfg_source"] = Out(configuration_signature(data_width))
        if "PTM" in capabilities:
            members["ptm_source"] = Out(ptm_signature(data_width))

        super().__init__(members)

    def elaborate(self, platform):
        m = Module()

        data_width = self._data_width
        endianness = self._endianness
        address_mask = self._address_mask
        capabilities = self._capabilities

        # -- Header Extracter --------------------------------------------------

        if data_width == 64:
            header_ext = TLPHeaderExtracter64b()
        else:
            header_ext = TLPHeaderExtracter(data_width)
        m.submodules.header_ext = header_ext

        # Connect sink → header extracter
        m.d.comb += [
            header_ext.sink.valid.eq(self.sink.valid),
            self.sink.ready.eq(header_ext.sink.ready),
            header_ext.sink.first.eq(self.sink.first),
            header_ext.sink.last.eq(self.sink.last),
            header_ext.sink.payload.dat.eq(self.sink.payload.dat),
            header_ext.sink.payload.be.eq(self.sink.payload.be),
        ]

        header = header_ext.source.payload.header

        # -- Dispatch Signature ------------------------------------------------

        # Build dispatch source list: DISCARD + capabilities
        dispatch_names = ["DISCARD"] + capabilities
        n_dispatch = len(dispatch_names)

        common_sig = _tlp_common_signature(data_width)

        # Create dispatcher
        dispatcher = StreamDispatcher(common_sig, n_dispatch)
        m.submodules.dispatcher = dispatcher

        # Map names to indices
        def dispatch_idx(name):
            return dispatch_names.index(name)

        # -- Connect Header Extracter → Dispatch Sink --------------------------

        # Endianness-swapped data/be
        dat_swapped = Signal(data_width, name="dat_swapped")
        be_swapped = Signal(data_width // 8, name="be_swapped")
        m.d.comb += dword_endianness_swap(
            src=header_ext.source.payload.dat,
            dst=dat_swapped,
            data_width=data_width,
            endianness=endianness,
            mode="dat",
        )
        m.d.comb += dword_endianness_swap(
            src=header_ext.source.payload.be,
            dst=be_swapped,
            data_width=data_width,
            endianness=endianness,
            mode="be",
        )

        # Decode fmt/type from header (DW0 bits [31:24])
        # fmt = header[29:31] (2 bits), type = header[24:29] (5 bits)
        header_fmt = header[29:31]
        header_type = header[24:29]

        m.d.comb += [
            dispatcher.i_stream.valid.eq(header_ext.source.valid),
            header_ext.source.ready.eq(dispatcher.i_stream.ready),
            dispatcher.i_stream.first.eq(header_ext.source.first),
            dispatcher.i_stream.last.eq(header_ext.source.last),
            dispatcher.i_stream.payload.fmt.eq(header_fmt),
            dispatcher.i_stream.payload.type.eq(header_type),
            dispatcher.i_stream.payload.dat.eq(dat_swapped),
            dispatcher.i_stream.payload.be.eq(be_swapped),
        ]

        # Create fmt_type for dispatch decoding
        fmt_type = Signal(7, name="fmt_type")
        m.d.comb += fmt_type.eq(Cat(dispatcher.i_stream.payload.type,
                                     dispatcher.i_stream.payload.fmt))

        # Default: DISCARD
        m.d.comb += dispatcher.sel.eq(dispatch_idx("DISCARD"))

        # DISCARD output is always ready
        discard_out = dispatcher.get_output(dispatch_idx("DISCARD"))
        m.d.comb += discard_out.ready.eq(1)

        # -- Decode/Dispatch TLP Requests --------------------------------------

        if "REQUEST" in capabilities:
            req_idx = dispatch_idx("REQUEST")
            req_out = dispatcher.get_output(req_idx)

            with m.If((fmt_type == fmt_type_dict["mem_rd32"]) |
                      (fmt_type == fmt_type_dict["mem_wr32"])):
                m.d.comb += dispatcher.sel.eq(req_idx)

            # Decode request header fields from raw header
            # DW0: fmt[31:30], type[28:24], tc[22:20], td[15], ep[14], attr[13:12], length[9:0]
            # DW1: requester_id[31:16], tag[15:8], last_be[7:4], first_be[3:0]
            # DW2-3: address[63:0]
            hdr_req_fmt = header[29:31]
            hdr_req_type = header[24:29]
            hdr_req_length = header[0:10]
            hdr_req_requester_id = header[32+16:32+32]
            hdr_req_tag = header[32+8:32+16]
            hdr_req_address = header[64:128]

            req_type = Signal(7, name="req_type")
            m.d.comb += req_type.eq(Cat(hdr_req_type, hdr_req_fmt))

            req_source = self.req_source
            m.d.comb += [
                req_source.valid.eq(req_out.valid),
                req_out.ready.eq(req_source.ready),
                req_source.first.eq(req_out.first),
                req_source.last.eq(req_out.last),
                req_source.payload.we.eq(req_out.valid & (req_type == fmt_type_dict["mem_wr32"])),
                req_source.payload.adr.eq(hdr_req_address & (~address_mask)),
                req_source.payload.len.eq(hdr_req_length),
                req_source.payload.req_id.eq(hdr_req_requester_id),
                req_source.payload.tag.eq(hdr_req_tag),
                req_source.payload.dat.eq(req_out.payload.dat),
            ]

        # -- Decode/Dispatch TLP Completions -----------------------------------

        if "COMPLETION" in capabilities:
            cmp_idx = dispatch_idx("COMPLETION")
            cmp_out = dispatcher.get_output(cmp_idx)

            with m.If((fmt_type == fmt_type_dict["cpld"]) |
                      (fmt_type == fmt_type_dict["cpl"])):
                m.d.comb += dispatcher.sel.eq(cmp_idx)

            # Decode completion header fields
            # DW0: fmt[31:30], type[28:24], length[9:0]
            # DW1: completer_id[31:16], status[15:13], bcm[12], byte_count[11:0]
            # DW2: requester_id[31:16], tag[15:8], lower_address[6:0]
            hdr_cmp_length = header[0:10]
            hdr_cmp_completer_id = header[32+16:32+32]
            hdr_cmp_status = header[32+13:32+16]
            hdr_cmp_byte_count = header[32+0:32+12]
            hdr_cmp_requester_id = header[64+16:64+32]
            hdr_cmp_tag = header[64+8:64+16]
            hdr_cmp_lower_address = header[64+0:64+7]

            cmp_source = self.cmp_source
            m.d.comb += [
                cmp_source.valid.eq(cmp_out.valid),
                cmp_out.ready.eq(cmp_source.ready),
                cmp_source.first.eq(cmp_out.first),
                cmp_source.last.eq(cmp_out.last),
                cmp_source.payload.len.eq(hdr_cmp_length),
                cmp_source.payload.end.eq(hdr_cmp_length == hdr_cmp_byte_count[2:]),
                cmp_source.payload.adr.eq(hdr_cmp_lower_address),
                cmp_source.payload.req_id.eq(hdr_cmp_requester_id),
                cmp_source.payload.cmp_id.eq(hdr_cmp_completer_id),
                cmp_source.payload.err.eq(hdr_cmp_status != 0),
                cmp_source.payload.tag.eq(hdr_cmp_tag),
                cmp_source.payload.dat.eq(cmp_out.payload.dat),
            ]

        # -- Decode/Dispatch TLP Configurations --------------------------------

        if "CONFIGURATION" in capabilities:
            cfg_idx = dispatch_idx("CONFIGURATION")
            cfg_out = dispatcher.get_output(cfg_idx)

            with m.If((fmt_type == fmt_type_dict["cfg_rd0"]) |
                      (fmt_type == fmt_type_dict["cfg_wr0"])):
                m.d.comb += dispatcher.sel.eq(cfg_idx)

            # Decode configuration header fields
            # DW1: requester_id[31:16], tag[15:8]
            # DW2: bus_number[31:24], device_no[23:19], func[18:16],
            #      ext_reg[10:8], register_no[7:2]
            hdr_cfg_requester_id = header[32+16:32+32]
            hdr_cfg_tag = header[32+8:32+16]
            hdr_cfg_bus_number = header[64+24:64+32]
            hdr_cfg_device_no = header[64+19:64+24]
            hdr_cfg_func = header[64+16:64+19]
            hdr_cfg_ext_reg = header[64+8:64+11]
            hdr_cfg_register_no = header[64+2:64+8]

            cfg_source = self.cfg_source
            m.d.comb += [
                cfg_source.valid.eq(cfg_out.valid),
                cfg_out.ready.eq(cfg_source.ready),
                cfg_source.first.eq(cfg_out.first),
                cfg_source.last.eq(cfg_out.last),
            ]
            with m.If(fmt_type == fmt_type_dict["cfg_rd0"]):
                m.d.comb += cfg_source.payload.we.eq(0)
            with m.If(fmt_type == fmt_type_dict["cfg_wr0"]):
                m.d.comb += cfg_source.payload.we.eq(1)
            m.d.comb += [
                cfg_source.payload.req_id.eq(hdr_cfg_requester_id),
                cfg_source.payload.bus_number.eq(hdr_cfg_bus_number),
                cfg_source.payload.device_no.eq(hdr_cfg_device_no),
                cfg_source.payload.func.eq(hdr_cfg_func),
                cfg_source.payload.ext_reg.eq(hdr_cfg_ext_reg),
                cfg_source.payload.register_no.eq(hdr_cfg_register_no),
                cfg_source.payload.tag.eq(hdr_cfg_tag),
                cfg_source.payload.dat.eq(cfg_out.payload.dat),
            ]

        # -- Decode/Dispatch TLP PTM -------------------------------------------

        if "PTM" in capabilities:
            ptm_idx = dispatch_idx("PTM")
            ptm_out = dispatcher.get_output(ptm_idx)

            with m.If((fmt_type == fmt_type_dict["ptm_req"]) |
                      (fmt_type == fmt_type_dict["ptm_res"])):
                m.d.comb += dispatcher.sel.eq(ptm_idx)

            # Decode PTM header fields
            # DW0: length[9:0]
            # DW1: requester_id[31:16], message_code[7:0]
            # DW2-3: master_time[63:0]
            hdr_ptm_length = header[0:10]
            hdr_ptm_requester_id = header[32+16:32+32]
            hdr_ptm_message_code = header[32+0:32+8]
            hdr_ptm_master_time = header[64:128]

            ptm_source = self.ptm_source
            m.d.comb += [
                ptm_source.valid.eq(ptm_out.valid),
                ptm_out.ready.eq(ptm_source.ready),
                ptm_source.first.eq(ptm_out.first),
                ptm_source.last.eq(ptm_out.last),
                ptm_source.payload.requester_id.eq(hdr_ptm_requester_id),
                ptm_source.payload.length.eq(hdr_ptm_length),
                ptm_source.payload.message_code.eq(hdr_ptm_message_code),
                ptm_source.payload.master_time.eq(hdr_ptm_master_time),
                ptm_source.payload.dat.eq(ptm_out.payload.dat),
            ]

        return m

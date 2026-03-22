"""TLP Controller — manages tag allocation and completion reordering.

Ported from ``litepcie/litepcie/tlp/controller.py``.

Architecture::

                        ┌──────────┐
      req_sink ────────►│ Tag Queue │◄──── recycled tags from completions
                        │ (FIFO)   │
                        └────┬─────┘
                             │ tag
      req_sink ─────────────►├──────────► req_source (with assigned tag)
                             │
                        ┌────┴─────┐
                        │ Req Queue│ (stores tag→channel/user_id mapping)
                        └────┬─────┘
                             │
      cmp_sink ──► Demux ────┼──► Buffer[0] ──► Mux ──► cmp_source
                   (by tag)  │    Buffer[1]      (by req_queue order)
                             │    Buffer[N]
"""

from amaranth import *
from amaranth.lib.wiring import Component, In, Out
from amaranth.lib.data import StructLayout
from amaranth.lib.fifo import SyncFIFO, SyncFIFOBuffered
from amaranth.utils import exact_log2

from amaranth_stream import (
    Signature as StreamSignature,
    StreamFIFO,
)

from amaranth_pcie.common import (
    request_signature,
    completion_signature,
)
from amaranth_pcie.tlp.common import (
    max_request_size,
)

from amaranth_lib.reset_inserter import add_reset_domain


__all__ = [
    "TLPController",
]


class TLPController(Component):
    """TLP requests/completions controller.

    Arbitrates/throttles TLP requests and reorders/assembles/redirects
    completions.

    Parameters
    ----------
    data_width : :class:`int`
        PHY data width in bits.
    max_pending_requests : :class:`int`
        Number of outstanding read requests (default 4).
    max_request_size_bytes : :class:`int`
        Maximum read request size in bytes (default 512).
    cmp_bufs_buffered : :class:`bool`
        Whether completion buffers use buffered FIFOs (default ``True``).
    address_width : :class:`int`
        Address width in bits (default 32).

    Ports
    -----
    req_sink : In(request_signature(data_width))
        Input request stream (from crossbar master path).
    req_source : Out(request_signature(data_width))
        Output request stream (to packetizer, with assigned tags).
    cmp_sink : In(completion_signature(data_width))
        Input completion stream (from depacketizer).
    cmp_source : Out(completion_signature(data_width))
        Output completion stream (to crossbar master path, reordered).
    ctrl_rst : In(1)
        Reset signal (from crossbar).
    """

    def __init__(self, data_width, max_pending_requests=4,
                 max_request_size_bytes=512, cmp_bufs_buffered=True,
                 address_width=32):
        assert max_pending_requests >= 1
        self._data_width = data_width
        self._max_pending_requests = max_pending_requests
        self._max_request_size_bytes = max_request_size_bytes
        self._cmp_bufs_buffered = cmp_bufs_buffered
        self._address_width = address_width

        req_sig = request_signature(data_width, address_width)
        cmp_sig = completion_signature(data_width, address_width)

        super().__init__({
            "req_sink":   In(req_sig),
            "req_source": Out(req_sig),
            "cmp_sink":   In(cmp_sig),
            "cmp_source": Out(cmp_sig),
            "ctrl_rst":   In(1),
        })

    def elaborate(self, platform):
        m = Module()

        data_width = self._data_width
        max_pending = self._max_pending_requests
        max_req_size = self._max_request_size_bytes
        cmp_bufs_buffered = self._cmp_bufs_buffered

        tag_bits = exact_log2(max_pending)

        req_sink = self.req_sink
        req_source = self.req_source
        cmp_sink = self.cmp_sink
        cmp_source = self.cmp_source

        # Create a resettable domain for all internal logic
        rst_domain = add_reset_domain(m, self.ctrl_rst, name="_tlp_ctrl_rst")

        # -- Tag Queue ---------------------------------------------------------
        # Pre-filled FIFO of available tags (0..max_pending-1).
        # A tag is dequeued when a read request is issued and re-queued when
        # a completion is fully received.

        tag_queue_w_data = Signal(tag_bits, name="tag_q_w_data")
        tag_queue_w_en = Signal(name="tag_q_w_en")
        tag_queue_w_rdy = Signal(name="tag_q_w_rdy")
        tag_queue_r_data = Signal(tag_bits, name="tag_q_r_data")
        tag_queue_r_en = Signal(name="tag_q_r_en")
        tag_queue_r_rdy = Signal(name="tag_q_r_rdy")

        if cmp_bufs_buffered:
            tag_fifo = SyncFIFOBuffered(width=tag_bits, depth=max_pending)
        else:
            tag_fifo = SyncFIFO(width=tag_bits, depth=max_pending)
        m.submodules.tag_fifo = tag_fifo

        m.d.comb += [
            tag_fifo.w_data.eq(tag_queue_w_data),
            tag_fifo.w_en.eq(tag_queue_w_en),
            tag_queue_w_rdy.eq(tag_fifo.w_rdy),
            tag_queue_r_data.eq(tag_fifo.r_data),
            tag_queue_r_rdy.eq(tag_fifo.r_rdy),
            tag_fifo.r_en.eq(tag_queue_r_en),
        ]

        # -- Request Queue -----------------------------------------------------
        # Stores {tag, channel, user_id} in request emission order.
        req_queue_width = tag_bits + 8 + 8  # tag + channel + user_id
        if cmp_bufs_buffered:
            req_queue_fifo = SyncFIFOBuffered(width=req_queue_width, depth=max_pending)
        else:
            req_queue_fifo = SyncFIFO(width=req_queue_width, depth=max_pending)
        m.submodules.req_queue = req_queue_fifo

        rq_w_tag = Signal(tag_bits, name="rq_w_tag")
        rq_w_channel = Signal(8, name="rq_w_channel")
        rq_w_user_id = Signal(8, name="rq_w_user_id")
        rq_w_en = Signal(name="rq_w_en")
        rq_w_rdy = Signal(name="rq_w_rdy")
        rq_r_tag = Signal(tag_bits, name="rq_r_tag")
        rq_r_channel = Signal(8, name="rq_r_channel")
        rq_r_user_id = Signal(8, name="rq_r_user_id")
        rq_r_en = Signal(name="rq_r_en")
        rq_r_rdy = Signal(name="rq_r_rdy")

        m.d.comb += [
            req_queue_fifo.w_data.eq(Cat(rq_w_tag, rq_w_channel, rq_w_user_id)),
            req_queue_fifo.w_en.eq(rq_w_en),
            rq_w_rdy.eq(req_queue_fifo.w_rdy),
            rq_r_tag.eq(req_queue_fifo.r_data[0:tag_bits]),
            rq_r_channel.eq(req_queue_fifo.r_data[tag_bits:tag_bits+8]),
            rq_r_user_id.eq(req_queue_fifo.r_data[tag_bits+8:tag_bits+16]),
            rq_r_rdy.eq(req_queue_fifo.r_rdy),
            req_queue_fifo.r_en.eq(rq_r_en),
        ]

        # -- Request Management ------------------------------------------------

        # Connect data path (all fields except valid, ready, tag)
        m.d.comb += [
            req_source.payload.req_id.eq(req_sink.payload.req_id),
            req_source.payload.we.eq(req_sink.payload.we),
            req_source.payload.adr.eq(req_sink.payload.adr),
            req_source.payload.len.eq(req_sink.payload.len),
            req_source.payload.dat.eq(req_sink.payload.dat),
            req_source.payload.channel.eq(req_sink.payload.channel),
            req_source.payload.user_id.eq(req_sink.payload.user_id),
            req_source.first.eq(req_sink.first),
            req_source.last.eq(req_sink.last),
        ]

        # Req queue write data
        m.d.comb += [
            rq_w_tag.eq(tag_queue_r_data),
            rq_w_channel.eq(req_sink.payload.channel),
            rq_w_user_id.eq(req_sink.payload.user_id),
        ]

        with m.FSM(domain=rst_domain, name="req_fsm") as req_fsm:
            with m.State("WAIT-REQ"):
                with m.If(req_sink.valid & req_sink.first):
                    # Write request: send directly
                    with m.If(req_sink.payload.we):
                        m.next = "SEND-WRITE-REQ"
                    # Read request: need available tag and space in req_queue
                    with m.Elif(tag_queue_r_rdy & rq_w_rdy):
                        m.next = "SEND-READ-REQ"

            with m.State("SEND-WRITE-REQ"):
                m.d.comb += [
                    req_source.valid.eq(req_sink.valid),
                    req_sink.ready.eq(req_source.ready),
                    req_source.payload.tag.eq(32),  # Fixed tag for writes
                ]
                with m.If(req_source.valid & req_source.ready & req_source.last):
                    m.next = "WAIT-REQ"

            with m.State("SEND-READ-REQ"):
                m.d.comb += [
                    req_source.valid.eq(req_sink.valid),
                    req_sink.ready.eq(req_source.ready),
                    req_source.payload.tag.eq(tag_queue_r_data),
                ]
                with m.If(req_source.valid & req_source.ready & req_source.last):
                    # Pop tag from tag_queue
                    m.d.comb += tag_queue_r_en.eq(1)
                    # Push to req_queue
                    m.d.comb += rq_w_en.eq(1)
                    m.next = "WAIT-REQ"

        # -- Completion Data Buffers (Reordering) ------------------------------

        cmp_buf_depth = 4 * max_req_size // (data_width // 8)
        cmp_sig = completion_signature(data_width, self._address_width)

        # Create per-tag completion buffers using StreamFIFO
        cmp_bufs = []
        for i in range(max_pending):
            cmp_buf = StreamFIFO(cmp_sig, cmp_buf_depth, buffered=cmp_bufs_buffered)
            m.submodules[f"cmp_buf_{i}"] = cmp_buf
            cmp_bufs.append(cmp_buf)

        # Intermediate signal for completion reordering input
        cmp_reorder_valid = Signal(name="cmp_reorder_valid")
        cmp_reorder_ready = Signal(name="cmp_reorder_ready")

        # Connect cmp input to buffers (demux by incoming tag)
        for i in range(max_pending):
            buf_in = cmp_bufs[i].i_stream
            with m.If(cmp_sink.payload.tag[:tag_bits] == i):
                m.d.comb += [
                    buf_in.valid.eq(cmp_reorder_valid),
                    buf_in.first.eq(cmp_sink.first),
                    buf_in.last.eq(cmp_sink.last),
                    buf_in.payload.eq(cmp_sink.payload),
                ]
                m.d.comb += cmp_reorder_ready.eq(buf_in.ready)

        # Default: if tag doesn't match any buffer, just accept and discard
        tag_match = Signal(name="tag_match")
        for i in range(max_pending):
            with m.If(cmp_sink.payload.tag[:tag_bits] == i):
                m.d.comb += tag_match.eq(1)
        with m.If(~tag_match):
            m.d.comb += cmp_reorder_ready.eq(1)

        # Connect buffers to cmp output (mux by tag from req_queue)
        for i in range(max_pending):
            buf_out = cmp_bufs[i].o_stream
            with m.If(rq_r_tag == i):
                m.d.comb += [
                    cmp_source.valid.eq(buf_out.valid),
                    cmp_source.first.eq(buf_out.first),
                    cmp_source.last.eq(buf_out.last),
                    cmp_source.payload.eq(buf_out.payload),
                    buf_out.ready.eq(cmp_source.ready),
                ]

        # Override channel/user_id from req_queue
        m.d.comb += [
            cmp_source.payload.channel.eq(rq_r_channel),
            cmp_source.payload.user_id.eq(rq_r_user_id),
        ]

        # Pop req from req_queue when completion is fully received
        with m.If(cmp_source.valid & cmp_source.last & cmp_source.payload.end):
            m.d.comb += rq_r_en.eq(cmp_source.ready)

        # -- Completion Management FSM -----------------------------------------

        fill_tag = Signal(tag_bits, name="fill_tag")
        # fill_tag is reset via the rst_domain's reset signal

        with m.FSM(domain=rst_domain, name="cmp_fsm") as cmp_fsm:
            with m.State("FILL-TAG-QUEUE"):
                # Pre-fill tag queue with tags 0..max_pending-1
                m.d.comb += [
                    tag_queue_w_en.eq(1),
                    tag_queue_w_data.eq(fill_tag),
                ]
                m.d[rst_domain] += fill_tag.eq(fill_tag + 1)
                with m.If(fill_tag == (max_pending - 1)):
                    m.next = "WAIT"

            with m.State("WAIT"):
                # Wait for a TLP completion
                with m.If(cmp_sink.valid & cmp_sink.first):
                    m.next = "RUN"
                with m.Else():
                    m.d.comb += cmp_sink.ready.eq(1)

            with m.State("RUN"):
                # Connect control path
                m.d.comb += [
                    cmp_reorder_valid.eq(cmp_sink.valid),
                    cmp_sink.ready.eq(cmp_reorder_ready),
                ]
                # Recycle tag when completion is fully received
                with m.If(cmp_sink.valid & cmp_sink.ready & cmp_sink.last):
                    with m.If(cmp_sink.payload.end):
                        m.d.comb += [
                            tag_queue_w_en.eq(1),
                            tag_queue_w_data.eq(cmp_sink.payload.tag[:tag_bits]),
                        ]
                    m.next = "WAIT"

        return m

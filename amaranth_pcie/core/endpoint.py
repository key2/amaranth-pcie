"""PCIe Endpoint — top-level assembly connecting PHY ↔ TLP ↔ Crossbar.

Ported from ``litepcie/litepcie/core/endpoint.py``.

Architecture
------------

Two modes based on PHY type:

1. **Shared channel** (single ``sink``/``source`` on PHY)::

    PHY.source → Depacketizer → {req_source → Crossbar.phy_slave.sink,
                                  cmp_source → Crossbar.phy_master.sink}
    {Crossbar.phy_slave.source → Packetizer.cmp_sink,
     Crossbar.phy_master.source → Packetizer.req_sink} → PHY.sink

2. **Separate channels** (``req_source``/``cmp_source`` and ``req_sink``/``cmp_sink`` on PHY)::

    PHY.req_source → req_depacketizer → Crossbar.phy_slave.sink
    PHY.cmp_source → cmp_depacketizer → Crossbar.phy_master.sink
    Crossbar.phy_slave.source → cmp_packetizer → PHY.cmp_sink
    Crossbar.phy_master.source → req_packetizer → PHY.req_sink
"""

from amaranth import *
from amaranth.lib.wiring import Component, In, Out

from amaranth_pcie.common import (
    phy_signature,
    request_signature,
    completion_signature,
)
from amaranth_pcie.tlp.depacketizer import TLPDepacketizer
from amaranth_pcie.tlp.packetizer import TLPPacketizer
from amaranth_pcie.core.crossbar import PCIeCrossbar


__all__ = [
    "PCIeEndpoint",
]


def _connect_streams(m, src, dst, sig):
    """Generate combinational connections between two stream interfaces."""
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


class _PHYConfig:
    """Minimal PHY configuration object for testing without a real PHY.

    Parameters
    ----------
    data_width : :class:`int`
        PHY data width in bits.
    bar0_mask : :class:`int`
        BAR0 address mask.
    id : :class:`int`
        PCIe device ID.
    max_request_size : :class:`int`
        Maximum request size in bytes.
    max_payload_size : :class:`int`
        Maximum payload size in bytes.
    shared_channel : :class:`bool`
        If ``True``, PHY uses shared sink/source (default ``True``).
    """

    def __init__(self, data_width=64, bar0_mask=0, id=0,
                 max_request_size=512, max_payload_size=512,
                 shared_channel=True):
        self.data_width = data_width
        self.bar0_mask = bar0_mask
        self.id = id
        self.max_request_size = max_request_size
        self.max_payload_size = max_payload_size
        # Python-int versions for construction-time arithmetic
        self.max_request_size_bytes = max_request_size
        self.max_payload_size_bytes = max_payload_size
        self._shared_channel = shared_channel

    @property
    def shared_channel(self):
        return self._shared_channel


class PCIeEndpoint(Elaboratable):
    """PCIe Endpoint — top-level assembly connecting PHY ↔ TLP ↔ Crossbar.

    Accepts either a PHY instance or a configuration dict, so it can be
    tested without a real PHY.

    Parameters
    ----------
    phy : object or dict
        PHY instance (with ``data_width``, ``bar0_mask``, etc.) or a dict
        with those keys.
    max_pending_requests : :class:`int`
        Maximum outstanding read requests (default 4).
    address_width : :class:`int`
        Address width (32 or 64, default 32).
    endianness : ``"big"`` or ``"little"``
        Byte order within each DWORD (default ``"big"``).
    cmp_bufs_buffered : :class:`bool`
        Whether completion buffers use buffered FIFOs (default ``True``).
    with_ptm : :class:`bool`
        Whether to support PTM TLPs (default ``False``).
    with_configuration : :class:`bool`
        Whether to support configuration TLPs (default ``False``).
    """

    def __init__(self, phy, max_pending_requests=4, address_width=32,
                 endianness="big", cmp_bufs_buffered=True,
                 with_ptm=False, with_configuration=False):
        # Accept dict or PHY instance
        if isinstance(phy, dict):
            phy = _PHYConfig(**phy)

        self.phy = phy
        self.max_pending_requests = max_pending_requests
        self.address_width = address_width
        self.endianness = endianness
        self.cmp_bufs_buffered = cmp_bufs_buffered
        self.with_ptm = with_ptm
        self.with_configuration = with_configuration

        # Extract PHY attributes
        self.data_width = phy.data_width
        self.bar0_mask = getattr(phy, "bar0_mask", 0)

        # Create crossbar
        self.crossbar = PCIeCrossbar(
            data_width=phy.data_width,
            address_width=address_width,
            max_pending_requests=max_pending_requests,
            cmp_bufs_buffered=cmp_bufs_buffered,
            with_configuration=with_configuration,
        )

        # Expose crossbar port allocation methods
        self.get_slave_port = self.crossbar.get_slave_port
        self.get_master_port = self.crossbar.get_master_port

        # TLP controller reset
        self.tlp_ctrl_rst = self.crossbar.tlp_ctrl_rst

    def elaborate(self, platform):
        m = Module()

        phy = self.phy
        data_width = self.data_width
        endianness = self.endianness
        address_width = self.address_width
        address_mask = self.bar0_mask

        req_sig = request_signature(data_width, address_width)
        cmp_sig = completion_signature(data_width, address_width)
        phy_sig = phy_signature(data_width)

        # -- Determine PHY channel mode ------------------------------------

        shared_channel = getattr(phy, "shared_channel", True)

        # -- Packetizer/Depacketizer capabilities --------------------------

        optional_pack_caps = []
        optional_depack_caps = []
        if self.with_ptm:
            optional_pack_caps = ["PTM"]
            optional_depack_caps = ["PTM", "CONFIGURATION"]

        # -- TLP Packetizer / Depacketizer ---------------------------------

        if shared_channel:
            # Shared Request/Completion channels
            depacketizer = TLPDepacketizer(
                data_width=data_width,
                endianness=endianness,
                address_mask=address_mask,
                capabilities=["REQUEST", "COMPLETION"] + optional_depack_caps,
            )
            m.submodules.depacketizer = depacketizer

            packetizer = TLPPacketizer(
                data_width=data_width,
                endianness=endianness,
                address_width=address_width,
                capabilities=["REQUEST", "COMPLETION"] + optional_pack_caps,
            )
            m.submodules.packetizer = packetizer

            # Connect PHY ↔ depacketizer/packetizer
            if hasattr(phy, "source") and hasattr(phy, "sink"):
                # Real PHY with stream interfaces
                _connect_streams(m, phy.source, depacketizer.sink, phy_sig)
                _connect_streams(m, packetizer.source, phy.sink, phy_sig)
            else:
                # Create external PHY-facing interfaces for testing
                self.phy_sink = phy_sig.create(path=["phy", "sink"])
                self.phy_source = phy_sig.create(path=["phy", "source"])
                _connect_streams(m, self.phy_source, depacketizer.sink, phy_sig)
                _connect_streams(m, packetizer.source, self.phy_sink, phy_sig)

            req_source = depacketizer.req_source
            cmp_sink = packetizer.cmp_sink
            req_sink = packetizer.req_sink
            cmp_source = depacketizer.cmp_source

        else:
            if self.with_ptm:
                raise NotImplementedError("PTM not supported with separate channels")

            # Separate Request/Completion channels
            cmp_depacketizer = TLPDepacketizer(
                data_width=data_width,
                endianness=endianness,
                address_mask=address_mask,
                capabilities=["COMPLETION"] + (["CONFIGURATION"] if self.with_configuration else []),
            )
            m.submodules.cmp_depacketizer = cmp_depacketizer

            req_depacketizer = TLPDepacketizer(
                data_width=data_width,
                endianness=endianness,
                address_mask=address_mask,
                capabilities=["REQUEST"],
            )
            m.submodules.req_depacketizer = req_depacketizer

            cmp_packetizer = TLPPacketizer(
                data_width=data_width,
                endianness=endianness,
                address_width=address_width,
                capabilities=["COMPLETION"],
            )
            m.submodules.cmp_packetizer = cmp_packetizer

            req_packetizer = TLPPacketizer(
                data_width=data_width,
                endianness=endianness,
                address_width=address_width,
                capabilities=["REQUEST"] + (["CONFIGURATION"] if self.with_configuration else []),
            )
            m.submodules.req_packetizer = req_packetizer

            # Connect PHY ↔ separate depacketizers/packetizers
            if hasattr(phy, "cmp_source"):
                _connect_streams(m, phy.cmp_source, cmp_depacketizer.sink, phy_sig)
                _connect_streams(m, phy.req_source, req_depacketizer.sink, phy_sig)
                _connect_streams(m, cmp_packetizer.source, phy.cmp_sink, phy_sig)
                _connect_streams(m, req_packetizer.source, phy.req_sink, phy_sig)
            else:
                # Create external PHY-facing interfaces for testing
                self.phy_req_source = phy_sig.create(path=["phy", "req_source"])
                self.phy_cmp_source = phy_sig.create(path=["phy", "cmp_source"])
                self.phy_req_sink = phy_sig.create(path=["phy", "req_sink"])
                self.phy_cmp_sink = phy_sig.create(path=["phy", "cmp_sink"])
                _connect_streams(m, self.phy_cmp_source, cmp_depacketizer.sink, phy_sig)
                _connect_streams(m, self.phy_req_source, req_depacketizer.sink, phy_sig)
                _connect_streams(m, cmp_packetizer.source, self.phy_cmp_sink, phy_sig)
                _connect_streams(m, req_packetizer.source, self.phy_req_sink, phy_sig)

            req_source = req_depacketizer.req_source
            cmp_sink = cmp_packetizer.cmp_sink
            req_sink = req_packetizer.req_sink
            cmp_source = cmp_depacketizer.cmp_source

        # -- Crossbar ------------------------------------------------------

        m.submodules.crossbar = self.crossbar

        # Slave: HOST initiates the transactions
        # req_source (from depacketizer) → crossbar.phy_slave_sink
        _connect_streams(m, req_source, self.crossbar.phy_slave_sink, req_sig)
        # crossbar.phy_slave_source → cmp_sink (to packetizer)
        _connect_streams(m, self.crossbar.phy_slave_source, cmp_sink, cmp_sig)

        # Master: FPGA initiates the transactions
        # crossbar.phy_master_source → req_sink (to packetizer)
        _connect_streams(m, self.crossbar.phy_master_source, req_sink, req_sig)
        # cmp_source (from depacketizer) → crossbar.phy_master_sink
        _connect_streams(m, cmp_source, self.crossbar.phy_master_sink, cmp_sig)

        return m

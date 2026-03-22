"""Gowin GW5AST PCIe PHY wrapper.

Wraps the Gowin SerDes PCIe hard IP block (``SerDes_Top``) using
:class:`~amaranth.hdl.Instance` and provides the common PHY interface
expected by the rest of the amaranth-pcie stack.

The Gowin PCIe IP uses a 256-bit TLP interface with SOP/EOP/valid[7:0]
framing.  :class:`GowinTLPAdapter` bridges this to the amaranth-pcie
stream interface (valid/ready/first/last/dat/be).

For IP generation, this module uses :mod:`gowin_pcie_gen` to
programmatically generate the Gowin PCIe IP core files.
"""

from amaranth import *
from amaranth.lib import wiring
from amaranth.lib.wiring import In, Out

from ..common import (
    phy_layout, phy_signature, msi_layout, msi_signature,
    get_bar_mask,
)
from .common import (
    PCIePHY, PCIeConfig, PCIeCreditInterface, PCIeMSIInterface,
    PCIeConfigAccess, PHYTXDatapath, PHYRXDatapath, LTSSMTracer,
)
from .gowin_pcie_gen import (
    PCIeConfig as GowinPCIeConfig, BARConfig, GowinPCIeGenerator,
)

import os
import hashlib
import json

__all__ = ["GowinTLPAdapter", "GW5ASTPCIePHY"]


# -- TLP Adapter -----------------------------------------------------------

class GowinTLPAdapter(Elaboratable):
    """Bridge between Gowin SOP/EOP/valid[7:0] interface and amaranth streams.

    Converts the Gowin PCIe IP's 256-bit TLP interface (SOP, EOP,
    valid[7:0], data[255:0]) to the amaranth-pcie stream interface
    (valid/ready/first/last with dat/be payload).

    The Gowin IP uses big-endian DWORD ordering (DWORD7 at bits [255:224]
    is the first DWORD on the wire).  This adapter reverses the DWORD
    order so that the first DWORD on the wire appears at bits [31:0] in
    the stream, matching the convention used by the rest of the stack.

    Parameters
    ----------
    data_width : :class:`int`
        Internal data width (always 256 for the Gowin IP).
    msi_enable : :class:`bool`
        Whether MSI is enabled in the IP configuration.
    """

    def __init__(self, data_width=256, msi_enable=False):
        self.data_width = data_width
        self.msi_enable = msi_enable

        # -- Gowin IP-side signals (directly connected to Instance ports) --

        # RX from IP
        self.rx_sop = Signal(name="gw_rx_sop")
        self.rx_eop = Signal(name="gw_rx_eop")
        self.rx_data = Signal(256, name="gw_rx_data")
        self.rx_valid = Signal(8, name="gw_rx_valid")
        self.rx_bardec = Signal(6, name="gw_rx_bardec")
        self.rx_err = Signal(8, name="gw_rx_err")

        # RX to IP (backpressure)
        self.rx_wait = Signal(name="gw_rx_wait")
        self.rx_masknp = Signal(name="gw_rx_masknp")

        # TX to IP
        self.tx_sop = Signal(name="gw_tx_sop")
        self.tx_eop = Signal(name="gw_tx_eop")
        self.tx_data = Signal(256, name="gw_tx_data")
        self.tx_valid = Signal(8, name="gw_tx_valid")

        # TX from IP (backpressure)
        self.tx_wait = Signal(name="gw_tx_wait")

        # -- Amaranth stream-side interfaces --

        # RX output to core (with bar_hit)
        self._source_sig = phy_signature(data_width, with_bar_hit=True)
        self.source = self._source_sig.create(path=("tlp_rx",))

        # TX input from core
        self._sink_sig = phy_signature(data_width)
        self.sink = self._sink_sig.create(path=("tlp_tx",))

    def elaborate(self, platform):
        m = Module()

        # ================================================================
        # RX Path: Gowin IP → Amaranth stream
        # ================================================================

        # DWORD swap: reverse DWORD order within 256 bits.
        # Gowin puts the first wire DWORD at bits [255:224] (DWORD7),
        # we want it at bits [31:0] (DWORD0).
        rx_data_swapped = Signal(256, name="rx_data_swapped")
        for i in range(8):  # 8 DWORDs in 256 bits
            m.d.comb += rx_data_swapped[i * 32:(i + 1) * 32].eq(
                self.rx_data[(7 - i) * 32:(8 - i) * 32]
            )

        # valid[7:0] → be[31:0]: each valid bit enables 4 bytes.
        # Also reversed to match the DWORD swap.
        rx_be = Signal(32, name="rx_be")
        for i in range(8):
            m.d.comb += rx_be[i * 4:(i + 1) * 4].eq(
                self.rx_valid[7 - i].replicate(4)
            )

        # Stream output
        m.d.comb += [
            self.source.valid.eq(self.rx_valid.any()),
            self.source.first.eq(self.rx_sop),
            self.source.last.eq(self.rx_eop),
            self.source.payload.dat.eq(rx_data_swapped),
            self.source.payload.be.eq(rx_be),
            self.source.payload.bar_hit.eq(self.rx_bardec),
            # Backpressure: assert rx_wait when downstream is not ready
            self.rx_wait.eq(~self.source.ready),
        ]

        # ================================================================
        # TX Path: Amaranth stream → Gowin IP
        # ================================================================

        # DWORD swap (reverse order, same as RX but in the other direction)
        tx_data_swapped = Signal(256, name="tx_data_swapped")
        for i in range(8):
            m.d.comb += tx_data_swapped[i * 32:(i + 1) * 32].eq(
                self.sink.payload.dat[(7 - i) * 32:(8 - i) * 32]
            )

        # be[31:0] → valid[7:0]: compress 4 bytes per DWORD to 1 bit.
        # Also reversed to match the DWORD swap.
        tx_valid = Signal(8, name="tx_valid_enc")
        for i in range(8):
            m.d.comb += tx_valid[7 - i].eq(
                self.sink.payload.be[i * 4:(i + 1) * 4].any()
            )

        m.d.comb += [
            self.tx_sop.eq(self.sink.first & self.sink.valid),
            self.tx_eop.eq(self.sink.last & self.sink.valid),
            self.tx_data.eq(tx_data_swapped),
            self.tx_valid.eq(Mux(self.sink.valid, tx_valid, 0)),
            # Backpressure: sink is ready when IP is not asserting tx_wait
            self.sink.ready.eq(~self.tx_wait),
        ]

        return m


# -- Main PHY Class --------------------------------------------------------

class GW5ASTPCIePHY(PCIePHY):
    """Gowin GW5AST PCIe PHY.

    Wraps the Gowin ``SerDes_Top`` hard IP block.  Provides the common
    PHY interface expected by the rest of the amaranth-pcie stack.

    The Gowin IP always uses a 256-bit internal TLP bus.  When the
    user-facing ``data_width`` is smaller (64 or 128), width conversion
    datapaths are inserted.

    Parameters
    ----------
    data_width : :class:`int`
        User-facing data width (64, 128, or 256).  Default 64.
    gowin_config : :class:`GowinPCIeConfig`
        A ``PCIeConfig`` instance from :mod:`gowin_pcie_gen` with all
        IP parameters (device, lanes, BARs, vendor/device ID, etc.).
    gowin_path : :class:`str`
        Path to the Gowin IDE installation directory (e.g.
        ``"/opt/gowin/IDE"``).
    ip_output_dir : :class:`str` or ``None``
        Optional override for IP output directory.  If ``None``, uses
        a cache directory based on a hash of the configuration.
    clock_domain : :class:`str`
        Clock domain name for the TLP clock.  Default ``"sync"``.

    Attributes
    ----------
    data_width : :class:`int`
        User-facing data width.
    endianness : :class:`str`
        Always ``"big"`` for Gowin.
    config : :class:`PCIeConfig`
        Standardized config space interface with runtime Signals.
    bar0_size : :class:`int`
        BAR0 region size in bytes.
    link_up : :class:`Signal`
        Link-up status.
    ltssm : :class:`Signal`
        5-bit LTSSM state.
    source : stream interface
        RX stream (PCIe → core), with ``bar_hit``.
    sink : stream interface
        TX stream (core → PCIe).
    credits : :class:`PCIeCreditInterface`
        TX credit availability (extended mode).
    msi : :class:`PCIeMSIInterface`
        MSI interrupt interface.
    config_access : :class:`PCIeConfigAccess`
        Configuration space read/write access port.
    perst_n : :class:`Signal`
        PERST# input (active low).  Directly connect to the board's
        PERST# pad, or leave unconnected for auto-start (tied high).
    """

    endianness = "big"
    shared_channel = False
    ltssm_width = 5

    def __init__(self, *, data_width=64, gowin_config, gowin_path,
                 ip_output_dir=None, clock_domain="sync"):
        assert data_width in (64, 128, 256), \
            f"data_width must be 64, 128, or 256, got {data_width}"

        self.data_width = data_width
        self.gowin_config = gowin_config
        self.gowin_path = gowin_path
        self.ip_output_dir = ip_output_dir
        self._clock_domain = clock_domain

        # Compute bar0_size from gowin_config
        self.bar0_size = (
            gowin_config.bars[0].size_bytes
            if gowin_config.bars[0].enabled else 0
        )
        self.bar0_mask = get_bar_mask(self.bar0_size)

        # PCIe config signals (runtime)
        self.config = PCIeConfig()

        # Python-int versions for construction-time arithmetic
        self.max_request_size_bytes = gowin_config.max_payload
        self.max_payload_size_bytes = gowin_config.max_payload

        # Link status
        self.link_up = Signal()
        self.ltssm = Signal(5)

        # Streams (user-facing width, with bar_hit on source)
        self._source_sig = phy_signature(data_width, with_bar_hit=True)
        self._sink_sig = phy_signature(data_width)
        self._msi_sig = msi_signature()

        self.source = self._source_sig.create(path=("source",))
        self.sink = self._sink_sig.create(path=("sink",))
        self.msi = self._msi_sig.create(path=("msi",))

        # Credits (extended for Gowin)
        self.credits = PCIeCreditInterface(extended=True)

        # MSI (extended when enabled in IP)
        self.msi_enable = gowin_config.msi_enable
        self.msi_ext = PCIeMSIInterface(extended=self.msi_enable)

        # Config access (DRP)
        self.config_access = PCIeConfigAccess()

        # LTSSM tracer
        self.ltssm_tracer = LTSSMTracer(ltssm_width=5)

        # PERST# input — create in __init__ so callers can reference it
        # before elaborate() runs (e.g. to wire it to a platform pad).
        self.perst_n = Signal(init=1, name="perst_n")

        # Store nlanes for reference
        self.nlanes = gowin_config.lane_count

    def elaborate(self, platform):
        m = Module()

        # --- IP Generation (build-time) ---
        ip_dir = self._generate_ip()

        # --- Add Verilog sources to platform ---
        if platform is not None:
            serdes_dir = os.path.join(ip_dir, "src", "serdes")
            # Add the main serdes.v
            serdes_v = os.path.join(serdes_dir, "serdes.v")
            if os.path.exists(serdes_v):
                with open(serdes_v, "r") as f:
                    platform.add_file("serdes.v", f.read())
            # Add the CSR file
            serdes_csr = os.path.join(serdes_dir, "serdes.csr")
            if os.path.exists(serdes_csr):
                with open(serdes_csr, "r") as f:
                    platform.add_file("serdes.csr", f.read())
            # Add pcie_controller.v (synthesized netlist)
            pcie_v = os.path.join(
                serdes_dir, "pcie_controller", "pcie_controller.v"
            )
            if os.path.exists(pcie_v):
                with open(pcie_v, "r") as f:
                    platform.add_file("pcie_controller.v", f.read())
            # Add upar_arbiter.v (synthesized netlist)
            upar_v = os.path.join(
                serdes_dir, "upar_arbiter", "upar_arbiter.v"
            )
            if os.path.exists(upar_v):
                with open(upar_v, "r") as f:
                    platform.add_file("upar_arbiter.v", f.read())

        # --- TLP Adapter ---
        m.submodules.tlp_adapter = tlp_adapter = GowinTLPAdapter(
            data_width=256,
            msi_enable=self.msi_enable,
        )

        # --- SerDes_Top Instance ---
        prefix = f"{self.gowin_config.pcie_module_name}_"

        # Internal signals for credit/config decoding
        creditsp = Signal(32, name="creditsp")
        creditsnp = Signal(32, name="creditsnp")
        creditscpl = Signal(32, name="creditscpl")
        cfg_busdev = Signal(13, name="cfg_busdev")

        # Reset signal
        pcie_rstn = Signal(name="pcie_rstn", init=0)

        # DRP signals (directly connected to config_access)
        drp_clk = Signal(name="drp_clk")
        drp_resp = Signal(name="drp_resp")
        drp_ready = Signal(name="drp_ready")

        # MSI signals
        msi_ack = Signal(name="msi_ack_ip")
        msi_status = Signal(name="msi_status_ip")
        msi_req = Signal(name="msi_req_ip")
        msi_msinum = Signal(5, name="msi_msinum_ip")

        # Build Instance port dict
        instance_ports = {}

        # Clock and reset
        instance_ports[f"i_{prefix}pcie_rstn_i"] = pcie_rstn
        instance_ports[f"i_{prefix}pcie_tl_clk_i"] = ClockSignal(self._clock_domain)

        # RX outputs from IP
        instance_ports[f"o_{prefix}pcie_tl_rx_sop_o"] = tlp_adapter.rx_sop
        instance_ports[f"o_{prefix}pcie_tl_rx_eop_o"] = tlp_adapter.rx_eop
        instance_ports[f"o_{prefix}pcie_tl_rx_data_o"] = tlp_adapter.rx_data
        instance_ports[f"o_{prefix}pcie_tl_rx_valid_o"] = tlp_adapter.rx_valid
        instance_ports[f"o_{prefix}pcie_tl_rx_bardec_o"] = tlp_adapter.rx_bardec
        instance_ports[f"o_{prefix}pcie_tl_rx_err_o"] = tlp_adapter.rx_err

        # RX inputs to IP
        instance_ports[f"i_{prefix}pcie_tl_rx_wait_i"] = tlp_adapter.rx_wait
        instance_ports[f"i_{prefix}pcie_tl_rx_masknp_i"] = tlp_adapter.rx_masknp

        # TX inputs to IP
        instance_ports[f"i_{prefix}pcie_tl_tx_sop_i"] = tlp_adapter.tx_sop
        instance_ports[f"i_{prefix}pcie_tl_tx_eop_i"] = tlp_adapter.tx_eop
        instance_ports[f"i_{prefix}pcie_tl_tx_data_i"] = tlp_adapter.tx_data
        instance_ports[f"i_{prefix}pcie_tl_tx_valid_i"] = tlp_adapter.tx_valid

        # TX output from IP
        instance_ports[f"o_{prefix}pcie_tl_tx_wait_o"] = tlp_adapter.tx_wait

        # LTSSM
        instance_ports[f"o_{prefix}pcie_ltssm_o"] = self.ltssm

        # Credits
        instance_ports[f"o_{prefix}pcie_tl_tx_creditsp_o"] = creditsp
        instance_ports[f"o_{prefix}pcie_tl_tx_creditsnp_o"] = creditsnp
        instance_ports[f"o_{prefix}pcie_tl_tx_creditscpl_o"] = creditscpl

        # Bus/Device config
        instance_ports[f"o_{prefix}pcie_tl_cfg_busdev_o"] = cfg_busdev

        # Link up
        instance_ports[f"o_{prefix}pcie_linkup_o"] = self.link_up

        # DRP (Config Access)
        instance_ports[f"o_{prefix}pcie_tl_drp_clk_o"] = drp_clk
        instance_ports[f"o_{prefix}pcie_tl_drp_rddata_o"] = self.config_access.read_data
        instance_ports[f"o_{prefix}pcie_tl_drp_resp_o"] = drp_resp
        instance_ports[f"o_{prefix}pcie_tl_drp_rd_valid_o"] = self.config_access.read_valid
        instance_ports[f"o_{prefix}pcie_tl_drp_ready_o"] = drp_ready
        instance_ports[f"i_{prefix}pcie_tl_drp_addr_i"] = self.config_access.read_addr
        instance_ports[f"i_{prefix}pcie_tl_drp_wrdata_i"] = self.config_access.write_data
        instance_ports[f"i_{prefix}pcie_tl_drp_strb_i"] = Cat(
            self.config_access.write_be, Const(0, 4)
        )  # 8-bit strobe, upper 4 unused
        instance_ports[f"i_{prefix}pcie_tl_drp_wr_i"] = self.config_access.write_en
        instance_ports[f"i_{prefix}pcie_tl_drp_rd_i"] = self.config_access.read_en

        # MSI ports (conditional)
        if self.msi_enable:
            instance_ports[f"o_{prefix}pcie_tl_int_ack_o"] = msi_ack
            instance_ports[f"i_{prefix}pcie_tl_int_status_i"] = msi_status
            instance_ports[f"i_{prefix}pcie_tl_int_req_i"] = msi_req
            instance_ports[f"i_{prefix}pcie_tl_int_msinum_i"] = msi_msinum

        # Create the Instance
        m.submodules.serdes = Instance(
            self.gowin_config.module_name,  # "SerDes_Top"
            **instance_ports,
        )

        # --- MSI wiring ---
        if self.msi_enable:
            # Extended MSI: connect IP signals to msi_ext interface
            m.d.comb += [
                self.msi_ext.ack.eq(msi_ack),
                msi_status.eq(self.msi_ext.status),
                msi_req.eq(self.msi_ext.valid),
                msi_msinum.eq(self.msi_ext.msinum),
            ]
            # Also bridge to the basic MSI interface for compatibility
            m.d.comb += [
                msi_req.eq(self.msi.valid),
                self.msi.ready.eq(msi_ack),
            ]
        else:
            # MSI disabled: tie off the basic MSI interface
            m.d.comb += self.msi.ready.eq(0)

        # --- Credit Decoding ---
        # Gowin credit format: bit[31] = available,
        # bits[15:8] = header count, bits[11:0] = data count
        m.d.comb += [
            self.credits.posted_header_available.eq(creditsp[31]),
            self.credits.posted_data_available.eq(creditsp[31]),
            self.credits.non_posted_header_available.eq(creditsnp[31]),
            self.credits.non_posted_data_available.eq(creditsnp[31]),
            self.credits.completion_header_available.eq(creditscpl[31]),
            self.credits.completion_data_available.eq(creditscpl[31]),
        ]
        # Extended credit counts
        if self.credits.extended:
            m.d.comb += [
                self.credits.posted_header_count.eq(creditsp[8:16]),
                self.credits.posted_data_count.eq(creditsp[0:12]),
                self.credits.non_posted_header_count.eq(creditsnp[8:16]),
                self.credits.non_posted_data_count.eq(creditsnp[0:12]),
                self.credits.completion_header_count.eq(creditscpl[8:16]),
                self.credits.completion_data_count.eq(creditscpl[0:12]),
            ]

        # --- Bus/Device Decode ---
        m.d.comb += [
            self.config.bus_number.eq(cfg_busdev[5:13]),
            self.config.device_number.eq(cfg_busdev[0:5]),
            self.config.function_number.eq(0),  # Single-function
        ]

        # --- Max Payload/Request Size ---
        # These are baked into the IP config, expose as constants
        mps_map = {128: 128, 256: 256, 512: 512, 1024: 1024,
                   2048: 2048, 4096: 4096}
        mps = mps_map.get(self.gowin_config.max_payload, 256)
        m.d.comb += [
            self.config.max_payload_size.eq(mps),
            self.config.max_request_size.eq(mps),
        ]

        # --- Reset Logic ---
        # PERST# debounce: 26-bit counter at 100MHz ≈ 670ms
        # Delayed start: 20-bit counter ≈ 10ms after PERST# deasserts
        perst_n = self.perst_n  # created in __init__
        debounce_cnt = Signal(26, init=0)
        delay_cnt = Signal(20, init=0)
        perst_debounced = Signal(init=0)

        with m.If(~perst_n):
            m.d.sync += [
                debounce_cnt.eq(0),
                delay_cnt.eq(0),
                perst_debounced.eq(0),
                pcie_rstn.eq(0),
            ]
        with m.Elif(~perst_debounced):
            m.d.sync += debounce_cnt.eq(debounce_cnt + 1)
            with m.If(debounce_cnt[-1]):  # MSB set = counter saturated
                m.d.sync += perst_debounced.eq(1)
        with m.Elif(~pcie_rstn):
            m.d.sync += delay_cnt.eq(delay_cnt + 1)
            with m.If(delay_cnt[-1]):
                m.d.sync += pcie_rstn.eq(1)

        # --- LTSSM Tracer ---
        m.submodules.ltssm_tracer = self.ltssm_tracer
        m.d.comb += self.ltssm_tracer._ltssm.eq(self.ltssm)

        # --- Width Conversion (if data_width != 256) ---
        if self.data_width == 256:
            # Direct connection, no conversion needed
            # RX: adapter source → PHY source
            m.d.comb += [
                self.source.payload.dat.eq(tlp_adapter.source.payload.dat),
                self.source.payload.be.eq(tlp_adapter.source.payload.be),
                self.source.payload.bar_hit.eq(
                    tlp_adapter.source.payload.bar_hit
                ),
                self.source.valid.eq(tlp_adapter.source.valid),
                self.source.first.eq(tlp_adapter.source.first),
                self.source.last.eq(tlp_adapter.source.last),
                tlp_adapter.source.ready.eq(self.source.ready),
            ]
            # TX: PHY sink → adapter sink
            m.d.comb += [
                tlp_adapter.sink.payload.dat.eq(self.sink.payload.dat),
                tlp_adapter.sink.payload.be.eq(self.sink.payload.be),
                tlp_adapter.sink.valid.eq(self.sink.valid),
                tlp_adapter.sink.first.eq(self.sink.first),
                tlp_adapter.sink.last.eq(self.sink.last),
                self.sink.ready.eq(tlp_adapter.sink.ready),
            ]
        else:
            # Use PHYTXDatapath and PHYRXDatapath for width conversion.
            # The datapaths include CDC when clock_domain != "pcie".
            # Since Gowin IP runs in the user's clock domain (not a
            # separate "pcie" domain), we set clock_domain to "pcie"
            # to get a wire-through (no CDC needed — the IP's TL clock
            # is the same as the user clock).

            # TX: user data_width → 256-bit (for IP)
            m.submodules.tx_datapath = tx_dp = PHYTXDatapath(
                phy_data_width=256,
                core_data_width=self.data_width,
                clock_domain=self._clock_domain,
            )
            # RX: 256-bit (from IP) → user data_width
            m.submodules.rx_datapath = rx_dp = PHYRXDatapath(
                phy_data_width=256,
                core_data_width=self.data_width,
                clock_domain=self._clock_domain,
            )

            # Connect TX: user sink → tx_datapath → adapter sink
            m.d.comb += [
                tx_dp.sink.payload.dat.eq(self.sink.payload.dat),
                tx_dp.sink.payload.be.eq(self.sink.payload.be),
                tx_dp.sink.valid.eq(self.sink.valid),
                tx_dp.sink.first.eq(self.sink.first),
                tx_dp.sink.last.eq(self.sink.last),
                self.sink.ready.eq(tx_dp.sink.ready),
            ]
            m.d.comb += [
                tlp_adapter.sink.payload.dat.eq(tx_dp.source.payload.dat),
                tlp_adapter.sink.payload.be.eq(tx_dp.source.payload.be),
                tlp_adapter.sink.valid.eq(tx_dp.source.valid),
                tlp_adapter.sink.first.eq(tx_dp.source.first),
                tlp_adapter.sink.last.eq(tx_dp.source.last),
                tx_dp.source.ready.eq(tlp_adapter.sink.ready),
            ]

            # Connect RX: adapter source → rx_datapath → user source
            m.d.comb += [
                rx_dp.sink.payload.dat.eq(tlp_adapter.source.payload.dat),
                rx_dp.sink.payload.be.eq(tlp_adapter.source.payload.be),
                rx_dp.sink.valid.eq(tlp_adapter.source.valid),
                rx_dp.sink.first.eq(tlp_adapter.source.first),
                rx_dp.sink.last.eq(tlp_adapter.source.last),
                tlp_adapter.source.ready.eq(rx_dp.sink.ready),
            ]
            m.d.comb += [
                self.source.payload.dat.eq(rx_dp.source.payload.dat),
                self.source.payload.be.eq(rx_dp.source.payload.be),
                self.source.valid.eq(rx_dp.source.valid),
                self.source.first.eq(rx_dp.source.first),
                self.source.last.eq(rx_dp.source.last),
                rx_dp.source.ready.eq(self.source.ready),
            ]
            # bar_hit is not carried through the width converter,
            # so we latch it from the adapter on SOP and hold it.
            bar_hit_latched = Signal(6, name="bar_hit_latched")
            with m.If(tlp_adapter.source.valid & tlp_adapter.source.first):
                m.d.sync += bar_hit_latched.eq(
                    tlp_adapter.source.payload.bar_hit
                )
            m.d.comb += self.source.payload.bar_hit.eq(bar_hit_latched)

        return m

    # -- IP Generation Helper Methods --------------------------------------

    def _generate_ip(self):
        """Generate the Gowin PCIe IP using gowin_pcie_gen, with caching."""
        if self.ip_output_dir is not None:
            output_dir = self.ip_output_dir
        else:
            # Create a cache key from config
            config_hash = self._config_hash()
            cache_dir = os.path.join(
                os.path.expanduser("~"),
                ".cache", "amaranth-pcie", "gowin",
            )
            output_dir = os.path.join(cache_dir, config_hash)

        # Check if already generated
        serdes_v = os.path.join(output_dir, "src", "serdes", "serdes.v")
        if os.path.exists(serdes_v):
            return output_dir

        # Populate gowin_dir and output_dir on the config
        cfg = self.gowin_config
        cfg.gowin_dir = self.gowin_path
        cfg.output_dir = output_dir

        # Generate
        generator = GowinPCIeGenerator(cfg)
        generator.generate()
        return output_dir

    def _config_hash(self):
        """Create a deterministic hash of the configuration for caching."""
        cfg = self.gowin_config
        config_dict = {
            "device": cfg.device,
            "device_version": cfg.device_version,
            "lane_width": cfg.lane_width,
            "gen": cfg.gen,
            "vendor_id": cfg.vendor_id,
            "device_id": cfg.device_id,
            "class_code": cfg.class_code,
            "revision": cfg.revision,
            "msi_enable": cfg.msi_enable,
            "max_payload": cfg.max_payload,
            "tl_clk_freq": cfg.tl_clk_freq,
            "bars": [
                {
                    "enabled": b.enabled,
                    "size_bytes": b.size_bytes,
                    "is_64bit": b.is_64bit,
                    "is_prefetchable": b.is_prefetchable,
                }
                for b in cfg.bars
            ],
        }
        config_json = json.dumps(config_dict, sort_keys=True)
        return hashlib.sha256(config_json.encode()).hexdigest()[:16]

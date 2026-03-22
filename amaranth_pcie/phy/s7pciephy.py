"""Xilinx 7-Series PCIe PHY wrapper.

Ported from ``litepcie/litepcie/phy/s7pciephy.py``.  Wraps the Xilinx
``pcie_7x`` hard IP block using :class:`~amaranth.hdl.Instance` and
provides the common PHY interface expected by the rest of the stack.

The actual Xilinx IP instantiation requires vendor-generated Verilog
and is very platform-specific.  This module provides:

1. The PHY interface contract (attributes, streams, MSI).
2. Clock domain creation (``pcie`` domain from the IP's output clock).
3. TX/RX datapaths with CDC and width conversion.
4. Configuration space reading (max_request_size, max_payload_size, etc.).
5. The ``Instance()`` wrapper with essential parameters/ports.

For simulation and testing without vendor IP, use :class:`SimPCIePHY`
from :mod:`amaranth_pcie.phy.sim`.
"""

from amaranth import *
from amaranth.lib import wiring
from amaranth.lib.wiring import In, Out, connect

from amaranth_stream import Signature as StreamSignature, StreamCDC

from ..common import (
    phy_layout, phy_signature, msi_layout, msi_signature,
    get_bar_mask, MB,
)
from .common import PHYTXDatapath, PHYRXDatapath, LTSSMTracer, PCIePHY, PCIeConfig

__all__ = ["S7PCIEPHY"]


def _convert_size(m, command_bits, size_signal, max_size):
    """Generate a Case statement to convert encoded size to byte count.

    Parameters
    ----------
    m : Module
        The module to add combinational logic to.
    command_bits : Signal
        3-bit encoded size from PCIe config space.
    size_signal : Signal
        Output signal to drive with the decoded byte count.
    max_size : int
        Maximum allowed size in bytes.
    """
    value = 128
    with m.Switch(command_bits):
        for i in range(6):
            with m.Case(i):
                m.d.comb += size_signal.eq(min(value, max_size))
            value = min(value * 2, max_size)


class S7PCIEPHY(PCIePHY):
    """Xilinx 7-Series PCIe PHY.

    Wraps the Xilinx ``pcie_7x`` (or ``pcie_s7``) hard IP block.  Creates
    the ``pcie`` clock domain from the IP's output clock and provides
    TX/RX datapaths with CDC.

    Parameters
    ----------
    nlanes : :class:`int`
        Number of PCIe lanes (1, 2, 4, or 8).
    data_width : :class:`int`
        Core-side data width (64 or 128).
    pcie_data_width : :class:`int` or ``None``
        PHY-side data width.  Defaults to ``data_width``.
    bar0_size : :class:`int`
        BAR0 region size in bytes (default 1 MB).
    clock_domain : :class:`str`
        Core clock domain name (default ``"sync"``).

    Attributes
    ----------
    data_width : :class:`int`
        Core-side data width.
    endianness : :class:`str`
        Always ``"big"`` for 7-Series.
    id : :class:`Signal`
        16-bit PCIe device ID (bus/device/function).
    bar0_size : :class:`int`
        BAR0 region size.
    bar0_mask : :class:`int`
        BAR0 mask value.
    max_request_size : :class:`Signal`
        Negotiated max request size (bytes).
    max_payload_size : :class:`Signal`
        Negotiated max payload size (bytes).
    sink : stream port
        TX stream (core → PCIe).
    source : stream port
        RX stream (PCIe → core).
    msi : stream port
        MSI interrupt stream.
    link_up : :class:`Signal`
        Link-up status.
    """

    endianness = "big"
    shared_channel = True
    qword_aligned = False

    def __init__(self, nlanes=1, data_width=64, pcie_data_width=None,
                 bar0_size=1 * MB, clock_domain="sync"):
        if pcie_data_width is None:
            pcie_data_width = data_width

        assert nlanes in [1, 2, 4, 8]
        assert data_width in [64, 128]
        assert pcie_data_width in [64, 128]

        self.nlanes = nlanes
        self.data_width = data_width
        self.pcie_data_width = pcie_data_width
        self.bar0_size = bar0_size
        self.bar0_mask = get_bar_mask(bar0_size)
        self._clock_domain = clock_domain

        # Standardized config interface (C1)
        self.config = PCIeConfig()

        # Python-int versions for construction-time arithmetic
        self.max_request_size_bytes = 512
        self.max_payload_size_bytes = 512

        self.link_up = Signal()

        # LTSSM state (6-bit, synced to core domain)
        self.ltssm_state = Signal(6)

        # Streams — created as wiring interface objects
        self._sink_sig = phy_signature(data_width)
        self._source_sig = phy_signature(data_width)
        self._msi_sig = msi_signature()

        self.sink = self._sink_sig.create(path=("sink",))
        self.source = self._source_sig.create(path=("source",))
        self.msi = self._msi_sig.create(path=("msi",))

    def elaborate(self, platform):
        m = Module()

        cd = self._clock_domain
        data_width = self.data_width
        pcie_data_width = self.pcie_data_width

        # -- PCIe clock domain (created by the hard IP) ----------------
        m.domains += ClockDomain("pcie")

        # -- TX Datapath (Core → PCIe) ---------------------------------
        tx_dp = PHYTXDatapath(
            phy_data_width=pcie_data_width,
            core_data_width=data_width,
            clock_domain=cd,
        )
        m.submodules.tx_datapath = tx_dp

        # Connect sink → tx_datapath.sink
        m.d.comb += [
            tx_dp.sink.payload.eq(self.sink.payload),
            tx_dp.sink.valid.eq(self.sink.valid),
            self.sink.ready.eq(tx_dp.sink.ready),
            tx_dp.sink.first.eq(self.sink.first),
            tx_dp.sink.last.eq(self.sink.last),
        ]

        # -- RX Datapath (PCIe → Core) ---------------------------------
        rx_dp = PHYRXDatapath(
            phy_data_width=pcie_data_width,
            core_data_width=data_width,
            clock_domain=cd,
            with_aligner=(pcie_data_width == 128),
        )
        m.submodules.rx_datapath = rx_dp

        # Connect rx_datapath.source → source
        m.d.comb += [
            self.source.payload.eq(rx_dp.source.payload),
            self.source.valid.eq(rx_dp.source.valid),
            rx_dp.source.ready.eq(self.source.ready),
            self.source.first.eq(rx_dp.source.first),
            self.source.last.eq(rx_dp.source.last),
        ]

        # -- Configuration space decoding ------------------------------
        bus_number = Signal(8)
        device_number = Signal(5)
        function_number = Signal(3)
        command = Signal(16)
        dcommand = Signal(16)

        # Populate PCIeConfig from hard IP signals
        _convert_size(m, dcommand[12:15], self.config.max_request_size, max_size=512)
        _convert_size(m, dcommand[5:8], self.config.max_payload_size, max_size=512)
        m.d.comb += [
            self.config.bus_number.eq(bus_number),
            self.config.device_number.eq(device_number),
            self.config.function_number.eq(function_number),
            self.config.command.eq(command),
        ]

        # -- Xilinx pcie_7x Instance -----------------------------------
        # Internal signals for the AXI-S interface to the hard IP
        s_axis_tx = tx_dp.source  # TX to hard IP
        m_axis_rx = rx_dp.sink    # RX from hard IP

        m_axis_rx_tlast = Signal()
        m_axis_rx_tuser = Signal(32)

        # PCIe reference clock and reset
        pcie_refclk = Signal()
        pcie_rst_n = Signal(init=1)

        # PIPE clocking signals
        pipe_txoutclk = Signal()

        m.submodules.pcie_ip = Instance("pcie_s7",
            # -- PCI Express Interface --
            i_sys_clk=pcie_refclk,
            i_sys_rst_n=pcie_rst_n,

            # TX
            o_pci_exp_txp=Signal(self.nlanes),
            o_pci_exp_txn=Signal(self.nlanes),

            # RX
            i_pci_exp_rxp=Signal(self.nlanes),
            i_pci_exp_rxn=Signal(self.nlanes),

            # -- AXI-S Interface --
            o_user_clk_out=ClockSignal("pcie"),
            o_user_reset_out=ResetSignal("pcie"),
            o_user_lnk_up=self.link_up,
            o_user_app_rdy=Signal(),

            # TX
            o_tx_buf_av=Signal(6),
            o_tx_err_drop=Signal(),
            o_tx_cfg_req=Signal(),
            i_tx_cfg_gnt=Const(1),
            i_s_axis_tx_tvalid=s_axis_tx.valid,
            i_s_axis_tx_tlast=s_axis_tx.last,
            o_s_axis_tx_tready=s_axis_tx.ready,
            i_s_axis_tx_tdata=s_axis_tx.payload.dat,
            i_s_axis_tx_tkeep=s_axis_tx.payload.be,
            i_s_axis_tx_tuser=Const(0, 4),

            # RX
            i_rx_np_ok=Const(1),
            i_rx_np_req=Const(1),
            o_m_axis_rx_tvalid=m_axis_rx.valid,
            o_m_axis_rx_tlast=m_axis_rx_tlast,
            i_m_axis_rx_tready=m_axis_rx.ready,
            o_m_axis_rx_tdata=m_axis_rx.payload.dat,
            o_m_axis_rx_tkeep=m_axis_rx.payload.be,
            o_m_axis_rx_tuser=m_axis_rx_tuser,

            # Flow Control
            o_fc_cpld=Signal(12),
            o_fc_cplh=Signal(8),
            o_fc_npd=Signal(12),
            o_fc_nph=Signal(8),
            o_fc_pd=Signal(12),
            o_fc_ph=Signal(8),
            i_fc_sel=Const(0, 3),

            # Configuration Interface
            o_cfg_command=command,
            o_cfg_dcommand=dcommand,
            o_cfg_bus_number=bus_number,
            o_cfg_device_number=device_number,
            o_cfg_function_number=function_number,
            o_cfg_status=Signal(16),
            o_cfg_dstatus=Signal(16),
            o_cfg_lstatus=Signal(16),
            o_cfg_lcommand=Signal(16),
            o_cfg_dcommand2=Signal(16),
            o_cfg_pcie_link_state=Signal(3),
            o_cfg_to_turnoff=Signal(),

            # Interrupt Interface
            i_cfg_interrupt=self.msi.valid,
            o_cfg_interrupt_rdy=self.msi.ready,
            i_cfg_interrupt_di=self.msi.payload.dat,
            i_cfg_interrupt_assert=Const(0),
            o_cfg_interrupt_do=Signal(8),
            o_cfg_interrupt_mmenable=Signal(3),
            o_cfg_interrupt_msienable=Signal(),
            o_cfg_interrupt_msixenable=Signal(),
            o_cfg_interrupt_msixfm=Signal(),
            i_cfg_interrupt_stat=Const(0),
            i_cfg_pciecap_interrupt_msgnum=Const(0, 5),

            # Management Interface
            o_cfg_mgmt_do=Signal(32),
            o_cfg_mgmt_rd_wr_done=Signal(),
            i_cfg_mgmt_di=Const(0, 32),
            i_cfg_mgmt_byte_en=Const(0, 4),
            i_cfg_mgmt_dwaddr=Const(0, 10),
            i_cfg_mgmt_wr_en=Const(0),
            i_cfg_mgmt_rd_en=Const(0),
            i_cfg_mgmt_wr_readonly=Const(0),
            i_cfg_mgmt_wr_rw1c_as_rw=Const(0),

            # Error Reporting
            i_cfg_err_ecrc=Const(0),
            i_cfg_err_ur=Const(0),
            i_cfg_err_cpl_timeout=Const(0),
            i_cfg_err_cpl_unexpect=Const(0),
            i_cfg_err_cpl_abort=Const(0),
            i_cfg_err_posted=Const(0),
            i_cfg_err_cor=Const(0),
            i_cfg_err_atomic_egress_blocked=Const(0),
            i_cfg_err_internal_cor=Const(0),
            i_cfg_err_malformed=Const(0),
            i_cfg_err_mc_blocked=Const(0),
            i_cfg_err_poisoned=Const(0),
            i_cfg_err_norecovery=Const(0),
            i_cfg_err_tlp_cpl_header=Const(0, 48),
            o_cfg_err_cpl_rdy=Signal(),
            i_cfg_err_locked=Const(0),
            i_cfg_err_acs=Const(0),
            i_cfg_err_internal_uncor=Const(0),

            # AER
            i_cfg_err_aer_headerlog=Const(0, 128),
            i_cfg_aer_interrupt_msgnum=Const(0, 5),
            o_cfg_err_aer_headerlog_set=Signal(),
            o_cfg_aer_ecrc_check_en=Signal(),
            o_cfg_aer_ecrc_gen_en=Signal(),

            # Power Management
            i_cfg_turnoff_ok=Const(0),
            i_cfg_trn_pending=Const(0),
            i_cfg_pm_halt_aspm_l0s=Const(0),
            i_cfg_pm_halt_aspm_l1=Const(0),
            i_cfg_pm_force_state_en=Const(0),
            i_cfg_pm_force_state=Const(0, 2),
            i_cfg_dsn=Const(0, 64),
            i_cfg_pm_send_pme_to=Const(0),
            i_cfg_ds_bus_number=Const(0, 8),
            i_cfg_ds_device_number=Const(0, 5),
            i_cfg_ds_function_number=Const(0, 3),
            i_cfg_pm_wake=Const(0),

            # Physical Layer
            i_pl_directed_link_change=Const(0, 2),
            i_pl_directed_link_width=Const(0, 2),
            i_pl_directed_link_speed=Const(0),
            i_pl_directed_link_auton=Const(0),
            i_pl_upstream_prefer_deemph=Const(1),
            o_pl_sel_lnk_rate=Signal(),
            o_pl_sel_lnk_width=Signal(2),
            o_pl_ltssm_state=self.ltssm_state,
            o_pl_lane_reversal_mode=Signal(2),
            o_pl_phy_lnk_up=Signal(),
            o_pl_tx_pm_state=Signal(3),
            o_pl_rx_pm_state=Signal(2),
            o_pl_link_upcfg_cap=Signal(),
            o_pl_link_gen2_cap=Signal(),
            o_pl_link_partner_gen2_supported=Signal(),
            o_pl_initial_link_width=Signal(3),
            o_pl_directed_change_done=Signal(),
            o_pl_received_hot_rst=Signal(),
            i_pl_transmit_hot_rst=Const(0),
            i_pl_downstream_deemph_source=Const(0),

            # PIPE Clocking
            o_pipe_txoutclk_out=pipe_txoutclk,
            o_pipe_rxoutclk_out=Signal(),
            o_pipe_pclk_sel_out=Signal(self.nlanes),
            o_pipe_gen3_out=Signal(),
            i_pipe_pclk_in=ClockSignal("pcie"),
            i_pipe_rxusrclk_in=ClockSignal("pcie"),
            i_pipe_rxoutclk_in=Const(0),
            i_pipe_dclk_in=ClockSignal("sync"),
            i_pipe_userclk1_in=ClockSignal("sync"),
            i_pipe_userclk2_in=ClockSignal("sync"),
            i_pipe_oobclk_in=ClockSignal("pcie"),
            i_pipe_mmcm_lock_in=Const(1),
            i_pipe_mmcm_rst_n=Const(1),
        )

        # -- RX framing signals ----------------------------------------
        if pcie_data_width == 128:
            rx_is_sof = m_axis_rx_tuser[10:15]
            rx_is_eof = m_axis_rx_tuser[17:22]
            m.d.comb += [
                m_axis_rx.first.eq(rx_is_sof[-1]),
                m_axis_rx.last.eq(rx_is_eof[-1]),
            ]
            # If SOF indicates DWORD2 start, tell the aligner
            if hasattr(rx_dp, 'aligner'):
                with m.If(rx_is_sof == 0b11000):
                    m.d.comb += rx_dp.aligner.first_dword.eq(2)
        else:
            m.d.comb += [
                m_axis_rx.first.eq(0),
                m_axis_rx.last.eq(m_axis_rx_tlast),
            ]

        return m

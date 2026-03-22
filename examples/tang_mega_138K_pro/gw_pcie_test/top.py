"""PCIe DMA Loopback top-level design for Gowin GW5AST-138B DVK.

Assembles the complete PCIe DMA loopback design:

- **Clock generation**: 50 MHz → PLL → 100 MHz TLP clock (``pcie`` domain)
- **PCIe PHY**: Gowin ``GW5ASTPCIePHY`` wrapping the SerDes hard IP
- **Endpoint**: TLP depacketizer/packetizer + crossbar
- **DMA**: Scatter-gather DMA with loopback, synchronizer, and buffering
- **LED status**: 4 LEDs showing PLL lock, link up, LTSSM state, DMA activity

Typical usage::

    from gw_pcie_test import PCIeDMALoopbackTop, GW5ASTDVKPlatform

    platform = GW5ASTDVKPlatform(toolchain="Gowin")
    platform.build(PCIeDMALoopbackTop(), name="pcie_dma_loopback")
"""

from amaranth import *
from amaranth.hdl import *

from amaranth_pcie.phy.gowin import GW5ASTPCIePHY
from amaranth_pcie.phy.gowin_pcie_gen import PCIeConfig as GowinPCIeConfig, BARConfig
from amaranth_pcie.core.endpoint import PCIeEndpoint
from amaranth_pcie.frontend.dma import PCIeDMA

from .clocking import GowinClockGen
from .led_status import LEDStatus


__all__ = ["PCIeDMALoopbackTop"]


class PCIeDMALoopbackTop(Elaboratable):
    """PCIe DMA loopback top-level design for the GW5AST-138B DVK board.

    Instantiates the full PCIe subsystem with DMA loopback for testing
    data throughput between the host and FPGA.

    Parameters
    ----------
    platform : :class:`~gw_pcie_test.platform.GW5ASTDVKPlatform` or ``None``
        Target platform.  Stored for use in ``elaborate()`` if the
        Amaranth framework doesn't pass one.

    Attributes
    ----------
    phy : :class:`~amaranth_pcie.phy.gowin.GW5ASTPCIePHY`
        PCIe PHY instance (available after construction).
    endpoint : :class:`~amaranth_pcie.core.endpoint.PCIeEndpoint`
        PCIe endpoint instance (available after construction).
    dma : :class:`~amaranth_pcie.frontend.dma.PCIeDMA`
        DMA engine instance (available after construction).
    """

    def __init__(self, platform=None):
        self._platform = platform

    def elaborate(self, platform):
        m = Module()

        # Use the platform passed by Amaranth's build flow, or fall back
        # to the one provided at construction time.
        plat = platform or self._platform

        # ==================================================================
        # Request platform resources
        # ==================================================================

        clk50_res = plat.request("clk50", 0)
        rst_n_res = plat.request("rst_n", 0)
        pcie_rstn_res = plat.request("pcie_rstn", 0)

        led_res = [plat.request("led", i) for i in range(4)]

        # Extract the clock signal from the resource
        clk50 = clk50_res.i

        # ==================================================================
        # Clock generation: 50 MHz → PLL → 100 MHz TLP clock
        # ==================================================================

        m.submodules.clock_gen = clock_gen = GowinClockGen(clk50)

        # Create clock domains at the top level so that Amaranth's
        # domain propagation can see them.
        m.domains += ClockDomain("sync")
        m.d.comb += [
            ClockSignal("sync").eq(clk50),
            ResetSignal("sync").eq(~rst_n_res.i),
        ]

        # "pcie" domain: 100 MHz TLP clock from PLL → CLKDIV2,
        # reset deasserted when PLL is locked.
        m.domains += ClockDomain("pcie")
        m.d.comb += [
            ClockSignal("pcie").eq(clock_gen.clk_100),
            ResetSignal("pcie").eq(~clock_gen.pll_lock),
        ]

        # ==================================================================
        # PCIe PHY: Gowin GW5AST SerDes hard IP
        # ==================================================================

        gowin_config = GowinPCIeConfig(
            # Device identification
            device="GW5AST-138",
            device_version="C",
            package="FCPBGA676A",
            part_number="GW5AST-LV138FPG676AC1/I0",
            device_id_short="gw5ast138c-003",

            # PCIe identity
            vendor_id="22C2",
            device_id="1100",
            class_code="0580",
            revision="00",

            # PCIe link configuration
            lane_width="X4",
            gen="gen3",

            # BARs: 3× 1 MB 64-bit BARs
            bars=[
                BARConfig(enabled=True, size_bytes=1 * 1024 * 1024, is_64bit=True),
                BARConfig(enabled=True, size_bytes=1 * 1024 * 1024, is_64bit=True),
                BARConfig(enabled=True, size_bytes=1 * 1024 * 1024, is_64bit=True),
                BARConfig(enabled=False, size_bytes=2048),
                BARConfig(enabled=False, size_bytes=2048),
                BARConfig(enabled=False, size_bytes=2048),
            ],

            # MSI
            msi_enable=True,

            # Performance
            max_payload=4096,
            tl_clk_freq=100,
        )

        gowin_path = plat.gowin_path if hasattr(plat, "gowin_path") else "/home/key2/Downloads/gowin"

        self.phy = phy = GW5ASTPCIePHY(
            data_width=64,
            gowin_config=gowin_config,
            gowin_path=gowin_path,
            clock_domain="pcie",
        )
        m.submodules.phy = phy

        # Connect PERST# to the PHY
        m.d.comb += phy.perst_n.eq(pcie_rstn_res.i)

        # ==================================================================
        # PCIe Endpoint: TLP depacketizer/packetizer + crossbar
        # ==================================================================

        self.endpoint = endpoint = PCIeEndpoint(
            phy,
            max_pending_requests=4,
            address_width=32,
            endianness="big",
        )
        m.submodules.endpoint = endpoint

        # ==================================================================
        # DMA: Scatter-gather with loopback, synchronizer, and buffering
        # ==================================================================

        self.dma = dma = PCIeDMA(
            endpoint=endpoint,
            data_width=64,
            with_loopback=True,
            with_synchronizer=True,
            with_buffering=True,
            buffering_depth=2048,
        )
        m.submodules.dma = dma

        # In loopback mode, dma.source and dma.sink are not used by the
        # loopback plugin itself (it connects reader → writer internally).
        # Tie off the external user-facing ports to avoid dangling signals.
        m.d.comb += [
            dma.source.ready.eq(1),
            dma.sink.valid.eq(0),
        ]

        # ==================================================================
        # LED status indicators
        # ==================================================================

        m.submodules.led_status = led_status = LEDStatus()

        m.d.comb += [
            led_status.pll_lock.eq(clock_gen.pll_lock),
            led_status.link_up.eq(phy.link_up),
            led_status.ltssm.eq(phy.ltssm),
            led_status.dma_activity.eq(dma.irq),
        ]

        # Connect LED outputs to platform resources
        for i in range(4):
            m.d.comb += led_res[i].o.eq(led_status.leds[i])

        return m

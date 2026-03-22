#!/usr/bin/env python3
"""DMA Loopback Simulation Example

Demonstrates DMA loopback testing using the Amaranth simulator.
The DMA reader reads data from "host memory" and the loopback plugin
feeds it directly back to the DMA writer, which writes it back to
"host memory".

This example:
1. Creates a PCIe endpoint with DMA (loopback enabled)
2. Runs a simulation that verifies the loopback path elaborates correctly
3. Generates a VCD waveform file for inspection

Usage:
    cd amaranth-pcie/
    pdm run python examples/dma_loopback.py
"""

from amaranth import *
from amaranth.sim import Simulator

from amaranth_pcie.phy.sim import SimPCIePHY
from amaranth_pcie.core.endpoint import PCIeEndpoint
from amaranth_pcie.frontend.dma import PCIeDMA


class DMALoopbackDesign(Elaboratable):
    """PCIe DMA design with loopback and buffering for testing.

    Architecture::

        Host memory
            │
        ┌───┴───────────────────────────────────────┐
        │  DMA Reader ──► Loopback ──► DMA Writer   │
        │       ↑              │              │      │
        │  ScatterGather   (bypass)     ScatterGather│
        │                      │                     │
        │               user source/sink             │
        │               (disconnected in             │
        │                loopback mode)               │
        └───────────────────────────────────────────┘
    """

    def __init__(self):
        self.phy = SimPCIePHY(
            data_width=64,
            max_request_size=512,
            max_payload_size=128,
            with_loopback=False,
        )
        self.endpoint = PCIeEndpoint(self.phy)

    def elaborate(self, platform):
        m = Module()

        m.submodules.phy = self.phy
        m.submodules.endpoint = self.endpoint

        # Create DMA with loopback and buffering
        m.submodules.dma = dma = PCIeDMA(
            endpoint=self.endpoint,
            data_width=64,
            with_loopback=True,
            with_buffering=True,
            buffering_depth=2048,
        )

        # Expose DMA signals for simulation access
        self.dma = dma

        # In loopback mode, dma.source and dma.sink are disconnected
        # (the loopback plugin connects reader output directly to writer input)

        # For non-loopback mode, connect a simple data generator/consumer:
        # Generator: feed incrementing data to writer
        gen_counter = Signal(64)
        gen_valid = Signal()

        m.d.comb += [
            dma.sink.payload.eq(gen_counter),
            dma.sink.valid.eq(gen_valid),
            dma.sink.first.eq(0),
            dma.sink.last.eq(0),
        ]

        # Consumer: accept all data from reader
        m.d.comb += dma.source.ready.eq(1)

        # Expose for testbench
        self.gen_counter = gen_counter
        self.gen_valid = gen_valid

        return m


def main():
    print("=" * 60)
    print("DMA Loopback Simulation Example")
    print("=" * 60)
    print()

    design = DMALoopbackDesign()

    sim = Simulator(design)
    sim.add_clock(1e-8)  # 100 MHz

    async def testbench(ctx):
        """Simple testbench that verifies the design runs without errors."""
        print("Starting simulation...")

        # Let the design settle for a few cycles
        for _ in range(20):
            await ctx.tick()

        # Verify DMA loopback enable register exists
        # (In a full test, we'd program descriptors and verify data flow)
        print("  - Design elaborated and simulated successfully")
        print("  - DMA loopback plugin is instantiated")
        print("  - Buffering plugin is instantiated")

        # Run for more cycles to generate interesting waveforms
        for _ in range(100):
            await ctx.tick()

        print("  - Simulation completed (120 cycles)")

    sim.add_testbench(testbench)

    # Generate VCD for waveform inspection
    vcd_path = "dma_loopback.vcd"
    gtkw_path = "dma_loopback.gtkw"

    print(f"Writing VCD to: {vcd_path}")
    print(f"Writing GTKW to: {gtkw_path}")
    print()

    with sim.write_vcd(vcd_path, gtkw_path):
        sim.run()

    print()
    print(f"Done! Inspect waveforms with:")
    print(f"  gtkwave {vcd_path}")
    print()
    print("Key signals to observe:")
    print("  - dma.source.valid/ready/payload  (reader output)")
    print("  - dma.sink.valid/ready/payload    (writer input)")
    print("  - loopback enable register")
    print("  - buffering FIFO levels")


if __name__ == "__main__":
    main()

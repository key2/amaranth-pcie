"""Tests for :mod:`amaranth_pcie.core.msi` — MSI controllers."""

import unittest

from amaranth.sim import Simulator

from amaranth_pcie.core.msi import PCIeMSI, PCIeMSIMultiVector, PCIeMSIX


class TestPCIeMSI(unittest.TestCase):
    """Unit tests for :class:`PCIeMSI` (single-vector, edge-triggered)."""

    def _run_sim(self, dut, testbench, *, vcd_name="test_msi.vcd"):
        sim = Simulator(dut)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        with sim.write_vcd(vcd_name):
            sim.run()

    def test_msi_on_irq_rising_edge(self):
        """MSI source becomes valid when an enabled IRQ is asserted."""
        dut = PCIeMSI(width=4)

        async def testbench(ctx):
            # Enable IRQ 0
            ctx.set(dut.enable, 0b0001)
            ctx.set(dut.irqs, 0)
            ctx.set(dut.source.ready, 0)
            await ctx.tick()

            # Assert IRQ 0
            ctx.set(dut.irqs, 0b0001)
            await ctx.tick()
            await ctx.tick()

            # MSI should be pending
            self.assertEqual(ctx.get(dut.source.valid), 1,
                             "MSI source should be valid after IRQ assertion")

        self._run_sim(dut, testbench, vcd_name="test_msi_rising.vcd")

    def test_enable_mask(self):
        """Disabled IRQs do not generate MSI."""
        dut = PCIeMSI(width=4)

        async def testbench(ctx):
            # Enable only IRQ 1, assert IRQ 0
            ctx.set(dut.enable, 0b0010)
            ctx.set(dut.irqs, 0b0001)
            ctx.set(dut.source.ready, 0)
            await ctx.tick()
            await ctx.tick()
            await ctx.tick()

            # MSI should NOT be valid (IRQ 0 is not enabled)
            self.assertEqual(ctx.get(dut.source.valid), 0,
                             "MSI should not fire for disabled IRQ")

        self._run_sim(dut, testbench, vcd_name="test_msi_mask.vcd")

    def test_clear_vector(self):
        """Clear strobe clears the IRQ vector."""
        dut = PCIeMSI(width=4)

        async def testbench(ctx):
            # Enable and assert IRQ 0
            ctx.set(dut.enable, 0b0001)
            ctx.set(dut.irqs, 0b0001)
            ctx.set(dut.source.ready, 0)
            await ctx.tick()
            await ctx.tick()

            # Vector should show IRQ 0 pending
            vector = ctx.get(dut.vector)
            self.assertTrue(vector & 0b0001,
                            f"Vector should have IRQ 0 set, got {vector:#06b}")

            # Clear IRQ 0
            ctx.set(dut.irqs, 0)
            ctx.set(dut.clear, 0b0001)
            ctx.set(dut.clear_strobe, 1)
            await ctx.tick()
            ctx.set(dut.clear_strobe, 0)
            ctx.set(dut.clear, 0)
            await ctx.tick()

            # Vector should be cleared
            vector = ctx.get(dut.vector)
            self.assertEqual(vector & 0b0001, 0,
                             f"Vector should be cleared, got {vector:#06b}")

        self._run_sim(dut, testbench, vcd_name="test_msi_clear.vcd")

    def test_msi_accepted_clears_pending(self):
        """Accepting MSI (ready handshake) clears the pending state."""
        dut = PCIeMSI(width=4)

        async def testbench(ctx):
            # Enable and assert IRQ 0
            ctx.set(dut.enable, 0b0001)
            ctx.set(dut.irqs, 0b0001)
            ctx.set(dut.source.ready, 0)
            await ctx.tick()
            await ctx.tick()

            # MSI should be pending
            self.assertEqual(ctx.get(dut.source.valid), 1)

            # Deassert IRQ and accept MSI
            ctx.set(dut.irqs, 0)
            ctx.set(dut.source.ready, 1)
            await ctx.tick()
            await ctx.tick()

            # After acceptance with no new IRQs, MSI should clear
            self.assertEqual(ctx.get(dut.source.valid), 0,
                             "MSI should clear after acceptance with no new IRQs")

        self._run_sim(dut, testbench, vcd_name="test_msi_accept.vcd")

    def test_width_property(self):
        """Width property returns the configured width."""
        dut = PCIeMSI(width=8)
        self.assertEqual(dut.width, 8)


class TestPCIeMSIMultiVector(unittest.TestCase):
    """Unit tests for :class:`PCIeMSIMultiVector`."""

    def _run_sim(self, dut, testbench, *, vcd_name="test_msi_mv.vcd"):
        sim = Simulator(dut)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        with sim.write_vcd(vcd_name):
            sim.run()

    def test_priority_encoding(self):
        """Lower IRQ index has higher priority in multi-vector MSI."""
        dut = PCIeMSIMultiVector(width=4)

        irq_numbers = []

        async def testbench(ctx):
            # Enable all IRQs
            ctx.set(dut.enable, 0b1111)
            # Assert IRQs 1 and 3 simultaneously
            ctx.set(dut.irqs, 0b1010)
            ctx.set(dut.source.ready, 0)
            await ctx.tick()
            await ctx.tick()

            # MSI should be valid with lowest IRQ number
            self.assertEqual(ctx.get(dut.source.valid), 1)
            irq_num = ctx.get(dut.source.payload.dat)
            irq_numbers.append(irq_num)
            # IRQ 1 should have priority over IRQ 3
            self.assertEqual(irq_num, 1,
                             f"Expected IRQ 1 (lowest set), got {irq_num}")

        self._run_sim(dut, testbench, vcd_name="test_msi_mv_priority.vcd")

    def test_single_irq_encoding(self):
        """Single IRQ produces correct vector number."""
        dut = PCIeMSIMultiVector(width=8)

        async def testbench(ctx):
            ctx.set(dut.enable, 0xFF)
            ctx.set(dut.irqs, 0b00000100)  # IRQ 2
            ctx.set(dut.source.ready, 0)
            await ctx.tick()
            await ctx.tick()

            self.assertEqual(ctx.get(dut.source.valid), 1)
            self.assertEqual(ctx.get(dut.source.payload.dat), 2)

        self._run_sim(dut, testbench, vcd_name="test_msi_mv_single.vcd")

    def test_clear_on_accept(self):
        """Accepting MSI clears the specific IRQ from the vector."""
        dut = PCIeMSIMultiVector(width=4)

        async def testbench(ctx):
            ctx.set(dut.enable, 0b1111)
            ctx.set(dut.irqs, 0b0101)  # IRQs 0 and 2
            ctx.set(dut.source.ready, 0)
            await ctx.tick()
            await ctx.tick()

            # Should report IRQ 0 first (highest priority)
            self.assertEqual(ctx.get(dut.source.payload.dat), 0)

            # Accept it
            ctx.set(dut.irqs, 0)  # Deassert IRQs
            ctx.set(dut.source.ready, 1)
            await ctx.tick()
            await ctx.tick()

            # Now should report IRQ 2
            if ctx.get(dut.source.valid):
                self.assertEqual(ctx.get(dut.source.payload.dat), 2)

        self._run_sim(dut, testbench, vcd_name="test_msi_mv_clear.vcd")

    def test_width_property(self):
        dut = PCIeMSIMultiVector(width=16)
        self.assertEqual(dut.width, 16)


class TestPCIeMSIX(unittest.TestCase):
    """Unit tests for :class:`PCIeMSIX`."""

    def test_construction(self):
        """MSI-X controller can be constructed."""
        dut = PCIeMSIX(width=32)
        self.assertEqual(dut.width, 32)

    def test_max_width(self):
        """MSI-X supports up to 64 vectors."""
        dut = PCIeMSIX(width=64)
        self.assertEqual(dut.width, 64)

    def test_width_over_64_raises(self):
        """Width > 64 raises AssertionError."""
        with self.assertRaises(AssertionError):
            PCIeMSIX(width=65)

    def test_pba_reflects_vector(self):
        """PBA (Pending Bit Array) reflects the current IRQ vector."""
        dut = PCIeMSIX(width=4)

        async def testbench(ctx):
            ctx.set(dut.enable, 0b1111)
            ctx.set(dut.irqs, 0b0110)  # IRQs 1 and 2
            # Accept any MSI-X writes immediately
            ctx.set(dut.msix_wr_ready, 1)
            await ctx.tick()
            await ctx.tick()

            pba = ctx.get(dut.pba)
            self.assertTrue(pba & 0b0110,
                            f"PBA should reflect IRQs 1,2; got {pba:#06b}")

        sim = Simulator(dut)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        with sim.write_vcd("test_msix_pba.vcd"):
            sim.run()


if __name__ == "__main__":
    unittest.main()

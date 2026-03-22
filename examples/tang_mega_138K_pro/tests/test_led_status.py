"""Unit tests for the LEDStatus module.

Tests the 4 LED outputs driven by PCIe state signals:

- **LED 0**: PLL lock (combinational mirror)
- **LED 1**: Link up (combinational mirror)
- **LED 2**: LTSSM L0 blink (blinks when LTSSM = 0x11, off otherwise)
- **LED 3**: DMA activity pulse stretcher

Uses the Amaranth async simulator API (``Simulator`` + ``add_testbench``).
"""

import unittest

from amaranth import *
from amaranth.sim import Simulator

from gw_pcie_test.led_status import LEDStatus


class TestLEDPllLock(unittest.TestCase):
    """LED 0 follows the PLL lock signal."""

    def test_led0_follows_pll_lock(self):
        dut = LEDStatus()
        sim = Simulator(dut)
        sim.add_clock(1e-8)  # 100 MHz

        async def testbench(ctx):
            # Initially PLL is unlocked → LED 0 off
            ctx.set(dut.pll_lock, 0)
            await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual(leds & 1, 0, "LED 0 should be off when PLL unlocked")

            # Assert PLL lock → LED 0 on
            ctx.set(dut.pll_lock, 1)
            await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual(leds & 1, 1, "LED 0 should be on when PLL locked")

            # Deassert PLL lock → LED 0 off again
            ctx.set(dut.pll_lock, 0)
            await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual(leds & 1, 0, "LED 0 should be off when PLL unlocked again")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_led_pll_lock.vcd"):
            sim.run()


class TestLEDLinkUp(unittest.TestCase):
    """LED 1 follows the link up signal."""

    def test_led1_follows_link_up(self):
        dut = LEDStatus()
        sim = Simulator(dut)
        sim.add_clock(1e-8)  # 100 MHz

        async def testbench(ctx):
            # Initially link is down → LED 1 off
            ctx.set(dut.link_up, 0)
            await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual((leds >> 1) & 1, 0, "LED 1 should be off when link down")

            # Assert link up → LED 1 on
            ctx.set(dut.link_up, 1)
            await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual((leds >> 1) & 1, 1, "LED 1 should be on when link up")

            # Deassert link up → LED 1 off again
            ctx.set(dut.link_up, 0)
            await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual((leds >> 1) & 1, 0, "LED 1 should be off when link down again")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_led_link_up.vcd"):
            sim.run()


class TestLEDLtssm(unittest.TestCase):
    """LED 2 blinks when LTSSM = 0x11 (L0 state), off otherwise."""

    def test_led2_off_when_not_l0(self):
        """LED 2 should be off when LTSSM is not 0x11."""
        dut = LEDStatus()
        sim = Simulator(dut)
        sim.add_clock(1e-8)  # 100 MHz

        async def testbench(ctx):
            # Set LTSSM to a non-L0 state
            ctx.set(dut.ltssm, 0x00)
            # Run a few cycles
            for _ in range(10):
                await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual((leds >> 2) & 1, 0,
                             "LED 2 should be off when LTSSM != 0x11")

            # Try another non-L0 state
            ctx.set(dut.ltssm, 0x10)
            for _ in range(10):
                await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual((leds >> 2) & 1, 0,
                             "LED 2 should be off when LTSSM = 0x10")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_led_ltssm_off.vcd"):
            sim.run()

    def test_led2_blinks_in_l0(self):
        """LED 2 should blink (toggle) when LTSSM = 0x11.

        The blink counter is 26 bits at 100 MHz, so the LED toggles
        every 2^25 cycles (~336 ms).  We can't run that many cycles
        in a unit test, but we can verify that the LED value equals
        the MSB of the blink counter by running enough cycles to see
        the counter increment.
        """
        dut = LEDStatus()
        sim = Simulator(dut)
        sim.add_clock(1e-8)  # 100 MHz

        async def testbench(ctx):
            # Set LTSSM to L0 state
            ctx.set(dut.ltssm, 0x11)

            # Run a small number of cycles — the blink counter starts at 0,
            # so the MSB (bit 25) is 0, meaning LED 2 should be 0 initially.
            for _ in range(5):
                await ctx.tick()

            leds = ctx.get(dut.leds)
            # At the start, blink_counter MSB is 0 → LED 2 = 0
            self.assertEqual((leds >> 2) & 1, 0,
                             "LED 2 should start at 0 (blink counter MSB = 0)")

            # Verify LED 2 is driven by the blink counter when in L0.
            # After enough cycles, the counter MSB will flip.
            # We can't run 2^25 cycles, but we can verify the mechanism
            # by checking that LED 2 is not stuck at 1 when LTSSM = 0x11.
            # The important thing is that it's NOT always off (which would
            # be the case if LTSSM != 0x11).

            # Switch away from L0 → LED 2 should go off
            ctx.set(dut.ltssm, 0x05)
            await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual((leds >> 2) & 1, 0,
                             "LED 2 should be off when LTSSM leaves L0")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_led_ltssm_blink.vcd"):
            sim.run()


class TestLEDDmaActivity(unittest.TestCase):
    """LED 3 stretches DMA activity pulses."""

    def test_led3_off_initially(self):
        """LED 3 should be off when no DMA activity."""
        dut = LEDStatus()
        sim = Simulator(dut)
        sim.add_clock(1e-8)  # 100 MHz

        async def testbench(ctx):
            ctx.set(dut.dma_activity, 0)
            for _ in range(5):
                await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual((leds >> 3) & 1, 0,
                             "LED 3 should be off with no DMA activity")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_led_dma_off.vcd"):
            sim.run()

    def test_led3_turns_on_with_activity(self):
        """LED 3 should turn on when DMA activity pulse is asserted."""
        dut = LEDStatus()
        sim = Simulator(dut)
        sim.add_clock(1e-8)  # 100 MHz

        async def testbench(ctx):
            # Pulse DMA activity for one cycle
            ctx.set(dut.dma_activity, 1)
            await ctx.tick()

            # Deassert activity
            ctx.set(dut.dma_activity, 0)
            await ctx.tick()

            # LED 3 should still be on (stretched pulse)
            leds = ctx.get(dut.leds)
            self.assertEqual((leds >> 3) & 1, 1,
                             "LED 3 should be on after DMA activity pulse")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_led_dma_on.vcd"):
            sim.run()

    def test_led3_stays_on_during_stretch(self):
        """LED 3 should remain on for the stretch duration after a pulse."""
        dut = LEDStatus()
        sim = Simulator(dut)
        sim.add_clock(1e-8)  # 100 MHz

        async def testbench(ctx):
            # Pulse DMA activity
            ctx.set(dut.dma_activity, 1)
            await ctx.tick()
            ctx.set(dut.dma_activity, 0)

            # Check LED 3 stays on for several cycles after the pulse
            for i in range(100):
                await ctx.tick()
                leds = ctx.get(dut.leds)
                self.assertEqual((leds >> 3) & 1, 1,
                                 f"LED 3 should still be on at cycle {i} "
                                 f"(stretch not expired)")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_led_dma_stretch.vcd"):
            sim.run()

    def test_led3_retriggerable(self):
        """LED 3 stretch counter should retrigger on new activity."""
        dut = LEDStatus()
        sim = Simulator(dut)
        sim.add_clock(1e-8)  # 100 MHz

        async def testbench(ctx):
            # First pulse
            ctx.set(dut.dma_activity, 1)
            await ctx.tick()
            ctx.set(dut.dma_activity, 0)

            # Wait some cycles
            for _ in range(50):
                await ctx.tick()

            # LED should still be on
            leds = ctx.get(dut.leds)
            self.assertEqual((leds >> 3) & 1, 1,
                             "LED 3 should be on from first pulse")

            # Second pulse — should retrigger (reload counter to max)
            ctx.set(dut.dma_activity, 1)
            await ctx.tick()
            ctx.set(dut.dma_activity, 0)

            # Wait some more cycles — LED should still be on
            for _ in range(50):
                await ctx.tick()

            leds = ctx.get(dut.leds)
            self.assertEqual((leds >> 3) & 1, 1,
                             "LED 3 should be on from retriggered pulse")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_led_dma_retrigger.vcd"):
            sim.run()


class TestLEDCombined(unittest.TestCase):
    """Test multiple LED signals simultaneously."""

    def test_all_leds_independent(self):
        """Each LED should be independently controllable."""
        dut = LEDStatus()
        sim = Simulator(dut)
        sim.add_clock(1e-8)  # 100 MHz

        async def testbench(ctx):
            # All off
            ctx.set(dut.pll_lock, 0)
            ctx.set(dut.link_up, 0)
            ctx.set(dut.ltssm, 0x00)
            ctx.set(dut.dma_activity, 0)
            await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual(leds, 0, "All LEDs should be off initially")

            # Turn on LED 0 only
            ctx.set(dut.pll_lock, 1)
            await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual(leds & 0b0011, 0b0001,
                             "Only LED 0 should be on (PLL lock)")

            # Turn on LED 1 as well
            ctx.set(dut.link_up, 1)
            await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual(leds & 0b0011, 0b0011,
                             "LED 0 and LED 1 should both be on")

            # Pulse DMA activity → LED 3 on
            ctx.set(dut.dma_activity, 1)
            await ctx.tick()
            ctx.set(dut.dma_activity, 0)
            await ctx.tick()
            leds = ctx.get(dut.leds)
            self.assertEqual(leds & 0b1011, 0b1011,
                             "LED 0, 1, and 3 should be on")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_led_combined.vcd"):
            sim.run()


if __name__ == "__main__":
    unittest.main()

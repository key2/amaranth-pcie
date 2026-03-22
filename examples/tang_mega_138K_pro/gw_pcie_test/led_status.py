"""LED status indicator for PCIe link state.

Drives 4 status LEDs from PCIe state signals:

- **LED 0**: PLL locked (steady on when locked)
- **LED 1**: PCIe link up (steady on when link is up)
- **LED 2**: LTSSM state indicator (blinks when in L0 state = 0x11)
- **LED 3**: Activity indicator (toggles on DMA activity)
"""

from amaranth import *

__all__ = ["LEDStatus"]


class LEDStatus(Elaboratable):
    """Drive 4 status LEDs from PCIe state signals.

    Parameters
    ----------
    None

    Attributes
    ----------
    pll_lock : :class:`Signal`, in
        PLL lock status (active high).
    link_up : :class:`Signal`, in
        PCIe link-up status (active high).
    ltssm : :class:`Signal`, in
        5-bit LTSSM state from the PHY.
    dma_activity : :class:`Signal`, in
        Pulse high on DMA activity (read or write IRQ).
    leds : :class:`Signal`, out
        4-bit LED output vector.
    """

    def __init__(self):
        self.pll_lock = Signal()
        self.link_up = Signal()
        self.ltssm = Signal(5)
        self.dma_activity = Signal()
        self.leds = Signal(4)

    def elaborate(self, platform):
        m = Module()

        # LED 0: PLL lock
        m.d.comb += self.leds[0].eq(self.pll_lock)

        # LED 1: Link up
        m.d.comb += self.leds[1].eq(self.link_up)

        # LED 2: LTSSM L0 state (0x11) - blink at ~1 Hz
        blink_counter = Signal(26)  # ~1 Hz at 100 MHz
        m.d.sync += blink_counter.eq(blink_counter + 1)
        with m.If(self.ltssm == 0x11):
            m.d.comb += self.leds[2].eq(blink_counter[-1])
        with m.Else():
            m.d.comb += self.leds[2].eq(0)

        # LED 3: DMA activity (stretch pulse)
        activity_counter = Signal(24)  # ~167ms stretch at 100 MHz
        with m.If(self.dma_activity):
            m.d.sync += activity_counter.eq((1 << 24) - 1)
        with m.Elif(activity_counter != 0):
            m.d.sync += activity_counter.eq(activity_counter - 1)
        m.d.comb += self.leds[3].eq(activity_counter != 0)

        return m

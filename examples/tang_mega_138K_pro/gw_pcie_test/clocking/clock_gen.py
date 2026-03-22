"""Gowin GW5AST clock generation for PCIe.

Wraps the Gowin PLL and CLKDIV2 primitives to produce the clock tree
needed by the PCIe subsystem:

- **Input**: 50 MHz board oscillator
- **PLL**: 50 MHz → VCO 800 MHz → CLKOUT0 100 MHz, CLKOUT1 200 MHz
- **CLKDIV2**: 200 MHz → 100 MHz (TLP clock)
- **PLL_INIT FSM**: Gowin-required calibration sequence for GW5AST PLL

The PLL_INIT FSM is translated from the Gowin-provided Verilog reference
(``pll_init.v``) into Amaranth HDL.  It iterates through a ROM of
ICP/LPF calibration values, toggling the PLL reset between each step
and sampling the LOCK signal to converge on optimal loop-filter settings.

Clock domain created:

- ``pcie`` — 100 MHz TLP clock, reset deasserted when PLL is locked.
"""

from amaranth import *
from amaranth.hdl import *

__all__ = ["GowinClockGen"]


# ---------------------------------------------------------------------------
# PLL_INIT calibration ROM helpers
# ---------------------------------------------------------------------------

def _build_rom(multi_fac: int) -> list[int]:
    """Build the 16-entry calibration ROM identical to Gowin ``pll_init.v``.

    Each 16-bit entry encodes:
      - ``[5:0]``  — ICPSEL value
      - ``[10:8]`` — LPFRES value
      - ``[12]``   — valid flag (1 = keep stepping, 0 = last group done)

    The ROM is split into two groups (entries 0–6 and 7–11) selected by
    the lock-pattern decoder.  Entries 12–15 are unused (zero).

    Parameters
    ----------
    multi_fac : int
        PLL multiplication factor (``MDIV_SEL``).
    """
    rom = [0] * 16

    # Group A (entries 0–6)
    rom[0] = 0x1400  # step 1 — always the same

    if multi_fac > 34:
        rom[1] = 0x1401
        rom[2] = 0x1501
        rom[3] = 0x1503
        rom[4] = 0x1507
        rom[5] = 0x0605
    elif multi_fac > 16:
        rom[1] = 0x1400
        rom[2] = 0x1500
        rom[3] = 0x1501
        rom[4] = 0x1503
        rom[5] = 0x0602
    else:
        rom[1] = 0x1400
        rom[2] = 0x1500
        rom[3] = 0x1500
        rom[4] = 0x1501
        rom[5] = 0x0601

    rom[6] = 0x0000  # terminator

    # Group B (entries 7–11) — "half-step" refinement
    if multi_fac > 34:
        rom[7]  = 0x1402
        rom[8]  = 0x1502
        rom[9]  = 0x1504
        rom[10] = 0x1603
    elif multi_fac > 16:
        rom[7]  = 0x1401
        rom[8]  = 0x1501
        rom[9]  = 0x1502
        rom[10] = 0x1601
    else:
        rom[7]  = 0x1400
        rom[8]  = 0x1500
        rom[9]  = 0x1501
        rom[10] = 0x1600

    rom[11] = 0x1400  # step 1.5

    return rom


# ---------------------------------------------------------------------------
# GowinClockGen
# ---------------------------------------------------------------------------

class GowinClockGen(Elaboratable):
    """Gowin GW5AST clock generator for PCIe.

    Instantiates the Gowin ``PLL`` hard primitive with the PLL_INIT
    calibration FSM and a ``CLKDIV2`` divider to produce the 100 MHz
    TLP clock from a 50 MHz board oscillator.

    Parameters
    ----------
    clk50 : :class:`Signal`
        50 MHz input clock from the board oscillator.
    multi_fac : int
        PLL multiplication factor (default 16 for 50 MHz × 16 = 800 MHz VCO).
    clk_period_ns : int
        Input clock period in nanoseconds (default 20 for 50 MHz).

    Attributes
    ----------
    pll_lock : :class:`Signal`, out
        Asserted when the PLL is locked and calibration is complete.
    clk_100 : :class:`Signal`, out
        100 MHz TLP clock (CLKDIV2 output).
    clk_200 : :class:`Signal`, out
        200 MHz clock (PLL CLKOUT1).
    """

    def __init__(self, clk50, *, multi_fac=16, clk_period_ns=20):
        self.clk50 = clk50
        self.multi_fac = multi_fac
        self.clk_period_ns = clk_period_ns

        # Public outputs
        self.pll_lock = Signal(name="pll_lock")
        self.clk_100  = Signal(name="clk_100")
        self.clk_200  = Signal(name="clk_200")

    def elaborate(self, platform):
        m = Module()

        # -- Internal signals -----------------------------------------------
        pll_clkout0 = Signal(name="pll_clkout0")   # 100 MHz from PLL
        pll_clkout1 = Signal(name="pll_clkout1")   # 200 MHz from PLL
        pll_lock_raw = Signal(name="pll_lock_raw")  # raw LOCK from PLL
        pll_clkfbout = Signal(name="pll_clkfbout")

        # PLL_INIT → PLL control signals
        pll_reset   = Signal(name="pll_reset")      # reset driven by FSM
        icpsel      = Signal(6, name="icpsel")
        lpfres      = Signal(3, name="lpfres")

        # ===================================================================
        # PLL Instance (Gowin PLL hard primitive)
        # ===================================================================
        #
        # Configuration:
        #   FCLKIN   = 50 MHz
        #   IDIV_SEL = 0  → input divider  = 1  → Fpfd = 50 MHz
        #   MDIV_SEL = 16 → VCO multiplier = 16 → Fvco = 800 MHz
        #   FBDIV_SEL= 0  → feedback div   = 1
        #   ODIV0_SEL= 8  → CLKOUT0 = 800/8 = 100 MHz
        #   ODIV1_SEL= 4  → CLKOUT1 = 800/4 = 200 MHz
        #   Internal feedback (CLKFB_SEL = "INTERNAL")
        #   Dynamic ICP/LPF selection enabled for PLL_INIT calibration
        #
        gw_gnd = Const(0, 1)
        gw_vcc = Const(1, 1)

        m.submodules.pll = Instance("PLL",
            # -- Outputs --
            o_LOCK    = pll_lock_raw,
            o_CLKOUT0 = pll_clkout0,
            o_CLKOUT1 = pll_clkout1,
            o_CLKOUT2 = Signal(name="_pll_clkout2"),
            o_CLKOUT3 = Signal(name="_pll_clkout3"),
            o_CLKOUT4 = Signal(name="_pll_clkout4"),
            o_CLKOUT5 = Signal(name="_pll_clkout5"),
            o_CLKOUT6 = Signal(name="_pll_clkout6"),
            o_CLKFBOUT = pll_clkfbout,

            # -- Inputs --
            i_CLKIN   = self.clk50,
            i_CLKFB   = gw_gnd,
            i_RESET   = pll_reset,
            i_PLLPWD  = gw_gnd,
            i_RESET_I = gw_gnd,
            i_RESET_O = gw_gnd,

            # Dynamic divider selects (active when DYN_*_SEL = "TRUE")
            i_FBDSEL       = Const(0, 6),
            i_IDSEL        = Const(0, 6),
            i_MDSEL        = Const(0, 7),
            i_MDSEL_FRAC   = Const(0, 3),
            i_ODSEL0       = Const(0, 7),
            i_ODSEL0_FRAC  = Const(0, 3),
            i_ODSEL1       = Const(0, 7),
            i_ODSEL2       = Const(0, 7),
            i_ODSEL3       = Const(0, 7),
            i_ODSEL4       = Const(0, 7),
            i_ODSEL5       = Const(0, 7),
            i_ODSEL6       = Const(0, 7),

            # Duty cycle / delay
            i_DT0 = Const(0, 4),
            i_DT1 = Const(0, 4),
            i_DT2 = Const(0, 4),
            i_DT3 = Const(0, 4),

            # Loop filter — driven by PLL_INIT FSM
            i_ICPSEL = icpsel,
            i_LPFRES = lpfres,
            i_LPFCAP = Const(0, 2),

            # Phase shift (unused)
            i_PSSEL  = Const(0, 3),
            i_PSDIR  = gw_gnd,
            i_PSPULSE = gw_gnd,

            # Clock output enables
            i_ENCLK0 = gw_vcc,
            i_ENCLK1 = gw_vcc,
            i_ENCLK2 = gw_gnd,
            i_ENCLK3 = gw_gnd,
            i_ENCLK4 = gw_gnd,
            i_ENCLK5 = gw_gnd,
            i_ENCLK6 = gw_gnd,

            # Spread spectrum (disabled)
            i_SSCPOL       = gw_gnd,
            i_SSCON        = gw_gnd,
            i_SSCMDSEL     = Const(0, 7),
            i_SSCMDSEL_FRAC = Const(0, 3),

            # -- Parameters --
            p_FCLKIN          = "50",
            p_IDIV_SEL        = 0,
            p_FBDIV_SEL       = 0,
            p_MDIV_SEL        = 16,
            p_MDIV_FRAC_SEL   = 0,
            p_ODIV0_SEL       = 8,
            p_ODIV0_FRAC_SEL  = 0,
            p_ODIV1_SEL       = 4,
            p_ODIV2_SEL       = 8,
            p_ODIV3_SEL       = 8,
            p_ODIV4_SEL       = 8,
            p_ODIV5_SEL       = 8,
            p_ODIV6_SEL       = 8,
            p_CLKOUT0_EN      = "TRUE",
            p_CLKOUT1_EN      = "TRUE",
            p_CLKOUT2_EN      = "FALSE",
            p_CLKOUT3_EN      = "FALSE",
            p_CLKOUT4_EN      = "FALSE",
            p_CLKOUT5_EN      = "FALSE",
            p_CLKOUT6_EN      = "FALSE",
            p_CLKFB_SEL       = "INTERNAL",
            p_CLKOUT0_DT_DIR  = 1,
            p_CLKOUT1_DT_DIR  = 1,
            p_CLKOUT2_DT_DIR  = 1,
            p_CLKOUT3_DT_DIR  = 1,
            p_CLKOUT0_DT_STEP = 0,
            p_CLKOUT1_DT_STEP = 0,
            p_CLKOUT2_DT_STEP = 0,
            p_CLKOUT3_DT_STEP = 0,
            p_CLK0_IN_SEL     = 0,
            p_CLK0_OUT_SEL    = 0,
            p_CLK1_IN_SEL     = 0,
            p_CLK1_OUT_SEL    = 0,
            p_CLK2_IN_SEL     = 0,
            p_CLK2_OUT_SEL    = 0,
            p_CLK3_IN_SEL     = 0,
            p_CLK3_OUT_SEL    = 0,
            p_CLK4_IN_SEL     = 0,
            p_CLK4_OUT_SEL    = 0,
            p_CLK5_IN_SEL     = 0,
            p_CLK5_OUT_SEL    = 0,
            p_CLK6_IN_SEL     = 0,
            p_CLK6_OUT_SEL    = 0,
            p_DYN_DPA_EN      = "FALSE",
            p_CLKOUT0_PE_COARSE = 0,
            p_CLKOUT0_PE_FINE   = 0,
            p_CLKOUT1_PE_COARSE = 0,
            p_CLKOUT1_PE_FINE   = 0,
            p_CLKOUT2_PE_COARSE = 0,
            p_CLKOUT2_PE_FINE   = 0,
            p_CLKOUT3_PE_COARSE = 0,
            p_CLKOUT3_PE_FINE   = 0,
            p_CLKOUT4_PE_COARSE = 0,
            p_CLKOUT4_PE_FINE   = 0,
            p_CLKOUT5_PE_COARSE = 0,
            p_CLKOUT5_PE_FINE   = 0,
            p_CLKOUT6_PE_COARSE = 0,
            p_CLKOUT6_PE_FINE   = 0,
            p_DYN_PE0_SEL     = "FALSE",
            p_DYN_PE1_SEL     = "FALSE",
            p_DYN_PE2_SEL     = "FALSE",
            p_DYN_PE3_SEL     = "FALSE",
            p_DYN_PE4_SEL     = "FALSE",
            p_DYN_PE5_SEL     = "FALSE",
            p_DYN_PE6_SEL     = "FALSE",
            p_DE0_EN          = "FALSE",
            p_DE1_EN          = "FALSE",
            p_DE2_EN          = "FALSE",
            p_DE3_EN          = "FALSE",
            p_DE4_EN          = "FALSE",
            p_DE5_EN          = "FALSE",
            p_DE6_EN          = "FALSE",
            p_RESET_I_EN      = "FALSE",
            p_RESET_O_EN      = "FALSE",
            p_ICP_SEL         = 0b111111,
            p_LPF_RES         = 0b111,
            p_LPF_CAP         = 0b00,
            p_SSC_EN          = "FALSE",
            # Dynamic ICP/LPF enabled for PLL_INIT calibration
            p_DYN_ICP_SEL     = "TRUE",
            p_DYN_LPF_SEL     = "TRUE",
            # All other dynamic selects disabled (static dividers)
            p_DYN_IDIV_SEL    = "FALSE",
            p_DYN_FBDIV_SEL   = "FALSE",
            p_DYN_MDIV_SEL    = "FALSE",
            p_DYN_ODIV0_SEL   = "FALSE",
            p_DYN_ODIV1_SEL   = "FALSE",
            p_DYN_ODIV2_SEL   = "FALSE",
            p_DYN_ODIV3_SEL   = "FALSE",
            p_DYN_ODIV4_SEL   = "FALSE",
            p_DYN_ODIV5_SEL   = "FALSE",
            p_DYN_ODIV6_SEL   = "FALSE",
            p_DYN_DT0_SEL     = "FALSE",
            p_DYN_DT1_SEL     = "FALSE",
            p_DYN_DT2_SEL     = "FALSE",
            p_DYN_DT3_SEL     = "FALSE",
        )

        # ===================================================================
        # PLL_INIT FSM (calibration sequence)
        # ===================================================================
        #
        # Translated from Gowin pll_init.v.  The FSM iterates through a
        # ROM of ICP/LPF calibration values.  At each step it:
        #   1. Asserts PLL reset
        #   2. Loads the next ROM entry (ICP + LPF values)
        #   3. Releases reset and waits for lock (with timeout)
        #   4. Samples the LOCK signal
        #   5. If the ROM entry's valid bit is set, advances to next entry
        #   6. If valid bit is clear (end of group), uses the lock-pattern
        #      decoder to jump to a refinement entry
        #   7. After the refinement pass, enters DONE state
        #
        # The FSM runs in the ``sync`` domain (50 MHz input clock).

        # Wait counter: 2 ms timeout at input clock frequency
        WAIT_TIME_NS = 2_000_000  # 2 ms in nanoseconds
        wait_max = (WAIT_TIME_NS + self.clk_period_ns - 1) // self.clk_period_ns
        wait_width = (wait_max + 1).bit_length()

        wait_cnt    = Signal(wait_width, name="pll_init_wait_cnt")
        wait_done   = Signal(name="pll_init_wait_done")
        m.d.comb += wait_done.eq(wait_cnt == wait_max)

        # ROM address and data register
        rom_addr    = Signal(4, name="pll_init_rom_addr")
        rom_data    = Signal(16, name="pll_init_rom_data")

        # Decode ROM fields
        rom_icp     = rom_data[0:6]    # ICPSEL[5:0]
        rom_lpf     = rom_data[8:11]   # LPFRES[2:0]
        rom_valid   = rom_data[12]     # valid flag

        # Lock history (one bit per ROM step, up to 8 steps)
        lock_sig    = Signal(8, name="pll_init_lock_sig")
        last_step   = Signal(name="pll_init_last_step")

        # Enable register (2-cycle startup delay)
        enable_sr   = Signal(2, name="pll_init_enable_sr", init=0)
        enable      = enable_sr[1]
        m.d.sync += enable_sr.eq(Cat(Const(1, 1), enable_sr[0]))

        # Build the calibration ROM as a constant Array lookup
        rom_values = _build_rom(self.multi_fac)
        rom_array = Array([Const(v, 16) for v in rom_values])

        # ROM read: combinational lookup from rom_addr via Array
        m.d.comb += rom_data.eq(rom_array[rom_addr])

        # Drive ICP/LPF outputs from ROM data register
        m.d.comb += [
            icpsel.eq(rom_icp),
            lpfres.eq(rom_lpf),
        ]

        # Lock-pattern decoder (combinational)
        # Maps the lock history pattern to a refinement ROM address.
        # Translated directly from the casex table in pll_init.v.
        rom_addr_vld = Signal(4, name="pll_init_rom_addr_vld")
        lock_bits = lock_sig[0:6]

        # Default
        m.d.comb += rom_addr_vld.eq(8)

        # Priority-encoded match (order matters — first match wins)
        # The Verilog uses casex with don't-cares; we replicate with
        # nested If/Elif matching the same priority order.
        with m.If(lock_bits == 0b111_111):
            m.d.comb += rom_addr_vld.eq(8)
        with m.Elif(lock_bits == 0b011_111):
            m.d.comb += rom_addr_vld.eq(8)
        with m.Elif(lock_bits[1:6] == 0b11111):
            # 6'b111_110
            m.d.comb += rom_addr_vld.eq(8)
        with m.Elif(lock_bits[2:6] == 0b1111):
            # 6'b111_10x
            m.d.comb += rom_addr_vld.eq(9)
        with m.Elif((lock_bits[0:5] == 0b11111) & (~lock_bits[5])):
            # 6'bx01_111 — bits[4:3]=01, bits[2:0]=111
            m.d.comb += rom_addr_vld.eq(7)
        with m.Elif(lock_bits[0:6] == 0b011_110):
            m.d.comb += rom_addr_vld.eq(8)
        with m.Elif(lock_bits[0:3] == 0b111):
            # 6'bxx0_111
            m.d.comb += rom_addr_vld.eq(1)
        with m.Elif(lock_bits[0:6] == 0b001_110):
            # x01_110 (simplified)
            m.d.comb += rom_addr_vld.eq(2)
        with m.Elif((lock_bits[1:6] == 0b01110) | (lock_bits[0:6] == 0b011_100)):
            # 6'b011_10x
            m.d.comb += rom_addr_vld.eq(3)
        with m.Elif(lock_bits[3:6] == 0b111):
            # 6'b111_0xx
            m.d.comb += rom_addr_vld.eq(4)
        with m.Elif(lock_bits[0:2] == 0b11):
            # 6'bxxx_011
            m.d.comb += rom_addr_vld.eq(1)
        with m.Elif((lock_bits[1:3] == 0b11) & (~lock_bits[3])):
            # 6'bxx0_110
            m.d.comb += rom_addr_vld.eq(7)
        with m.Elif(lock_bits[0:6] == 0b001_100):
            # x01_100
            m.d.comb += rom_addr_vld.eq(8)
        with m.Elif(lock_bits[0:6] == 0b011_000):
            m.d.comb += rom_addr_vld.eq(9)
        with m.Elif(lock_bits[0:6] == 0b110_000):
            m.d.comb += rom_addr_vld.eq(10)
        with m.Elif(lock_bits[0:1] == 0b1):
            # 6'bxxx_x01
            m.d.comb += rom_addr_vld.eq(0)
        with m.Elif(lock_bits[0:2] == 0b10):
            # 6'bxxx_010
            m.d.comb += rom_addr_vld.eq(1)
        with m.Elif(lock_bits[0:3] == 0b100):
            # 6'bxx0_100
            m.d.comb += rom_addr_vld.eq(2)
        with m.Elif(lock_bits[0:4] == 0b1000):
            # 6'bx01_000
            m.d.comb += rom_addr_vld.eq(3)
        with m.Elif(lock_bits[0:5] == 0b10000):
            # 6'b010_000
            m.d.comb += rom_addr_vld.eq(4)
        with m.Elif(lock_bits[0:6] == 0b100_000):
            m.d.comb += rom_addr_vld.eq(5)
        with m.Elif(lock_bits[0:6] == 0b000_000):
            m.d.comb += rom_addr_vld.eq(8)

        # FSM output: PLL reset and lock
        fsm_reset_pll = Signal(name="fsm_reset_pll", init=1)
        fsm_lock_out  = Signal(name="fsm_lock_out")

        m.d.comb += [
            pll_reset.eq(~enable | fsm_reset_pll),
            self.pll_lock.eq(fsm_lock_out),
        ]

        # -- PLL_INIT FSM ---------------------------------------------------
        with m.FSM(name="pll_init") as fsm:

            with m.State("IDLE"):
                m.d.sync += [
                    rom_addr.eq(0),
                    last_step.eq(0),
                    lock_sig.eq(0),
                    wait_cnt.eq(0),
                ]
                m.d.comb += [
                    fsm_reset_pll.eq(1),
                    fsm_lock_out.eq(0),
                ]
                with m.If(enable):
                    m.next = "LOAD"

            with m.State("LOAD"):
                # ROM data is available combinationally; advance to
                # APPLY on the next cycle so rom_data is stable.
                m.d.comb += [
                    fsm_reset_pll.eq(1),
                    fsm_lock_out.eq(0),
                ]
                m.next = "APPLY"

            with m.State("APPLY"):
                # ICP/LPF values are now on the PLL inputs.
                # If this is the refinement pass (last_step), go to DONE.
                m.d.comb += [
                    fsm_reset_pll.eq(1),
                    fsm_lock_out.eq(0),
                ]
                with m.If(last_step):
                    m.next = "DONE"
                with m.Else():
                    # Release reset and start waiting for lock
                    m.next = "WAIT_LOCK"

            with m.State("WAIT_LOCK"):
                # PLL reset released; wait for lock or timeout.
                m.d.comb += [
                    fsm_reset_pll.eq(0),
                    fsm_lock_out.eq(0),
                ]
                m.d.sync += wait_cnt.eq(wait_cnt + 1)
                with m.If(wait_done):
                    m.d.sync += wait_cnt.eq(0)
                    m.next = "SAMPLE"

            with m.State("SAMPLE"):
                # Sample the PLL LOCK signal into the lock history.
                m.d.comb += [
                    fsm_reset_pll.eq(0),
                    fsm_lock_out.eq(0),
                ]
                m.d.sync += lock_sig.bit_select(rom_addr, 1).eq(pll_lock_raw)
                m.next = "CHECK"

            with m.State("CHECK"):
                # Decide whether to advance, or jump to refinement.
                m.d.comb += [
                    fsm_reset_pll.eq(0),
                    fsm_lock_out.eq(0),
                ]
                with m.If(rom_valid):
                    # More entries in this group — advance ROM address
                    m.d.sync += rom_addr.eq(rom_addr + 1)
                    m.next = "LOAD"
                with m.Else():
                    # End of group — jump to refinement address
                    m.next = "REFINE"

            with m.State("REFINE"):
                # Load the refinement ROM address from the lock-pattern
                # decoder and mark this as the last pass.
                m.d.comb += [
                    fsm_reset_pll.eq(0),
                    fsm_lock_out.eq(0),
                ]
                m.d.sync += [
                    rom_addr.eq(rom_addr_vld),
                    last_step.eq(1),
                ]
                m.next = "LOAD"

            with m.State("DONE"):
                # Calibration complete.  Hold ICP/LPF values and pass
                # through the raw PLL lock signal.
                m.d.comb += [
                    fsm_reset_pll.eq(0),
                    fsm_lock_out.eq(pll_lock_raw),
                ]

        # ===================================================================
        # CLKDIV2 Instance (200 MHz → 100 MHz)
        # ===================================================================
        clkdiv2_out = Signal(name="clkdiv2_out")

        m.submodules.clkdiv2 = Instance("CLKDIV",
            # -- Outputs --
            o_CLKOUT = clkdiv2_out,
            # -- Inputs --
            i_HCLKIN = pll_clkout1,       # 200 MHz from PLL CLKOUT1
            i_RESETN = self.pll_lock,     # hold in reset until PLL locked
            i_CALIB  = Const(0, 1),       # no calibration
            # -- Parameters --
            p_DIV_MODE = "2",             # divide by 2
        )

        # Wire up output signals
        m.d.comb += [
            self.clk_200.eq(pll_clkout1),
            self.clk_100.eq(clkdiv2_out),
        ]

        # NOTE: The ``pcie`` clock domain is created by the top-level
        # module (PCIeDMALoopbackTop) using clk_100 and pll_lock.
        # This keeps domain definitions at the top level so that
        # Amaranth's domain propagation works correctly.

        return m

"""Tests for the Gowin GW5AST PCIe PHY wrapper.

Covers:
  1. GowinTLPAdapter simulation tests (RX/TX DWORD swap, valid expansion/
     compression, backpressure, BAR hit passthrough)
  2. GW5ASTPCIePHY construction tests (default construction, lane widths,
     MSI enable/disable, data widths, BAR size extraction, config hash
     determinism, capability queries)
  3. Credit decoding tests (credit register format)
"""

import sys
import os
import unittest
import hashlib
import json

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from amaranth import *
from amaranth.hdl import Shape
from amaranth.sim import Simulator

from amaranth_pcie.phy.gowin import GW5ASTPCIePHY, GowinTLPAdapter
from amaranth_pcie.phy.gowin_pcie_gen import PCIeConfig as GowinPCIeConfig, BARConfig
from amaranth_pcie.phy.common import (
    PCIePHY,
    PCIeConfig,
    PCIeCreditInterface,
    PCIeMSIInterface,
    PCIeConfigAccess,
)
from amaranth_pcie.common import get_bar_mask


# =====================================================================
# Helper: Wrapper to give GowinTLPAdapter a sync domain for simulation
# =====================================================================

class _AdapterWrapper(Elaboratable):
    """Wraps GowinTLPAdapter in a module with a sync domain for simulation."""

    def __init__(self, **kwargs):
        self.adapter = GowinTLPAdapter(**kwargs)

    def elaborate(self, platform):
        m = Module()
        m.submodules.adapter = self.adapter
        # Force sync domain creation with a dummy register
        dummy = Signal(name="sim_dummy")
        m.d.sync += dummy.eq(~dummy)
        return m


# =====================================================================
# Helper: default GowinPCIeConfig for construction tests
# =====================================================================

def _default_gowin_config(**overrides):
    """Create a GowinPCIeConfig with sensible defaults for testing."""
    kwargs = dict(
        gowin_dir="/tmp/fake_gowin",
        output_dir="/tmp/fake_output",
        device="GW5AST-138",
        device_version="C",
        vendor_id="22C2",
        device_id="1100",
        class_code="0580",
        revision="00",
        lane_width="X4",
        gen="gen3",
        msi_enable=True,
        max_payload=1024,
        tl_clk_freq=100,
        bars=[
            BARConfig(enabled=True, size_bytes=1024),
            BARConfig(enabled=True, size_bytes=2048),
            BARConfig(enabled=True, size_bytes=2048),
            BARConfig(enabled=False, size_bytes=2048),
            BARConfig(enabled=False, size_bytes=2048),
            BARConfig(enabled=False, size_bytes=2048),
        ],
    )
    kwargs.update(overrides)
    return GowinPCIeConfig(**kwargs)


def _make_phy(data_width=64, **config_overrides):
    """Create a GW5ASTPCIePHY with fake paths (no IP generation)."""
    cfg = _default_gowin_config(**config_overrides)
    return GW5ASTPCIePHY(
        data_width=data_width,
        gowin_config=cfg,
        gowin_path="/tmp/fake_gowin",
        ip_output_dir="/tmp/fake_output",
    )


def _make_adapter_sim(data_width=256, msi_enable=False):
    """Create a wrapped GowinTLPAdapter and Simulator for simulation tests."""
    wrapper = _AdapterWrapper(data_width=data_width, msi_enable=msi_enable)
    dut = wrapper.adapter
    sim = Simulator(wrapper)
    sim.add_clock(1e-6)
    return dut, sim


# =====================================================================
# 1. GowinTLPAdapter Simulation Tests
# =====================================================================

class TestGowinTLPAdapterRXDwordSwap(unittest.TestCase):
    """Test RX DWORD swap and valid expansion."""

    def test_rx_dword_swap_known_pattern(self):
        """Drive rx_data with a known 256-bit pattern, verify DWORDs are reversed."""
        dut, sim = _make_adapter_sim()

        # Build a known 256-bit pattern: DWORD7=0xAABBCCDD at [255:224],
        # DWORD0=0x11223344 at [31:0]
        # After swap, DWORD7 should appear at [31:0] in source.dat
        dwords = [
            0x11223344,  # DWORD0 at [31:0]   → after swap at [255:224]
            0x55667788,  # DWORD1 at [63:32]   → after swap at [223:192]
            0x99AABBCC,  # DWORD2 at [95:64]   → after swap at [191:160]
            0xDDEEFF00,  # DWORD3 at [127:96]  → after swap at [159:128]
            0x12345678,  # DWORD4 at [159:128] → after swap at [127:96]
            0x9ABCDEF0,  # DWORD5 at [191:160] → after swap at [95:64]
            0xFEDCBA98,  # DWORD6 at [223:192] → after swap at [63:32]
            0xAABBCCDD,  # DWORD7 at [255:224] → after swap at [31:0]
        ]
        rx_data_val = 0
        for i, dw in enumerate(dwords):
            rx_data_val |= (dw << (i * 32))

        # Expected after swap: DWORD order reversed
        expected_dwords = list(reversed(dwords))
        expected_dat = 0
        for i, dw in enumerate(expected_dwords):
            expected_dat |= (dw << (i * 32))

        async def testbench(ctx):
            ctx.set(dut.rx_data, rx_data_val)
            ctx.set(dut.rx_valid, 0xFF)
            ctx.set(dut.rx_sop, 1)
            ctx.set(dut.rx_eop, 0)
            ctx.set(dut.source.ready, 1)
            await ctx.tick()

            actual_dat = ctx.get(dut.source.payload.dat)
            self.assertEqual(actual_dat, expected_dat,
                             f"DWORD swap mismatch: got 0x{actual_dat:064X}, "
                             f"expected 0x{expected_dat:064X}")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_rx_dword_swap.vcd"):
            sim.run()

    def test_rx_valid_expansion(self):
        """Verify rx_valid[7:0] expands to 32-bit byte enables with reversal."""
        dut, sim = _make_adapter_sim()

        # rx_valid = 0b10000001 → bit7=1 (DWORD7), bit0=1 (DWORD0)
        # After reversal: bit7→be[0:4], bit0→be[28:32]
        # So be should have bits [3:0]=0xF and bits [31:28]=0xF
        rx_valid_val = 0b10000001

        async def testbench(ctx):
            ctx.set(dut.rx_data, 0)
            ctx.set(dut.rx_valid, rx_valid_val)
            ctx.set(dut.rx_sop, 0)
            ctx.set(dut.rx_eop, 0)
            ctx.set(dut.source.ready, 1)
            await ctx.tick()

            actual_be = ctx.get(dut.source.payload.be)
            # valid[7] → be[0:4] (reversed: index 7-7=0 → be[0*4:1*4])
            # valid[0] → be[28:32] (reversed: index 7-0=7 → be[7*4:8*4])
            expected_be = 0xF000000F
            self.assertEqual(actual_be, expected_be,
                             f"BE expansion mismatch: got 0x{actual_be:08X}, "
                             f"expected 0x{expected_be:08X}")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_rx_valid_expansion.vcd"):
            sim.run()

    def test_rx_valid_all_ones(self):
        """All valid bits set → all byte enables set."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            ctx.set(dut.rx_valid, 0xFF)
            ctx.set(dut.source.ready, 1)
            await ctx.tick()

            actual_be = ctx.get(dut.source.payload.be)
            self.assertEqual(actual_be, 0xFFFFFFFF)

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_rx_valid_all_ones.vcd"):
            sim.run()

    def test_rx_valid_all_zeros(self):
        """No valid bits → no byte enables, source.valid=0."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            ctx.set(dut.rx_valid, 0x00)
            ctx.set(dut.source.ready, 1)
            await ctx.tick()

            actual_be = ctx.get(dut.source.payload.be)
            actual_valid = ctx.get(dut.source.valid)
            self.assertEqual(actual_be, 0x00000000)
            self.assertEqual(actual_valid, 0)

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_rx_valid_all_zeros.vcd"):
            sim.run()

    def test_rx_sop_eop_passthrough(self):
        """Verify source.first = rx_sop, source.last = rx_eop."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            # Test SOP=1, EOP=0
            ctx.set(dut.rx_valid, 0xFF)
            ctx.set(dut.rx_sop, 1)
            ctx.set(dut.rx_eop, 0)
            ctx.set(dut.source.ready, 1)
            await ctx.tick()

            self.assertEqual(ctx.get(dut.source.first), 1)
            self.assertEqual(ctx.get(dut.source.last), 0)

            # Test SOP=0, EOP=1
            ctx.set(dut.rx_sop, 0)
            ctx.set(dut.rx_eop, 1)
            await ctx.tick()

            self.assertEqual(ctx.get(dut.source.first), 0)
            self.assertEqual(ctx.get(dut.source.last), 1)

            # Test SOP=1, EOP=1 (single-beat packet)
            ctx.set(dut.rx_sop, 1)
            ctx.set(dut.rx_eop, 1)
            await ctx.tick()

            self.assertEqual(ctx.get(dut.source.first), 1)
            self.assertEqual(ctx.get(dut.source.last), 1)

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_rx_sop_eop.vcd"):
            sim.run()

    def test_rx_source_valid_from_any_valid(self):
        """source.valid should be rx_valid.any()."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            # Single valid bit → source.valid=1
            ctx.set(dut.rx_valid, 0x01)
            ctx.set(dut.source.ready, 1)
            await ctx.tick()
            self.assertEqual(ctx.get(dut.source.valid), 1)

            # No valid bits → source.valid=0
            ctx.set(dut.rx_valid, 0x00)
            await ctx.tick()
            self.assertEqual(ctx.get(dut.source.valid), 0)

            # All valid bits → source.valid=1
            ctx.set(dut.rx_valid, 0xFF)
            await ctx.tick()
            self.assertEqual(ctx.get(dut.source.valid), 1)

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_rx_source_valid.vcd"):
            sim.run()


class TestGowinTLPAdapterTXDwordSwap(unittest.TestCase):
    """Test TX DWORD swap and valid compression."""

    def test_tx_dword_swap_known_pattern(self):
        """Drive sink.dat with a known pattern, verify tx_data has DWORDs reversed."""
        dut, sim = _make_adapter_sim()

        # Input DWORDs in sink.dat
        dwords = [
            0xAABBCCDD,  # DWORD0 at [31:0]   → after swap at [255:224]
            0x11223344,  # DWORD1 at [63:32]   → after swap at [223:192]
            0x55667788,  # DWORD2 at [95:64]   → after swap at [191:160]
            0x99AABBCC,  # DWORD3 at [127:96]  → after swap at [159:128]
            0xDDEEFF00,  # DWORD4 at [159:128] → after swap at [127:96]
            0x12345678,  # DWORD5 at [191:160] → after swap at [95:64]
            0x9ABCDEF0,  # DWORD6 at [223:192] → after swap at [63:32]
            0xFEDCBA98,  # DWORD7 at [255:224] → after swap at [31:0]
        ]
        sink_dat_val = 0
        for i, dw in enumerate(dwords):
            sink_dat_val |= (dw << (i * 32))

        # Expected: reversed DWORD order
        expected_dwords = list(reversed(dwords))
        expected_tx_data = 0
        for i, dw in enumerate(expected_dwords):
            expected_tx_data |= (dw << (i * 32))

        async def testbench(ctx):
            ctx.set(dut.sink.payload.dat, sink_dat_val)
            ctx.set(dut.sink.payload.be, 0xFFFFFFFF)
            ctx.set(dut.sink.valid, 1)
            ctx.set(dut.sink.first, 1)
            ctx.set(dut.sink.last, 0)
            ctx.set(dut.tx_wait, 0)
            await ctx.tick()

            actual_tx_data = ctx.get(dut.tx_data)
            self.assertEqual(actual_tx_data, expected_tx_data,
                             f"TX DWORD swap mismatch: got 0x{actual_tx_data:064X}, "
                             f"expected 0x{expected_tx_data:064X}")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_tx_dword_swap.vcd"):
            sim.run()

    def test_tx_valid_compression(self):
        """Verify be[31:0] compresses to tx_valid[7:0] with reversal."""
        dut, sim = _make_adapter_sim()

        # be = 0xF000000F → DWORD0 (be[3:0]=0xF) and DWORD7 (be[31:28]=0xF)
        # After reversal: DWORD0 → tx_valid[7], DWORD7 → tx_valid[0]
        be_val = 0xF000000F

        async def testbench(ctx):
            ctx.set(dut.sink.payload.dat, 0)
            ctx.set(dut.sink.payload.be, be_val)
            ctx.set(dut.sink.valid, 1)
            ctx.set(dut.sink.first, 0)
            ctx.set(dut.sink.last, 0)
            ctx.set(dut.tx_wait, 0)
            await ctx.tick()

            actual_valid = ctx.get(dut.tx_valid)
            # DWORD0 (be[3:0]=0xF) → tx_valid[7-0]=tx_valid[7]=1
            # DWORD7 (be[31:28]=0xF) → tx_valid[7-7]=tx_valid[0]=1
            expected_valid = 0b10000001
            self.assertEqual(actual_valid, expected_valid,
                             f"TX valid compression mismatch: got 0b{actual_valid:08b}, "
                             f"expected 0b{expected_valid:08b}")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_tx_valid_compression.vcd"):
            sim.run()

    def test_tx_valid_all_ones(self):
        """All byte enables → all valid bits."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            ctx.set(dut.sink.payload.be, 0xFFFFFFFF)
            ctx.set(dut.sink.valid, 1)
            ctx.set(dut.tx_wait, 0)
            await ctx.tick()

            actual_valid = ctx.get(dut.tx_valid)
            self.assertEqual(actual_valid, 0xFF)

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_tx_valid_all_ones.vcd"):
            sim.run()

    def test_tx_valid_zero_when_sink_not_valid(self):
        """When sink.valid=0, tx_valid should be 0 regardless of be."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            ctx.set(dut.sink.payload.be, 0xFFFFFFFF)
            ctx.set(dut.sink.valid, 0)
            ctx.set(dut.tx_wait, 0)
            await ctx.tick()

            actual_valid = ctx.get(dut.tx_valid)
            self.assertEqual(actual_valid, 0x00)

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_tx_valid_zero.vcd"):
            sim.run()

    def test_tx_sop_eop_gating(self):
        """Verify tx_sop = sink.first & sink.valid, tx_eop = sink.last & sink.valid."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            ctx.set(dut.tx_wait, 0)

            # first=1, valid=1 → tx_sop=1
            ctx.set(dut.sink.first, 1)
            ctx.set(dut.sink.last, 0)
            ctx.set(dut.sink.valid, 1)
            await ctx.tick()
            self.assertEqual(ctx.get(dut.tx_sop), 1)
            self.assertEqual(ctx.get(dut.tx_eop), 0)

            # first=1, valid=0 → tx_sop=0 (gated by valid)
            ctx.set(dut.sink.valid, 0)
            await ctx.tick()
            self.assertEqual(ctx.get(dut.tx_sop), 0)
            self.assertEqual(ctx.get(dut.tx_eop), 0)

            # last=1, valid=1 → tx_eop=1
            ctx.set(dut.sink.first, 0)
            ctx.set(dut.sink.last, 1)
            ctx.set(dut.sink.valid, 1)
            await ctx.tick()
            self.assertEqual(ctx.get(dut.tx_sop), 0)
            self.assertEqual(ctx.get(dut.tx_eop), 1)

            # last=1, valid=0 → tx_eop=0 (gated by valid)
            ctx.set(dut.sink.valid, 0)
            await ctx.tick()
            self.assertEqual(ctx.get(dut.tx_sop), 0)
            self.assertEqual(ctx.get(dut.tx_eop), 0)

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_tx_sop_eop.vcd"):
            sim.run()

    def test_tx_partial_be_compression(self):
        """Partial byte enables: any bit in a 4-bit group → valid=1 for that DWORD."""
        dut, sim = _make_adapter_sim()

        # be = 0x00000001 → only bit 0 set in DWORD0 group
        # DWORD0 → tx_valid[7] (after reversal)
        be_val = 0x00000001

        async def testbench(ctx):
            ctx.set(dut.sink.payload.be, be_val)
            ctx.set(dut.sink.valid, 1)
            ctx.set(dut.tx_wait, 0)
            await ctx.tick()

            actual_valid = ctx.get(dut.tx_valid)
            # Only DWORD0 has any be bits → tx_valid[7]=1
            expected_valid = 0b10000000
            self.assertEqual(actual_valid, expected_valid,
                             f"Partial BE compression: got 0b{actual_valid:08b}, "
                             f"expected 0b{expected_valid:08b}")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_tx_partial_be.vcd"):
            sim.run()


class TestGowinTLPAdapterRXBackpressure(unittest.TestCase):
    """Test RX backpressure: rx_wait = ~source.ready."""

    def test_rx_backpressure_not_ready(self):
        """source.ready=0 → rx_wait=1."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            ctx.set(dut.source.ready, 0)
            await ctx.tick()
            self.assertEqual(ctx.get(dut.rx_wait), 1)

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_rx_bp_not_ready.vcd"):
            sim.run()

    def test_rx_backpressure_ready(self):
        """source.ready=1 → rx_wait=0."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            ctx.set(dut.source.ready, 1)
            await ctx.tick()
            self.assertEqual(ctx.get(dut.rx_wait), 0)

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_rx_bp_ready.vcd"):
            sim.run()


class TestGowinTLPAdapterTXBackpressure(unittest.TestCase):
    """Test TX backpressure: sink.ready = ~tx_wait."""

    def test_tx_backpressure_wait(self):
        """tx_wait=1 → sink.ready=0."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            ctx.set(dut.tx_wait, 1)
            await ctx.tick()
            self.assertEqual(ctx.get(dut.sink.ready), 0)

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_tx_bp_wait.vcd"):
            sim.run()

    def test_tx_backpressure_no_wait(self):
        """tx_wait=0 → sink.ready=1."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            ctx.set(dut.tx_wait, 0)
            await ctx.tick()
            self.assertEqual(ctx.get(dut.sink.ready), 1)

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_tx_bp_no_wait.vcd"):
            sim.run()


class TestGowinTLPAdapterBARHit(unittest.TestCase):
    """Test BAR hit passthrough."""

    def test_bar_hit_passthrough(self):
        """Drive rx_bardec with various values, verify source.bar_hit matches."""
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            ctx.set(dut.source.ready, 1)

            for bar_val in [0b000001, 0b000010, 0b000100, 0b001000,
                            0b010000, 0b100000, 0b111111, 0b000000]:
                ctx.set(dut.rx_bardec, bar_val)
                ctx.set(dut.rx_valid, 0xFF)
                await ctx.tick()
                actual = ctx.get(dut.source.payload.bar_hit)
                self.assertEqual(actual, bar_val,
                                 f"BAR hit mismatch: got 0b{actual:06b}, "
                                 f"expected 0b{bar_val:06b}")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_bar_hit.vcd"):
            sim.run()


class TestGowinTLPAdapterElaboration(unittest.TestCase):
    """Smoke test: GowinTLPAdapter elaborates without errors."""

    def test_elaboration(self):
        """GowinTLPAdapter elaborates successfully via wrapper."""
        wrapper = _AdapterWrapper(data_width=256)
        sim = Simulator(wrapper)
        sim.add_clock(1e-6)
        sim.run()

    def test_elaboration_with_msi(self):
        """GowinTLPAdapter with msi_enable=True elaborates."""
        wrapper = _AdapterWrapper(data_width=256, msi_enable=True)
        sim = Simulator(wrapper)
        sim.add_clock(1e-6)
        sim.run()

    def test_elaboration_without_msi(self):
        """GowinTLPAdapter with msi_enable=False elaborates."""
        wrapper = _AdapterWrapper(data_width=256, msi_enable=False)
        sim = Simulator(wrapper)
        sim.add_clock(1e-6)
        sim.run()


class TestGowinTLPAdapterRXValidExpansionPatterns(unittest.TestCase):
    """Test various rx_valid patterns and their byte enable expansions."""

    def _run_valid_test(self, rx_valid_val, expected_be):
        dut, sim = _make_adapter_sim()

        async def testbench(ctx):
            ctx.set(dut.rx_valid, rx_valid_val)
            ctx.set(dut.source.ready, 1)
            await ctx.tick()
            actual_be = ctx.get(dut.source.payload.be)
            self.assertEqual(actual_be, expected_be,
                             f"rx_valid=0b{rx_valid_val:08b}: "
                             f"got be=0x{actual_be:08X}, expected 0x{expected_be:08X}")

        sim.add_testbench(testbench)
        with sim.write_vcd(f"test_gowin_rx_valid_{rx_valid_val:02x}.vcd"):
            sim.run()

    def test_single_dword7(self):
        """rx_valid=0x80 (bit7 only) → be[3:0]=0xF (after reversal)."""
        self._run_valid_test(0x80, 0x0000000F)

    def test_single_dword0(self):
        """rx_valid=0x01 (bit0 only) → be[31:28]=0xF (after reversal)."""
        self._run_valid_test(0x01, 0xF0000000)

    def test_lower_half(self):
        """rx_valid=0x0F (bits 3:0) → be[31:16]=0xFFFF (after reversal)."""
        self._run_valid_test(0x0F, 0xFFFF0000)

    def test_upper_half(self):
        """rx_valid=0xF0 (bits 7:4) → be[15:0]=0xFFFF (after reversal)."""
        self._run_valid_test(0xF0, 0x0000FFFF)

    def test_alternating(self):
        """rx_valid=0xAA (bits 7,5,3,1) → alternating DWORD enables."""
        # bit7→be[0:4], bit5→be[8:12], bit3→be[16:20], bit1→be[24:28]
        self._run_valid_test(0xAA, 0x0F0F0F0F)

    def test_alternating_inverse(self):
        """rx_valid=0x55 (bits 6,4,2,0) → alternating DWORD enables."""
        # bit6→be[4:8], bit4→be[12:16], bit2→be[20:24], bit0→be[28:32]
        self._run_valid_test(0x55, 0xF0F0F0F0)


# =====================================================================
# 2. GW5ASTPCIePHY Construction Tests
# =====================================================================

class TestGW5ASTPCIePHYConstruction(unittest.TestCase):
    """Test GW5ASTPCIePHY construction with various configurations."""

    def test_default_construction(self):
        """Create with default params, verify basic attributes."""
        phy = _make_phy(data_width=64)
        self.assertEqual(phy.data_width, 64)
        self.assertEqual(phy.endianness, "big")
        self.assertEqual(phy.bar0_size, 1024)
        self.assertEqual(phy.nlanes, 4)
        self.assertFalse(phy.shared_channel)
        self.assertEqual(phy.ltssm_width, 5)

    def test_is_pcie_phy_subclass(self):
        """GW5ASTPCIePHY inherits from PCIePHY."""
        phy = _make_phy()
        self.assertIsInstance(phy, PCIePHY)

    def test_has_config(self):
        """GW5ASTPCIePHY has a PCIeConfig instance."""
        phy = _make_phy()
        self.assertIsInstance(phy.config, PCIeConfig)

    def test_has_link_up(self):
        """GW5ASTPCIePHY has a link_up Signal."""
        phy = _make_phy()
        self.assertIsInstance(phy.link_up, Signal)

    def test_has_ltssm(self):
        """GW5ASTPCIePHY has a 5-bit ltssm Signal."""
        phy = _make_phy()
        self.assertIsInstance(phy.ltssm, Signal)
        self.assertEqual(Shape.cast(phy.ltssm.shape()).width, 5)


class TestGW5ASTPCIePHYLaneWidths(unittest.TestCase):
    """Test various lane width configurations."""

    def test_x1_lanes(self):
        """X1 config → nlanes=1."""
        phy = _make_phy(lane_width="X1")
        self.assertEqual(phy.nlanes, 1)

    def test_x2_lanes(self):
        """X2 config → nlanes=2."""
        phy = _make_phy(lane_width="X2")
        self.assertEqual(phy.nlanes, 2)

    def test_x4_lanes(self):
        """X4 config → nlanes=4."""
        phy = _make_phy(lane_width="X4")
        self.assertEqual(phy.nlanes, 4)


class TestGW5ASTPCIePHYMSI(unittest.TestCase):
    """Test MSI enable/disable configurations."""

    def test_msi_enabled(self):
        """msi_enable=True → msi_ext has extended signals."""
        phy = _make_phy(msi_enable=True)
        self.assertTrue(phy.msi_enable)
        self.assertTrue(phy.msi_ext.extended)
        self.assertTrue(hasattr(phy.msi_ext, "ack"))
        self.assertTrue(hasattr(phy.msi_ext, "status"))
        self.assertTrue(hasattr(phy.msi_ext, "msinum"))

    def test_msi_disabled(self):
        """msi_enable=False → msi_ext is basic (no extended signals)."""
        phy = _make_phy(msi_enable=False)
        self.assertFalse(phy.msi_enable)
        self.assertFalse(phy.msi_ext.extended)
        self.assertFalse(hasattr(phy.msi_ext, "ack"))
        self.assertFalse(hasattr(phy.msi_ext, "status"))
        self.assertFalse(hasattr(phy.msi_ext, "msinum"))

    def test_basic_msi_interface_exists(self):
        """Both MSI modes have the basic msi interface."""
        for msi_en in [True, False]:
            phy = _make_phy(msi_enable=msi_en)
            self.assertTrue(hasattr(phy.msi, "valid"))
            self.assertTrue(hasattr(phy.msi, "ready"))


class TestGW5ASTPCIePHYDataWidths(unittest.TestCase):
    """Test various data width configurations."""

    def test_data_width_64(self):
        """data_width=64 constructs successfully."""
        phy = _make_phy(data_width=64)
        self.assertEqual(phy.data_width, 64)
        dat_shape = Shape.cast(phy.source.payload.dat.shape())
        self.assertEqual(dat_shape.width, 64)
        be_shape = Shape.cast(phy.source.payload.be.shape())
        self.assertEqual(be_shape.width, 8)

    def test_data_width_128(self):
        """data_width=128 constructs successfully."""
        phy = _make_phy(data_width=128)
        self.assertEqual(phy.data_width, 128)
        dat_shape = Shape.cast(phy.source.payload.dat.shape())
        self.assertEqual(dat_shape.width, 128)
        be_shape = Shape.cast(phy.source.payload.be.shape())
        self.assertEqual(be_shape.width, 16)

    def test_data_width_256(self):
        """data_width=256 constructs successfully."""
        phy = _make_phy(data_width=256)
        self.assertEqual(phy.data_width, 256)
        dat_shape = Shape.cast(phy.source.payload.dat.shape())
        self.assertEqual(dat_shape.width, 256)
        be_shape = Shape.cast(phy.source.payload.be.shape())
        self.assertEqual(be_shape.width, 32)

    def test_invalid_data_width(self):
        """Invalid data widths are rejected."""
        with self.assertRaises(AssertionError):
            _make_phy(data_width=32)
        with self.assertRaises(AssertionError):
            _make_phy(data_width=512)


class TestGW5ASTPCIePHYBARSize(unittest.TestCase):
    """Test BAR size extraction from config."""

    def test_bar0_size_1kb(self):
        """BAR0 size 1024 bytes."""
        phy = _make_phy(bars=[
            BARConfig(enabled=True, size_bytes=1024),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
        ])
        self.assertEqual(phy.bar0_size, 1024)
        self.assertEqual(phy.bar0_mask, get_bar_mask(1024))

    def test_bar0_size_1mb(self):
        """BAR0 size 1 MB."""
        phy = _make_phy(bars=[
            BARConfig(enabled=True, size_bytes=1024 * 1024),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
        ])
        self.assertEqual(phy.bar0_size, 1024 * 1024)
        self.assertEqual(phy.bar0_mask, get_bar_mask(1024 * 1024))

    def test_bar0_disabled(self):
        """BAR0 disabled → bar0_size=0."""
        phy = _make_phy(bars=[
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
        ])
        self.assertEqual(phy.bar0_size, 0)

    def test_bar0_size_4kb(self):
        """BAR0 size 4 KB."""
        phy = _make_phy(bars=[
            BARConfig(enabled=True, size_bytes=4096),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
        ])
        self.assertEqual(phy.bar0_size, 4096)


class TestGW5ASTPCIePHYConfigHash(unittest.TestCase):
    """Test config hash determinism."""

    def test_same_config_same_hash(self):
        """Two PHYs with same config produce the same hash."""
        phy1 = _make_phy()
        phy2 = _make_phy()
        self.assertEqual(phy1._config_hash(), phy2._config_hash())

    def test_different_config_different_hash(self):
        """Two PHYs with different config produce different hashes."""
        phy1 = _make_phy(vendor_id="22C2")
        phy2 = _make_phy(vendor_id="AABB")
        self.assertNotEqual(phy1._config_hash(), phy2._config_hash())

    def test_different_lanes_different_hash(self):
        """Different lane widths produce different hashes."""
        phy1 = _make_phy(lane_width="X1")
        phy2 = _make_phy(lane_width="X4")
        self.assertNotEqual(phy1._config_hash(), phy2._config_hash())

    def test_different_bar_sizes_different_hash(self):
        """Different BAR sizes produce different hashes."""
        phy1 = _make_phy(bars=[
            BARConfig(enabled=True, size_bytes=1024),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
        ])
        phy2 = _make_phy(bars=[
            BARConfig(enabled=True, size_bytes=4096),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
            BARConfig(enabled=False, size_bytes=0),
        ])
        self.assertNotEqual(phy1._config_hash(), phy2._config_hash())

    def test_hash_is_16_chars(self):
        """Config hash is a 16-character hex string."""
        phy = _make_phy()
        h = phy._config_hash()
        self.assertEqual(len(h), 16)
        # Verify it's valid hex
        int(h, 16)


class TestGW5ASTPCIePHYCapabilities(unittest.TestCase):
    """Test has_credits, has_config_access, has_bar_hit."""

    def test_has_credits(self):
        """Gowin PHY has credits (PCIeCreditInterface)."""
        phy = _make_phy()
        self.assertTrue(phy.has_credits())
        self.assertIsInstance(phy.credits, PCIeCreditInterface)

    def test_credits_extended(self):
        """Gowin PHY credits are extended mode."""
        phy = _make_phy()
        self.assertTrue(phy.credits.extended)

    def test_has_config_access(self):
        """Gowin PHY has config_access (PCIeConfigAccess)."""
        phy = _make_phy()
        self.assertTrue(phy.has_config_access())
        self.assertIsInstance(phy.config_access, PCIeConfigAccess)

    def test_source_has_bar_hit(self):
        """Gowin PHY source stream has bar_hit field."""
        phy = _make_phy()
        self.assertTrue(hasattr(phy.source.payload, "bar_hit"))
        bar_hit_shape = Shape.cast(phy.source.payload.bar_hit.shape())
        self.assertEqual(bar_hit_shape.width, 6)

    def test_has_ltssm_tracer(self):
        """Gowin PHY has an LTSSM tracer."""
        phy = _make_phy()
        self.assertIsNotNone(phy.ltssm_tracer)


class TestGW5ASTPCIePHYMaxPayload(unittest.TestCase):
    """Test max payload/request size attributes."""

    def test_max_payload_size_bytes(self):
        """max_payload_size_bytes matches config."""
        phy = _make_phy(max_payload=1024)
        self.assertEqual(phy.max_payload_size_bytes, 1024)

    def test_max_request_size_bytes(self):
        """max_request_size_bytes matches config."""
        phy = _make_phy(max_payload=512)
        self.assertEqual(phy.max_request_size_bytes, 512)

    def test_max_payload_256(self):
        """max_payload=256."""
        phy = _make_phy(max_payload=256)
        self.assertEqual(phy.max_payload_size_bytes, 256)


class TestGW5ASTPCIePHYEndianness(unittest.TestCase):
    """Test endianness attribute."""

    def test_endianness_is_big(self):
        """Gowin PHY endianness is always 'big'."""
        phy = _make_phy()
        self.assertEqual(phy.endianness, "big")

    def test_shared_channel_false(self):
        """Gowin PHY shared_channel is False."""
        phy = _make_phy()
        self.assertFalse(phy.shared_channel)


# =====================================================================
# 3. Credit Decoding Tests
# =====================================================================

class TestGowinCreditDecoding(unittest.TestCase):
    """Test the credit register format decoding.

    Gowin credit format: bit[31] = available,
    bits[15:8] = header count, bits[11:0] = data count.
    """

    def test_credit_available_flags_all_set(self):
        """Credit interface has all expected availability signals."""
        phy = _make_phy()
        cred = phy.credits

        self.assertTrue(hasattr(cred, "posted_header_available"))
        self.assertTrue(hasattr(cred, "posted_data_available"))
        self.assertTrue(hasattr(cred, "non_posted_header_available"))
        self.assertTrue(hasattr(cred, "non_posted_data_available"))
        self.assertTrue(hasattr(cred, "completion_header_available"))
        self.assertTrue(hasattr(cred, "completion_data_available"))

    def test_credit_extended_counts(self):
        """Extended credit interface has count signals with correct widths."""
        phy = _make_phy()
        cred = phy.credits

        self.assertTrue(cred.extended)
        self.assertTrue(hasattr(cred, "posted_header_count"))
        self.assertTrue(hasattr(cred, "posted_data_count"))
        self.assertTrue(hasattr(cred, "non_posted_header_count"))
        self.assertTrue(hasattr(cred, "non_posted_data_count"))
        self.assertTrue(hasattr(cred, "completion_header_count"))
        self.assertTrue(hasattr(cred, "completion_data_count"))

        # Verify widths
        self.assertEqual(Shape.cast(cred.posted_header_count.shape()).width, 8)
        self.assertEqual(Shape.cast(cred.posted_data_count.shape()).width, 12)
        self.assertEqual(Shape.cast(cred.non_posted_header_count.shape()).width, 8)
        self.assertEqual(Shape.cast(cred.non_posted_data_count.shape()).width, 12)
        self.assertEqual(Shape.cast(cred.completion_header_count.shape()).width, 8)
        self.assertEqual(Shape.cast(cred.completion_data_count.shape()).width, 12)


# =====================================================================
# 4. GowinPCIeConfig Tests
# =====================================================================

class TestGowinPCIeConfig(unittest.TestCase):
    """Test GowinPCIeConfig dataclass properties."""

    def test_lane_count_x1(self):
        """X1 → lane_count=1."""
        cfg = _default_gowin_config(lane_width="X1")
        self.assertEqual(cfg.lane_count, 1)

    def test_lane_count_x2(self):
        """X2 → lane_count=2."""
        cfg = _default_gowin_config(lane_width="X2")
        self.assertEqual(cfg.lane_count, 2)

    def test_lane_count_x4(self):
        """X4 → lane_count=4."""
        cfg = _default_gowin_config(lane_width="X4")
        self.assertEqual(cfg.lane_count, 4)

    def test_series_property(self):
        """series extracts device family."""
        cfg = _default_gowin_config(device="GW5AST-138")
        self.assertEqual(cfg.series, "GW5AST")

    def test_device_name_with_version(self):
        """device_name_with_version combines device and version."""
        cfg = _default_gowin_config(device="GW5AST-138", device_version="C")
        self.assertEqual(cfg.device_name_with_version, "GW5AST-138C")

    def test_base_class_property(self):
        """base_class extracts first two hex digits of class_code."""
        cfg = _default_gowin_config(class_code="0580")
        self.assertEqual(cfg.base_class, "05")

    def test_sub_class_property(self):
        """sub_class extracts last two hex digits of class_code."""
        cfg = _default_gowin_config(class_code="0580")
        self.assertEqual(cfg.sub_class, "80")

    def test_is_gen3(self):
        """is_gen3 returns True for gen3."""
        cfg = _default_gowin_config(gen="gen3")
        self.assertTrue(cfg.is_gen3)

    def test_is_not_gen3(self):
        """is_gen3 returns False for gen2."""
        cfg = _default_gowin_config(gen="gen2")
        self.assertFalse(cfg.is_gen3)

    def test_toml_to_csr_binary_138k(self):
        """138K device selects correct binary."""
        cfg = _default_gowin_config(device="GW5AST-138")
        self.assertEqual(cfg.toml_to_csr_binary_name, "serdes_toml_to_csr_138k.bin")

    def test_toml_to_csr_binary_60k(self):
        """60K device selects correct binary."""
        cfg = _default_gowin_config(device="GW5AST-60")
        self.assertEqual(cfg.toml_to_csr_binary_name, "serdes_toml_to_csr_60k.bin")

    def test_default_bars(self):
        """Default config has 3 enabled BARs."""
        cfg = GowinPCIeConfig()
        enabled_count = sum(1 for b in cfg.bars if b.enabled)
        self.assertEqual(enabled_count, 3)
        self.assertEqual(cfg.bars[0].size_bytes, 1024)
        self.assertEqual(cfg.bars[1].size_bytes, 2048)
        self.assertEqual(cfg.bars[2].size_bytes, 2048)


# =====================================================================
# 5. DWORD Swap Roundtrip Test
# =====================================================================

class TestGowinTLPAdapterRoundtrip(unittest.TestCase):
    """Test that RX→TX roundtrip preserves data (DWORD swap is symmetric)."""

    def test_dword_swap_is_involution(self):
        """Applying the DWORD swap twice returns the original data.

        The swap reverses DWORD order: DWORD[i] ↔ DWORD[7-i].
        Applying it twice should yield the identity.
        """
        dut, sim = _make_adapter_sim()

        # Arbitrary test pattern
        original = 0
        for i in range(8):
            original |= ((i * 0x11111111 + 0x01020304) & 0xFFFFFFFF) << (i * 32)

        async def testbench(ctx):
            # Drive RX side
            ctx.set(dut.rx_data, original)
            ctx.set(dut.rx_valid, 0xFF)
            ctx.set(dut.rx_sop, 1)
            ctx.set(dut.rx_eop, 1)
            ctx.set(dut.source.ready, 1)
            ctx.set(dut.tx_wait, 0)
            await ctx.tick()

            # Read the swapped data from source
            swapped = ctx.get(dut.source.payload.dat)

            # Now drive the swapped data back through TX
            ctx.set(dut.sink.payload.dat, swapped)
            ctx.set(dut.sink.payload.be, 0xFFFFFFFF)
            ctx.set(dut.sink.valid, 1)
            ctx.set(dut.sink.first, 1)
            ctx.set(dut.sink.last, 1)
            await ctx.tick()

            # The TX output should match the original RX input
            roundtrip = ctx.get(dut.tx_data)
            self.assertEqual(roundtrip, original,
                             f"Roundtrip mismatch: got 0x{roundtrip:064X}, "
                             f"expected 0x{original:064X}")

        sim.add_testbench(testbench)
        with sim.write_vcd("test_gowin_roundtrip.vcd"):
            sim.run()


# =====================================================================
# 6. GowinTLPAdapter Interface Tests (no simulation)
# =====================================================================

class TestGowinTLPAdapterInterface(unittest.TestCase):
    """Test GowinTLPAdapter interface attributes."""

    def test_source_has_bar_hit(self):
        """Source stream includes bar_hit field."""
        dut = GowinTLPAdapter(data_width=256)
        self.assertTrue(hasattr(dut.source.payload, "bar_hit"))
        bar_hit_shape = Shape.cast(dut.source.payload.bar_hit.shape())
        self.assertEqual(bar_hit_shape.width, 6)

    def test_sink_no_bar_hit(self):
        """Sink stream does not include bar_hit field."""
        dut = GowinTLPAdapter(data_width=256)
        self.assertFalse(hasattr(dut.sink.payload, "bar_hit"))

    def test_source_dat_width(self):
        """Source dat width matches data_width."""
        dut = GowinTLPAdapter(data_width=256)
        dat_shape = Shape.cast(dut.source.payload.dat.shape())
        self.assertEqual(dat_shape.width, 256)

    def test_source_be_width(self):
        """Source be width is data_width // 8."""
        dut = GowinTLPAdapter(data_width=256)
        be_shape = Shape.cast(dut.source.payload.be.shape())
        self.assertEqual(be_shape.width, 32)

    def test_sink_dat_width(self):
        """Sink dat width matches data_width."""
        dut = GowinTLPAdapter(data_width=256)
        dat_shape = Shape.cast(dut.sink.payload.dat.shape())
        self.assertEqual(dat_shape.width, 256)

    def test_sink_be_width(self):
        """Sink be width is data_width // 8."""
        dut = GowinTLPAdapter(data_width=256)
        be_shape = Shape.cast(dut.sink.payload.be.shape())
        self.assertEqual(be_shape.width, 32)

    def test_rx_data_width(self):
        """rx_data is 256 bits."""
        dut = GowinTLPAdapter(data_width=256)
        self.assertEqual(Shape.cast(dut.rx_data.shape()).width, 256)

    def test_rx_valid_width(self):
        """rx_valid is 8 bits."""
        dut = GowinTLPAdapter(data_width=256)
        self.assertEqual(Shape.cast(dut.rx_valid.shape()).width, 8)

    def test_tx_data_width(self):
        """tx_data is 256 bits."""
        dut = GowinTLPAdapter(data_width=256)
        self.assertEqual(Shape.cast(dut.tx_data.shape()).width, 256)

    def test_tx_valid_width(self):
        """tx_valid is 8 bits."""
        dut = GowinTLPAdapter(data_width=256)
        self.assertEqual(Shape.cast(dut.tx_valid.shape()).width, 8)

    def test_rx_bardec_width(self):
        """rx_bardec is 6 bits."""
        dut = GowinTLPAdapter(data_width=256)
        self.assertEqual(Shape.cast(dut.rx_bardec.shape()).width, 6)

    def test_rx_err_width(self):
        """rx_err is 8 bits."""
        dut = GowinTLPAdapter(data_width=256)
        self.assertEqual(Shape.cast(dut.rx_err.shape()).width, 8)

    def test_data_width_attribute(self):
        """data_width attribute is stored."""
        dut = GowinTLPAdapter(data_width=256)
        self.assertEqual(dut.data_width, 256)

    def test_msi_enable_attribute(self):
        """msi_enable attribute is stored."""
        dut = GowinTLPAdapter(data_width=256, msi_enable=True)
        self.assertTrue(dut.msi_enable)
        dut2 = GowinTLPAdapter(data_width=256, msi_enable=False)
        self.assertFalse(dut2.msi_enable)


# =====================================================================
# 7. BARConfig Tests
# =====================================================================

class TestBARConfig(unittest.TestCase):
    """Test BARConfig dataclass."""

    def test_default_values(self):
        """BARConfig defaults."""
        bar = BARConfig()
        self.assertTrue(bar.enabled)
        self.assertEqual(bar.size_bytes, 1024)
        self.assertFalse(bar.is_64bit)
        self.assertFalse(bar.is_prefetchable)

    def test_custom_values(self):
        """BARConfig with custom values."""
        bar = BARConfig(enabled=False, size_bytes=4096,
                        is_64bit=True, is_prefetchable=True)
        self.assertFalse(bar.enabled)
        self.assertEqual(bar.size_bytes, 4096)
        self.assertTrue(bar.is_64bit)
        self.assertTrue(bar.is_prefetchable)


if __name__ == "__main__":
    unittest.main()

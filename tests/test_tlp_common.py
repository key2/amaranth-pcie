"""Tests for :mod:`amaranth_pcie.tlp.common` — TLP header definitions and helpers."""

import unittest

from amaranth import *
from amaranth.sim import Simulator

from amaranth_pcie.tlp.common import (
    # Constants
    max_payload_size,
    max_request_size,
    fmt_dict,
    type_dict,
    fmt_type_dict,
    cpl_dict,
    tlp_common_header_length,
    # Header layouts
    tlp_common_header,
    tlp_request_header,
    tlp_completion_header,
    tlp_configuration_header,
    tlp_ptm_header,
    # Struct layouts
    tlp_request_header_layout,
    tlp_completion_header_layout,
    tlp_configuration_header_layout,
    tlp_ptm_header_layout,
    # Stream signatures
    tlp_raw_signature,
    tlp_request_signature,
    tlp_completion_signature,
    tlp_configuration_signature,
    tlp_ptm_signature,
    # Helpers
    dword_endianness_swap,
)


class TestTLPConstants(unittest.TestCase):
    """Test TLP constant values."""

    def test_max_sizes(self):
        self.assertEqual(max_payload_size, 512)
        self.assertEqual(max_request_size, 512)

    def test_common_header_length(self):
        """Common header is 16 bytes (4 DWORDs)."""
        self.assertEqual(tlp_common_header_length, 16)

    def test_fmt_dict_values(self):
        """Format field values for known TLP types."""
        self.assertEqual(fmt_dict["mem_rd32"], 0b00)
        self.assertEqual(fmt_dict["mem_rd64"], 0b01)
        self.assertEqual(fmt_dict["mem_wr32"], 0b10)
        self.assertEqual(fmt_dict["mem_wr64"], 0b11)
        self.assertEqual(fmt_dict["cpld"], 0b10)
        self.assertEqual(fmt_dict["cpl"], 0b00)

    def test_type_dict_values(self):
        """Type field values for known TLP types."""
        self.assertEqual(type_dict["mem_rd32"], 0b00000)
        self.assertEqual(type_dict["mem_wr32"], 0b00000)
        self.assertEqual(type_dict["cpld"], 0b01010)
        self.assertEqual(type_dict["cpl"], 0b01010)
        self.assertEqual(type_dict["cfg_rd0"], 0b00100)
        self.assertEqual(type_dict["cfg_wr0"], 0b00100)

    def test_fmt_type_dict_consistency(self):
        """Combined fmt_type values match fmt << 5 | type."""
        for key in fmt_dict:
            if key in type_dict:
                expected = (fmt_dict[key] << 5) | type_dict[key]
                self.assertEqual(
                    fmt_type_dict[key], expected,
                    f"fmt_type_dict[{key!r}] = {fmt_type_dict[key]:#09b} "
                    f"!= ({fmt_dict[key]:#04b} << 5) | {type_dict[key]:#07b} "
                    f"= {expected:#09b}"
                )

    def test_cpl_dict_values(self):
        """Completion status codes."""
        self.assertEqual(cpl_dict["sc"], 0b000)
        self.assertEqual(cpl_dict["ur"], 0b001)
        self.assertEqual(cpl_dict["crs"], 0b010)
        self.assertEqual(cpl_dict["ca"], 0b011)


class TestTLPHeaderLayouts(unittest.TestCase):
    """Test TLP header layout field definitions."""

    def test_common_header_fields(self):
        """Common header has ``fmt`` and ``type`` fields."""
        fields = dict(tlp_common_header.fields)
        self.assertIn("fmt", fields)
        self.assertIn("type", fields)
        # fmt is 2 bits, type is 5 bits
        self.assertEqual(fields["fmt"][0], 2)
        self.assertEqual(fields["type"][0], 5)

    def test_request_header_fields(self):
        """Request header has all expected fields."""
        fields = dict(tlp_request_header.fields)
        expected_fields = [
            "fmt", "type", "tc", "td", "ep", "attr", "length",
            "requester_id", "tag", "last_be", "first_be", "address",
        ]
        for name in expected_fields:
            self.assertIn(name, fields, f"Missing field: {name}")

    def test_request_header_address_width(self):
        """Request header address field is 64 bits."""
        fields = dict(tlp_request_header.fields)
        self.assertEqual(fields["address"][0], 64)

    def test_completion_header_fields(self):
        """Completion header has all expected fields."""
        fields = dict(tlp_completion_header.fields)
        expected_fields = [
            "fmt", "type", "tc", "td", "ep", "attr", "length",
            "completer_id", "status", "bcm", "byte_count",
            "requester_id", "tag", "lower_address",
        ]
        for name in expected_fields:
            self.assertIn(name, fields, f"Missing field: {name}")

    def test_configuration_header_fields(self):
        """Configuration header has all expected fields."""
        fields = dict(tlp_configuration_header.fields)
        expected_fields = [
            "fmt", "type", "requester_id", "tag",
            "bus_number", "device_no", "func", "ext_reg", "register_no",
        ]
        for name in expected_fields:
            self.assertIn(name, fields, f"Missing field: {name}")

    def test_ptm_header_fields(self):
        """PTM header has all expected fields."""
        fields = dict(tlp_ptm_header.fields)
        expected_fields = [
            "fmt", "type", "requester_id", "message_code", "master_time",
        ]
        for name in expected_fields:
            self.assertIn(name, fields, f"Missing field: {name}")
        self.assertEqual(fields["master_time"][0], 64)


class TestTLPStructLayouts(unittest.TestCase):
    """Test TLP struct layouts (flat field access)."""

    def _get_fields(self, layout):
        from amaranth.hdl import Shape
        return {name: Shape.cast(field.shape).width for name, field in layout}

    def test_request_struct_layout(self):
        fields = self._get_fields(tlp_request_header_layout)
        self.assertEqual(fields["fmt"], 2)
        self.assertEqual(fields["type"], 5)
        self.assertEqual(fields["length"], 10)
        self.assertEqual(fields["requester_id"], 16)
        self.assertEqual(fields["tag"], 8)
        self.assertEqual(fields["address"], 64)

    def test_completion_struct_layout(self):
        fields = self._get_fields(tlp_completion_header_layout)
        self.assertEqual(fields["completer_id"], 16)
        self.assertEqual(fields["status"], 3)
        self.assertEqual(fields["byte_count"], 12)
        self.assertEqual(fields["lower_address"], 7)

    def test_configuration_struct_layout(self):
        fields = self._get_fields(tlp_configuration_header_layout)
        self.assertEqual(fields["bus_number"], 8)
        self.assertEqual(fields["device_no"], 5)
        self.assertEqual(fields["func"], 3)
        self.assertEqual(fields["register_no"], 6)

    def test_ptm_struct_layout(self):
        fields = self._get_fields(tlp_ptm_header_layout)
        self.assertEqual(fields["master_time"], 64)
        self.assertEqual(fields["message_code"], 8)


class TestTLPStreamSignatures(unittest.TestCase):
    """Test TLP stream signature creation."""

    def test_raw_signature(self):
        sig = tlp_raw_signature(64)
        self.assertTrue(sig.has_first_last)
        iface = sig.create()
        self.assertTrue(hasattr(iface, "valid"))
        self.assertTrue(hasattr(iface, "payload"))

    def test_request_signature(self):
        sig = tlp_request_signature(64)
        self.assertTrue(sig.has_first_last)

    def test_completion_signature(self):
        sig = tlp_completion_signature(64)
        self.assertTrue(sig.has_first_last)

    def test_configuration_signature(self):
        sig = tlp_configuration_signature(64)
        self.assertTrue(sig.has_first_last)

    def test_ptm_signature(self):
        sig = tlp_ptm_signature(64)
        self.assertTrue(sig.has_first_last)


class TestDwordEndiannessSwap(unittest.TestCase):
    """Test :func:`dword_endianness_swap` helper."""

    def test_little_endian_passthrough(self):
        """Little-endian swap is a no-op (identity)."""
        src = Signal(64)
        dst = Signal(64)
        stmts = dword_endianness_swap(src, dst, 64, "little")
        # Should produce 2 assignments (one per DWORD)
        self.assertEqual(len(stmts), 2)

    def test_big_endian_dat_swap(self):
        """Big-endian dat swap reverses bytes within each DWORD."""
        src = Signal(32)
        dst = Signal(32)

        class SwapModule(Elaboratable):
            def elaborate(self, platform):
                m = Module()
                # Add a dummy sync register so the module has a sync domain
                dummy = Signal()
                m.d.sync += dummy.eq(dummy)
                m.d.comb += dword_endianness_swap(src, dst, 32, "big", mode="dat")
                return m

        dut = SwapModule()

        async def testbench(ctx):
            ctx.set(src, 0x01020304)
            await ctx.tick()
            result = ctx.get(dst)
            # 0x01020304 bytes reversed within DWORD → 0x04030201
            self.assertEqual(result, 0x04030201,
                             f"Expected 0x04030201, got {result:#010x}")

        sim = Simulator(dut)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        with sim.write_vcd("test_dword_swap.vcd"):
            sim.run()

    def test_big_endian_be_swap(self):
        """Big-endian be swap reverses bits within each nibble."""
        src = Signal(4)
        dst = Signal(4)

        class SwapModule(Elaboratable):
            def elaborate(self, platform):
                m = Module()
                dummy = Signal()
                m.d.sync += dummy.eq(dummy)
                m.d.comb += dword_endianness_swap(src, dst, 32, "big", mode="be")
                return m

        dut = SwapModule()

        async def testbench(ctx):
            # Input: 0b1000 → reversed: 0b0001
            ctx.set(src, 0b1000)
            await ctx.tick()
            result = ctx.get(dst)
            self.assertEqual(result, 0b0001,
                             f"Expected 0b0001, got {result:#06b}")

        sim = Simulator(dut)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        with sim.write_vcd("test_be_swap.vcd"):
            sim.run()

    def test_invalid_endianness_raises(self):
        """Invalid endianness raises ValueError."""
        src = Signal(32)
        dst = Signal(32)
        with self.assertRaises(ValueError):
            dword_endianness_swap(src, dst, 32, "middle")

    def test_64bit_swap(self):
        """64-bit big-endian swap processes two DWORDs independently."""
        src = Signal(64)
        dst = Signal(64)

        class SwapModule(Elaboratable):
            def elaborate(self, platform):
                m = Module()
                dummy = Signal()
                m.d.sync += dummy.eq(dummy)
                m.d.comb += dword_endianness_swap(src, dst, 64, "big", mode="dat")
                return m

        dut = SwapModule()

        async def testbench(ctx):
            # Two DWORDs: low=0xAABBCCDD, high=0x11223344
            ctx.set(src, 0x11223344_AABBCCDD)
            await ctx.tick()
            result = ctx.get(dst)
            # Each DWORD reversed independently:
            # low: 0xAABBCCDD → 0xDDCCBBAA
            # high: 0x11223344 → 0x44332211
            expected = 0x44332211_DDCCBBAA
            self.assertEqual(result, expected,
                             f"Expected {expected:#018x}, got {result:#018x}")

        sim = Simulator(dut)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        with sim.write_vcd("test_dword_swap_64.vcd"):
            sim.run()


if __name__ == "__main__":
    unittest.main()

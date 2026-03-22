"""Tests for :mod:`amaranth_pcie.common` — PCIe stream signatures and layouts."""

import unittest

from amaranth.lib.data import StructLayout
from amaranth.hdl import Shape

from amaranth_pcie.common import (
    KB, MB, GB,
    get_bar_mask,
    phy_layout,
    phy_signature,
    request_layout,
    request_signature,
    completion_layout,
    completion_signature,
    configuration_layout,
    configuration_signature,
    ptm_layout,
    ptm_signature,
    msi_layout,
    msi_signature,
    dma_signature,
)


class TestSizeHelpers(unittest.TestCase):
    """Test size constants and helpers."""

    def test_size_constants(self):
        self.assertEqual(KB, 1024)
        self.assertEqual(MB, 1024 * 1024)
        self.assertEqual(GB, 1024 * 1024 * 1024)

    def test_get_bar_mask_1mb(self):
        """BAR mask for 1 MB region."""
        mask = get_bar_mask(1 * MB)
        # 1 MB = 0x100000, mask should have bits [20:31] set
        self.assertEqual(mask & 0xFFF00000, 0xFFF00000)
        self.assertEqual(mask & 0x000FFFFF, 0)

    def test_get_bar_mask_4kb(self):
        """BAR mask for 4 KB region."""
        mask = get_bar_mask(4 * KB)
        # 4 KB = 0x1000, mask should have bits [12:31] set
        self.assertEqual(mask & 0xFFFFF000, 0xFFFFF000)
        self.assertEqual(mask & 0x00000FFF, 0)


class TestPhySignature(unittest.TestCase):
    """Test PHY stream signature creation."""

    def test_phy_layout_fields(self):
        """PHY layout has ``dat`` and ``be`` fields with correct widths."""
        layout = phy_layout(64)
        self.assertIsInstance(layout, StructLayout)
        fields = {name: Shape.cast(field.shape).width for name, field in layout}
        self.assertEqual(fields["dat"], 64)
        self.assertEqual(fields["be"], 8)

    def test_phy_layout_128(self):
        """PHY layout with 128-bit data width."""
        layout = phy_layout(128)
        fields = {name: Shape.cast(field.shape).width for name, field in layout}
        self.assertEqual(fields["dat"], 128)
        self.assertEqual(fields["be"], 16)

    def test_phy_signature_has_first_last(self):
        """PHY signature has first/last framing."""
        sig = phy_signature(64)
        self.assertTrue(sig.has_first_last)

    def test_phy_signature_creates_interface(self):
        """PHY signature can create a stream interface."""
        sig = phy_signature(64)
        iface = sig.create()
        # Should have valid, ready, payload, first, last
        self.assertTrue(hasattr(iface, "valid"))
        self.assertTrue(hasattr(iface, "ready"))
        self.assertTrue(hasattr(iface, "payload"))
        self.assertTrue(hasattr(iface, "first"))
        self.assertTrue(hasattr(iface, "last"))


class TestRequestSignature(unittest.TestCase):
    """Test request stream signature."""

    def test_request_layout_fields(self):
        """Request layout has all required fields."""
        layout = request_layout(64)
        fields = {name: Shape.cast(field.shape).width for name, field in layout}
        self.assertIn("req_id", fields)
        self.assertIn("we", fields)
        self.assertIn("adr", fields)
        self.assertIn("len", fields)
        self.assertIn("tag", fields)
        self.assertIn("dat", fields)
        self.assertIn("channel", fields)
        self.assertIn("user_id", fields)

    def test_request_layout_widths(self):
        """Request layout field widths are correct."""
        layout = request_layout(64, address_width=32)
        fields = {name: Shape.cast(field.shape).width for name, field in layout}
        self.assertEqual(fields["req_id"], 16)
        self.assertEqual(fields["we"], 1)
        self.assertEqual(fields["adr"], 32)
        self.assertEqual(fields["len"], 10)
        self.assertEqual(fields["tag"], 8)
        self.assertEqual(fields["dat"], 64)
        self.assertEqual(fields["channel"], 8)
        self.assertEqual(fields["user_id"], 8)

    def test_request_layout_64bit_address(self):
        """Request layout with 64-bit address."""
        layout = request_layout(64, address_width=64)
        fields = {name: Shape.cast(field.shape).width for name, field in layout}
        self.assertEqual(fields["adr"], 64)

    def test_request_signature_has_first_last(self):
        sig = request_signature(64)
        self.assertTrue(sig.has_first_last)


class TestCompletionSignature(unittest.TestCase):
    """Test completion stream signature."""

    def test_completion_layout_fields(self):
        """Completion layout has all required fields."""
        layout = completion_layout(64)
        fields = {name: Shape.cast(field.shape).width for name, field in layout}
        self.assertIn("req_id", fields)
        self.assertIn("cmp_id", fields)
        self.assertIn("adr", fields)
        self.assertIn("len", fields)
        self.assertIn("end", fields)
        self.assertIn("err", fields)
        self.assertIn("tag", fields)
        self.assertIn("dat", fields)
        self.assertIn("channel", fields)
        self.assertIn("user_id", fields)

    def test_completion_layout_widths(self):
        """Completion layout field widths are correct."""
        layout = completion_layout(64)
        fields = {name: Shape.cast(field.shape).width for name, field in layout}
        self.assertEqual(fields["req_id"], 16)
        self.assertEqual(fields["cmp_id"], 16)
        self.assertEqual(fields["adr"], 32)
        self.assertEqual(fields["len"], 10)
        self.assertEqual(fields["end"], 1)
        self.assertEqual(fields["err"], 1)
        self.assertEqual(fields["tag"], 8)
        self.assertEqual(fields["dat"], 64)

    def test_completion_signature_has_first_last(self):
        sig = completion_signature(64)
        self.assertTrue(sig.has_first_last)


class TestMSISignature(unittest.TestCase):
    """Test MSI stream signature."""

    def test_msi_layout_fields(self):
        """MSI layout has ``dat`` field (8 bits)."""
        layout = msi_layout()
        fields = {name: Shape.cast(field.shape).width for name, field in layout}
        self.assertIn("dat", fields)
        self.assertEqual(fields["dat"], 8)

    def test_msi_signature_no_first_last(self):
        """MSI signature does not have first/last framing."""
        sig = msi_signature()
        self.assertFalse(sig.has_first_last)


class TestConfigurationSignature(unittest.TestCase):
    """Test configuration stream signature."""

    def test_configuration_layout_fields(self):
        layout = configuration_layout(64)
        fields = {name: Shape.cast(field.shape).width for name, field in layout}
        self.assertIn("req_id", fields)
        self.assertIn("we", fields)
        self.assertIn("bus_number", fields)
        self.assertIn("device_no", fields)
        self.assertIn("func", fields)
        self.assertIn("ext_reg", fields)
        self.assertIn("register_no", fields)
        self.assertIn("tag", fields)
        self.assertIn("dat", fields)
        self.assertIn("channel", fields)

    def test_configuration_signature_has_first_last(self):
        sig = configuration_signature(64)
        self.assertTrue(sig.has_first_last)


class TestPTMSignature(unittest.TestCase):
    """Test PTM stream signature."""

    def test_ptm_layout_fields(self):
        layout = ptm_layout(64)
        fields = {name: Shape.cast(field.shape).width for name, field in layout}
        self.assertIn("request", fields)
        self.assertIn("response", fields)
        self.assertIn("requester_id", fields)
        self.assertIn("length", fields)
        self.assertIn("message_code", fields)
        self.assertIn("master_time", fields)
        self.assertIn("dat", fields)
        self.assertIn("channel", fields)
        self.assertEqual(fields["master_time"], 64)

    def test_ptm_signature_has_first_last(self):
        sig = ptm_signature(64)
        self.assertTrue(sig.has_first_last)


class TestDMASignature(unittest.TestCase):
    """Test DMA data stream signature."""

    def test_dma_signature_has_first_last(self):
        sig = dma_signature(64)
        self.assertTrue(sig.has_first_last)

    def test_dma_signature_creates_interface(self):
        sig = dma_signature(64)
        iface = sig.create()
        self.assertTrue(hasattr(iface, "valid"))
        self.assertTrue(hasattr(iface, "ready"))
        self.assertTrue(hasattr(iface, "first"))
        self.assertTrue(hasattr(iface, "last"))


if __name__ == "__main__":
    unittest.main()

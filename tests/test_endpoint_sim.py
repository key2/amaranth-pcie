"""Tests for :mod:`amaranth_pcie.core.endpoint` — Endpoint integration with SimPHY."""

import unittest

from amaranth import *
from amaranth.sim import Simulator

from amaranth_pcie.phy.sim import SimPCIePHY
from amaranth_pcie.core.endpoint import PCIeEndpoint


class TestEndpointConstruction(unittest.TestCase):
    """Test that the endpoint can be constructed with various configurations."""

    def test_construct_with_sim_phy(self):
        """Endpoint can be constructed with a SimPCIePHY."""
        phy = SimPCIePHY(data_width=64)
        endpoint = PCIeEndpoint(phy)
        self.assertEqual(endpoint.data_width, 64)

    def test_construct_with_dict(self):
        """Endpoint can be constructed with a configuration dict."""
        endpoint = PCIeEndpoint({
            "data_width": 64,
            "bar0_mask": 0xFFF00000,
            "id": 0x1234,
            "max_request_size": 512,
            "max_payload_size": 128,
        })
        self.assertEqual(endpoint.data_width, 64)

    def test_allocate_slave_port(self):
        """Slave port can be allocated on the endpoint."""
        phy = SimPCIePHY(data_width=64)
        endpoint = PCIeEndpoint(phy)
        port = endpoint.get_slave_port(address_decoder=lambda a: a[0])
        self.assertIsNotNone(port)

    def test_allocate_master_port(self):
        """Master port can be allocated on the endpoint."""
        phy = SimPCIePHY(data_width=64)
        endpoint = PCIeEndpoint(phy)
        port = endpoint.get_master_port()
        self.assertIsNotNone(port)

    def test_allocate_write_only_master(self):
        """Write-only master port can be allocated."""
        phy = SimPCIePHY(data_width=64)
        endpoint = PCIeEndpoint(phy)
        port = endpoint.get_master_port(write_only=True)
        self.assertIsNotNone(port)


class TestEndpointElaboration(unittest.TestCase):
    """Test that the endpoint elaborates correctly."""

    def test_elaborate_with_sim_phy(self):
        """Full endpoint with SimPCIePHY elaborates without error."""
        phy = SimPCIePHY(data_width=64)
        endpoint = PCIeEndpoint(phy)

        # Allocate at least one slave and one master port
        slave = endpoint.get_slave_port(address_decoder=lambda a: a[0])
        master = endpoint.get_master_port()

        # Wrap in a top-level module that includes both PHY and endpoint
        class Top(Elaboratable):
            def elaborate(self, platform):
                m = Module()
                m.submodules.phy = phy
                m.submodules.endpoint = endpoint
                return m

        dut = Top()

        # Just verify it elaborates (no simulation needed)
        sim = Simulator(dut)
        sim.add_clock(1e-6)

        async def testbench(ctx):
            # Smoke test: just run a few cycles
            for _ in range(5):
                await ctx.tick()

        sim.add_testbench(testbench)
        with sim.write_vcd("test_endpoint_elaborate.vcd"):
            sim.run()

    def test_elaborate_with_dict_config(self):
        """Endpoint with dict config elaborates without error."""
        endpoint = PCIeEndpoint({
            "data_width": 64,
            "bar0_mask": 0xFFF00000,
            "id": 0,
            "max_request_size": 512,
            "max_payload_size": 128,
        })

        slave = endpoint.get_slave_port(address_decoder=lambda a: a[0])
        master = endpoint.get_master_port()

        sim = Simulator(endpoint)
        sim.add_clock(1e-6)

        async def testbench(ctx):
            for _ in range(5):
                await ctx.tick()

        sim.add_testbench(testbench)
        with sim.write_vcd("test_endpoint_dict.vcd"):
            sim.run()

    def test_elaborate_multiple_ports(self):
        """Endpoint with multiple slave and master ports elaborates."""
        phy = SimPCIePHY(data_width=64)
        endpoint = PCIeEndpoint(phy)

        # Two slave ports with different address decoders
        slave0 = endpoint.get_slave_port(address_decoder=lambda a: ~a[20])
        slave1 = endpoint.get_slave_port(address_decoder=lambda a: a[20])

        # Two master ports: one read/write, one write-only
        master_rw = endpoint.get_master_port()
        master_wr = endpoint.get_master_port(write_only=True)

        class Top(Elaboratable):
            def elaborate(self, platform):
                m = Module()
                m.submodules.phy = phy
                m.submodules.endpoint = endpoint
                return m

        dut = Top()
        sim = Simulator(dut)
        sim.add_clock(1e-6)

        async def testbench(ctx):
            for _ in range(5):
                await ctx.tick()

        sim.add_testbench(testbench)
        with sim.write_vcd("test_endpoint_multi.vcd"):
            sim.run()


class TestSimPCIePHY(unittest.TestCase):
    """Unit tests for :class:`SimPCIePHY`."""

    def test_phy_attributes(self):
        """SimPCIePHY has expected attributes."""
        phy = SimPCIePHY(data_width=64, bar0_size=1 * 1024 * 1024)
        self.assertEqual(phy.data_width, 64)
        self.assertEqual(phy.endianness, "big")
        self.assertEqual(phy.bar0_size, 1 * 1024 * 1024)
        self.assertFalse(phy.qword_aligned)

    def test_phy_loopback(self):
        """SimPCIePHY with loopback: TX data appears on RX."""
        phy = SimPCIePHY(data_width=64, with_loopback=True)

        received = []

        async def testbench(ctx):
            # Send a word through TX
            ctx.set(phy.sink.payload.dat, 0xDEADBEEF_CAFEBABE)
            ctx.set(phy.sink.payload.be, 0xFF)
            ctx.set(phy.sink.valid, 1)
            ctx.set(phy.sink.first, 1)
            ctx.set(phy.sink.last, 1)
            ctx.set(phy.source.ready, 1)
            await ctx.tick()

            # Wait for data to appear on RX (through FIFO)
            ctx.set(phy.sink.valid, 0)
            for _ in range(10):
                await ctx.tick()
                if ctx.get(phy.source.valid):
                    received.append(ctx.get(phy.source.payload.dat))
                    break

        sim = Simulator(phy)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        with sim.write_vcd("test_phy_loopback.vcd"):
            sim.run()

        self.assertGreaterEqual(len(received), 1,
                                "Should receive looped-back data")
        self.assertEqual(received[0], 0xDEADBEEF_CAFEBABE)

    def test_phy_no_loopback(self):
        """SimPCIePHY without loopback: TX is consumed, RX is idle."""
        phy = SimPCIePHY(data_width=64, with_loopback=False)

        # Wrap in a top-level that ensures a sync domain exists
        class Top(Elaboratable):
            def elaborate(self, platform):
                m = Module()
                m.submodules.phy = phy
                # Ensure sync domain exists
                dummy = Signal()
                m.d.sync += dummy.eq(dummy)
                return m

        dut = Top()

        async def testbench(ctx):
            # TX should always be ready (data is dropped)
            ctx.set(phy.sink.valid, 1)
            ctx.set(phy.sink.payload.dat, 0x12345678)
            await ctx.tick()
            self.assertEqual(ctx.get(phy.sink.ready), 1,
                             "TX should always be ready in no-loopback mode")

            # RX should never be valid
            self.assertEqual(ctx.get(phy.source.valid), 0,
                             "RX should be idle in no-loopback mode")

        sim = Simulator(dut)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        with sim.write_vcd("test_phy_no_loopback.vcd"):
            sim.run()

    def test_link_up(self):
        """SimPCIePHY link_up is always 1."""
        phy = SimPCIePHY()

        async def testbench(ctx):
            self.assertEqual(ctx.get(phy.link_up), 1)

        sim = Simulator(phy)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        with sim.write_vcd("test_phy_link_up.vcd"):
            sim.run()


if __name__ == "__main__":
    unittest.main()

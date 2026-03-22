"""PCIe internal and user port type definitions.

Ported from ``litepcie/litepcie/core/common.py``.  Defines the port
types used by the PCIe crossbar to connect masters and slaves.

In LitePCIe, ports are plain Python objects holding Migen stream
endpoints.  Here we follow the same pattern: port objects eagerly
create their stream interfaces so that both the crossbar and the
frontend modules can reference the same interface objects.
"""

from amaranth.lib.wiring import Component, In, Out

from amaranth_pcie.common import request_signature, completion_signature


__all__ = [
    "PCIeSlaveInternalPort",
    "PCIeMasterInternalPort",
    "PCIeSlavePort",
    "PCIeMasterPort",
]


class PCIeSlaveInternalPort:
    """Internal slave port (crossbar side).

    Host → FPGA direction:

    - **sink** : completion stream (user sends completions to host).
    - **source** : request stream (crossbar dispatches requests to user).

    Stream interfaces are created eagerly so both the crossbar and
    frontend modules can reference the same objects.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    address_width : :class:`int`
        Address width in bits (default 32).
    address_decoder : callable or ``None``
        Optional address decoder function for routing.
    """

    def __init__(self, data_width, address_width=32, address_decoder=None):
        self.data_width = data_width
        self.address_width = address_width
        self.address_decoder = address_decoder
        self.sink_signature = completion_signature(data_width, address_width)
        self.source_signature = request_signature(data_width, address_width)

        # Eagerly create stream interfaces
        self.sink = self.sink_signature.create(path=["slave_int", "sink"])
        self.source = self.source_signature.create(path=["slave_int", "source"])


class PCIeMasterInternalPort:
    """Internal master port (crossbar side).

    FPGA → Host direction:

    - **sink** : request stream (user sends requests to host).
    - **source** : completion stream (crossbar dispatches completions to user).

    Stream interfaces are created eagerly so both the crossbar and
    frontend modules can reference the same objects.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    address_width : :class:`int`
        Address width in bits (default 32).
    channel : :class:`int` or ``None``
        Crossbar channel number for routing.
    write_only : :class:`bool`
        If ``True``, this port only issues write requests.
    read_only : :class:`bool`
        If ``True``, this port only issues read requests.
    """

    def __init__(self, data_width, address_width=32, channel=None,
                 write_only=False, read_only=False):
        self.data_width = data_width
        self.address_width = address_width
        self.channel = channel
        self.write_only = write_only
        self.read_only = read_only
        self.sink_signature = request_signature(data_width, address_width)
        self.source_signature = completion_signature(data_width, address_width)

        # Eagerly create stream interfaces
        self.sink = self.sink_signature.create(path=["master_int", "sink"])
        self.source = self.source_signature.create(path=["master_int", "source"])


class PCIeSlavePort:
    """User-facing slave port.

    Wraps an internal port and swaps sink/source so the user sees:

    - **sink** : request stream (requests from the host to handle).
    - **source** : completion stream (completions to send back).

    The stream interfaces are shared with the internal port (not copies),
    so driving them in the frontend module also drives the crossbar side.

    Parameters
    ----------
    internal_port : :class:`PCIeSlaveInternalPort`
        The internal port to wrap.
    """

    def __init__(self, internal_port):
        self._internal = internal_port
        self.address_decoder = internal_port.address_decoder
        # Swap: user sink = internal source (requests), user source = internal sink (completions)
        self.sink_signature = internal_port.source_signature
        self.source_signature = internal_port.sink_signature
        # Share the same stream interface objects (swapped)
        self.sink = internal_port.source    # requests from host
        self.source = internal_port.sink    # completions to host


class PCIeMasterPort:
    """User-facing master port.

    Wraps an internal port and swaps sink/source so the user sees:

    - **sink** : completion stream (completions from the host).
    - **source** : request stream (requests to send to the host).

    The stream interfaces are shared with the internal port (not copies),
    so driving them in the frontend module also drives the crossbar side.

    Parameters
    ----------
    internal_port : :class:`PCIeMasterInternalPort`
        The internal port to wrap.
    """

    def __init__(self, internal_port):
        self._internal = internal_port
        self.channel = internal_port.channel
        # Swap: user sink = internal source (completions), user source = internal sink (requests)
        self.sink_signature = internal_port.source_signature
        self.source_signature = internal_port.sink_signature
        # Share the same stream interface objects (swapped)
        self.sink = internal_port.source    # completions from host
        self.source = internal_port.sink    # requests to host

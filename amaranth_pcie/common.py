"""PCIe constants, stream signatures, and common layouts.

Ported from ``litepcie/litepcie/common.py``.  Uses
:class:`~amaranth.lib.data.StructLayout` for structured payloads and
:class:`~amaranth_stream.Signature` for stream signatures.
"""

from amaranth.lib.data import StructLayout
from amaranth_stream import Signature as StreamSignature


__all__ = [
    # Size helpers
    "KB", "MB", "GB",
    "get_bar_mask",
    # Stream signatures
    "phy_signature",
    "request_signature",
    "completion_signature",
    "configuration_signature",
    "ptm_signature",
    "msi_layout",
    "msi_signature",
    "dma_signature",
    # Payload layouts (for use as param_shape)
    "phy_layout",
    "request_layout",
    "completion_layout",
    "configuration_layout",
    "ptm_layout",
]


# -- Size helpers ----------------------------------------------------------

KB = 1024
MB = 1024 * KB
GB = 1024 * MB


def get_bar_mask(size):
    """Compute the BAR mask for a given BAR *size* in bytes.

    Parameters
    ----------
    size : :class:`int`
        BAR region size (must be a power of two).

    Returns
    -------
    :class:`int`
        32-bit BAR mask value.
    """
    mask = 0
    found = 0
    for i in range(32):
        if size % 2:
            found = 1
        if found:
            mask |= (1 << i)
        size = size >> 1
    return mask


# -- Payload layouts (StructLayout) ----------------------------------------

def phy_layout(data_width, with_bar_hit=False):
    """PHY-level payload layout.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    with_bar_hit : :class:`bool`
        If ``True``, include a 6-bit ``bar_hit`` field for hardware
        BAR decode passthrough (default ``False``).

    Fields
    ------
    dat : *data_width*
        Data.
    be : *data_width // 8*
        Byte enables.
    bar_hit : 6
        BAR hit vector (only when ``with_bar_hit=True``).
    """
    fields = {
        "dat": data_width,
        "be":  data_width // 8,
    }
    if with_bar_hit:
        fields["bar_hit"] = 6
    return StructLayout(fields)


def request_layout(data_width, address_width=32):
    """Request payload layout (memory read/write requests).

    Fields
    ------
    req_id : 16
        Requester ID.
    we : 1
        Request type; 0 = Read, 1 = Write.
    adr : *address_width*
        Request address (in bytes).
    len : 10
        Request length (in DWords).
    tag : 8
        Request tag.
    dat : *data_width*
        Data.
    channel : 8
        Crossbar channel (internal routing).
    user_id : 8
        Packet identification (internal delimitation).
    """
    return StructLayout({
        "req_id":   16,
        "we":       1,
        "adr":      address_width,
        "len":      10,
        "tag":      8,
        "dat":      data_width,
        "channel":  8,
        "user_id":  8,
    })


def completion_layout(data_width, address_width=32):
    """Completion payload layout.

    Fields
    ------
    req_id : 16
        Requester ID.
    cmp_id : 16
        Completer ID.
    adr : *address_width*
        Completion address (in bytes).
    len : 10
        Completion length (in DWords).
    end : 1
        Current packet is the last completion.
    err : 1
        Completion error.
    tag : 8
        Completion tag.
    dat : *data_width*
        Data.
    channel : 8
        Crossbar channel (internal routing).
    user_id : 8
        Packet identification (internal delimitation).
    """
    return StructLayout({
        "req_id":   16,
        "cmp_id":   16,
        "adr":      address_width,
        "len":      10,
        "end":      1,
        "err":      1,
        "tag":      8,
        "dat":      data_width,
        "channel":  8,
        "user_id":  8,
    })


def configuration_layout(data_width, address_width=32):
    """Configuration request payload layout.

    Fields
    ------
    req_id : 16
        Requester ID.
    we : 1
        Configuration type; 0 = Read, 1 = Write.
    bus_number : 8
        Configuration bus number.
    device_no : 5
        Configuration device number.
    func : 3
        Configuration function number.
    ext_reg : 3
        Configuration extended register.
    register_no : 6
        Configuration register number.
    tag : 8
        Configuration tag.
    dat : *data_width*
        Data.
    channel : 8
        Crossbar channel (internal routing).
    """
    return StructLayout({
        "req_id":       16,
        "we":           1,
        "bus_number":   8,
        "device_no":    5,
        "func":         3,
        "ext_reg":      3,
        "register_no":  6,
        "tag":          8,
        "dat":          data_width,
        "channel":      8,
    })


def ptm_layout(data_width):
    """PTM (Precision Time Measurement) payload layout.

    Fields
    ------
    request : 1
        PTM request.
    response : 1
        PTM response.
    requester_id : 16
        Requester ID.
    length : 10
        Length.
    message_code : 8
        Message code.
    master_time : 64
        Master time.
    dat : *data_width*
        Data.
    channel : 8
        Crossbar channel (internal routing).
    """
    return StructLayout({
        "request":       1,
        "response":      1,
        "requester_id":  16,
        "length":        10,
        "message_code":  8,
        "master_time":   64,
        "dat":           data_width,
        "channel":       8,
    })


def msi_layout():
    """MSI (Message Signaled Interrupt) layout.

    Returns
    -------
    :class:`~amaranth.lib.data.StructLayout`
        Layout with a single ``dat`` field (8 bits).
    """
    return StructLayout({
        "dat": 8,
    })


# -- Stream signatures -----------------------------------------------------

def phy_signature(data_width, with_bar_hit=False):
    """PHY-level stream signature.

    Payload carries ``dat`` and ``be`` fields (and optionally ``bar_hit``).
    Uses ``first``/``last`` for packet framing.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    with_bar_hit : :class:`bool`
        If ``True``, include a 6-bit ``bar_hit`` field in the payload
        for hardware BAR decode passthrough (default ``False``).
    """
    return StreamSignature(
        phy_layout(data_width, with_bar_hit=with_bar_hit),
        has_first_last=True,
    )


def request_signature(data_width, address_width=32):
    """Request stream signature (memory read/write).

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    address_width : :class:`int`
        Address width in bits (default 32).
    """
    return StreamSignature(
        request_layout(data_width, address_width),
        has_first_last=True,
    )


def completion_signature(data_width, address_width=32):
    """Completion stream signature.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    address_width : :class:`int`
        Address width in bits (default 32).
    """
    return StreamSignature(
        completion_layout(data_width, address_width),
        has_first_last=True,
    )


def configuration_signature(data_width, address_width=32):
    """Configuration request stream signature.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    address_width : :class:`int`
        Address width in bits (default 32).
    """
    return StreamSignature(
        configuration_layout(data_width, address_width),
        has_first_last=True,
    )


def ptm_signature(data_width):
    """PTM stream signature.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    """
    return StreamSignature(
        ptm_layout(data_width),
        has_first_last=True,
    )


def msi_signature():
    """MSI stream signature (8-bit data, no framing)."""
    return StreamSignature(msi_layout())


def dma_signature(data_width):
    """DMA data stream signature.

    Simple data stream with first/last framing.  Reuses the generic
    DMA data signature from :mod:`amaranth_lib.dma.common`.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    """
    from amaranth_lib.dma.common import dma_data_signature
    return dma_data_signature(data_width)

"""TLP (Transaction Layer Packet) header definitions and stream layouts.

Ported from ``litepcie/litepcie/tlp/common.py``.  Uses
:class:`~amaranth.lib.data.StructLayout` for header definitions and
:class:`~amaranth_stream.Signature` for stream signatures.

The original LitePCIe code uses ``HeaderField(byte, offset, width)`` to
describe bit positions within a multi-DWORD header.  Here we use
:class:`~amaranth_stream.HeaderLayout` which stores ``(width, byte_offset)``
pairs, and flat :class:`~amaranth.lib.data.StructLayout` for the logical
field groupings.
"""

from amaranth.lib.data import StructLayout
from amaranth_stream import Signature as StreamSignature, HeaderLayout


__all__ = [
    # Constants
    "max_payload_size",
    "max_request_size",
    "fmt_dict",
    "type_dict",
    "fmt_type_dict",
    "cpl_dict",
    "tlp_common_header_length",
    # Header layouts (HeaderLayout instances)
    "tlp_common_header",
    "tlp_request_header",
    "tlp_completion_header",
    "tlp_configuration_header",
    "tlp_ptm_header",
    # Struct layouts (for direct field access)
    "tlp_request_header_layout",
    "tlp_completion_header_layout",
    "tlp_configuration_header_layout",
    "tlp_ptm_header_layout",
    # Stream signatures
    "tlp_raw_signature",
    "tlp_request_signature",
    "tlp_completion_signature",
    "tlp_configuration_signature",
    "tlp_ptm_signature",
    # Helpers
    "dword_endianness_swap",
]


# -- Constants -------------------------------------------------------------

# Maximum payload size and request size (in bytes).
max_payload_size = 512
max_request_size = 512

# Format (fmt) field of different types of TLPs.
fmt_dict = {
    "mem_rd32": 0b00,   # Memory Read Request  (32-bit).
    "mem_rd64": 0b01,   # Memory Read Request  (64-bit).
    "mem_wr32": 0b10,   # Memory Write Request (32-bit).
    "mem_wr64": 0b11,   # Memory Write Request (64-bit).
    "cpld":     0b10,   # Completion with Data.
    "cpl":      0b00,   # Completion without Data.
    "cfg_rd0":  0b00,   # Configuration Read Request (Type 0).
    "cfg_wr0":  0b10,   # Configuration Write Request (Type 0).
    "ptm_req":  0b01,   # PTM Request.
    "ptm_res":  0b11,   # PTM Response.
}

# Type (type) field of different types of TLPs.
type_dict = {
    "mem_rd32": 0b00000,  # Memory Read Request  (32-bit).
    "mem_rd64": 0b00000,  # Memory Read Request  (64-bit).
    "mem_wr32": 0b00000,  # Memory Write Request (32-bit).
    "mem_wr64": 0b00000,  # Memory Write Request (64-bit).
    "cpld":     0b01010,  # Completion with Data.
    "cpl":      0b01010,  # Completion without Data.
    "cfg_rd0":  0b00100,  # Configuration Read Request (Type 0).
    "cfg_wr0":  0b00100,  # Configuration Write Request (Type 0).
    "ptm_req":  0b10100,  # PTM Request.
    "ptm_res":  0b10100,  # PTM Response.
}

# Combined Format + Type fields (7 bits: fmt[1:0] << 5 | type[4:0]).
fmt_type_dict = {
    "mem_rd32": 0b00_00000,  # Memory Read Request  (32-bit).
    "mem_rd64": 0b01_00000,  # Memory Read Request  (64-bit).
    "mem_wr32": 0b10_00000,  # Memory Write Request (32-bit).
    "mem_wr64": 0b11_00000,  # Memory Write Request (64-bit).
    "cpld":     0b10_01010,  # Completion with Data.
    "cpl":      0b00_01010,  # Completion without Data.
    "cfg_rd0":  0b00_00100,  # Configuration Read Request (Type 0).
    "cfg_wr0":  0b10_00100,  # Configuration Write Request (Type 0).
    "ptm_req":  0b01_10100,  # PTM Request.
    "ptm_res":  0b11_10100,  # PTM Response.
}

# Completion Status (cpl) field of Completion TLPs.
cpl_dict = {
    "sc":  0b000,  # Successful Completion.
    "ur":  0b001,  # Unsupported Request.
    "crs": 0b010,  # Configuration Request Retry Status.
    "ca":  0b011,  # Completer Abort.
}


# -- TLP common header length (bytes) -------------------------------------

tlp_common_header_length = 16  # 4 DWORDs = 16 bytes.


# -- Header layouts (HeaderLayout) -----------------------------------------
#
# HeaderLayout fields: name → (width_in_bits, byte_offset)
#
# These mirror the original LitePCIe HeaderField(byte=N*4, offset=M, width=W)
# definitions.  The byte_offset here is the byte position of the field's
# least-significant bit within the header.

tlp_common_header = HeaderLayout({
    "fmt":  (2,  0 * 4),  # DW0[31:30] — but stored at byte offset 0.
    "type": (5,  0 * 4),  # DW0[28:24].
})

tlp_request_header = HeaderLayout({
    # DW0
    "fmt":          (2,  0 * 4),
    "type":         (5,  0 * 4),
    "tc":           (3,  0 * 4),
    "td":           (1,  0 * 4),
    "ep":           (1,  0 * 4),
    "attr":         (2,  0 * 4),
    "length":       (10, 0 * 4),
    # DW1
    "requester_id": (16, 1 * 4),
    "tag":          (8,  1 * 4),
    "last_be":      (4,  1 * 4),
    "first_be":     (4,  1 * 4),
    # DW2-DW3
    "address":      (64, 2 * 4),
})

tlp_completion_header = HeaderLayout({
    # DW0
    "fmt":           (2,  0 * 4),
    "type":          (5,  0 * 4),
    "tc":            (3,  0 * 4),
    "td":            (1,  0 * 4),
    "ep":            (1,  0 * 4),
    "attr":          (2,  0 * 4),
    "length":        (10, 0 * 4),
    # DW1
    "completer_id":  (16, 1 * 4),
    "status":        (3,  1 * 4),
    "bcm":           (1,  1 * 4),
    "byte_count":    (12, 1 * 4),
    # DW2
    "requester_id":  (16, 2 * 4),
    "tag":           (8,  2 * 4),
    "lower_address": (7,  2 * 4),
})

tlp_configuration_header = HeaderLayout({
    # DW0
    "fmt":          (2,  0 * 4),
    "type":         (5,  0 * 4),
    "tc":           (3,  0 * 4),
    "td":           (1,  0 * 4),
    "ep":           (1,  0 * 4),
    "attr":         (2,  0 * 4),
    "length":       (10, 0 * 4),
    # DW1
    "requester_id": (16, 1 * 4),
    "tag":          (8,  1 * 4),
    "last_be":      (4,  1 * 4),
    "first_be":     (4,  1 * 4),
    # DW2
    "bus_number":   (8,  2 * 4),
    "device_no":    (5,  2 * 4),
    "func":         (3,  2 * 4),
    "ext_reg":      (3,  2 * 4),
    "register_no":  (6,  2 * 4),
})

tlp_ptm_header = HeaderLayout({
    # DW0
    "fmt":          (2,  0 * 4),
    "type":         (5,  0 * 4),
    "tc":           (3,  0 * 4),
    "ln":           (1,  0 * 4),
    "th":           (1,  0 * 4),
    "td":           (1,  0 * 4),
    "ep":           (1,  0 * 4),
    "attr":         (2,  0 * 4),
    "length":       (10, 0 * 4),
    # DW1
    "requester_id": (16, 1 * 4),
    "message_code": (8,  1 * 4),
    # DW2-DW3
    "master_time":  (64, 2 * 4),
})


# -- Struct layouts (for direct field access without byte offsets) ----------

tlp_request_header_layout = StructLayout({
    "fmt":          2,
    "type":         5,
    "tc":           3,
    "td":           1,
    "ep":           1,
    "attr":         2,
    "length":       10,
    "requester_id": 16,
    "tag":          8,
    "last_be":      4,
    "first_be":     4,
    "address":      64,
})

tlp_completion_header_layout = StructLayout({
    "fmt":           2,
    "type":          5,
    "tc":            3,
    "td":            1,
    "ep":            1,
    "attr":          2,
    "length":        10,
    "completer_id":  16,
    "status":        3,
    "bcm":           1,
    "byte_count":    12,
    "requester_id":  16,
    "tag":           8,
    "lower_address": 7,
})

tlp_configuration_header_layout = StructLayout({
    "fmt":          2,
    "type":         5,
    "tc":           3,
    "td":           1,
    "ep":           1,
    "attr":         2,
    "length":       10,
    "requester_id": 16,
    "tag":          8,
    "last_be":      4,
    "first_be":     4,
    "bus_number":   8,
    "device_no":    5,
    "func":         3,
    "ext_reg":      3,
    "register_no":  6,
})

tlp_ptm_header_layout = StructLayout({
    "fmt":          2,
    "type":         5,
    "tc":           3,
    "ln":           1,
    "th":           1,
    "td":           1,
    "ep":           1,
    "attr":         2,
    "length":       10,
    "requester_id": 16,
    "message_code": 8,
    "master_time":  64,
})


# -- Stream signatures -----------------------------------------------------

def tlp_raw_signature(data_width):
    """Raw TLP stream signature.

    Payload carries ``fmt``, ``header``, ``dat``, and ``be`` fields.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    """
    return StreamSignature(
        StructLayout({
            "fmt":    2,
            "header": 4 * 32,       # 128-bit header (4 DWORDs).
            "dat":    data_width,
            "be":     data_width // 8,
        }),
        has_first_last=True,
    )


def _struct_to_dict(struct_layout):
    """Extract {name: width} from a StructLayout."""
    from amaranth.hdl import Shape
    return {name: Shape.cast(field.shape).width for name, field in struct_layout}


def tlp_request_signature(data_width):
    """Request TLP stream signature.

    Payload carries the request header fields plus ``dat`` and ``be``.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    """
    fields = _struct_to_dict(tlp_request_header_layout)
    fields["dat"] = data_width
    fields["be"] = data_width // 8
    return StreamSignature(
        StructLayout(fields),
        has_first_last=True,
    )


def tlp_completion_signature(data_width):
    """Completion TLP stream signature.

    Payload carries the completion header fields plus ``dat`` and ``be``.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    """
    fields = _struct_to_dict(tlp_completion_header_layout)
    fields["dat"] = data_width
    fields["be"] = data_width // 8
    return StreamSignature(
        StructLayout(fields),
        has_first_last=True,
    )


def tlp_configuration_signature(data_width):
    """Configuration TLP stream signature.

    Payload carries the configuration header fields plus ``dat`` and ``be``.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    """
    fields = _struct_to_dict(tlp_configuration_header_layout)
    fields["dat"] = data_width
    fields["be"] = data_width // 8
    return StreamSignature(
        StructLayout(fields),
        has_first_last=True,
    )


def tlp_ptm_signature(data_width):
    """PTM TLP stream signature.

    Payload carries the PTM header fields plus ``dat`` and ``be``.

    Parameters
    ----------
    data_width : :class:`int`
        Data bus width in bits.
    """
    fields = _struct_to_dict(tlp_ptm_header_layout)
    fields["dat"] = data_width
    fields["be"] = data_width // 8
    return StreamSignature(
        StructLayout(fields),
        has_first_last=True,
    )


# -- Helpers ---------------------------------------------------------------

def dword_endianness_swap(src, dst, data_width, endianness, *, mode="dat", ndwords=None):
    """Generate combinational assignments for DWORD-level endianness swap.

    Parameters
    ----------
    src : :class:`~amaranth.hdl.Signal`
        Source signal.
    dst : :class:`~amaranth.hdl.Signal`
        Destination signal.
    data_width : :class:`int`
        Width of the data in bits (must be a multiple of 32).
    endianness : ``"little"``, ``"big"``, or ``"native"``
        Target endianness.  ``"native"`` performs no swap (pass-through).
    mode : ``"dat"`` or ``"be"``
        ``"dat"`` swaps bytes within each DWORD (32-bit granularity).
        ``"be"`` swaps bits within each nibble (4-bit granularity).
    ndwords : :class:`int` or ``None``
        Number of DWORDs to process.  Defaults to ``data_width // 32``.

    Returns
    -------
    :class:`list`
        List of combinational assignment statements.
    """
    from amaranth import Cat

    assert len(src) == len(dst)
    assert data_width % 32 == 0
    assert mode in ("dat", "be")

    nbits = {"dat": 32, "be": 4}[mode]
    if ndwords is None:
        ndwords = data_width // 32

    r = []
    for n in range(ndwords):
        low = n * nbits
        high = (n + 1) * nbits
        if endianness in ("little", "native"):
            # "native" means no swap needed — same as little-endian pass-through
            r.append(dst[low:high].eq(src[low:high]))
        elif endianness == "big":
            # Reverse bytes (dat) or bits (be) within each DWORD.
            chunk = src[low:high]
            if mode == "dat":
                # Reverse 4 bytes within the 32-bit DWORD.
                reversed_chunk = Cat(
                    chunk[24:32], chunk[16:24], chunk[8:16], chunk[0:8]
                )
            else:
                # Reverse 4 bits within the nibble.
                reversed_chunk = Cat(
                    chunk[3], chunk[2], chunk[1], chunk[0]
                )
            r.append(dst[low:high].eq(reversed_chunk))
        else:
            raise ValueError(f"endianness must be 'little', 'big', or 'native', got {endianness!r}")
    return r

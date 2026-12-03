"""Bounded epdiy RLE, without BLE or dashboard dependencies.

Encoding/packet boundaries adapted from AgentMing/zkc42v-ai-usage bleprobe.py
at 27c31bf22cbe3cfe387101bd7fcb1834423a406c (MIT).
Copyright (c) 2026 e-paper contributors. Full license: reference/agentming/LICENSE.
"""


def compress(data, *, max_literal=127):
    if not 1 <= max_literal <= 127:
        raise ValueError("RLE literal limit must be 1..127")
    output, index = bytearray(), 0
    while index < len(data):
        run = 1
        while index + run < len(data) and run < 130 and data[index + run] == data[index]:
            run += 1
        if run >= 3:
            output.extend((0x80 | (run - 3), data[index]))
            index += run
        else:
            start = index
            while index < len(data) and index - start < max_literal:
                if index + 2 < len(data) and data[index] == data[index + 1] == data[index + 2]:
                    break
                index += 1
            output.append(index - start - 1)
            output.extend(data[start:index])
    return bytes(output)


def decode(data, *, maximum):
    output, index = bytearray(), 0
    while index < len(data):
        code = data[index]
        index += 1
        count = (code & 127) + 3 if code & 128 else code + 1
        needed = 1 if code & 128 else count
        if index + needed > len(data) or len(output) + count > maximum:
            raise ValueError("Malformed or oversized RLE")
        output.extend(bytes((data[index],)) * count if code & 128 else data[index:index + count])
        index += needed
    return bytes(output)


def split_codes(encoded, *, limit):
    """Each packet contains complete RLE records; reject unsupported small MTUs."""
    if not 2 <= limit <= 242:
        raise ValueError("RLE payload limit must be 2..242")
    index, start = 0, 0
    while index < len(encoded):
        code_length = 2 if encoded[index] & 128 else encoded[index] + 2
        if code_length > limit or index + code_length > len(encoded):
            raise ValueError("Invalid or oversized RLE code")
        if index - start + code_length > limit:
            yield encoded[start:index]
            start = index
        index += code_length
    if index > start:
        yield encoded[start:index]


def encode_chunks(plane, *, limit=242):
    if not plane or not 2 <= limit <= 242:
        raise ValueError("Expected nonempty bitplane and reviewed RLE payload limit")
    encoded = compress(plane, max_literal=min(127, limit - 1))
    chunks = tuple(split_codes(encoded, limit=limit))
    # Check each independently as the firmware decodes individual packets.
    recovered = b"".join(decode(chunk, maximum=len(plane)) for chunk in chunks)
    if recovered != plane:
        raise ValueError("RLE packet round-trip mismatch")
    return chunks

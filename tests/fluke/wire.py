"""Helpers for tests that look at what the host wrote to the simulated serial port."""


def sent_lines(writes):
    """`(position, bytes)` for each command in a list of port writes. The link writes a command one byte at a
    time, so those are joined up to their CR (`position` is the index of that last write); any other write
    (a setup block, ESC) is one entry as it was written."""
    found, pending = [], bytearray()
    for position, data in enumerate(writes):
        if len(data) == 1 and data != b"\x1b":
            pending += data
            if data == b"\r":
                found.append((position, bytes(pending)))
                pending.clear()
        else:
            if pending:
                found.append((position - 1, bytes(pending)))
                pending.clear()
            found.append((position, data))
    if pending:
        found.append((len(writes) - 1, bytes(pending)))
    return found


def sent(writes):
    """Just the bytes of each command, in order."""
    return [data for _, data in sent_lines(writes)]

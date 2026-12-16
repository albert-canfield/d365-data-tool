from __future__ import annotations

import socket

from d365tool.cli.ui import pick_port


def test_free_port_is_kept():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    assert pick_port("127.0.0.1", free) == free


def test_busy_port_falls_back_to_a_free_one():
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        taken = busy.getsockname()[1]
        other = pick_port("127.0.0.1", taken)
    assert other != taken and other > 0


def test_zero_means_any_free_port():
    assert pick_port("127.0.0.1", 0) > 0

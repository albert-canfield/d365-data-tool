from __future__ import annotations

from d365tool.cli import _common


def test_fail_keeps_square_brackets(capsys):
    _common.fail("install the extra (pip install 'd365-data-tool[tds]')")
    assert "d365-data-tool[tds]" in capsys.readouterr().err

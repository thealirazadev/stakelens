"""The transaction worker's command line refuses amounts it could never send correctly."""

import sys

import pytest

from app import txworker


@pytest.mark.parametrize("tokens", ["0", "-5", "1.5", "lots"])
def test_fund_rewards_refuses_an_amount_that_is_not_a_positive_whole_number(
    tokens: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["txworker", "fund-rewards", "--tokens", tokens, "--key", "k"])
    # The settings and database are never reached: argparse stops first, with usage exit 2.
    monkeypatch.setattr(txworker, "get_settings", lambda: pytest.fail("parsed past --tokens"))
    with pytest.raises(SystemExit) as exit_info:
        txworker.main()
    assert exit_info.value.code == 2
    assert "--tokens" in capsys.readouterr().err


def test_positive_tokens_accepts_a_whole_number() -> None:
    assert txworker.positive_tokens("1000") == 1000

import pytest

from patchwork_use.runtime.channel_router import ChannelRouter


@pytest.mark.parametrize("failure", ["low", "error", "exception", "invalid"])
def test_uncertain_write_never_replayed(failure):
    calls = []
    router = ChannelRouter()

    def apply(params):
        calls.append(1)
        if failure == "exception":
            raise TimeoutError
        return {"ok": failure != "error", "confidence": None if failure == "invalid" else 0.3}

    router.register("consume", apply)
    router.register("consume", apply, tier=1, provider_name="backup")
    result = router.route("consume")
    assert not result.ok and result.reason.startswith("WRITE_OUTCOME_UNKNOWN:")
    assert result.result["requires_reconciliation"]
    assert calls == [1]


def test_write_cannot_be_cached_or_mixed_with_reader():
    calls = []
    router = ChannelRouter()
    router.register("consume", lambda p: calls.append(1) or {"ok": True}, cache_ttl_s=30)
    assert router.route("consume").ok
    assert router.route("consume").ok
    router.register("consume", lambda p: {}, side_effect="read_only", provider_name="other")
    assert router.route("consume").reason.startswith("MIXED_SIDE_EFFECTS:")
    assert calls == [1, 1]


def test_explicit_decline_allows_fallback():
    router = ChannelRouter()
    router.register("write", lambda p: {"ok": False, "execution_status": "not_applied"})
    router.register("write", lambda p: {"ok": True}, tier=1, provider_name="backup")
    assert router.route("write").chosen_provider == "backup"


def test_doctor_without_runtime(monkeypatch, capsys):
    import json
    import sys

    from patchwork_use.preflight import main

    monkeypatch.setitem(sys.modules, "patchwork_use.cli", None)
    monkeypatch.setenv("GEMINI_API_KEY", "secret-test-value")
    monkeypatch.setattr(sys, "argv", ["patchwork-use", "doctor", "--json"])
    assert main() == 0
    output = capsys.readouterr().out
    assert "secret-test-value" not in output
    assert json.loads(output)["cloud"] == "unchecked"

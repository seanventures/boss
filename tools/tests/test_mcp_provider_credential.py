import asyncio
import json
import sys

import pytest

from tools.mcp_provider_credential import ProviderCredential, ProviderSignInRequired


def test_acquisition_coalesces_renews_and_uses_valid_token_during_outage(tmp_path):
    output = tmp_path / "response"
    def issue(value):
        output.write_text(json.dumps({"access_token": value, "expires_in": 120}))
    provider = ProviderCredential([sys.executable, "-c", "import sys;print(open(sys.argv[1]).read())",
                                   str(output)], "TEST_TOKEN")
    async def exercise():
        issue("first")
        assert await asyncio.gather(provider.current(), provider.current()) == ["first", "first"]
        issue("second")
        assert await provider.current() == "first"
        provider.refresh_at = 0
        assert await provider.current() == "second"
        output.write_text("invalid")
        provider.refresh_at = 0
        assert await provider.current() == "second"
        provider.expires = 0
        with pytest.raises(ProviderSignInRequired):
            await provider.current()
    asyncio.run(exercise())


def test_provider_configuration_stays_local_and_token_scoped():
    with pytest.raises(ValueError):
        ProviderCredential(["relative"], "ACCESS_TOKEN")
    with pytest.raises(ValueError):
        ProviderCredential(["/usr/bin/false"], "PATH")

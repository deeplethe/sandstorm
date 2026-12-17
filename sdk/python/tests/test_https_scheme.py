"""A private CA must apply to case-insensitive HTTPS URL schemes."""
import pytest

from sandstorm import Controller


@pytest.mark.parametrize("scheme", ["HTTPS", "hTtPs"])
def test_https_scheme_does_not_silently_skip_the_configured_ca(tmp_path, scheme):
    missing_ca = str(tmp_path / "missing.pem")
    with pytest.raises(OSError):
        Controller(base_url=f"{scheme}://master.invalid", ca_file=missing_ca)

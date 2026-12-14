import json
import os

import pytest

from herdr_master.cockpit.auth import (
    AuthError,
    CockpitAuthStore,
    RateLimitError,
    render_systemd_unit,
    totp_code,
    verify_totp,
)


def test_systemd_unit_sets_user_local_bin_path(tmp_path):
    unit = render_systemd_unit(
        executable="aihead", env_file=tmp_path / "env", working_dir=tmp_path
    )
    assert "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin\n" in unit


def test_rfc6238_vector():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert totp_code(secret, for_time=59, digits=8) == "94287082"


def test_totp_replay_and_device(tmp_path):
    store = CockpitAuthStore(tmp_path)
    secret = store.setup_totp("user")["secret"]
    code = totp_code(secret)
    assert verify_totp(secret, code) is not None
    result = store.verify_totp_and_issue_device(code, device_name="test")
    assert store.validate_device_token(result["session_token"])["name"] == "test"
    with pytest.raises(AuthError):
        store.verify_totp_and_issue_device(code, device_name="test")
    data = json.loads((tmp_path / "auth.json").read_text())
    assert result["session_token"] not in json.dumps(data)
    assert os.stat(tmp_path / "auth.json").st_mode & 0o777 == 0o600
    assert store.revoke_device(result["device"]["id"])
    assert store.validate_device_token(result["session_token"]) is None


def test_pairing_one_time_and_rate_limit(tmp_path):
    store = CockpitAuthStore(tmp_path)
    code = store.create_pairing_code()["code"]
    store.redeem_pairing_code(code, device_name="browser")
    for _ in range(5):
        with pytest.raises(AuthError):
            store.redeem_pairing_code(code, device_name="browser", client_ip="one")
    with pytest.raises(RateLimitError):
        store.redeem_pairing_code(code, device_name="browser", client_ip="one")

import pytest

from lantai.security.secret_guard import find_secret_shapes, redact_secret_text


def test_detects_openai_key_shape():
    assert find_secret_shapes("key is sk-abcdefghijklmnopqrstuvwx") == ["openai_key"]


def test_detects_fullwidth_key_after_nfkc():
    assert find_secret_shapes("ｓｋ-abcdefghijklmnopqrstuvwx") == ["openai_key"]


def test_plain_text_has_no_hit():
    assert find_secret_shapes("just a normal sentence about code") == []


def test_detects_aws_access_key_shape():
    assert find_secret_shapes("AKIA" + "0" * 16) == ["aws_access_key"]


def test_redacts_multiple_credential_shapes_without_touching_normal_text():
    openai_key = "sk-" + "a" * 24
    github_pat = "github_pat_" + "a" * 70
    slack_token = "xoxb-" + "a" * 30
    jwt = ".".join(["a" * 12, "b" * 12, "c" * 12])
    text = (
        f"中文备注 20261208，{openai_key}，{github_pat}，{slack_token}，"
        f"Authorization: Bearer {jwt}，正常数字 123456。"
    )

    redacted = redact_secret_text(text, enabled=True)

    assert openai_key not in redacted
    assert github_pat not in redacted
    assert slack_token not in redacted
    assert jwt not in redacted
    assert "中文备注 20261208" in redacted
    assert "正常数字 123456" in redacted
    assert redacted.count("<redacted:") == 4


def test_redaction_is_disabled_by_default():
    key = "sk-" + "b" * 24
    assert redact_secret_text(f"记住 {key}") == f"记住 {key}"


def test_redaction_preserves_unmatched_fullwidth_prose():
    text = "普通全角：ＡＢＣ１２３，中文句子保持原样。"
    assert redact_secret_text(text, enabled=True) == text


def test_redacts_url_password_and_credential_assignment():
    text = "postgres://app:Hunter2pass@db.local:5432/lantai DB_PASSWORD=Hunter2pass"

    redacted = redact_secret_text(text, enabled=True)

    assert "Hunter2pass" not in redacted
    assert "postgres://app:<redacted:url_password>@db.local:5432/lantai" in redacted
    assert "DB_PASSWORD=<redacted:credential_assignment>" in redacted


@pytest.mark.parametrize(
    "name",
    ["PASSWORD", "PASSWD", "TOKEN", "SECRET", "API_KEY", "PRIVATE_KEY", "ACCESS_KEY", "token"],
)
def test_redacts_bare_credential_assignment(name):
    text = f"正常备注 {name}=synthetic-canary 保留备注"

    assert find_secret_shapes(text) == ["credential_assignment"]
    assert redact_secret_text(text, enabled=True) == (
        f"正常备注 {name}=<redacted:credential_assignment> 保留备注"
    )
    assert redact_secret_text(text, enabled=False) == text


def test_redaction_preserves_assignment_name_when_value_repeats_it():
    assert redact_secret_text("PASSWORD=PASSWORD", enabled=True) == (
        "PASSWORD=<redacted:credential_assignment>"
    )

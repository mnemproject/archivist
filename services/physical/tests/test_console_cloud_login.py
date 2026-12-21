"""The Overview's "Console login" card for a console on the person's own Google Cloud project."""
from physical.console import pages


def test_card_says_access_isolation_and_risks_and_gives_the_command():
    html = pages.cloud_console_login_card("example-project-id")
    for w in ("What it does", "Access it uses", "Isolation", "Risks", "revoke"):
        assert w in html
    assert "arann cloud-console create-owner example-project-id --email" in html
    assert "arann cloud-console reset-password example-project-id" in html
    assert "password" in html and "PYTHONPATH" not in html and "SELFHOST" not in html


def test_the_name_is_escaped():
    assert "<script>" not in pages.cloud_console_login_card("<script>")

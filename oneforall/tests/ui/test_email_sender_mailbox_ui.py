"""The Email Settings page keeps a sender typed as `Name <address>` through a real save and reload: both request
cleaners run in the live app."""


def test_a_sender_with_a_name_and_address_survives_save_and_reload(login_as, live_app):
    page = login_as("super_admin")
    page.goto(f"{live_app}/admin/email")
    page.wait_for_selector("#saveRow")
    page.locator('[data-provider-id="smtp"]').click()
    page.fill("#fSmtpHostCustom", "smtp.example.test")
    page.fill("#fSmtpPortCustom", "587")
    page.fill("#fSmtpUserCustom", "emailapikey")
    page.fill("#fSmtpFromCustom", "ThemisIQ <admin@example.test>")
    with page.expect_response(lambda r: r.url.endswith("/api/admin/email-config") and r.request.method == "POST") as saved:
        page.click("#saveEmailConfigBtn")
    assert saved.value.ok
    page.reload()
    page.wait_for_function("() => document.getElementById('fSmtpHostCustom').value === 'smtp.example.test'")
    assert page.locator("#fSmtpFromCustom").input_value() == "ThemisIQ <admin@example.test>"
    assert not page.console_errors

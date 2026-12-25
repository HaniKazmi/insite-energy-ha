"""Tests for the Insite Energy client."""
from __future__ import annotations

import asyncio
import copy
from http.cookies import SimpleCookie
import json

import aiohttp
import pytest
from yarl import URL

from custom_components.insite_energy.api import (
    InsiteApiError,
    InsiteAuthError,
    InsiteClient,
    InsiteTwoFactorInvalid,
    InsiteTwoFactorRequired,
    _parse_view_model,
    strict_cookie_jar,
)
from custom_components.insite_energy.const import (
    CHECK_TWO_FACTOR_URL,
    DETAILS_URL,
    LOGIN_URL,
    MY_ACCOUNT_URL,
    REGISTRATION_LOGIN_URL,
    RESEND_CODE_URL,
    RESEND_ENABLE_URL,
    TWO_FACTOR_URL,
    VALIDATE_ACCOUNT_URL,
)

# Carries the inline `genericError` script the real page always renders. Its
# text matches the transient-login regex, so a fixture without it lets the
# client agree with the tests that a wrong password raises InsiteAuthError while
# the live site produces an endless retry instead.
LOGIN_PAGE = (
    "<script>var genericError = 'We are unable to process your request at this "
    "time. Please try again later.'; var base64AuthKey = 'login-key';</script>"
    '<form><input name="__RequestVerificationToken" type="hidden" '
    'value="tok-123" /></form>'
)


VERIFY_PAGE = (
    "<script>var base64AuthKey = 'verify-key';</script>"
    '<form id="verifyForm"><input type="checkbox" name="RememberBrowser"></form>'
)

VERIFY_URL = f"{TWO_FACTOR_URL}?email=user%40example.com&isSubsequent=true"


class FakeCookie:
    """A jar entry, which the client reads by key and value alone."""

    def __init__(self, key: str, value: str) -> None:
        self.key = key
        self.value = value


class FakeCookieJar:
    """Records what the client puts in and hands the same back."""

    def __init__(self) -> None:
        self._cookies: dict[str, str] = {}

    def update_cookies(self, cookies, response_url=None) -> None:
        self._cookies.update(cookies)

    def __iter__(self):
        return iter(
            FakeCookie(key, value) for key, value in self._cookies.items()
        )


def details_page(view_model: dict) -> str:
    """Render a details page carrying the given viewModel."""
    return f"<html><script>var viewModel = {json.dumps(view_model)};</script></html>"


class FakeResponse:
    """Stands in for a ClientResponse, with a settable final URL.

    aioresponses doesn't work against the pinned aiohttp, and the client's
    auth detection turns on the URL it *landed* on after redirects, so the
    fake needs to control that directly.
    """

    def __init__(
        self,
        final_url: str,
        status: int = 200,
        body: str = "",
        cookies: dict[str, str] | None = None,
    ) -> None:
        self.url = URL(final_url)
        self.status = status
        self._body = body
        self.cookies = cookies or {}

    async def text(self) -> str:
        return self._body

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc_info) -> bool:
        return False


class FakeSession:
    """Serves queued responses and records the request sequence."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self._queues: dict[tuple[str, str], list] = {}
        self.cookie_jar = FakeCookieJar()

    def add(self, method: str, url: str, response) -> None:
        self._queues.setdefault((method, url), []).append(response)

    def get(self, url: str, **kwargs):
        return self._take("GET", url)

    def post(self, url: str, **kwargs):
        return self._take("POST", url)

    def _take(self, method: str, url: str):
        self.requests.append((method, url))
        queue = self._queues.get((method, url))
        if not queue:
            raise AssertionError(f"unexpected request: {method} {url}")
        response = queue.pop(0)
        if isinstance(response, Exception):
            raise response
        if response.cookies:
            self.cookie_jar.update_cookies(response.cookies)
        return response


@pytest.fixture
def session() -> FakeSession:
    """A fake session with no responses queued."""
    return FakeSession()


def queue_login_gate(session: FakeSession, sign_in_status: str = "Success") -> None:
    """Queue the two checks the client makes before it posts the login form."""
    session.add(
        "POST",
        VALIDATE_ACCOUNT_URL,
        FakeResponse(VALIDATE_ACCOUNT_URL, body=json.dumps({"ErrorCode": ""})),
    )
    session.add(
        "POST",
        CHECK_TWO_FACTOR_URL,
        FakeResponse(
            CHECK_TWO_FACTOR_URL,
            body=json.dumps({"IsSuccess": True, "signInStatus": sign_in_status}),
        ),
    )


# A poll logs in with the plain form: fetch the page for its token, post the
# credentials. The site's own account/2FA checks belong to the reauth flow, not
# here - a poll that already holds a verified-browser cookie lands straight on
# the details page.
LOGIN_SEQUENCE = [("GET", LOGIN_URL), ("POST", LOGIN_URL)]


def queue_successful_login(session: FakeSession, view_model: dict) -> None:
    """Queue the GET+POST pair for a full login."""
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, body=LOGIN_PAGE))
    session.add(
        "POST", LOGIN_URL, FakeResponse(DETAILS_URL, body=details_page(view_model))
    )


async def test_cold_login_returns_view_model(session, view_model):
    """A first call logs in and reads the viewModel out of the response."""
    queue_successful_login(session, view_model)

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data() == view_model
    assert session.requests == LOGIN_SEQUENCE


async def test_warm_call_skips_the_login(session, view_model):
    """Once authenticated we hit the details page only.

    This is the point of the rework: a login costs 6-30s, and while the cookie
    is valid the login page redirects away and yields no CSRF token, so the
    old code failed outright on the second poll.
    """
    queue_successful_login(session, view_model)
    session.add(
        "GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(view_model))
    )
    session.add(
        "GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(view_model))
    )

    client = InsiteClient(session, "user@example.com", "pw")
    await client.async_get_data()
    await client.async_get_data()
    await client.async_get_data()

    assert session.requests == [
        *LOGIN_SEQUENCE,
        ("GET", DETAILS_URL),
        ("GET", DETAILS_URL),
    ]


async def test_expired_session_falls_back_to_login(session, view_model):
    """A bounce to the login page triggers a fresh login."""
    # Logged out, /Customer/Details lands on /Account/Login?ReturnUrl=...
    session.add(
        "GET",
        DETAILS_URL,
        FakeResponse(f"{LOGIN_URL}?ReturnUrl=/Customer/Details", body=LOGIN_PAGE),
    )
    queue_successful_login(session, view_model)

    client = InsiteClient(session, "user@example.com", "pw")
    client._authenticated = True  # stale
    assert await client.async_get_data() == view_model
    assert session.requests == [("GET", DETAILS_URL), *LOGIN_SEQUENCE]


async def test_already_logged_in_login_page_redirect(session, view_model):
    """A login page that redirects to details is used, not treated as an error."""
    session.add(
        "GET", LOGIN_URL, FakeResponse(DETAILS_URL, body=details_page(view_model))
    )

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data() == view_model


async def test_bad_password_raises_auth_error(session):
    """A login that lands back on the login page means bad credentials."""
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, body=LOGIN_PAGE))
    queue_login_gate(session)
    session.add("POST", LOGIN_URL, FakeResponse(LOGIN_URL, body=LOGIN_PAGE))

    client = InsiteClient(session, "user@example.com", "wrong")
    with pytest.raises(InsiteAuthError):
        await client.async_get_data()


async def test_lockout_message_is_not_reported_as_bad_credentials(session):
    """A lockout notice in the rendered page keeps polling on the retry ladder.

    Treating it as a bad password stops polls until the user re-enters a
    password that was correct all along.
    """
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, body=LOGIN_PAGE))
    queue_login_gate(session)
    session.add(
        "POST",
        LOGIN_URL,
        FakeResponse(
            LOGIN_URL,
            body=LOGIN_PAGE + "<p>Your account is locked out.</p>",
        ),
    )

    client = InsiteClient(session, "user@example.com", "pw")
    with pytest.raises(InsiteApiError) as err:
        await client.async_get_data()
    assert not isinstance(err.value, InsiteAuthError)


async def test_outage_is_not_reported_as_bad_credentials(session):
    """A 503 must not look like an invalid password."""
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, status=503, body="maintenance"))

    client = InsiteClient(session, "user@example.com", "pw")
    with pytest.raises(InsiteApiError) as err:
        await client.async_get_data()
    assert not isinstance(err.value, InsiteAuthError)


async def test_unexpected_landing_page_is_not_an_auth_error(session):
    """Being redirected somewhere unknown is a site problem, not a bad password."""
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, body=LOGIN_PAGE))
    queue_login_gate(session)
    session.add(
        "POST",
        LOGIN_URL,
        FakeResponse("https://my.insite-energy.co.uk/Account/Terms", body="accept"),
    )

    client = InsiteClient(session, "user@example.com", "pw")
    with pytest.raises(InsiteApiError) as err:
        await client.async_get_data()
    assert not isinstance(err.value, InsiteAuthError)


async def test_two_factor_landing_page_asks_for_a_code(session):
    """A login that reaches the code form is an auth failure, not a site fault.

    Retrying it can only ever land on the same form, so it has to stop polling
    and ask the user rather than sit on the update ladder.
    """
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, body=LOGIN_PAGE))
    session.add("POST", LOGIN_URL, FakeResponse(TWO_FACTOR_URL, body=VERIFY_PAGE))

    client = InsiteClient(session, "user@example.com", "pw")
    with pytest.raises(InsiteTwoFactorRequired):
        await client.async_get_data()


async def test_two_factor_is_recognised_by_the_form_it_renders(session):
    """The code form is honoured wherever the site chooses to serve it.

    Keying only on the known path turns a moved form into "unexpected page",
    which retries for ever instead of asking for the code that would fix it.
    """
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, body=LOGIN_PAGE))
    session.add(
        "POST",
        LOGIN_URL,
        FakeResponse(
            "https://my.insite-energy.co.uk/Account/SendCode", body=VERIFY_PAGE
        ),
    )

    client = InsiteClient(session, "user@example.com", "pw")
    with pytest.raises(InsiteTwoFactorRequired):
        await client.async_get_data()


def queue_two_factor_request(session: FakeSession) -> None:
    """Queue a failed poll that asks for a code, then the code request itself.

    A poll first: the login form lands on the code form, which is the auth
    failure that prompts reauth. Then the reauth's own chain - the login page
    for its key, the account and 2FA checks, and the verify page for its key.
    """
    # The poll: login form -> code form.
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, body=LOGIN_PAGE))
    session.add("POST", LOGIN_URL, FakeResponse(TWO_FACTOR_URL, body=VERIFY_PAGE))
    # async_start_two_factor: page key, the two checks, verify-page key.
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, body=LOGIN_PAGE))
    queue_login_gate(session, sign_in_status="RequiresVerification")
    session.add("GET", VERIFY_URL, FakeResponse(VERIFY_URL, body=VERIFY_PAGE))


async def begin_verification(session: FakeSession) -> InsiteClient:
    """Drive a client to the point where it is waiting for a code."""
    client = InsiteClient(session, "user@example.com", "pw")
    with pytest.raises(InsiteTwoFactorRequired):
        await client.async_get_data()
    await client.async_start_two_factor()
    return client


async def test_a_remembered_browser_logs_in_without_a_code(session, view_model):
    """A verified browser reaches the details page from the login form alone.

    The remembered-browser cookie is what the login POST trades for the details
    page; the poll never has to touch the 2FA endpoints, and so never draws a
    fresh code.
    """
    queue_successful_login(session, view_model)

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data() == view_model
    assert ("POST", CHECK_TWO_FACTOR_URL) not in session.requests
    assert ("GET", VERIFY_URL) not in session.requests


async def test_a_verified_code_returns_the_account(session, view_model):
    """The whole code exchange lands on the details page."""
    queue_two_factor_request(session)
    session.add(
        "POST",
        TWO_FACTOR_URL,
        FakeResponse(
            TWO_FACTOR_URL,
            body=json.dumps({"IsSuccess": True, "signInStatus": "Success"}),
        ),
    )
    session.add(
        "POST",
        REGISTRATION_LOGIN_URL,
        FakeResponse(REGISTRATION_LOGIN_URL, body=json.dumps({"IsSuccess": True})),
    )
    session.add(
        "GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(view_model))
    )

    client = await begin_verification(session)
    assert await client.async_submit_two_factor("123456") == view_model
    assert ("GET", VERIFY_URL) in session.requests
    assert ("POST", REGISTRATION_LOGIN_URL) in session.requests



async def test_the_code_request_names_a_wrong_password(session):
    """If the account check refuses the password, say so, before any code.

    The validate step is the only one that explains a refusal; misreading it
    as a connection fault would tell the user to check their network over a
    typo.
    """
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, body=LOGIN_PAGE))
    session.add(
        "POST",
        VALIDATE_ACCOUNT_URL,
        FakeResponse(
            VALIDATE_ACCOUNT_URL,
            body=json.dumps(
                {
                    "ErrorCode": "WrongUserNamePassword",
                    "ErrorDescription": "Your login details are incorrect#1",
                }
            ),
        ),
    )

    client = InsiteClient(session, "user@example.com", "wrong")
    with pytest.raises(InsiteAuthError):
        await client.async_start_two_factor()
    assert ("POST", CHECK_TWO_FACTOR_URL) not in session.requests


async def test_the_code_request_keeps_a_lockout_retryable(session):
    """A lockout while requesting a code must not become a reauth loop."""
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, body=LOGIN_PAGE))
    session.add(
        "POST",
        VALIDATE_ACCOUNT_URL,
        FakeResponse(
            VALIDATE_ACCOUNT_URL,
            body=json.dumps(
                {"ErrorCode": "locked_out", "ErrorDescription": "User is locked out"}
            ),
        ),
    )

    client = InsiteClient(session, "user@example.com", "pw")
    with pytest.raises(InsiteApiError) as err:
        await client.async_start_two_factor()
    assert not isinstance(err.value, InsiteAuthError)


async def test_a_wrong_code_is_told_apart_from_a_site_failure(session):
    """A rejected code re-prompts; anything else must not look like one."""
    queue_two_factor_request(session)
    session.add(
        "POST",
        TWO_FACTOR_URL,
        FakeResponse(
            TWO_FACTOR_URL,
            body=json.dumps({"IsSuccess": True, "signInStatus": "Failure"}),
        ),
    )

    client = await begin_verification(session)
    with pytest.raises(InsiteTwoFactorInvalid):
        await client.async_submit_two_factor("000000")


async def test_a_lockout_during_verification_is_not_a_wrong_code(session):
    """Being locked out must not send the user round the code prompt again."""
    queue_two_factor_request(session)
    session.add(
        "POST",
        TWO_FACTOR_URL,
        FakeResponse(
            TWO_FACTOR_URL,
            body=json.dumps({"IsSuccess": True, "signInStatus": "LockedOut"}),
        ),
    )

    client = await begin_verification(session)
    with pytest.raises(InsiteApiError) as err:
        await client.async_submit_two_factor("123456")
    assert not isinstance(err.value, InsiteTwoFactorInvalid)


async def test_a_resend_goes_through_both_site_steps(session):
    """Enabling the resend and asking for one are separate calls.

    Asking for a code without enabling it first is refused, so a resend that
    skips the first call silently sends nothing.
    """
    queue_two_factor_request(session)
    session.add(
        "POST",
        RESEND_ENABLE_URL,
        FakeResponse(
            RESEND_ENABLE_URL,
            body=json.dumps({"IsSuccess": True, "ResetAttemptsCount": "1"}),
        ),
    )
    session.add(
        "POST",
        RESEND_CODE_URL,
        FakeResponse(RESEND_CODE_URL, body=json.dumps({"IsSuccess": True})),
    )

    client = await begin_verification(session)
    await client.async_resend_two_factor()

    assert ("POST", RESEND_ENABLE_URL) in session.requests
    assert ("POST", RESEND_CODE_URL) in session.requests


async def test_a_used_up_resend_allowance_does_not_ask_for_a_code(session):
    """Past the site's limit, asking anyway just fails less clearly."""
    queue_two_factor_request(session)
    session.add(
        "POST",
        RESEND_ENABLE_URL,
        FakeResponse(
            RESEND_ENABLE_URL,
            body=json.dumps({"IsSuccess": False, "Message": "limit reached"}),
        ),
    )

    client = await begin_verification(session)
    with pytest.raises(InsiteApiError):
        await client.async_resend_two_factor()
    assert ("POST", RESEND_CODE_URL) not in session.requests


async def test_a_resend_needs_a_verification_in_progress(session):
    """Without the verify page's key there is nothing to resend against."""
    client = InsiteClient(session, "user@example.com", "pw")
    with pytest.raises(InsiteApiError):
        await client.async_resend_two_factor()


async def test_a_code_cannot_be_submitted_without_a_verification(session):
    """The verify endpoint only accepts the key from its own page render."""
    client = InsiteClient(session, "user@example.com", "pw")
    with pytest.raises(InsiteApiError):
        await client.async_submit_two_factor("123456")


async def test_cookies_survive_a_round_trip(session):
    """What is kept across a restart is what the jar is holding."""
    client = InsiteClient(session, "user@example.com", "pw")
    client.load_cookies({"remember": "yes"})
    assert client.dump_cookies() == {"remember": "yes"}


async def test_a_login_marks_its_cookies_worth_keeping(session, view_model):
    """A fresh session cookie is only useful if someone writes it down."""
    queue_successful_login(session, view_model)

    client = InsiteClient(session, "user@example.com", "pw")
    assert not client.cookies_changed
    await client.async_get_data()
    assert client.cookies_changed


async def test_connection_error_is_wrapped(session):
    """Transport failures surface as InsiteApiError, not raw aiohttp errors."""
    session.add("GET", LOGIN_URL, aiohttp.ClientConnectionError("boom"))

    client = InsiteClient(session, "user@example.com", "pw")
    with pytest.raises(InsiteApiError):
        await client.async_get_data()


async def test_transport_error_clears_authenticated_flag(session, view_model):
    """After a network failure the next call must not assume a live session."""
    queue_successful_login(session, view_model)
    session.add("GET", DETAILS_URL, aiohttp.ClientConnectionError("boom"))
    queue_successful_login(session, view_model)

    client = InsiteClient(session, "user@example.com", "pw")
    await client.async_get_data()
    with pytest.raises(InsiteApiError):
        await client.async_get_data()
    assert await client.async_get_data() == view_model


async def test_missing_csrf_token_is_an_api_error(session):
    """A login page with no token is reported, not silently retried."""
    session.add("GET", LOGIN_URL, FakeResponse(LOGIN_URL, body="<html>nope</html>"))

    client = InsiteClient(session, "user@example.com", "pw")
    with pytest.raises(InsiteApiError, match="CSRF"):
        await client.async_get_data()


def test_parse_view_model_handles_braces_in_strings():
    """raw_decode must not truncate where the old non-greedy regex would."""
    payload = {"Address": "Flat 1};\nLondon", "CreditAccountBalance": "-47.53"}
    assert _parse_view_model(details_page(payload)) == payload


def test_parse_view_model_missing_returns_none():
    """A page with no viewModel is reported as absent, not as an error."""
    assert _parse_view_model("<html>nothing here</html>") is None


def test_parse_view_model_invalid_json_raises():
    """Malformed JSON is a hard error."""
    with pytest.raises(InsiteApiError):
        _parse_view_model("var viewModel = {broken;")


async def test_non_200_details_falls_back_to_login(session, view_model):
    """A status error on the warm path must not wedge the client.

    Only transport errors used to clear the authenticated flag, so a session
    revoked with a 403 rather than a redirect looped forever on a request
    that could never succeed.
    """
    queue_successful_login(session, view_model)
    session.add("GET", DETAILS_URL, FakeResponse(DETAILS_URL, status=403, body=""))
    queue_successful_login(session, view_model)

    client = InsiteClient(session, "user@example.com", "pw")
    await client.async_get_data()
    assert await client.async_get_data() == view_model
    assert session.requests[-(len(LOGIN_SEQUENCE) + 1) :] == [
        ("GET", DETAILS_URL),
        *LOGIN_SEQUENCE,
    ]


async def test_unparseable_details_falls_back_to_login(session, view_model):
    """Malformed JSON on the warm path also triggers a fresh login."""
    queue_successful_login(session, view_model)
    session.add(
        "GET", DETAILS_URL, FakeResponse(DETAILS_URL, body="var viewModel = {oops;")
    )
    queue_successful_login(session, view_model)

    client = InsiteClient(session, "user@example.com", "pw")
    await client.async_get_data()
    assert await client.async_get_data() == view_model


async def test_the_remember_token_is_sent_unquoted():
    """The browser-trust token must go back exactly as the portal issued it.

    insite_2fa_rb is base64, so its value carries '/' and '+'. aiohttp's default
    jar quotes such a value on send; the portal compares the raw token, so a
    quoted one is read as no token and every login draws a fresh emailed code.
    Storing the cookie faithfully is not enough - it has to leave unquoted.
    """
    from yarl import URL

    token = "abc/def+ghi=="
    jar = strict_cookie_jar()
    cookie = SimpleCookie()
    cookie["insite_2fa_rb"] = token
    jar.update_cookies(cookie, URL("https://my.insite-energy.co.uk/"))

    sent = jar.filter_cookies(URL("https://my.insite-energy.co.uk/Account/Login"))
    rendered = sent.output(header="", sep=";").strip()
    assert rendered == f"insite_2fa_rb={token}"
    assert '"' not in rendered


def unloaded_view_model(view_model: dict) -> dict:
    """Return a copy shaped like /Customer/Details before tariff hydration."""
    data = copy.deepcopy(view_model)
    data["TariffsLoaded"] = False
    for utility in data["UtilityDetails"]:
        utility["Rates"] = None
        utility["StandingChargeValue"] = None
    return data


def loaded_view_model(view_model: dict) -> dict:
    """Return a copy marked as having hydrated tariffs."""
    data = copy.deepcopy(view_model)
    data["TariffsLoaded"] = True
    return data


async def test_cold_login_hydrates_unloaded_tariffs(session, view_model):
    """A cold login with TariffsLoaded=false visits MyAccount and refetches."""
    unloaded = unloaded_view_model(view_model)
    loaded = loaded_view_model(view_model)
    queue_successful_login(session, unloaded)
    session.add("GET", MY_ACCOUNT_URL, FakeResponse(MY_ACCOUNT_URL, body="<html></html>"))
    session.add("GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(loaded)))

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data() == loaded
    assert session.requests == [
        *LOGIN_SEQUENCE,
        ("GET", MY_ACCOUNT_URL),
        ("GET", DETAILS_URL),
    ]


async def test_login_redirect_hydrates_unloaded_tariffs(session, view_model):
    """A login-page redirect with TariffsLoaded=false hydrates on the same session."""
    unloaded = unloaded_view_model(view_model)
    loaded = loaded_view_model(view_model)
    session.add("GET", LOGIN_URL, FakeResponse(DETAILS_URL, body=details_page(unloaded)))
    session.add("GET", MY_ACCOUNT_URL, FakeResponse(MY_ACCOUNT_URL, body="<html></html>"))
    session.add("GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(loaded)))

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data() == loaded
    assert not client.cookies_changed
    assert session.requests == [
        ("GET", LOGIN_URL),
        ("GET", MY_ACCOUNT_URL),
        ("GET", DETAILS_URL),
    ]


async def test_warm_fetch_hydrates_unloaded_tariffs(session, view_model):
    """A warm details fetch hydrates once, then skips MyAccount once loaded."""
    unloaded = unloaded_view_model(view_model)
    loaded = loaded_view_model(view_model)
    queue_successful_login(session, loaded)
    session.add(
        "GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(unloaded))
    )
    session.add("GET", MY_ACCOUNT_URL, FakeResponse(MY_ACCOUNT_URL, body="<html></html>"))
    session.add("GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(loaded)))
    session.add("GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(loaded)))

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data() == loaded
    assert await client.async_get_data() == loaded
    assert await client.async_get_data() == loaded
    assert session.requests == [
        *LOGIN_SEQUENCE,
        ("GET", DETAILS_URL),
        ("GET", MY_ACCOUNT_URL),
        ("GET", DETAILS_URL),
        ("GET", DETAILS_URL),
    ]


async def test_two_factor_completion_hydrates_unloaded_tariffs(session, view_model):
    """Two-factor completion hydrates unloaded tariffs on the verified session."""
    unloaded = unloaded_view_model(view_model)
    loaded = loaded_view_model(view_model)
    queue_two_factor_request(session)
    session.add(
        "POST",
        TWO_FACTOR_URL,
        FakeResponse(
            TWO_FACTOR_URL,
            body=json.dumps({"IsSuccess": True, "signInStatus": "Success"}),
        ),
    )
    session.add(
        "POST",
        REGISTRATION_LOGIN_URL,
        FakeResponse(REGISTRATION_LOGIN_URL, body=json.dumps({"IsSuccess": True})),
    )
    session.add(
        "GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(unloaded))
    )
    session.add("GET", MY_ACCOUNT_URL, FakeResponse(MY_ACCOUNT_URL, body="<html></html>"))
    session.add("GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(loaded)))

    client = await begin_verification(session)
    assert await client.async_submit_two_factor("123456") == loaded
    assert client._authenticated is True
    assert client.cookies_changed is True
    assert client._two_factor_key is None
    assert session.requests[-3:] == [
        ("GET", DETAILS_URL),
        ("GET", MY_ACCOUNT_URL),
        ("GET", DETAILS_URL),
    ]


async def test_two_factor_hydration_failure_keeps_verified_session(session, view_model):
    """A failed tariff hydration after 2FA still completes verification."""
    unloaded = unloaded_view_model(view_model)
    queue_two_factor_request(session)
    session.add(
        "POST",
        TWO_FACTOR_URL,
        FakeResponse(
            TWO_FACTOR_URL,
            body=json.dumps({"IsSuccess": True, "signInStatus": "Success"}),
        ),
    )
    session.add(
        "POST",
        REGISTRATION_LOGIN_URL,
        FakeResponse(REGISTRATION_LOGIN_URL, body=json.dumps({"IsSuccess": True})),
    )
    session.add(
        "GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(unloaded))
    )
    session.add("GET", MY_ACCOUNT_URL, FakeResponse(MY_ACCOUNT_URL, status=500))

    client = await begin_verification(session)
    assert await client.async_submit_two_factor("123456") == unloaded
    assert client._authenticated is True
    assert client.cookies_changed is True
    assert client._two_factor_key is None


@pytest.mark.parametrize("tariffs_loaded", [True, None])
async def test_loaded_or_null_tariffs_skip_my_account(
    session, view_model, tariffs_loaded
):
    """Only an explicit False triggers a visit to /Account/MyAccount."""
    payload = copy.deepcopy(view_model)
    payload["TariffsLoaded"] = tariffs_loaded
    queue_successful_login(session, payload)
    session.add("GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(payload)))

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data() == payload
    assert await client.async_get_data() == payload
    assert ("GET", MY_ACCOUNT_URL) not in session.requests


@pytest.mark.parametrize(
    "failure",
    [
        lambda: FakeResponse(MY_ACCOUNT_URL, status=500, body="error"),
        lambda: FakeResponse(
            f"{LOGIN_URL}?ReturnUrl=/Account/MyAccount", body=LOGIN_PAGE
        ),
        lambda: aiohttp.ClientConnectionError("boom"),
        asyncio.TimeoutError,
    ],
    ids=["http_500", "redirect_login", "client_error", "timeout"],
)
async def test_my_account_failure_falls_back_to_original_view_model(
    session, view_model, failure
):
    """A failing /Account/MyAccount keeps the original payload without refetching."""
    unloaded = unloaded_view_model(view_model)
    queue_successful_login(session, unloaded)
    session.add("GET", MY_ACCOUNT_URL, failure())

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data() == unloaded
    assert client._authenticated is True
    assert session.requests == [*LOGIN_SEQUENCE, ("GET", MY_ACCOUNT_URL)]


@pytest.mark.parametrize(
    "failure",
    [
        lambda: FakeResponse(DETAILS_URL, status=500, body="error"),
        lambda: FakeResponse(
            f"{LOGIN_URL}?ReturnUrl=/Customer/Details", body=LOGIN_PAGE
        ),
        lambda: FakeResponse(DETAILS_URL, body="<html>no model</html>"),
        lambda: FakeResponse(DETAILS_URL, body="var viewModel = {broken;"),
        lambda: aiohttp.ClientConnectionError("boom"),
        asyncio.TimeoutError,
    ],
    ids=[
        "http_500",
        "redirect_login",
        "missing_view_model",
        "invalid_json",
        "client_error",
        "timeout",
    ],
)
async def test_refetch_failure_falls_back_to_original_view_model(
    session, view_model, failure
):
    """A failing follow-up /Customer/Details keeps the original payload."""
    unloaded = unloaded_view_model(view_model)
    queue_successful_login(session, unloaded)
    session.add("GET", MY_ACCOUNT_URL, FakeResponse(MY_ACCOUNT_URL, body="<html></html>"))
    session.add("GET", DETAILS_URL, failure())

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data() == unloaded
    assert client._authenticated is True
    assert session.requests == [
        *LOGIN_SEQUENCE,
        ("GET", MY_ACCOUNT_URL),
        ("GET", DETAILS_URL),
    ]


async def test_hydration_still_unloaded_does_not_loop(session, view_model):
    """If the refetch still says TariffsLoaded=false, return it without retrying."""
    unloaded = unloaded_view_model(view_model)
    still_unloaded = copy.deepcopy(unloaded)
    still_unloaded["CreditAccountBalance"] = "-48.00"
    queue_successful_login(session, unloaded)
    session.add("GET", MY_ACCOUNT_URL, FakeResponse(MY_ACCOUNT_URL, body="<html></html>"))
    session.add(
        "GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(still_unloaded))
    )

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data() == still_unloaded
    assert session.requests == [
        *LOGIN_SEQUENCE,
        ("GET", MY_ACCOUNT_URL),
        ("GET", DETAILS_URL),
    ]


async def test_hydration_cookie_change_marks_cookies_changed(session, view_model):
    """Updated affinity or session cookies during hydration get persisted."""
    unloaded = unloaded_view_model(view_model)
    loaded = loaded_view_model(view_model)
    queue_successful_login(session, loaded)
    session.add(
        "GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(unloaded))
    )
    session.add(
        "GET",
        MY_ACCOUNT_URL,
        FakeResponse(
            MY_ACCOUNT_URL,
            body="<html></html>",
            cookies={"ARRAffinity": "node2"},
        ),
    )
    session.add("GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(loaded)))

    client = InsiteClient(session, "user@example.com", "pw")
    await client.async_get_data()
    client.cookies_changed = False

    assert await client.async_get_data() == loaded
    assert client.cookies_changed is True
    assert client.dump_cookies()["ARRAffinity"] == "node2"


async def test_hydration_failure_does_not_mark_cookies_changed(session, view_model):
    """Cookies from a failed hydration redirect are not marked for persistence."""
    unloaded = unloaded_view_model(view_model)
    loaded = loaded_view_model(view_model)
    queue_successful_login(session, loaded)
    session.add(
        "GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(unloaded))
    )
    session.add(
        "GET",
        MY_ACCOUNT_URL,
        FakeResponse(
            f"{LOGIN_URL}?ReturnUrl=/Account/MyAccount",
            body=LOGIN_PAGE,
            cookies={"ASP.NET_SessionId": "anonymous"},
        ),
    )

    client = InsiteClient(session, "user@example.com", "pw")
    await client.async_get_data()
    client.cookies_changed = False

    assert await client.async_get_data() == unloaded
    assert client.cookies_changed is False


async def test_login_redirect_cookie_change_marks_cookies_changed(session, view_model):
    """Rotated cookies on a login-page redirect get marked for persistence."""
    session.add(
        "GET",
        LOGIN_URL,
        FakeResponse(
            DETAILS_URL,
            body=details_page(view_model),
            cookies={"ASP.NET_SessionId": "rotated"},
        ),
    )

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data() == view_model
    assert client.cookies_changed is True
    assert client.dump_cookies()["ASP.NET_SessionId"] == "rotated"


async def test_hydrate_tariffs_false_skips_my_account_on_all_paths(
    session, view_model
):
    """Credential-only checks can opt out of tariff hydration."""
    unloaded = unloaded_view_model(view_model)

    # Cold login POST
    queue_successful_login(session, unloaded)
    # Warm fetch
    session.add(
        "GET", DETAILS_URL, FakeResponse(DETAILS_URL, body=details_page(unloaded))
    )

    client = InsiteClient(session, "user@example.com", "pw")
    assert await client.async_get_data(hydrate_tariffs=False) == unloaded
    assert await client.async_get_data(hydrate_tariffs=False) == unloaded
    assert ("GET", MY_ACCOUNT_URL) not in session.requests

    # Login redirect
    redirect_session = FakeSession()
    redirect_session.add(
        "GET", LOGIN_URL, FakeResponse(DETAILS_URL, body=details_page(unloaded))
    )
    redirect_client = InsiteClient(redirect_session, "user@example.com", "pw")
    assert await redirect_client.async_get_data(hydrate_tariffs=False) == unloaded
    assert redirect_session.requests == [("GET", LOGIN_URL)]

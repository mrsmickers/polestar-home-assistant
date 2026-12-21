"""Tests for Polestar ID's Keycloak login flow (November 2026 migration)."""

import logging
import traceback
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.polestar_soc.const import OIDC_AUTH_URL, OIDC_TOKEN_URL
from custom_components.polestar_soc.coordinator import InvalidOTPError, PolestarAPI

KC_AUTH_PAGE_URL = (
    "https://auth.polestar.com/realms/polestar/protocol/openid-connect/auth?client_id=test"
)
KC_LOGIN_ACTION = (
    "https://auth.polestar.com/realms/polestar/login-actions/authenticate"
    "?session_code=s1&execution=e1&client_id=test&tab_id=t1"
)
KC_OTP_ACTION = (
    "https://auth.polestar.com/realms/polestar/login-actions/authenticate"
    "?session_code=s2&execution=e2&client_id=test&tab_id=t2"
)
KC_NEXT_OTP_ACTION = (
    "https://auth.polestar.com/realms/polestar/login-actions/authenticate"
    "?session_code=s3&execution=e3&client_id=test&tab_id=t3"
)
CB_OPENID_URL = "https://polestarid.eu.polestar.com/sp/abc/cb.openid?code=BROKER_CODE&state=state"
RESUME_HTTP_URL = "http://polestarid.eu.polestar.com/as/abc/resume/as/authorization.ping?x=1"
RESUME_HTTPS_URL = "https://polestarid.eu.polestar.com/as/abc/resume/as/authorization.ping?x=1"
CALLBACK_URL = "https://www.polestar.com/sign-in-callback?code=KC_CODE&state=state"


def _kc_page(page_id: str, action: str, extra: str = "") -> str:
    escaped = action.replace("/", "\\/")
    return (
        '<script>const kcContext = {"pageId": "' + page_id + '", '
        '"url": {"loginAction": "' + escaped + '"}' + extra + "};</script>"
    )


KC_LOGIN_HTML = _kc_page("login-username-password-form", KC_LOGIN_ACTION)
KC_OTP_HTML = _kc_page("login-otp-email", KC_OTP_ACTION)
KC_INVALID_OTP_HTML = _kc_page(
    "login-otp-email",
    KC_NEXT_OTP_ACTION,
    ', "summary": "You have entered an invalid code. Please try again."',
)


def _resp(
    status: int = 200,
    text: str = "",
    headers: dict | None = None,
    url: str = KC_AUTH_PAGE_URL,
):
    response = MagicMock()
    response.status_code = status
    response.text = text
    response.headers = headers or {}
    response.url = url
    response.raise_for_status = MagicMock()
    return response


def _redirect(location: str):
    return _resp(302, "", {"Location": location})


def _token_response():
    response = _resp(200, url=OIDC_TOKEN_URL)
    response.json = MagicMock(
        return_value={
            "access_token": "kc_access_token",
            "refresh_token": "kc_refresh_token",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
    )
    return response


def _kc_login_session(post_after_credentials):
    """Build a mocked session for the Keycloak web login redirect chain."""
    session = MagicMock()
    calls = {"get": [], "post": []}

    def get(url, **kwargs):
        calls["get"].append(url)
        if url == OIDC_AUTH_URL:
            return _resp(200, KC_LOGIN_HTML, url=KC_AUTH_PAGE_URL)
        if url == CB_OPENID_URL:
            return _redirect(RESUME_HTTP_URL)
        if url == RESUME_HTTPS_URL:
            return _redirect(CALLBACK_URL)
        raise AssertionError("unexpected GET " + url)

    def post(url, **kwargs):
        calls["post"].append((url, kwargs.get("data")))
        if "login-actions/authenticate" in url:
            if post_after_credentials is None:
                return _redirect(CB_OPENID_URL)
            return post_after_credentials(url, kwargs)
        if url == OIDC_TOKEN_URL:
            return _token_response()
        raise AssertionError("unexpected POST " + url)

    session.get = get
    session.post = post
    return session, calls


def _kc_otp_redirect_chain():
    """Mock the GET hops after a successful Keycloak OTP submission."""

    def get(url, **kwargs):
        if url == CB_OPENID_URL:
            return _redirect(RESUME_HTTP_URL)
        if url == RESUME_HTTPS_URL:
            return _redirect(CALLBACK_URL)
        raise AssertionError("unexpected GET " + url)

    return get


class TestKeycloakLogin:
    """The web login now redirects through auth.polestar.com."""

    def test_login_completes_full_redirect_chain(self):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        session, calls = _kc_login_session(None)

        with patch(
            "custom_components.polestar_soc.coordinator.requests.Session",
            return_value=session,
        ):
            result = api.login("user@test.com", "pw")

        assert result["access_token"] == "kc_access_token"
        assert calls["post"][0][1] == {
            "username": "user@test.com",
            "password": "pw",
            "credentialId": "",
        }
        assert calls["post"][0][0] == KC_LOGIN_ACTION
        # The plain-HTTP hop from Polestar ID is upgraded before following.
        assert RESUME_HTTPS_URL in calls["get"]
        assert RESUME_HTTP_URL not in calls["get"]
        # The intermediate broker code must not be exchanged.
        token_call = next(data for url, data in calls["post"] if url == OIDC_TOKEN_URL)
        assert token_call["code"] == "KC_CODE"

    def test_invalid_credentials_raise_auth_failed(self):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        session = MagicMock()
        session.get = lambda url, **kwargs: _resp(200, KC_LOGIN_HTML, url=KC_AUTH_PAGE_URL)
        session.post = lambda url, **kwargs: _resp(
            200, "<p>Invalid username or password.</p>", url=KC_LOGIN_ACTION
        )

        with (
            patch(
                "custom_components.polestar_soc.coordinator.requests.Session",
                return_value=session,
            ),
            pytest.raises(ConfigEntryAuthFailed),
        ):
            api.login("user@test.com", "wrong")

    def test_untrusted_login_form_host_is_rejected(self):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        evil_action = "https://evil.example/realms/polestar/login-actions/authenticate"
        html = _kc_page("login-username-password-form", evil_action)
        session = MagicMock()
        session.get = lambda url, **kwargs: _resp(200, html, url=KC_AUTH_PAGE_URL)

        with (
            patch(
                "custom_components.polestar_soc.coordinator.requests.Session",
                return_value=session,
            ),
            pytest.raises(UpdateFailed, match="Unexpected login form host"),
        ):
            api.login("user@test.com", "pw")
        session.post.assert_not_called()

    def test_web_login_otp_page_without_callback_fails_clearly(self):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        session = MagicMock()
        session.get = lambda url, **kwargs: _resp(200, KC_LOGIN_HTML, url=KC_AUTH_PAGE_URL)
        session.post = lambda url, **kwargs: _resp(200, KC_OTP_HTML, url=KC_AUTH_PAGE_URL)

        with (
            patch(
                "custom_components.polestar_soc.coordinator.requests.Session",
                return_value=session,
            ),
            pytest.raises(UpdateFailed, match="2FA code required but not provided"),
        ):
            api.login("user@test.com", "pw")


class TestKeycloakPccsOtp:
    """PCCS login now gets its one-time code through the Keycloak page."""

    def test_login_start_2fa_returns_keycloak_state(self):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        session = MagicMock()
        session.get = lambda url, **kwargs: _resp(200, KC_LOGIN_HTML, url=KC_AUTH_PAGE_URL)
        session.post = lambda url, **kwargs: _resp(200, KC_OTP_HTML, url=KC_AUTH_PAGE_URL)

        with patch(
            "custom_components.polestar_soc.coordinator.requests.Session",
            return_value=session,
        ):
            result = api.login_start_2fa("user@test.com", "pw")

        assert result["needs_otp"] is True
        state = result["_session_state"]
        assert state["auth_kind"] == "keycloak"
        assert state["otp_resume"] == KC_OTP_ACTION
        assert state["session"] is session
        assert state["code_verifier"]

    def test_login_complete_2fa_submits_code_and_returns_tokens(self):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        session = MagicMock()
        session.get = _kc_otp_redirect_chain()
        session.post = MagicMock(return_value=_redirect(CB_OPENID_URL))

        state = {
            "auth_kind": "keycloak",
            "session": session,
            "otp_resume": KC_OTP_ACTION,
            "resume_url": KC_OTP_ACTION,
            "code_verifier": "verifier",
        }

        def post(url, **kwargs):
            if url == KC_OTP_ACTION:
                assert kwargs["data"] == {"otp": "123456"}
                return _redirect(CB_OPENID_URL)
            if url == OIDC_TOKEN_URL:
                assert kwargs["data"]["code"] == "KC_CODE"
                return _token_response()
            raise AssertionError("unexpected POST " + url)

        session.post = post
        result = api.login_complete_2fa(state, "123456")
        assert result["access_token"] == "kc_access_token"

    def test_invalid_otp_keeps_challenge_and_rotates_action(self):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        session = MagicMock()
        session.post = MagicMock(return_value=_resp(200, KC_INVALID_OTP_HTML, url=KC_OTP_ACTION))
        state = {
            "auth_kind": "keycloak",
            "session": session,
            "otp_resume": KC_OTP_ACTION,
            "resume_url": KC_OTP_ACTION,
            "code_verifier": "verifier",
        }

        with pytest.raises(InvalidOTPError):
            api.login_complete_2fa(state, "000000")
        assert state["otp_resume"] == KC_NEXT_OTP_ACTION

    def test_unconfirmed_otp_page_is_not_retryable(self):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        session = MagicMock()
        session.post = MagicMock(
            return_value=_resp(
                200, _kc_page("login-otp-email", KC_NEXT_OTP_ACTION), url=KC_OTP_ACTION
            )
        )
        state = {
            "auth_kind": "keycloak",
            "session": session,
            "otp_resume": KC_OTP_ACTION,
            "resume_url": KC_OTP_ACTION,
            "code_verifier": "verifier",
        }

        with pytest.raises(UpdateFailed) as err:
            api.login_complete_2fa(state, "000000")
        assert not isinstance(err.value, InvalidOTPError)
        assert state["otp_resume"] == KC_OTP_ACTION

    def test_otp_failure_does_not_log_session_material(self, caplog):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        session = MagicMock()
        session.post = MagicMock(return_value=_resp(200, KC_INVALID_OTP_HTML, url=KC_OTP_ACTION))
        state = {
            "auth_kind": "keycloak",
            "session": session,
            "otp_resume": KC_OTP_ACTION,
            "resume_url": KC_OTP_ACTION,
            "code_verifier": "verifier",
        }
        otp_code = "654321"

        with caplog.at_level(logging.DEBUG), pytest.raises(InvalidOTPError) as err:
            api.login_complete_2fa(state, otp_code)

        rendered = "".join(traceback.format_exception(err.value))
        for secret in ("session_code", otp_code):
            assert secret not in caplog.text
            assert secret not in str(err.value)
            assert secret not in rendered


class TestKeycloakHardening:
    """Negative and protocol-safety cases from the independent review."""

    @pytest.mark.parametrize(
        "action",
        [
            "https://auth.polestar.com:8443/realms/polestar/login-actions/authenticate",
            "https://user:pass@auth.polestar.com/realms/polestar/login-actions/authenticate",
        ],
    )
    def test_non_default_port_or_userinfo_action_is_rejected(self, action):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        html = _kc_page("login-username-password-form", action)
        session = MagicMock()
        session.get = lambda url, **kwargs: _resp(200, html, url=KC_AUTH_PAGE_URL)

        with (
            patch(
                "custom_components.polestar_soc.coordinator.requests.Session",
                return_value=session,
            ),
            pytest.raises(UpdateFailed, match="Unexpected login form host"),
        ):
            api.login("user@test.com", "pw")
        session.post.assert_not_called()

    def test_redirect_loop_is_bounded(self):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        loop_url = "https://polestarid.eu.polestar.com/loop"
        session = MagicMock()
        session.get = MagicMock(return_value=_redirect(loop_url))
        resp = _redirect(loop_url)

        with pytest.raises(UpdateFailed, match="No authorization code received"):
            api._extract_auth_code(session, resp, loop_url, "keycloak")
        assert session.get.call_count == 10

    def test_non_matching_redirect_with_only_broker_code_is_rejected(self):
        api = PolestarAPI(client_id="test_client", redirect_uri="https://other.example/cb")
        resp = _redirect(CB_OPENID_URL)
        session = MagicMock()
        # The chain ends on a callback that is not the configured redirect URI.
        session.get = lambda url, **kwargs: _resp(200, "", url=url)

        with pytest.raises(UpdateFailed, match="No authorization code received"):
            api._extract_auth_code(session, resp, KC_LOGIN_ACTION, "keycloak")

    def test_keycloak_uid_hop_does_not_trigger_legacy_consent_post(self):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        resp = _redirect(
            "https://polestarid.eu.polestar.com/as/abc/resume/as/authorization.ping?uid=u1"
        )
        session = MagicMock()
        session.get = lambda url, **kwargs: _redirect(CALLBACK_URL)

        assert api._extract_auth_code(session, resp, KC_LOGIN_ACTION, "keycloak") == "KC_CODE"
        session.post.assert_not_called()

    def test_pccs_login_invalid_credentials_raise_auth_failed(self):
        api = PolestarAPI(
            client_id="test_client", redirect_uri="https://www.polestar.com/sign-in-callback"
        )
        session = MagicMock()
        session.get = lambda url, **kwargs: _resp(200, KC_LOGIN_HTML, url=KC_AUTH_PAGE_URL)
        session.post = lambda url, **kwargs: _resp(
            200, "<p>Invalid username or password.</p>", url=KC_LOGIN_ACTION
        )

        with (
            patch(
                "custom_components.polestar_soc.coordinator.requests.Session",
                return_value=session,
            ),
            pytest.raises(ConfigEntryAuthFailed),
        ):
            api.login_start_2fa("user@test.com", "wrong")

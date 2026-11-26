from contextlib import redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import patch

import httpx

from presence import ThreeCXClient


class ThreeCXTokenRetryTests(unittest.TestCase):
    def mock_api(self, *statuses):
        results = iter(statuses)
        requests = []
        token_count = 0

        def handle(request):
            nonlocal token_count
            if request.url.path == "/connect/token":
                token_count += 1
                requests.append(("POST", request.url.path))
                return httpx.Response(200, json={"access_token": f"token-{token_count}", "expires_in": 3600})
            requests.append((
                request.method, request.url.path, request.headers["Authorization"], json.loads(request.content)
            ))
            return httpx.Response(next(results))

        transport = httpx.MockTransport(handle)
        client_class = httpx.Client
        client_patch = patch("presence.httpx.Client", side_effect=lambda **kwargs: client_class(
            transport=transport, **kwargs
        ))
        client_patch.start()
        self.addCleanup(client_patch.stop)
        output = redirect_stdout(StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        return ThreeCXClient("example.com", "test", "test"), requests

    def assert_profile_error(self, client, user, status):
        with self.assertRaises(httpx.HTTPStatusError) as error:
            client.set_user_profile(user, "Away")
        self.assertEqual(error.exception.response.status_code, status)

    def test_third_401_renews_token_and_retries_same_change(self):
        client, requests = self.mock_api(401, 401, 401, 204, 204)
        self.assert_profile_error(client, 75, 401)
        self.assert_profile_error(client, 77, 401)
        self.assertEqual([r for r in requests if r[0] == "POST"], [("POST", "/connect/token")])
        client.set_user_profile(75, "Away")
        client.set_user_profile(77, "Available")
        self.assertEqual(requests[3:6], [
            ("PATCH", "/xapi/v1/Users(75)", "Bearer token-1", {"CurrentProfileName": "Away"}),
            ("POST", "/connect/token"),
            ("PATCH", "/xapi/v1/Users(75)", "Bearer token-2", {"CurrentProfileName": "Away"}),
        ])
        self.assertEqual(requests[-1][2], "Bearer token-2")

    def test_successful_and_other_http_responses_break_the_streak(self):
        client, requests = self.mock_api(401, 401, 204, 401, 401, 403, 401, 401)
        self.assert_profile_error(client, 75, 401)
        self.assert_profile_error(client, 75, 401)
        client.set_user_profile(75, "Away")
        for status in (401, 401, 403, 401, 401):
            self.assert_profile_error(client, 75, status)
        self.assertEqual([r for r in requests if r[0] == "POST"], [("POST", "/connect/token")])

    def test_refresh_is_limited_to_one_retry_per_write(self):
        client, requests = self.mock_api(401, 401, 401, 401)
        for _ in range(3):
            self.assert_profile_error(client, 75, 401)
        self.assertEqual([r[0] for r in requests], ["POST", "PATCH", "PATCH", "PATCH", "POST", "PATCH"])


if __name__ == "__main__":
    unittest.main()

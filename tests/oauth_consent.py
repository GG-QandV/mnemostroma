# SPDX-License-Identifier: FSL-1.1-MIT
"""Test helper: /authorize followed by the owner's approval."""
import re

from mnemostroma.integration import mcp_oauth_adapter as oauth


def authorize(client, params, secret=None):
    """Return the redirect response after approval, or the /authorize error as is."""
    page = client.get("/authorize", params=params, follow_redirects=False)
    if page.status_code != 200:
        return page
    request_id = re.search(r'name="request_id" value="([^"]+)"', page.text).group(1)
    return client.post(
        "/authorize/confirm",
        data={"request_id": request_id, "secret": secret or oauth.get_consent_secret()},
        follow_redirects=False,
    )

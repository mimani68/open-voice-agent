"""Shared test configuration."""

import os

# The OpenAI SDK reads proxy settings from the environment and rejects
# non-http schemes such as "socks://", which breaks app imports on machines
# with such proxies configured. The fake clients used here never touch the
# network, so proxy variables are irrelevant and removed for the test run.
for _name in (
    "ALL_PROXY",
    "all_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
):
    os.environ.pop(_name, None)

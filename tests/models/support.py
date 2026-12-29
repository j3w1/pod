"""Helpers for the model tests."""

import os

from tests.support import PodCase

ROUTES = """schema: pod/v2
routes:
  codex/gpt-6.1-sol/high: enabled
  codex/gpt-6.1-sol/medium: disabled   # kept comment
  claude/claude-opus-5-6/high: enabled
preferred: null
pinned: null
workers:
  max_active: 6
decision_policy:
  preset: hands_off
  categories:
    merge_publish: any_agent
authorization_verifier:
- /usr/local/bin/verifier
"""


class ModelCase(PodCase):
    def setUp(self):
        super().setUp()
        os.environ.pop("CODEX_HOME", None)      # the base case restores the environment afterwards

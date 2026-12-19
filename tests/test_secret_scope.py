"""API key is read through Hermes's secret scope; the environment is a fallback outside Hermes."""

import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

LAUNCH = "launch-" + "profile"
ENVKEY = " env-" + "key "
ROOT = Path(__file__).resolve().parent.parent / "hostyourai"


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"_ss_{name}",
        ROOT / ("__init__.py" if name == "plugin" else f"{name}.py"),
        submodule_search_locations=[str(ROOT)] if name == "plugin" else None,
    )
    mod = importlib.util.module_from_spec(spec)
    providers = types.ModuleType("providers")
    providers.register_provider = lambda *a, **k: None
    base = types.ModuleType("providers.base")
    base.ProviderProfile = type("ProviderProfile", (), {"__init__": lambda self, *a, **k: None})
    with mock.patch.dict(sys.modules, {"providers": providers, "providers.base": base}):
        spec.loader.exec_module(mod)
    return mod


def _stub_scope(get_secret):
    agent = types.ModuleType("agent")
    scope = types.ModuleType("agent.secret_scope")
    scope.get_secret = get_secret
    return mock.patch.dict(sys.modules, {"agent": agent, "agent.secret_scope": scope})


def _no_scope():
    return mock.patch.dict(sys.modules, {"agent": None, "agent.secret_scope": None})


class SecretScopeTests(unittest.TestCase):
    def setUp(self):
        self.plugin = _load("plugin")
        self.client = _load("decision_client")

    def test_scope_value_wins_over_launch_profile_environment(self):
        with (
            mock.patch.dict(os.environ, {"HOSTYOURAI_API_KEY": LAUNCH}),
            _stub_scope(lambda name, default=None: " scoped-key "),
        ):
            self.assertEqual(self.plugin._api_key(), "scoped-key")
            self.assertEqual(self.client._api_key(), "scoped-key")

    def test_scope_miss_is_not_filled_from_environment_by_the_plugin(self):
        with (
            mock.patch.dict(os.environ, {"HOSTYOURAI_API_KEY": LAUNCH}),
            _stub_scope(lambda name, default=None: None),
        ):
            self.assertEqual(self.plugin._api_key(), "")
            with self.assertRaises(self.client.DecisionError):
                self.client._api_key()

    def test_unscoped_read_fails_closed(self):
        def boom(name, default=None):
            raise RuntimeError("UnscopedSecretError")

        with mock.patch.dict(os.environ, {"HOSTYOURAI_API_KEY": LAUNCH}), _stub_scope(boom):
            self.assertEqual(self.plugin._api_key(), "")
            with self.assertRaises(self.client.DecisionError) as cm:
                self.client._api_key()
            self.assertNotIn(LAUNCH, str(cm.exception))

    def test_outside_hermes_falls_back_to_environment(self):
        with mock.patch.dict(os.environ, {"HOSTYOURAI_API_KEY": ENVKEY}), _no_scope():
            self.assertEqual(self.plugin._api_key(), "env-key")
            self.assertEqual(self.client._api_key(), "env-key")


if __name__ == "__main__":
    unittest.main()

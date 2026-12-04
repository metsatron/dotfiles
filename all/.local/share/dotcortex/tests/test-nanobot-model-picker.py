"""Regression checks for the /model picker: space form, R-0078 walls.

Red until the model-picker patch is applied to the installed package (the
helpers this suite imports do not exist in a pristine nanobot), green after.
Run with the gateway venv interpreter:

    ~/.venv-for-nanobot/bin/python -m unittest \
        test-nanobot-model-picker -v
"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from nanobot.command import builtin
from nanobot.config import loader as config_loader
from nanobot.webui import settings_models


def fake_config() -> SimpleNamespace:
    return SimpleNamespace(model_presets={}, providers=SimpleNamespace(model_extra={}))


def make_loop(presets: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        model_presets=presets or {},
        sessions=SimpleNamespace(get_or_create=lambda key: SimpleNamespace(key=key)),
        runtime_for_session=lambda session, recover_removed=False: SimpleNamespace(
            model_preset="default", model="glm-5.3"
        ),
        runtime_resolver=SimpleNamespace(invalidate=lambda: None),
        set_session_model_preset=lambda key, name: SimpleNamespace(
            model_preset=name,
            model="glm-5.3",
            context_window_tokens=200_000,
            generation=SimpleNamespace(max_tokens=8_192),
        ),
    )


def make_ctx(loop: SimpleNamespace, args: str) -> SimpleNamespace:
    return SimpleNamespace(
        loop=loop,
        session=None,
        msg=SimpleNamespace(channel="telegram", chat_id="1", metadata={}),
        args=args,
        key="k",
    )


def run_model(loop: SimpleNamespace, args: str):
    with patch.object(config_loader, "load_config", return_value=fake_config()), \
            patch.object(config_loader, "get_config_path", return_value="/tmp/fake-config.json"), \
            patch.object(config_loader, "save_config", lambda cfg, path: None), \
            patch.object(
                settings_models,
                "resolve_settings_provider",
                lambda config, name: SimpleNamespace(api_base="x") if name == "prov" else None,
            ), \
            patch.object(
                settings_models,
                "provider_models_payload",
                lambda config, params, http_get=None: {
                    "status": "available", "models": [], "model_count": 0,
                },
            ):
        return asyncio.run(builtin.cmd_model(make_ctx(loop, args)))


class ModelPickerHelperTest(unittest.TestCase):
    def test_split_pick_recognises_the_space_form(self):
        self.assertEqual(
            builtin._model_split_pick("helmcortex_opencode_go glm-5.3"),
            ("helmcortex_opencode_go", "glm-5.3"),
        )

    def test_split_pick_refuses_everything_else(self):
        self.assertIsNone(builtin._model_split_pick("a:b c"))
        self.assertIsNone(builtin._model_split_pick("glm-5.3"))
        self.assertIsNone(builtin._model_split_pick("one two three"))
        self.assertIsNone(builtin._model_split_pick("  "))

    def test_pick_refusal_matches_banned_ids_and_devstral(self):
        for model in (
            "mistral-medium-3.5",
            "mistral-medium-3-5",
            "mistral-medium-latest",
            "mistral-vibe-cli-latest",
            "devstral-latest",
            "Devstral-Small",
        ):
            self.assertTrue(builtin._model_pick_refused(model), model)
        self.assertFalse(builtin._model_pick_refused("glm-5.3"))
        self.assertFalse(builtin._model_pick_refused(""))

    def test_preset_refusal_reads_the_preset_model(self):
        self.assertTrue(
            builtin._model_preset_refused(SimpleNamespace(model="mistral-vibe-cli-latest"))
        )
        self.assertFalse(builtin._model_preset_refused(SimpleNamespace(model="glm-5.3")))
        self.assertFalse(builtin._model_preset_refused(None))

    def test_preset_names_hide_refused_presets(self):
        loop = make_loop({
            "telegram": SimpleNamespace(model="openai-codex/gpt-5.6-sol"),
            "mistral-medium": SimpleNamespace(model="mistral-medium-latest"),
            "mistral-vibe": SimpleNamespace(model="mistral-vibe-cli-latest"),
            "glm53": SimpleNamespace(model="zai-glm-5-3"),
        })
        names = builtin._model_preset_names(loop)
        self.assertNotIn("mistral-medium", names)
        self.assertNotIn("mistral-vibe", names)
        self.assertIn("telegram", names)
        self.assertIn("glm53", names)
        self.assertIn("default", names)


class ModelPickerCommandTest(unittest.TestCase):
    def test_space_form_picks_provider_and_model(self):
        out = run_model(make_loop(), "prov glm-5.3")
        self.assertIn("Switched model preset", out.content)
        self.assertIn("glm-5.3", out.content)

    def test_colon_form_still_picks(self):
        out = run_model(make_loop(), "prov:glm-5.3")
        self.assertIn("Switched model preset", out.content)

    def test_refused_preset_switch_is_refused(self):
        loop = make_loop({"mistral-medium": SimpleNamespace(model="mistral-medium-latest")})
        out = run_model(loop, "mistral-medium")
        self.assertTrue(out.content.startswith("Refusing to switch"), out.content)
        self.assertIn("R-0078", out.content)

    def test_unknown_pick_suggests_the_colon_form(self):
        out = run_model(make_loop(), "nosuchprov glm-5.3")
        self.assertIn("Unknown preset, provider, or pick", out.content)
        self.assertIn("`/model <provider>:<model>`", out.content)

    def test_refused_model_pick_is_refused(self):
        out = run_model(make_loop(), "prov mistral-medium-latest")
        self.assertIn("Could not select", out.content)
        self.assertIn("R-0078", out.content)

    def test_status_hides_refused_presets(self):
        loop = make_loop({
            "mistral-medium": SimpleNamespace(model="mistral-medium-latest"),
            "ok": SimpleNamespace(model="glm-5.3"),
        })
        out = run_model(loop, "")
        self.assertNotIn("mistral-medium", out.content)
        self.assertIn("`ok`", out.content)


if __name__ == "__main__":
    unittest.main()

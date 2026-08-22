import unittest
from pathlib import Path

from src import llm_profiles
from src.app import (
    apply_profile_request_overrides,
    build_history,
    build_profile_identity_prompt,
    upstream_payload,
)


class LlmProfileTests(unittest.TestCase):
    def test_env_example_never_contains_real_deepseek_key(self):
        env_example = Path(__file__).resolve().parents[1] / ".env.example"
        values = {}
        for raw_line in env_example.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()

        self.assertIn("DS_API_KEY", values)
        self.assertEqual(values["DS_API_KEY"], "")

    def test_default_profile_is_listed_first_without_losing_models(self):
        names = llm_profiles.list_models()
        default_name = llm_profiles.get_profile(None).name

        self.assertTrue(names)
        self.assertEqual(names[0], default_name)
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), {profile.name for profile in llm_profiles._PROFILES})

    def test_default_profile_routes_to_official_deepseek(self):
        profile = llm_profiles.get_profile(None)

        self.assertEqual(profile.name, "deepseek")
        self.assertEqual(profile.model, "deepseek-v4-pro")
        self.assertEqual(profile.base_url, "https://api.deepseek.com")
        self.assertEqual(
            profile.identity,
            {"provider": "DeepSeek", "api_channel": "DeepSeek 官方 API"},
        )
        self.assertEqual(profile.request_overrides, {"thinking": {"type": "enabled"}})

        payload = upstream_payload(
            {"messages": [{"role": "user", "content": "hello"}]},
            profile,
            stream=True,
        )
        self.assertEqual(payload["model"], "deepseek-v4-pro")
        self.assertEqual(payload["thinking"], {"type": "enabled"})

    def test_profile_identity_is_injected_from_runtime_configuration(self):
        profile = llm_profiles.Profile(
            name="runtime-alias",
            model="runtime-model",
            base_url="https://example.test",
            api_key="secret",
            identity={
                "provider": "Runtime Provider",
                "api_channel": "Official API",
                "model": "spoofed-model",
                "profile": "spoofed-profile",
            },
        )

        prompt = build_profile_identity_prompt(profile)
        history = build_history([{"role": "user", "content": "你是什么模型？"}], profile)

        self.assertIn('"provider": "Runtime Provider"', prompt)
        self.assertIn('"api_channel": "Official API"', prompt)
        self.assertIn('"model": "runtime-model"', prompt)
        self.assertIn('"profile": "runtime-alias"', prompt)
        self.assertIn('"api_base_url": "https://example.test"', prompt)
        self.assertIn('"official_deepseek_api": false', prompt)
        self.assertNotIn("spoofed-model", prompt)
        self.assertNotIn("spoofed-profile", prompt)
        self.assertNotIn("secret", prompt)
        self.assertEqual(history[0]["role"], "system")
        self.assertIn(prompt, history[0]["content"])

    def test_official_deepseek_identity_instructions_require_complete_answer(self):
        profile = llm_profiles.get_profile(None)

        prompt = build_profile_identity_prompt(profile)

        self.assertIn('"model": "deepseek-v4-pro"', prompt)
        self.assertIn('"api_base_url": "https://api.deepseek.com"', prompt)
        self.assertIn('"provider": "DeepSeek"', prompt)
        self.assertIn('"api_channel": "DeepSeek 官方 API"', prompt)
        self.assertIn('"official_deepseek_api": true', prompt)
        self.assertIn("具体模型型号", prompt)
        self.assertIn("API 调用地址", prompt)
        self.assertIn("API 供应商", prompt)
        self.assertIn("API 渠道", prompt)
        self.assertIn("服务路由名称", prompt)
        self.assertIn("不经过第三方模型中转", prompt)
        self.assertIn("禁止用‘最新版’", prompt)
        if profile.api_key:
            self.assertNotIn(profile.api_key, prompt)

    def test_profile_overrides_cannot_replace_agent_routing_fields(self):
        profile = llm_profiles.Profile(
            name="test",
            model="real-model",
            base_url="https://example.test",
            api_key="secret",
            request_overrides={
                "model": "wrong-model",
                "tools": ["wrong-tool"],
                "thinking": {"type": "disabled"},
            },
        )
        payload = {"model": "real-model", "tools": [{"type": "function"}]}

        apply_profile_request_overrides(payload, profile)

        self.assertEqual(payload["model"], "real-model")
        self.assertEqual(payload["tools"], [{"type": "function"}])
        self.assertEqual(payload["thinking"], {"type": "disabled"})
if __name__ == "__main__":
    unittest.main()

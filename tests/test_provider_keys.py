"""保存した鍵と番地は、それを保存したときのサービス（provider）にだけ使う。

確かめること:
- 役職だけ別のサービスに替えたとき、全体のサービスの鍵と番地を持ち込まない
- 全体のサービスを替えて保存したとき、前のサービスの鍵を新しいサービスに引き継がない。
  前の鍵は覚えておき、元のサービスに戻したら使える（鍵そのものは画面と API に返さない）
- 画面が伏せ字か空の鍵で、モデルの一覧や確認を頼んだとき、別のサービスに保存済みの鍵を使わない

通信はしない。make_provider と answer_check に渡る値までを見る。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from company import aas, runner, server  # noqa: E402
from company.providers import make_provider  # noqa: E402

OLLAMA = "http://localhost:11434/v1"


def base(**over) -> dict:
    return {**runner.DEFAULT_SETTINGS, "provider": "openai", "api_key": "sk-OPENAI", "base_url": OLLAMA, "model": "gpt", **over}


class RoleOnAnotherServiceTest(unittest.TestCase):
    def test_role_on_another_service_does_not_get_the_global_key(self):
        settings = base(roles={"cfo": {"provider": "groq", "model": "llama"}})
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "gsk-ENV"}):
            p = make_provider(runner.settings_for_role(settings, "cfo"))
        self.assertEqual((p.base_url, p.api_key), ("https://api.groq.com/openai/v1", "gsk-ENV"))

    def test_role_on_the_same_service_keeps_the_global_key(self):
        p = make_provider(runner.settings_for_role(base(roles={"cto": {"model": "gpt-big"}}), "cto"))
        self.assertEqual((p.model, p.api_key), ("gpt-big", "sk-OPENAI"))

    def test_role_with_its_own_key_uses_it(self):
        settings = base(roles={"ceo": {"provider": "groq", "model": "m", "api_key": "gsk-OWN"}})
        self.assertEqual(make_provider(runner.settings_for_role(settings, "ceo")).api_key, "gsk-OWN")

    def test_role_on_aas_does_not_inherit_the_local_engine_address(self):
        settings = base(provider="openai_compatible", api_key="", roles={"ops": {"provider": "aas", "model": "x"}})
        self.assertEqual(make_provider(runner.settings_for_role(settings, "ops")).base_url, aas.DEFAULT_URL)


class SavedKeyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._settings = runner.SETTINGS_PATH
        runner.SETTINGS_PATH = self.tmp / "settings.json"
        self.addCleanup(setattr, runner, "SETTINGS_PATH", self._settings)
        self.client = TestClient(server.app)

    def test_switching_service_does_not_carry_the_old_key_and_switching_back_restores_it(self):
        runner.save_settings({"provider": "openai", "api_key": "sk-OPENAI", "model": "gpt"})
        runner.save_settings({"provider": "groq", "api_key": runner.KEPT, "model": "llama"})   # 画面は伏せ字のまま送ってくる
        self.assertEqual(runner.load_settings()["api_key"], "")
        self.assertNotIn("sk-OPENAI", json.dumps(runner.public_settings()))
        runner.save_settings({"provider": "openai", "api_key": runner.KEPT})
        self.assertEqual(runner.load_settings()["api_key"], "sk-OPENAI")

    def test_saving_on_the_screen_keeps_what_the_screen_does_not_send_for_a_role(self):
        """画面は、役職ごとのサービスとモデルだけを送る。API から入れた鍵と上限が、画面の保存で消えた（B-048）。"""
        mine = {"provider": "groq", "model": "a", "api_key": "gsk-ROLE", "max_turns": 9}
        runner.save_settings({"provider": "openai", "roles": {"cto": mine, "cmo": {"temperature": 0.7}}})
        runner.save_settings({"roles": {"cto": {"provider": "groq", "model": "b"}}})
        self.assertEqual(runner.load_settings()["roles"], {"cto": {**mine, "model": "b"}, "cmo": {"temperature": 0.7}})
        runner.save_settings({"roles": {"cto": {"provider": "openai", "model": "b"}}})   # 別のサービスに、前の鍵を送らない
        self.assertEqual(runner.load_settings()["roles"]["cto"], {"provider": "openai", "model": "b", "max_turns": 9})
        runner.save_settings({"roles": {}})   # 画面で「全体に従う」に戻した
        self.assertEqual(runner.load_settings()["roles"], {"cmo": {"temperature": 0.7}})

    def test_a_key_with_the_mask_in_it_is_refused(self):
        runner.save_settings({"provider": "openai", "api_key": "sk-OPENAI"})
        for patch in ({"api_key": runner.KEPT + "x"}, {"roles": {"cto": {"provider": "openai", "api_key": "sk" + runner.KEPT}}}):
            got = self.client.post("/api/settings", json=patch)
            self.assertEqual(got.status_code, 400, got.text)
            self.assertIn("伏せ字", got.json()["detail"])
        self.assertEqual(runner.load_settings()["api_key"], "sk-OPENAI")

    def test_the_screen_switching_with_an_empty_key_field_gets_the_remembered_key(self):
        """画面は、サービスを替えると鍵の欄を空にして保存する。前にそのサービス用に入れた鍵は、入れ直させない。"""
        runner.save_settings({"provider": "openai", "api_key": "sk-OPENAI"})
        runner.save_settings({"provider": "groq", "api_key": ""})
        self.assertEqual(runner.load_settings()["api_key"], "")
        runner.save_settings({"provider": "groq", "api_key": "gsk-GROQ"})
        runner.save_settings({"provider": "openai", "api_key": ""})
        self.assertEqual(runner.load_settings()["api_key"], "sk-OPENAI")
        runner.save_settings({"provider": "groq", "api_key": ""})
        self.assertEqual(runner.load_settings()["api_key"], "gsk-GROQ")
        runner.save_settings({"api_key": ""})   # 同じサービスのまま空にしたら、鍵を消す
        runner.save_settings({"provider": "openai"})
        runner.save_settings({"provider": "groq"})
        self.assertEqual(runner.load_settings()["api_key"], "")

    def test_switching_service_alone_also_drops_the_old_key(self):
        runner.save_settings({"provider": "openai", "api_key": "sk-OPENAI"})
        runner.save_settings({"provider": "groq"})
        self.assertEqual(runner.load_settings()["api_key"], "")

    def test_switching_with_a_new_key_saves_the_new_key(self):
        runner.save_settings({"provider": "openai", "api_key": "sk-OPENAI"})
        runner.save_settings({"provider": "groq", "api_key": "gsk-NEW"})
        self.assertEqual(runner.load_settings()["api_key"], "gsk-NEW")

    def test_role_key_does_not_follow_a_service_switch(self):
        runner.save_settings({"provider": "openai", "api_key": "sk-OPENAI", "model": "gpt", "roles": {"ceo": {"api_key": "sk-ROLE"}}})
        runner.save_settings({"provider": "groq", "model": "llama"})
        self.assertEqual(runner.settings_for_role(runner.load_settings(), "ceo")["api_key"], "")

    def test_models_and_check_do_not_send_the_saved_key_to_another_service(self):
        runner.save_settings({"provider": "openai", "api_key": "sk-OPENAI", "model": "gpt"})
        with mock.patch.object(server, "make_provider") as made:
            made.return_value.list_models.return_value = []
            self.client.get("/api/models", params={"provider": "groq", "api_key": runner.KEPT})
            self.assertEqual(made.call_args[0][0]["api_key"], "")
            self.client.get("/api/models", params={"provider": "openai", "api_key": runner.KEPT})
            self.assertEqual(made.call_args[0][0]["api_key"], "sk-OPENAI")
        with mock.patch.object(server, "answer_check", return_value={"answer": "2"}) as asked:
            self.client.post("/api/check", json={"provider": "groq", "model": "llama"})
            self.assertEqual(asked.call_args[0][0]["api_key"], "")
            self.client.post("/api/check", json={"provider": "openai", "model": "gpt"})
            self.assertEqual(asked.call_args[0][0]["api_key"], "sk-OPENAI")


if __name__ == "__main__":
    unittest.main()

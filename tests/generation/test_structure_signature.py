"""结构层配置指纹：换模型/端点/参数后 outline 缓存 key 必须变；Key/显示名不得入指纹。"""

import unittest

from core.generation.polish import compute_cache_key
from core.generation.providers import LLMLayer, struct_signature


def _layers(**kw):
    base = dict(base_url="https://api.example.com/v1", api_key="SECRET_SENTINEL",
                model="model-a")
    base.update(kw)
    return [LLMLayer(**base)]


class TestStructSignature(unittest.TestCase):
    def test_same_config_stable(self):
        self.assertEqual(struct_signature(_layers()), struct_signature(_layers()))

    def test_fields_that_change_output_change_signature(self):
        for field, value in (("base_url", "https://other.example.com/v1"),
                             ("model", "model-b"),
                             ("temperature", 0.5),
                             ("reasoning_effort", "low"),
                             ("max_tokens", 4096)):
            with self.subTest(field=field):
                self.assertNotEqual(struct_signature(_layers()),
                                    struct_signature(_layers(**{field: value})))

    def test_key_and_display_name_do_not_change_signature(self):
        sig = struct_signature(_layers())
        self.assertEqual(sig, struct_signature(_layers(api_key="ANOTHER_SECRET")))
        self.assertEqual(sig, struct_signature(_layers(name="显示名A")))
        self.assertEqual(sig, struct_signature(_layers(name="显示名B")))

    def test_layer_order_matters(self):
        l1 = LLMLayer(base_url="https://a/v1", api_key="k1", model="m1")
        l2 = LLMLayer(base_url="https://b/v1", api_key="k2", model="m2")
        self.assertNotEqual(struct_signature([l1, l2]), struct_signature([l2, l1]))

    def test_empty_layers_has_signature(self):
        self.assertTrue(struct_signature([]))

    def test_no_secret_leaks_into_signature(self):
        self.assertNotIn("SECRET_SENTINEL", struct_signature(_layers()))

    def test_placeholder_objects_do_not_crash(self):
        # 既有测试用 [object()] 作 load_struct_layers 替身，签名不得因此崩
        sig = struct_signature([object()])
        self.assertTrue(sig)
        self.assertEqual(sig, struct_signature([object()]))

    def test_cache_key_uses_signature(self):
        blocks = [{"page_num": 1, "content": "第一章"}]
        k1 = compute_cache_key("a.pdf", blocks, struct_signature(_layers()))
        k2 = compute_cache_key("a.pdf", blocks,
                               struct_signature(_layers(model="model-b")))
        self.assertNotEqual(k1, k2)
        # 旧调用（不传签名）行为保持：两参数调用稳定
        self.assertEqual(compute_cache_key("a.pdf", blocks),
                         compute_cache_key("a.pdf", list(blocks)))


if __name__ == "__main__":
    unittest.main()

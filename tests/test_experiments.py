import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from experiments.runner import Evidence, identity, sample_keys
from server.config import MODEL_ID, MODEL_REVISION


class EvidenceTest(unittest.TestCase):
    def test_model_provenance(self):
        with patch.dict(os.environ, MODEL_ID=MODEL_ID, MODEL_REVISION=MODEL_REVISION, KV_DTYPE="float32"):
            attention = identity("attention")
            self.assertEqual((attention["model"], attention["revision"]), (MODEL_ID, MODEL_REVISION))
            self.assertEqual(attention["input_source"], "synthetic_qkv")
            self.assertFalse(attention["weights_loaded"])
            self.assertEqual(identity("kv")["revision"], "989aa7980e4cf806f80c7fef2b1adb7bc71aa306")
            self.assertEqual(identity("prefix")["model"], MODEL_ID)
        with patch.dict(os.environ, MODEL_REVISION="main"):
            with self.assertRaises(ValueError):
                identity("attention")

    def test_matrices_and_limits(self):
        for case, count in (("attention", 18), ("kv", 12), ("prefix", 96)):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                path = Path(d)
                evidence = Evidence(path, case)
                self.assertEqual(len(evidence.remaining), count)
                fields = ("variant", "group", "repeat", "index") if case == "prefix" else ("variant", "length", "repeat")
                rows = [dict(zip(fields, sample)) for sample in sorted(sample_keys(case))]
                for invalid in ({"repeat": 3}, {"elapsed_ms": float("nan")}, {"extra": "a"*256000}):
                    with self.assertRaises(ValueError):
                        evidence.row(**{**rows[0], **invalid})
                for row in rows:
                    self.assertTrue(evidence.remaining)
                    evidence.row(**row)
                self.assertFalse(evidence.remaining)
                with self.assertRaises(ValueError):
                    evidence.row(**rows[0])
                self.assertEqual([json.loads(x) for x in (path/"raw.jsonl").read_text().splitlines()], rows)
                self.assertEqual(evidence.finish({}, False), 1)
                self.assertTrue(evidence.manifest["complete"])
                self.assertFalse(evidence.manifest["correctness_pass"])
                with self.assertRaises(ValueError):
                    evidence.save("summary.json", "a"*255998)
                with self.assertRaises(ValueError):
                    Evidence(path, case)


@unittest.skipUnless(importlib.util.find_spec("torch") and importlib.util.find_spec("transformers"),
                     "requires torch and transformers from the experiment environment")
class KVTest(unittest.TestCase):
    def test_strict_thresholds(self):
        import torch
        from experiments.kv import compare
        ref = torch.tensor([[100., 0.]] * 32)
        other = ref.clone()
        other[-1, 0] += .002
        self.assertFalse(compare(ref, other)["correct"])
        other = ref.clone()
        ref[-1], other[-1] = torch.tensor([0., .0001]), torch.tensor([.0001, 0.])
        self.assertFalse(compare(ref, other)["correct"])
        other[0, 0] = float("nan")
        failure = compare(ref, other)
        self.assertFalse(failure["correct"])
        self.assertIsNone(failure["max_abs_error"])
        json.dumps(failure, allow_nan=False)
        with self.assertRaises(ValueError):
            compare(ref[:-1], other[:-1])

    def test_qwen_decode_positions(self):
        import torch
        from transformers import Qwen2Config, Qwen2ForCausalLM
        from experiments.kv import compare, replay
        torch.manual_seed(7)
        threads = torch.get_num_threads()
        self.addCleanup(torch.set_num_threads, threads)
        torch.set_num_threads(1)
        config = Qwen2Config(vocab_size=128, hidden_size=32, intermediate_size=64,
                             num_hidden_layers=2, num_attention_heads=4, num_key_value_heads=2,
                             attn_implementation="eager")
        model = Qwen2ForCausalLM(config).eval()
        seen = []
        model.register_forward_pre_hook(lambda m, args, kw: seen.append(kw["input_ids"].clone()), with_kwargs=True)
        with torch.inference_mode():
            for n in (128, 512):
                prompt = torch.randint(0, 128, (1, n))
                continuation = torch.arange(32).reshape(1, 32)
                seen.clear()
                decode = replay(model, prompt, continuation, True, capture=True)
                self.assertEqual(len(seen), 1)
                self.assertTrue(torch.equal(seen[0], prompt))
                on = decode()
                self.assertEqual(len(seen), 33)
                self.assertTrue(torch.equal(torch.cat(seen[1:], dim=1), continuation))
                seen.clear()
                off = replay(model, prompt, continuation, False, capture=True)()
                self.assertEqual([x.shape[1] for x in seen], list(range(n+1, n+33)))
                self.assertTrue(torch.equal(seen[-1], torch.cat((prompt, continuation), dim=1)))
                check = compare(off, on)
                self.assertEqual(len(check["position_max_abs_errors"]), 32)
                self.assertTrue(check["correct"], check)

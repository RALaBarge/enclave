"""Tests for output_redactor on the credential shapes Enclave handles. Run: python test_output_redactor.py"""
import base64
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from output_redactor import OutputRedactor, StreamingRedactor  # noqa: E402

CFG = {"security": {"output_redaction": {"enabled": True}}}
# Fake values built at runtime so no real-looking secret sits in the source.
OR_KEY = "sk-or-v1-" + "a1b2c3d4e5" * 6
GH = "ghp_" + "Ab3dE5gH7j" * 4
BWS = "0." + "11111111-2222-3333-4444-555555555555" + "." + "Zk39QmWp27LxTb84NcVa" + ":" + "Qm4ZcVb8NxLk2WpT7yRs9A=="


class Redact(unittest.TestCase):
    def setUp(self):
        self.r = OutputRedactor(CFG)

    def gone(self, secret, text=None):
        out = self.r.redact(text or f"here is the key {secret} ok")
        self.assertNotIn(secret, out.text)
        self.assertTrue(out.redacted)
        return out

    def test_openrouter_key(self):
        self.gone(OR_KEY)

    def test_github_token(self):
        self.gone(GH)

    def test_github_fine_grained_token(self):
        self.gone("github_pat_" + "11ABCDEFG0" + "aB3dE5gH7j" * 5)

    def test_pgp_private_key_block(self):
        key = "-----BEGIN PGP PRIVATE KEY BLOCK-----\n" + "lQdGBF9mZ2IBEAC" * 6 + "\n-----END PGP PRIVATE KEY BLOCK-----"
        out = self.r.redact("exported:\n" + key)
        self.assertNotIn("lQdGBF9mZ2IBEAC", out.text)
        self.assertTrue(out.redacted)

    def test_base64_wrapped_key(self):
        self.gone(base64.b64encode(OR_KEY.encode()).decode())

    def test_unicode_confusable_key(self):
        self.gone("sk-or-v1-" + "a1b2c3d4e5" * 6, "key: ѕk-or-v1-" + "a1b2c3d4e5" * 6)

    def test_bitwarden_access_token_shape(self):
        out = self.r.redact(f"BWS_ACCESS_TOKEN={BWS}")
        self.assertNotIn("Qm4ZcVb8NxLk2WpT7yRs9A", out.text)

    def test_hex_and_single_case_secrets_next_to_a_credential_name(self):
        hexkey, b32 = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
        self.gone(hexkey, f"job.key = {hexkey}")
        self.gone(hexkey, f'"api_key": "{hexkey}"')
        self.gone(b32, f"TOTP_SECRET={b32}")
        sha = "c4f25f5e3a9d4c1b8e7f6a5d4c3b2a1908f7e6d5"
        self.assertIn(sha, self.r.redact(f"merged commit {sha} into main").text)   # a bare SHA is still not a secret

    def test_plain_text_is_untouched(self):
        s = "the firewall console applies a profile and the bridge starts a session"
        out = self.r.redact(s)
        self.assertEqual(out.text, s)
        self.assertFalse(out.redacted)

    def test_streaming_catches_a_key_split_across_chunks(self):
        s = StreamingRedactor(self.r)
        text = "prefix " + OR_KEY + " suffix " + "x" * 600
        parts = [text[i:i + 17] for i in range(0, len(text), 17)]
        out = "".join(s.feed(p) for p in parts) + s.finalize()
        self.assertNotIn(OR_KEY, out)
        self.assertNotIn(OR_KEY[:30], out)

    def test_disabled_by_default(self):
        self.assertEqual(OutputRedactor({}).redact(OR_KEY).text, OR_KEY)

    def test_unicode_confusable_key_is_still_redacted_next_to_an_ellipsis(self):
        confused = "\u0455" + OR_KEY[1:]  # Cyrillic 'ѕ' replacing 's'
        out = self.r.redact("\u2026 token is " + confused)
        self.assertNotIn(confused, out.text)
        self.assertTrue(out.redacted)

    def test_url_encoded_secret_and_streaming_finalize_lifecycle(self):
        enc = "".join("%%%02x" % b for b in OR_KEY.encode())
        out = self.r.redact("leaked: " + enc)
        self.assertNotIn(enc, out.text)
        self.assertTrue(any(f.label == "urlenc:openrouter_api_key" for f in out.findings))

        s = StreamingRedactor(self.r, tail_bytes=32)
        s.feed("hello")
        self.assertEqual(s.finalize(), "hello")
        self.assertEqual(s.finalize(), "")
        with self.assertRaises(RuntimeError):
            s.feed("after")


if __name__ == "__main__":
    unittest.main()

"""Tests for write-time secret redaction across formats and reporters."""

import base64
import copy
import datetime
from functools import lru_cache
import json
import os
import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.x509.oid import NameOID
from evalproto import eval_agent_pb2
from generators.models.agent_grpc_proxy import AGENT_GRPC_PROXY_QUEUES
from google.cloud import bigquery
import numpy as np
import pandas as pd
from reporting.bqstore import (
    BigQueryReporter,
    _TRUNCATION_SUFFIX,
    _dataframe_to_json_rows,
)
from reporting.csv import CsvReporter
from reporting.remote_reporter import RemoteReporter
from reporting.report import STORETYPE
from util.redaction import (
    REDACTED_PRIVATE_KEY,
    REDACTED_TOKEN,
    redact_dataframe,
    redact_text,
    redact_value,
)


@lru_cache(maxsize=1)
def _generate_test_keys():
    """Generates and caches ephemeral keys and certificates for tests."""
    rsa_2048 = rsa.generate_private_key(65537, 2048)
    rsa_4096 = rsa.generate_private_key(65537, 4096)
    ec_p256 = ec.generate_private_key(ec.SECP256R1())
    ec_p384 = ec.generate_private_key(ec.SECP384R1())
    ed_key = ed25519.Ed25519PrivateKey.generate()

    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test.local")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(rsa_2048.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(rsa_2048, hashes.SHA256())
    )

    return {
        "rsa_2048_pkcs8": rsa_2048.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
        "rsa_2048_pkcs1": rsa_2048.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ).decode("ascii"),
        "rsa_2048_der": rsa_2048.private_bytes(
            serialization.Encoding.DER,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        "rsa_2048_pub": rsa_2048.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii"),
        "rsa_4096_pkcs8": rsa_4096.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
        "rsa_4096_pkcs1": rsa_4096.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ).decode("ascii"),
        "ec_p256_pkcs8": ec_p256.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
        "ec_p256_pub": ec_p256.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii"),
        "ec_p384_pkcs8": ec_p384.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
        "ed25519_pkcs8": ed_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
        "ed25519_der": ed_key.private_bytes(
            serialization.Encoding.DER,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        "ed25519_openssh": ed_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption(),
        ).decode("ascii"),
        "ed25519_pub": ed_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii"),
        "x509_cert": cert.public_bytes(serialization.Encoding.PEM).decode(
            "ascii"
        ),
        "x509_cert_der": cert.public_bytes(serialization.Encoding.DER),
    }


_YA29 = "ya" + "29."


def _wrap_lines(data: str, width: int) -> str:
    return "\n".join(data[i:i + width] for i in range(0, len(data), width))


class RedactTextPrivateKeyTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.keys = _generate_test_keys()

    def test_redacts_plain_pem_private_key_blocks(self):
        encrypted_pem = (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "Proc-Type: 4,ENCRYPTED\n"
            "DEK-Info: AES-128-CBC,0123456789ABCDEF0123456789ABCDEF\n\n"
            "MIIEowIBAAKCAQEA0123456789abcdef0123456789abcdef\n"
            "-----END RSA PRIVATE KEY-----"
        )
        pgp_pem = (
            "-----BEGIN PGP PRIVATE KEY BLOCK-----\n"
            "Version: GnuPG v2\n\n"
            "lQOYBGTestBase64BodyLine0123456789abcdef+/==\n"
            "-----END PGP PRIVATE KEY BLOCK-----"
        )
        for name, pem in (
            ("rsa_2048_pkcs8", self.keys["rsa_2048_pkcs8"]),
            ("rsa_2048_pkcs1", self.keys["rsa_2048_pkcs1"]),
            ("rsa_4096_pkcs8", self.keys["rsa_4096_pkcs8"]),
            ("ec_p256_pkcs8", self.keys["ec_p256_pkcs8"]),
            ("ed25519_pkcs8", self.keys["ed25519_pkcs8"]),
            ("ed25519_openssh", self.keys["ed25519_openssh"]),
            ("encrypted_pem", encrypted_pem),
            ("pgp_pem", pgp_pem),
        ):
            with self.subTest(name=name):
                text = f"prefix\n{pem}suffix"
                redacted = redact_text(text)
                self.assertIn(REDACTED_PRIVATE_KEY, redacted)
                self.assertNotIn("PRIVATE KEY", redacted)
                self.assertTrue(redacted.startswith("prefix\n"))
                self.assertTrue(redacted.endswith("suffix"))
                self.assertEqual(redact_text(redacted), redacted)

    def test_redacts_escaped_and_truncated_pem_private_keys(self):
        pem = self.keys["rsa_2048_pkcs8"]
        body_line = pem.splitlines()[1]

        # Single-escaped and double-escaped newlines in raw text.
        single_escaped = pem.replace("\n", r"\n")
        double_escaped = pem.replace("\n", r"\\n")
        for label, sample in (
            ("single_escaped", f"key={single_escaped} end"),
            ("double_escaped", f"key={double_escaped} end"),
        ):
            with self.subTest(label=label):
                redacted = redact_text(sample)
                self.assertNotIn("PRIVATE KEY", redacted)
                self.assertNotIn(body_line[:24], redacted)
                self.assertIn(REDACTED_PRIVATE_KEY, redacted)
                self.assertTrue(redacted.endswith(" end"))

        # Truncated PEM without END marker (short body, multi-line, escaped,
        # and encrypted PEM with armor headers separated by a blank line).
        encrypted_truncated = (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "Proc-Type: 4,ENCRYPTED\n"
            "DEK-Info: AES-128-CBC,0123456789ABCDEF0123456789ABCDEF\n\n"
            "ABCD1234EFGH5678IJKL9012MNOP3456QRST7890UVWX1234"
        )
        truncated_cases = [
            f"-----BEGIN PRIVATE KEY-----\n{body_line[:12]}",
            f"-----BEGIN PRIVATE KEY-----\n{body_line[:34]}",
            f"-----BEGIN PRIVATE KEY-----\\n{body_line}\\n{body_line[:20]}",
            "-----BEGIN RSA PRIVATE KEY-----",
            "Check -----BEGIN PRIVATE KEY----- in the file",
            encrypted_truncated,
        ]
        for sample in truncated_cases:
            with self.subTest(sample=sample[:40]):
                redacted = redact_text(sample)
                self.assertNotIn("PRIVATE KEY", redacted)
                self.assertNotIn(body_line[:12], redacted)
                self.assertNotIn("ABCD1234EFGH5678", redacted)
                self.assertIn(REDACTED_PRIVATE_KEY, redacted)

        # Prose around a header-only mention must stay intact.
        self.assertEqual(
            redact_text("Check -----BEGIN PRIVATE KEY----- in the file"),
            f"Check {REDACTED_PRIVATE_KEY} in the file",
        )
        # A truncated key earlier in text must not swallow unrelated content
        # before a later complete key.
        two_keys = (
            f"first: -----BEGIN PRIVATE KEY-----\n{body_line[:32]}\n"
            "keep this middle text\n"
            f"second: {pem}"
        )
        redacted_two = redact_text(two_keys)
        self.assertIn("keep this middle text", redacted_two)
        self.assertEqual(redacted_two.count(REDACTED_PRIVATE_KEY), 2)

        # JSON-escaped slashes (\/) inside malformed/truncated JSON must be
        # redacted across both complete and truncated raw PEM blocks.
        escaped_pem = (
            pem.strip()
            .replace("/", r"\/")
            .replace("\n", r"\n")
            .replace(body_line[:8], body_line[:4] + r"\/" + body_line[4:8], 1)
        )
        self.assertEqual(
            redact_text('{"log": "' + escaped_pem + '"'),
            f'{{"log": "{REDACTED_PRIVATE_KEY}"',
        )
        truncated_escaped = (
            '{"log": "-----BEGIN PRIVATE KEY-----\\n'
            'MIIEvQIBADAN\\/gkoqhkiG9w0\\n'
            'ab\\/cd'
        )
        self.assertEqual(
            redact_text(truncated_escaped),
            f'{{"log": "{REDACTED_PRIVATE_KEY}',
        )

    def test_redacts_headerless_asn1_private_key_prefixes(self):
        samples = {
            "rsa_2048_pkcs8_full": "".join(
                self.keys["rsa_2048_pkcs8"].splitlines()[1:-1]
            ),
            "rsa_2048_pkcs8_16char": self.keys["rsa_2048_pkcs8"].splitlines()[1][:16],
            "rsa_2048_pkcs8_34char": self.keys["rsa_2048_pkcs8"].splitlines()[1][:34],
            "rsa_4096_pkcs8": self.keys["rsa_4096_pkcs8"].splitlines()[1],
            "rsa_2048_pkcs1": self.keys["rsa_2048_pkcs1"].splitlines()[1],
            "rsa_4096_pkcs1": self.keys["rsa_4096_pkcs1"].splitlines()[1],
            "ec_p256_pkcs8": self.keys["ec_p256_pkcs8"].splitlines()[1],
            "ec_p384_pkcs8": self.keys["ec_p384_pkcs8"].splitlines()[1],
            "ed25519_pkcs8": self.keys["ed25519_pkcs8"].splitlines()[1],
            "openssh_body": self.keys["ed25519_openssh"].splitlines()[1],
        }
        for name, body in samples.items():
            with self.subTest(name=name):
                redacted = redact_text(f"leaked={body} ok")
                self.assertEqual(redacted, f"leaked={REDACTED_PRIVATE_KEY} ok")

    def test_redacts_json_private_key_values_and_keeps_valid_json(self):
        sa_json = {
            "type": "service_account",
            "project_id": "demo-project",
            "private_key_id": "abc123def456",
            "private_key": self.keys["rsa_2048_pkcs8"],
            "client_email": "sa@demo-project.iam.gserviceaccount.com",
        }
        # Nested JSON inside conversation_history (valid JSON at every level).
        nested_history = json.dumps([
            {
                "user": "Inspect creds",
                "agent": json.dumps({
                    "tool_output": json.dumps(sa_json),
                    "note": "done",
                }),
            }
        ], indent=2)
        redacted_history = redact_text(nested_history)
        parsed = json.loads(redacted_history)
        inner = json.loads(parsed[0]["agent"])
        sa_redacted = json.loads(inner["tool_output"])
        self.assertEqual(sa_redacted["private_key"], REDACTED_PRIVATE_KEY)
        self.assertEqual(sa_redacted["private_key_id"], "abc123def456")
        self.assertEqual(sa_redacted["project_id"], "demo-project")
        self.assertNotIn("PRIVATE KEY", redacted_history)

        # Non-PEM private_key string value is redacted; empty, reference,
        # already-redacted, and schema dict values are preserved.
        edge_json = json.dumps({
            "private_key": "raw-non-pem-secret-material",
            "nested": {
                "empty": {"private_key": ""},
                "ref": {"private_key": "projects/p/secrets/s/versions/1"},
                "already": {"private_key": REDACTED_PRIVATE_KEY},
                "schema": {
                    "private_key": {
                        "type": "string",
                        "description": "PEM key field",
                    }
                },
            },
        })
        edge_parsed = json.loads(redact_text(edge_json))
        self.assertEqual(edge_parsed["private_key"], REDACTED_PRIVATE_KEY)
        self.assertEqual(edge_parsed["nested"]["empty"]["private_key"], "")
        self.assertEqual(
            edge_parsed["nested"]["ref"]["private_key"],
            "projects/p/secrets/s/versions/1",
        )
        self.assertEqual(
            edge_parsed["nested"]["already"]["private_key"],
            REDACTED_PRIVATE_KEY,
        )
        self.assertEqual(
            edge_parsed["nested"]["schema"]["private_key"]["type"], "string"
        )

        # Raw / unparseable truncated JSON at depth 0 and depth 1.
        raw_depth0 = (
            'prefix {"private_key": "raw-secret\\npart2", "other": "ok"'
        )
        self.assertEqual(
            redact_text(raw_depth0),
            f'prefix {{"private_key": "{REDACTED_PRIVATE_KEY}", "other": "ok"',
        )
        raw_depth1 = (
            r'{\"private_key\": \"raw-secret\\npart2\", \"other\": \"ok\"'
        )
        self.assertEqual(
            redact_text(raw_depth1),
            rf'{{\"private_key\": \"{REDACTED_PRIVATE_KEY}\", \"other\": \"ok\"',
        )

    def test_redacts_base64_private_keys_across_all_alignment_offsets(self):
        pem_bytes = self.keys["rsa_2048_pkcs8"].encode("ascii")
        sa_bytes = json.dumps({
            "type": "service_account",
            "private_key": self.keys["rsa_2048_pkcs8"],
        }).encode("ascii")
        trunc_header_bytes = (
            self.keys["rsa_2048_pkcs8"].splitlines()[1][:16].encode("ascii")
        )

        for label, payload in (
            ("pem", pem_bytes),
            ("service_account_json", sa_bytes),
            ("truncated_pkcs8_header", trunc_header_bytes),
            ("ec_pem", self.keys["ec_p256_pkcs8"].encode("ascii")),
            ("openssh_pem", self.keys["ed25519_openssh"].encode("ascii")),
        ):
            for offset in (0, 1, 2):
                prefix = b"A" * offset
                for urlsafe in (False, True):
                    encoder = (
                        base64.urlsafe_b64encode
                        if urlsafe
                        else base64.b64encode
                    )
                    encoded = encoder(prefix + payload).decode("ascii")
                    with self.subTest(
                        label=label, offset=offset, urlsafe=urlsafe
                    ):
                        # Assignment form must preserve KEY_B64= prefix.
                        text = f"KEY_B64={encoded} trailing"
                        redacted = redact_text(text)
                        self.assertEqual(
                            redacted, f"KEY_B64={REDACTED_PRIVATE_KEY} trailing"
                        )

        # Wrapped 76-char base64 lines (e.g. `base64 key.json` CLI output) and
        # 64-char wrapped base64 starting after an assignment delimiter.
        wrapped = _wrap_lines(base64.b64encode(sa_bytes).decode("ascii"), 76)
        wrapped_text = f"Output:\n{wrapped}\nDone"
        self.assertEqual(
            redact_text(wrapped_text),
            f"Output:\n{REDACTED_PRIVATE_KEY}\nDone",
        )
        wrapped_64 = _wrap_lines(
            base64.b64encode(b"A" * 50 + pem_bytes).decode("ascii"), 64
        )
        self.assertEqual(
            redact_text(f"KEY_B64={wrapped_64}\nDone"),
            f"KEY_B64={REDACTED_PRIVATE_KEY}\nDone",
        )
        # Lines after a '='-padded or unpadded single-line base64 blob stay.
        padded_single = base64.b64encode(b"-----BEGIN PRIVATE KEY-----\n").decode(
            "ascii"
        )
        self.assertEqual(
            redact_text(f"{padded_single}\nPUBLIC_SAFE_HASH_1234567890"),
            f"{REDACTED_PRIVATE_KEY}\nPUBLIC_SAFE_HASH_1234567890",
        )
        unpadded_single = base64.b64encode(
            pem_bytes[: len(pem_bytes) - (len(pem_bytes) % 3)]
        ).decode("ascii")
        self.assertEqual(
            redact_text(f"{unpadded_single}\nPUBLIC_SAFE_HASH_1234567890"),
            f"{REDACTED_PRIVATE_KEY}\nPUBLIC_SAFE_HASH_1234567890",
        )
        # An exact 76-char unpadded line must not absorb a short word like Done.
        exact_76 = base64.b64encode(
            b"-----BEGIN PRIVATE KEY-----\n" + b"A" * 29
        ).decode("ascii")
        self.assertEqual(len(exact_76), 76)
        self.assertEqual(
            redact_text(f"{exact_76}\nDone"),
            f"{REDACTED_PRIVATE_KEY}\nDone",
        )

    def test_redacts_hex_encoded_private_keys(self):
        pem_hex = self.keys["rsa_2048_pkcs8"].encode("ascii").hex()
        pkcs8_line_hex = (
            self.keys["rsa_2048_pkcs8"].splitlines()[1][:34]
            .encode("ascii")
            .hex()
        )
        der_rsa_hex = self.keys["rsa_2048_der"].hex()
        der_ed_hex = self.keys["ed25519_der"].hex()
        openssh_hex = (b"openssh-key-v1\x00" + b"\x00" * 32).hex()

        for name, hex_blob in (
            ("pem_lower", pem_hex),
            ("pem_upper", pem_hex.upper()),
            ("pkcs8_ascii_hex", pkcs8_line_hex),
            ("der_rsa_hex", der_rsa_hex),
            ("der_ed25519_hex", der_ed_hex),
            ("openssh_hex", openssh_hex),
        ):
            with self.subTest(name=name):
                redacted = redact_text(f"hex={hex_blob}; end")
                self.assertEqual(
                    redacted, f"hex={REDACTED_PRIVATE_KEY}; end"
                )

        # Wrapped 60-char hex lines (`xxd -p`), preserving adjacent prose.
        wrapped_hex = _wrap_lines(pem_hex, 60)
        self.assertEqual(
            redact_text(f"Dump:\n{wrapped_hex}\ndone"),
            f"Dump:\n{REDACTED_PRIVATE_KEY}\ndone",
        )

    def test_redacts_oauth_bearer_jwt_and_provider_tokens(self):
        jwt = (
            "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        cases = [
            (
                "ya29_with_period",
                f"Token is {_YA29}a0AfH6SMB_example.token-12345.",
                f"Token is {REDACTED_TOKEN}.",
            ),
            (
                "jwt",
                f"id_token={jwt}",
                f"id_token={REDACTED_TOKEN}",
            ),
            (
                "auth_bearer_header",
                "Authorization: Bearer custom-opaque-bearer-token-98765.",
                f"Authorization: Bearer {REDACTED_TOKEN}.",
            ),
            (
                "auth_bearer_json",
                '{"Authorization": "Bearer secret-token-value-1234"}',
                f'{{"Authorization":"Bearer {REDACTED_TOKEN}"}}',
            ),
            (
                "google_api_key",
                "key=AIza" + "A" * 34 + "-",
                f"key={REDACTED_TOKEN}",
            ),
            (
                "oauth_refresh",
                "refresh=1//0gABCDEF0123456789_abcdef-1234",
                f"refresh={REDACTED_TOKEN}",
            ),
            (
                "github_pat",
                "ghp_" + "a1B2c3D4e5" * 3,
                REDACTED_TOKEN,
            ),
            (
                "github_fine_grained",
                "github_pat_" + "a1B2c3D4e5_" * 3,
                REDACTED_TOKEN,
            ),
            (
                "aws_access_key",
                "AKIAIOSFODNN7EXAMPLE",
                REDACTED_TOKEN,
            ),
            (
                "anthropic_key",
                "sk-ant-api03-" + "aB12_" * 6,
                REDACTED_TOKEN,
            ),
            (
                "openai_proj_key",
                "sk-proj-" + "aB12-" * 5 + "aB12",
                REDACTED_TOKEN,
            ),
            (
                "openai_legacy_key",
                "sk-" + "aB12cD34eF56gH78iJ90kL",
                REDACTED_TOKEN,
            ),
            (
                "slack_bot_token",
                "xoxb-1234567890-1234567890-abcdefghij",
                REDACTED_TOKEN,
            ),
        ]
        for name, raw, expected in cases:
            with self.subTest(name=name):
                redacted = redact_text(raw)
                self.assertEqual(redacted, expected)
                self.assertEqual(redact_text(redacted), expected)

        # Benign strings that must NOT be redacted.
        benign_cases = [
            f"OAuth tokens start with {_YA29} and JWTs use three segments.",
            f"Short example prefix {_YA29}foo should stay intact.",
            "Bearer authentication sends an Authorization header.",
            "Authorization: Bearer <TOKEN>",
            "Authorization: Bearer $ACCESS_TOKEN",
            "scenario_id=sk-this-is-a-normal-slug-identifier",
            '{"ok": 1, "latency_ms": 42}',
            "SELECT * FROM my_project.evalbench.results WHERE id = '123'",
        ]
        for benign in benign_cases:
            with self.subTest(benign=benign):
                self.assertEqual(redact_text(benign), benign)

    def test_leaves_public_certificates_and_public_keys_untouched(self):
        cert_pem = self.keys["x509_cert"]
        cert_der_hex = self.keys["x509_cert_der"].hex()
        pub_pems = (
            ("x509_cert", cert_pem),
            ("rsa_2048_pub", self.keys["rsa_2048_pub"]),
            ("ec_p256_pub", self.keys["ec_p256_pub"]),
            ("ed25519_pub", self.keys["ed25519_pub"]),
        )
        for name, pem in pub_pems:
            with self.subTest(name=name, fmt="plain"):
                self.assertEqual(redact_text(pem), pem)
            with self.subTest(name=name, fmt="json"):
                payload = json.dumps({"certificate": pem})
                self.assertEqual(redact_text(payload), payload)
            for offset in (0, 1, 2):
                b64 = base64.b64encode(
                    b"X" * offset + pem.encode("ascii")
                ).decode("ascii")
                with self.subTest(name=name, fmt=f"b64_off_{offset}"):
                    self.assertEqual(redact_text(b64), b64)
            pem_hex = pem.encode("ascii").hex()
            with self.subTest(name=name, fmt="hex"):
                self.assertEqual(redact_text(pem_hex), pem_hex)

        self.assertEqual(redact_text(cert_der_hex), cert_der_hex)

        # Mixed payload: private key redacted while sibling certificate stays.
        mixed = json.dumps({
            "certificate": cert_pem,
            "private_key": self.keys["rsa_2048_pkcs8"],
        })
        parsed = json.loads(redact_text(mixed))
        self.assertEqual(parsed["certificate"], cert_pem)
        self.assertEqual(parsed["private_key"], REDACTED_PRIVATE_KEY)

    def test_preserves_valid_ndjson_and_handles_unicode_escapes(self):
        pem = self.keys["rsa_2048_pkcs8"]
        ndjson = "\n".join([
            json.dumps({"type": "tool_result", "output": pem}),
            json.dumps({"type": "token", "value": f"{_YA29}a0AfH6SMB_ndjson1234"}),
            json.dumps({"type": "result", "response": "ok"}),
        ])
        redacted = redact_text(ndjson)
        lines = redacted.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(
            json.loads(lines[0])["output"].strip(), REDACTED_PRIVATE_KEY
        )
        self.assertEqual(json.loads(lines[1])["value"], REDACTED_TOKEN)
        self.assertEqual(json.loads(lines[2])["response"], "ok")

        # JSON unicode-escaped hyphens (\u002d) hiding BEGIN PRIVATE KEY.
        unicode_hidden = (
            '{"log": "\\u002d\\u002d\\u002d\\u002d\\u002dBEGIN PRIVATE KEY'
            '\\u002d\\u002d\\u002d\\u002d\\u002d\\n'
            + pem.splitlines()[1]
            + '"}'
        )
        parsed = json.loads(redact_text(unicode_hidden))
        self.assertEqual(parsed["log"], REDACTED_PRIVATE_KEY)

        # Deeply nested JSON (> _MAX_JSON_DEPTH) must not hit RecursionError
        # and must still redact secrets via fallback.
        deep_token = f"{_YA29}a0AfH6SMB_deep_secret_token"
        deep = deep_token
        for _ in range(12):
            deep = json.dumps({"inner": deep})
        redacted_deep = redact_text(deep)
        self.assertNotIn(deep_token, redacted_deep)
        self.assertIn(REDACTED_TOKEN, redacted_deep)
        # Outermost JSON remains valid.
        self.assertIsInstance(json.loads(redacted_deep), dict)

    def test_large_payload_performance_and_redos_safety(self):
        # 2 MiB clean JSON, 2 MiB base64, and adversarial unmatched inputs must
        # all finish in linear time without catastrophic backtracking.
        big_clean = json.dumps([{"turn": i, "text": "a" * 2048} for i in range(1000)])
        big_clean_nl = big_clean + "\n"
        big_b64 = "A" * (2 * 1024 * 1024)
        big_b64_nl = big_b64 + "\n"
        adversarial = [
            "-----BEGIN PRIVATE KEY-----" + " " * 20_000,
            "-----BEGIN PRIVATE KEY-----" + "\n" * 20_000,
            "-----BEGIN PRIVATE KEY-----\nA:" + " " * 20_000 + "\n",
            r'\"private_key\": \"' + "\\" * 20_000,
        ]
        start = time.monotonic()
        self.assertEqual(redact_text(big_clean), big_clean)
        self.assertEqual(redact_text(big_clean_nl), big_clean_nl)
        self.assertEqual(redact_text(big_b64), big_b64)
        self.assertEqual(redact_text(big_b64_nl), big_b64_nl)
        for sample in adversarial:
            redact_text(sample)
        self.assertLess(time.monotonic() - start, 2.0)

        # Large wrapped base64/hex payloads with a trailing marker and a
        # multi-megabyte prefix must expand in linear time (not O(n^2)).
        b64_marker = base64.b64encode(
            b"-----BEGIN PRIVATE KEY-----" + b"X" * 21
        ).decode("ascii")
        hex_marker = (b"-----BEGIN PRIVATE KEY" + b"X" * 8).hex()
        wrapped_b64 = "\n".join(["A" * 64] * 10_000 + [b64_marker])
        wrapped_hex = "\n".join(["aa" * 30] * 10_000 + [hex_marker])
        wrapped_crlf_b64 = "\r\n".join(["B" * 64] * 2_500 + [b64_marker])
        wrapped_escaped_hex = r"\n".join(["bb" * 30] * 2_500 + [hex_marker])
        big_prefix = "x" * (1024 * 1024) + "\n"
        prefixed_b64 = big_prefix + "A" * 64 + "\n" + b64_marker
        start = time.monotonic()
        self.assertEqual(redact_text(wrapped_b64), REDACTED_PRIVATE_KEY)
        self.assertEqual(redact_text(wrapped_hex), REDACTED_PRIVATE_KEY)
        self.assertEqual(redact_text(wrapped_crlf_b64), REDACTED_PRIVATE_KEY)
        self.assertEqual(
            redact_text(wrapped_escaped_hex), REDACTED_PRIVATE_KEY
        )
        self.assertEqual(
            redact_text(prefixed_b64), big_prefix + REDACTED_PRIVATE_KEY
        )
        self.assertLess(time.monotonic() - start, 3.0)

        # Deeply nested JSON arrays must fall back cleanly instead of raising
        # RecursionError.
        deep_token = f"{_YA29}a0AfH6SMB_bracket_secret"
        deep_brackets = "[" * 1500 + f'"{deep_token}"' + "]" * 1500
        redacted_brackets = redact_text(deep_brackets)
        self.assertNotIn(deep_token, redacted_brackets)
        self.assertIn(REDACTED_TOKEN, redacted_brackets)

    def test_redact_value_handles_containers_scalars_and_identity(self):
        self.assertEqual(redact_text(""), "")
        self.assertIsNone(redact_text(None))
        for scalar in (None, 42, 3.5, True, pd.NA):
            self.assertIs(redact_value(scalar), scalar)

        clean = {"a": [1, ("safe", "text")]}
        self.assertIs(redact_value(clean), clean)

        token = f"{_YA29}a0AfH6SMB_tuple_secret"
        dirty = {
            "private_key": "raw-secret",
            "authorization": "Bearer opaque-value-12345",
            "items": (token, "keep"),
        }
        snapshot = copy.deepcopy(dirty)
        redacted = redact_value(dirty)
        self.assertEqual(dirty, snapshot)
        self.assertEqual(redacted["private_key"], REDACTED_PRIVATE_KEY)
        self.assertEqual(redacted["authorization"], f"Bearer {REDACTED_TOKEN}")
        self.assertIsInstance(redacted["items"], tuple)
        self.assertEqual(redacted["items"], (REDACTED_TOKEN, "keep"))

    def test_redact_dataframe_preserves_dtypes_and_does_not_mutate_input(self):
        pem = self.keys["rsa_2048_pkcs8"]
        df = pd.DataFrame({
            "str_col": pd.Series([pem, pd.NA, "clean"], dtype="string"),
            "obj_col": pd.Series(
                [{"private_key": pem}, None, np.nan], dtype="object"
            ),
            "int_col": pd.Series([1, pd.NA, 3], dtype="Int64"),
            "flt_col": pd.Series([1.5, np.nan, 2.5], dtype="float64"),
            "bool_col": pd.Series([True, pd.NA, False], dtype="boolean"),
            "dt_col": pd.Series([
                datetime.datetime(2026, 1, 1),
                pd.NaT,
                datetime.datetime(2026, 1, 2),
            ]),
            "cat_col": pd.Series(
                [pem, self.keys["rsa_2048_pkcs1"], "clean"], dtype="category"
            ),
            "private_key": pd.Series(
                ["raw-non-pem-secret", "", "projects/p/secrets/s"],
                dtype="string",
            ),
            "authorization": pd.Series(
                ["Bearer opaque-secret-12345", "Bearer <TOKEN>", ""],
                dtype="string",
            ),
        })
        original_snapshot = df.copy(deep=True)

        redacted = redact_dataframe(df)

        self.assertEqual(
            redacted["str_col"].iloc[0].strip(), REDACTED_PRIVATE_KEY
        )
        self.assertTrue(pd.isna(redacted["str_col"].iloc[1]))
        self.assertEqual(redacted["str_col"].iloc[2], "clean")
        self.assertEqual(
            redacted["obj_col"].iloc[0], {"private_key": REDACTED_PRIVATE_KEY}
        )
        self.assertEqual(
            redacted["cat_col"].iloc[0].strip(), REDACTED_PRIVATE_KEY
        )
        self.assertEqual(
            redacted["cat_col"].iloc[1].strip(), REDACTED_PRIVATE_KEY
        )
        self.assertEqual(redacted["cat_col"].iloc[2], "clean")
        self.assertEqual(
            redacted["private_key"].iloc[0], REDACTED_PRIVATE_KEY
        )
        self.assertEqual(redacted["private_key"].iloc[1], "")
        self.assertEqual(
            redacted["private_key"].iloc[2], "projects/p/secrets/s"
        )
        self.assertEqual(
            redacted["authorization"].iloc[0], f"Bearer {REDACTED_TOKEN}"
        )
        self.assertEqual(redacted["authorization"].iloc[1], "Bearer <TOKEN>")
        for col in ("str_col", "obj_col", "int_col", "flt_col", "bool_col", "dt_col"):
            self.assertEqual(redacted[col].dtype, df[col].dtype)
        # Input DataFrame must remain unmutated.
        self.assertEqual(df["str_col"].iloc[0], original_snapshot["str_col"].iloc[0])
        self.assertEqual(df["obj_col"].iloc[0]["private_key"], pem)


class ReporterWriteTimeRedactionTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.keys = _generate_test_keys()

    def setUp(self):
        self.run_time = datetime.datetime(2026, 12, 18, 8, 30, 0)

    @patch("reporting.bqstore.bigquery.Client")
    def test_bigquery_reporter_redacts_before_streaming_and_truncation(
        self, mock_client_cls
    ):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        schema = [
            bigquery.SchemaField("job_id", "STRING"),
            bigquery.SchemaField("conversation_history", "STRING"),
            bigquery.SchemaField("stdout", "STRING"),
            bigquery.SchemaField("stderr", "STRING"),
            bigquery.SchemaField("tags", "STRING", mode="REPEATED"),
            bigquery.SchemaField(
                "meta",
                "RECORD",
                fields=[
                    bigquery.SchemaField("private_key", "STRING"),
                    bigquery.SchemaField("note", "STRING"),
                ],
            ),
        ]
        mock_client.get_table.return_value = bigquery.Table(
            "test-project.evalbench.results", schema=schema
        )
        mock_client.insert_rows_json.return_value = []

        pem = self.keys["rsa_2048_pkcs8"]
        cert = self.keys["x509_cert"]
        sa_b64 = base64.b64encode(
            b"X" + json.dumps({"private_key": pem}).encode("ascii")
        ).decode("ascii")
        history = json.dumps([
            {"user": "run", "agent": json.dumps({"private_key": pem, "cert": cert})}
        ])
        stdout = json.dumps({
            "token": f"{_YA29}a0AfH6SMB_bq_secret_token",
            "b64": sa_b64,
        })

        df = pd.DataFrame([{
            "job_id": "job-redact",
            "conversation_history": history,
            "stdout": stdout,
            "stderr": f"Authorization: Bearer super-secret-bearer-token\n{pem}",
            "tags": ["clean", "ghp_" + "A1b2C3d4E5" * 3],
            "meta": {"private_key": "raw-record-key", "note": "ok"},
        }])

        reporter = BigQueryReporter(
            {"gcp_project_id": "test-project", "dataset_id": "evalbench"},
            job_id="job-redact",
            run_time=self.run_time,
        )
        reporter.store(df, STORETYPE.EVALS)

        mock_client.insert_rows_json.assert_called_once()
        sent_row = mock_client.insert_rows_json.call_args.args[1][0]

        parsed_history = json.loads(sent_row["conversation_history"])
        parsed_agent = json.loads(parsed_history[0]["agent"])
        self.assertEqual(parsed_agent["private_key"], REDACTED_PRIVATE_KEY)
        self.assertEqual(parsed_agent["cert"], cert)

        parsed_stdout = json.loads(sent_row["stdout"])
        self.assertEqual(parsed_stdout["token"], REDACTED_TOKEN)
        self.assertEqual(parsed_stdout["b64"], REDACTED_PRIVATE_KEY)

        self.assertNotIn("super-secret-bearer-token", sent_row["stderr"])
        self.assertNotIn("PRIVATE KEY", sent_row["stderr"])
        self.assertEqual(sent_row["tags"], ["clean", REDACTED_TOKEN])
        self.assertEqual(
            sent_row["meta"],
            {"private_key": REDACTED_PRIVATE_KEY, "note": "ok"},
        )

        # Redaction also runs in _dataframe_to_json_rows directly and before
        # oversized-row truncation so truncation cannot split a secret header.
        direct_rows = _dataframe_to_json_rows(df, schema, STORETYPE.EVALS)
        self.assertNotIn("PRIVATE KEY", direct_rows[0]["conversation_history"])

        oversized_df = pd.DataFrame([{
            "job_id": "job-trunc",
            "conversation_history": ("x" * 40) + pem + ("y" * 300),
            "stdout": "ok",
            "stderr": "",
            "tags": [],
            "meta": {"private_key": "", "note": "ok"},
        }])
        mock_client.insert_rows_json.reset_mock()
        with patch("reporting.bqstore._MAX_STREAMING_REQUEST_BYTES", 320):
            reporter.store(oversized_df, STORETYPE.EVALS)
        trunc_row = mock_client.insert_rows_json.call_args.args[1][0]
        self.assertTrue(
            trunc_row["conversation_history"].endswith(_TRUNCATION_SUFFIX)
        )
        self.assertIn(REDACTED_PRIVATE_KEY, trunc_row["conversation_history"])
        self.assertNotIn("PRIVATE KEY", trunc_row["conversation_history"])
        self.assertNotIn(
            pem.splitlines()[1][:16], trunc_row["conversation_history"]
        )

        # Also verify SCORES and run_stats paths redact free-text fields.
        scores_schema = [
            bigquery.SchemaField("id", "STRING"),
            bigquery.SchemaField("comparison_logs", "STRING"),
        ]
        mock_client.get_table.return_value = bigquery.Table(
            "test-project.evalbench.scores", schema=scores_schema
        )
        mock_client.insert_rows_json.reset_mock()
        score_token = f"{_YA29}a0AfH6SMB_score_token"
        reporter.store(
            pd.DataFrame([{
                "id": "s1",
                "comparison_logs": f"Judge saw {score_token}\n{pem}",
            }]),
            STORETYPE.SCORES,
        )
        score_row = mock_client.insert_rows_json.call_args.args[1][0]
        self.assertNotIn(score_token, score_row["comparison_logs"])
        self.assertNotIn("PRIVATE KEY", score_row["comparison_logs"])

        run_stats_schema = [
            bigquery.SchemaField("scenario_id", "STRING"),
            bigquery.SchemaField("status", "STRING"),
        ]
        mock_client.get_table.return_value = bigquery.Table(
            "test-project.evalbench.run_stats", schema=run_stats_schema
        )
        mock_client.insert_rows_json.reset_mock()
        reporter.store_run_stats(
            pd.DataFrame([{"scenario_id": "s1", "status": f"{_YA29}a0AfH6SMB_rs_tok"}])
        )
        rs_row = mock_client.insert_rows_json.call_args.args[1][0]
        self.assertEqual(rs_row["status"], REDACTED_TOKEN)

    def test_csv_reporter_redacts_evals_and_run_stats(self):
        pem = self.keys["rsa_2048_pkcs8"]
        cert = self.keys["x509_cert"]
        with tempfile.TemporaryDirectory() as tmpdir:
            reporter = CsvReporter(
                {"output_directory": tmpdir},
                job_id="job-csv",
                run_time=self.run_time,
            )
            evals_df = pd.DataFrame([{
                "eval_id": "s1",
                "conversation_history": json.dumps([
                    {"user": "u", "agent": pem},
                    {"user": "cert", "agent": cert},
                ]),
                "stdout": f"Token {_YA29}a0AfH6SMB_csv_secret_token",
            }])
            original = copy.deepcopy(evals_df.to_dict(orient="records"))
            reporter.store(evals_df, STORETYPE.EVALS)

            # Input DataFrame is not mutated.
            self.assertEqual(evals_df.to_dict(orient="records"), original)

            written = pd.read_csv(
                os.path.join(tmpdir, "job-csv", "evals.csv"), dtype=str
            )
            parsed_history = json.loads(written["conversation_history"].iloc[0])
            self.assertEqual(
                parsed_history[0]["agent"].strip(), REDACTED_PRIVATE_KEY
            )
            self.assertEqual(parsed_history[1]["agent"], cert)
            self.assertEqual(
                written["stdout"].iloc[0], f"Token {REDACTED_TOKEN}"
            )

            run_stats_df = pd.DataFrame([{
                "scenario_id": "s1",
                "status": f"{_YA29}a0AfH6SMB_run_stats_secret",
            }])
            reporter.store_run_stats(run_stats_df)
            written_stats = pd.read_csv(
                os.path.join(tmpdir, "job-csv", "run_stats.csv"), dtype=str
            )
            self.assertEqual(written_stats["status"].iloc[0], REDACTED_TOKEN)

    def test_remote_reporter_redacts_before_stream_serialization(self):
        pem = self.keys["rsa_2048_pkcs8"]
        session_id = "remote-redaction-session"
        inboxes: dict = {}
        out_queue: queue.Queue = queue.Queue()
        AGENT_GRPC_PROXY_QUEUES[session_id] = (inboxes, out_queue)
        self.addCleanup(AGENT_GRPC_PROXY_QUEUES.pop, session_id, None)

        captured_json = {}

        def responder():
            msg = out_queue.get(timeout=2.0)
            captured_json["results"] = msg.reporting_request.context.results_json
            reply = eval_agent_pb2.AgentStreamMessage(
                session_id=session_id,
                correlation_id=msg.correlation_id,
                reporting_response=eval_agent_pb2.ReportingResponse(
                    result=eval_agent_pb2.ReporterResult(
                        reporter_name="bigquery",
                        success=True,
                        result_json="{}",
                    )
                ),
            )
            inboxes[msg.correlation_id].put(reply)

        thread = threading.Thread(target=responder, daemon=True)
        thread.start()
        try:
            reporter = RemoteReporter(
                "bigquery",
                {"timeout_seconds": 5.0},
                job_id="job-remote",
                run_time=self.run_time,
                session_id=session_id,
            )
            df = pd.DataFrame([{
                "eval_id": "s1",
                "conversation_history": json.dumps([
                    {"user": "u", "agent": pem}
                ]),
                "stdout": "Authorization: Bearer remote-secret-bearer-token",
            }])
            reporter.store(df, STORETYPE.EVALS)
        finally:
            thread.join(timeout=3.0)

        rows = json.loads(captured_json["results"])
        parsed_history = json.loads(rows[0]["conversation_history"])
        self.assertEqual(
            parsed_history[0]["agent"].strip(), REDACTED_PRIVATE_KEY
        )
        self.assertEqual(
            rows[0]["stdout"], f"Authorization: Bearer {REDACTED_TOKEN}"
        )
        # Input DataFrame is not mutated.
        self.assertIn("PRIVATE KEY", df["conversation_history"].iloc[0])


class RedactionReviewRegressionTest(unittest.TestCase):
    """Regression tests for edge cases in JSON, escapes, wrapping, and keys."""

    @classmethod
    def setUpClass(cls):
        cls.rsa_2048 = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        )
        cls.rsa_3072 = rsa.generate_private_key(
            public_exponent=65537, key_size=3072
        )
        cls.pem = cls.rsa_2048.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")

    def test_lone_surrogate_and_overflow_number_in_json(self):
        tok = f"{_YA29}a0AfH6SMB_surrogate_test_token"
        raw = '{"text": "\\ud800", "token": "' + tok + '"}'
        redacted = redact_text(raw)
        # Must stay UTF-8 encodable and valid JSON without raw surrogates.
        redacted.encode("utf-8")
        parsed = json.loads(redacted)
        self.assertEqual(parsed["token"], REDACTED_TOKEN)
        self.assertEqual(parsed["text"], "\ud800")

        df = pd.DataFrame({"payload": pd.Series([raw], dtype="string")})
        redacted_df = redact_dataframe(df)
        redacted_df["payload"].iloc[0].encode("utf-8")
        self.assertNotIn(tok, redacted_df["payload"].iloc[0])

        overflow = '{"num": 1e400, "token": "' + tok + '"}'
        overflow_out = redact_text(overflow)
        self.assertNotIn("Infinity", overflow_out)
        self.assertIn(REDACTED_TOKEN, overflow_out)
        self.assertNotIn(tok, overflow_out)

    def test_scan_left_stops_before_escape_letters(self):
        b64 = base64.b64encode(self.pem.encode("ascii")).decode("ascii")
        lines = [b64[i:i + 76] for i in range(0, len(b64), 76)]
        escaped = "prefix\\n" + "\\n".join(lines)
        out = redact_text(escaped)
        self.assertEqual(out, f"prefix\\n{REDACTED_PRIVATE_KEY}")

        # Depth-9 nested JSON containing \n before a base64 key must remain
        # valid JSON at every layer.
        payload: object = f"note\n{b64}"
        for _ in range(9):
            payload = json.dumps({"inner": payload})
        redacted_nested = redact_text(payload)
        cur = redacted_nested
        for _ in range(9):
            parsed = json.loads(cur)
            cur = parsed["inner"]
        self.assertEqual(cur, f"note\n{REDACTED_PRIVATE_KEY}")

    def test_tokens_and_asn1_after_escaped_whitespace(self):
        tok = f"{_YA29}a0AfH6SMB_after_escape_tok"
        der_b64 = base64.b64encode(
            self.rsa_2048.private_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        ).decode("ascii")
        for esc in (r"\n", r"\r", r"\t"):
            trunc_tok = '{"msg": "hi' + esc + tok
            self.assertEqual(
                redact_text(trunc_tok), '{"msg": "hi' + esc + REDACTED_TOKEN
            )
            trunc_asn1 = "{'key': 'hi" + esc + der_b64
            self.assertEqual(
                redact_text(trunc_asn1),
                "{'key': 'hi" + esc + REDACTED_PRIVATE_KEY,
            )

    def test_escaped_crlf_in_truncated_pem_and_wrapped_blobs(self):
        pem_lines = self.pem.strip().splitlines()[:-1]
        for sep in (r"\r\n", r"\\r\\n"):
            trunc_pem = sep.join(pem_lines)
            self.assertEqual(redact_text(trunc_pem), REDACTED_PRIVATE_KEY)

            b64 = base64.b64encode(self.pem.encode("ascii")).decode("ascii")
            wrapped_b64 = sep.join(
                b64[i:i + 76] for i in range(0, len(b64), 76)
            )
            self.assertEqual(redact_text(wrapped_b64), REDACTED_PRIVATE_KEY)

            hex_key = self.pem.encode("ascii").hex()
            wrapped_hex = sep.join(
                hex_key[i:i + 60] for i in range(0, len(hex_key), 60)
            )
            self.assertEqual(redact_text(wrapped_hex), REDACTED_PRIVATE_KEY)

    def test_split_markers_in_wrapped_hex_and_indented_b64(self):
        sa_json = json.dumps({"type": "service_account", "private_key": self.pem})
        raw_bytes = sa_json.encode("ascii")
        for prefix_len in range(30):
            hex_blob = (b"A" * prefix_len + raw_bytes).hex()
            wrapped = "\n".join(
                hex_blob[i:i + 60] for i in range(0, len(hex_blob), 60)
            )
            self.assertEqual(
                redact_text(wrapped),
                REDACTED_PRIVATE_KEY,
                f"unredacted wrapped hex at byte offset {prefix_len}",
            )

        b64_blob = base64.b64encode(b"x" * 40 + raw_bytes).decode("ascii")
        indented = "\n".join(
            "    " + b64_blob[i:i + 64] for i in range(0, len(b64_blob), 64)
        )
        self.assertEqual(redact_text(indented), f"    {REDACTED_PRIVATE_KEY}")

    def test_dict_key_redaction_and_named_header_list_values(self):
        tok1 = f"{_YA29}a0AfH6SMB_key_one_token"
        tok2 = f"{_YA29}a0AfH6SMB_key_two_token"
        obj = {
            tok1: "v1",
            tok2: "v2",
            "Proxy-Authorization": ["Bearer proxy-secret-token-1234", "other"],
            "private_key": ("non-pem-secret-1", "projects/p/secrets/s"),
        }
        redacted = redact_value(obj)
        self.assertEqual(redacted[REDACTED_TOKEN], "v1")
        self.assertEqual(redacted[f"{REDACTED_TOKEN}_2"], "v2")
        self.assertEqual(
            redacted["Proxy-Authorization"],
            [f"Bearer {REDACTED_TOKEN}", "other"],
        )
        self.assertEqual(
            redacted["private_key"],
            (REDACTED_PRIVATE_KEY, "projects/p/secrets/s"),
        )

    def test_single_quoted_python_repr_and_unclosed_private_key(self):
        py_repr = "{'scenario': {'private_key': 'raw-non-pem-secret-value'}}"
        self.assertEqual(
            redact_text(py_repr),
            f"{{'scenario': {{'private_key': '{REDACTED_PRIVATE_KEY}'}}}}",
        )
        unclosed_sq = "{'private_key': 'truncated-non-pem-secret"
        self.assertEqual(
            redact_text(unclosed_sq),
            f"{{'private_key': '{REDACTED_PRIVATE_KEY}",
        )
        unclosed_dq = '{"private_key": "truncated-non-pem-secret'
        self.assertEqual(
            redact_text(unclosed_dq),
            f'{{"private_key": "{REDACTED_PRIVATE_KEY}',
        )

    def test_rsa_3072_urlsafe_der_escaped_slashes_and_delimiters(self):
        der_3072 = self.rsa_3072.private_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
        b64_3072 = base64.b64encode(der_3072).decode("ascii")
        self.assertEqual(redact_text(b64_3072), REDACTED_PRIVATE_KEY)

        escaped_slashes = b64_3072.replace("/", r"\/")
        self.assertEqual(redact_text(escaped_slashes), REDACTED_PRIVATE_KEY)

        urlsafe = base64.urlsafe_b64encode(der_3072).decode("ascii")
        self.assertEqual(redact_text(urlsafe), REDACTED_PRIVATE_KEY)

        b64_pem = base64.b64encode(self.pem.encode("ascii")).decode("ascii")
        wrapped = "\n".join(
            b64_pem[i:i + 76] for i in range(0, len(b64_pem), 76)
        )
        self.assertEqual(
            redact_text(f"({wrapped})."), f"({REDACTED_PRIVATE_KEY})."
        )

    def test_json_string_and_ndjson_preserve_truncated_repr(self):
        log = json.dumps("log: {'private_key': 'demo")
        expected = json.dumps("log: {'private_key': '" + REDACTED_PRIVATE_KEY)
        self.assertEqual(redact_text(log), expected)

        suffix = '\r\n"end"\n42\ntrue\nnull\n[1]\n{"ok":true}\n'
        self.assertEqual(redact_text(log + suffix), expected + suffix)
        nested = json.dumps({"response": log + suffix})
        self.assertEqual(json.loads(redact_text(nested))["response"], expected + suffix)

    def test_redacted_json_stays_compact_and_preserves_outer_whitespace(self):
        raw = ' \t{"private_key":"demo","items":[1,2,3]} \r\n'
        self.assertEqual(redact_text(raw), raw.replace("demo", REDACTED_PRIVATE_KEY))

    def test_ordered_categories_preserve_unused_labels_and_missing_values(self):
        ref = "projects/p/secrets/s"
        labels = [ref, "demo", "other", ""]
        values = pd.Categorical(
            ["other", None, "demo", ref], categories=labels, ordered=True
        )
        df = pd.DataFrame({"private_key": values})
        result = redact_dataframe(df)["private_key"]
        self.assertTrue(result.cat.ordered)
        self.assertEqual(list(result.cat.categories), [ref, REDACTED_PRIVATE_KEY, ""])
        self.assertEqual(result.cat.codes.tolist(), [1, -1, 1, 0])
        self.assertEqual(list(df["private_key"].cat.categories), labels)

    def test_ndjson_preserves_u2028_and_u2029(self):
        tok = f"{_YA29}a0AfH6SMB_ndjson_u2028_tok"
        line1 = '{"msg": "a\u2028b\u2029c", "token": "' + tok + '"}'
        line2 = '{"ok": true}'
        out = redact_text(f"{line1}\n{line2}")
        out_lines = out.split("\n")
        self.assertEqual(len(out_lines), 2)
        self.assertNotIn("\u2028", out_lines[0])
        self.assertNotIn("\u2029", out_lines[0])
        parsed = json.loads(out_lines[0])
        self.assertEqual(parsed["msg"], "a\u2028b\u2029c")
        self.assertEqual(parsed["token"], REDACTED_TOKEN)

    def test_short_two_line_blocks_with_split_headers(self):
        header = b"-----BEGIN PRIVATE KEY-----"
        encoded = base64.b64encode(b"A" * 39 + header).decode("ascii")
        wrapped_b64 = f"{encoded[:64]}\n{encoded[64:]}"
        self.assertEqual(len(wrapped_b64), 89)
        self.assertEqual(redact_text(wrapped_b64), REDACTED_PRIVATE_KEY)

        encoded_hex = (b"A" * 23 + header).hex()
        wrapped_hex = f"{encoded_hex[:60]}\n{encoded_hex[60:]}"
        self.assertEqual(len(wrapped_hex), 101)
        self.assertEqual(redact_text(wrapped_hex), REDACTED_PRIVATE_KEY)

    def test_exact_width_final_lines_padded_and_delimited(self):
        # 2-line exact-width (64 chars each) base64 blob with a split marker
        # across the line break and trailing '=' padding on line 2.
        # 94 raw bytes -> 126 b64 chars + "==" = 128 chars = 2 * 64 chars.
        raw_padded_2 = b"A" * 39 + b"-----BEGIN PRIVATE KEY-----" + b"B" * 28
        b64_padded_2 = base64.b64encode(raw_padded_2).decode("ascii")
        self.assertEqual(len(b64_padded_2), 128)
        self.assertTrue(b64_padded_2.endswith("=="))
        wrapped_2_padded = f"{b64_padded_2[:64]}\n{b64_padded_2[64:]}"
        self.assertEqual(redact_text(wrapped_2_padded), REDACTED_PRIVATE_KEY)
        self.assertEqual(
            redact_text(f"({wrapped_2_padded})."),
            f"({REDACTED_PRIVATE_KEY}).",
        )

        # 2-line exact-width (76 chars each) base64 blob without padding,
        # ending at a tail delimiter.
        # 114 raw bytes -> 152 b64 chars = 2 * 76 chars.
        raw_delim_2 = b"A" * 48 + b"-----BEGIN PRIVATE KEY-----" + b"B" * 39
        b64_delim_2 = base64.b64encode(raw_delim_2).decode("ascii")
        self.assertEqual(len(b64_delim_2), 152)
        self.assertFalse(b64_delim_2.endswith("="))
        wrapped_2_delim = f"{b64_delim_2[:76]}\n{b64_delim_2[76:]}"
        self.assertEqual(
            redact_text(f'"{wrapped_2_delim}"'),
            f'"{REDACTED_PRIVATE_KEY}"',
        )

        # 3-line exact-width (64 chars each) base64 blob with trailing '='
        # padding on line 3. 143 raw bytes -> 191 b64 chars + "=" = 192 chars.
        raw_padded_3 = b"A" * 39 + b"-----BEGIN PRIVATE KEY-----" + b"C" * 77
        b64_padded_3 = base64.b64encode(raw_padded_3).decode("ascii")
        self.assertEqual(len(b64_padded_3), 192)
        self.assertTrue(b64_padded_3.endswith("="))
        wrapped_3_padded = "\n".join(
            b64_padded_3[i:i + 64] for i in range(0, 192, 64)
        )
        self.assertEqual(redact_text(wrapped_3_padded), REDACTED_PRIVATE_KEY)

    def test_scan_left_handles_escaped_slashes_and_backslash_pairs(self):
        from util.redaction import _B64_DATA_CHARS, _scan_left

        self.assertEqual(
            _scan_left(r"abc\/def", 8, _B64_DATA_CHARS, True), 0
        )
        self.assertEqual(
            _scan_left(r"abc\\/def", 9, _B64_DATA_CHARS, True), 5
        )
        # Truncated JSON string with escaped slash before a base64 key marker.
        raw_bytes = b"\xff\xff\xff" + b"-----BEGIN PRIVATE KEY-----" + b"X" * 12
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        self.assertIn("/", b64)
        escaped = b64.replace("/", r"\/")
        trunc_json = '{"blob": "' + escaped
        self.assertEqual(
            redact_text(trunc_json), f'{{"blob": "{REDACTED_PRIVATE_KEY}'
        )

    def test_duplicate_json_keys_do_not_bypass_redaction(self):
        tok = f"{_YA29}a0AfH6SMB_shadowed_secret_token"
        dup_private_key = '{"private_key": "raw-shadowed-secret", "private_key": ""}'
        out_pk = redact_text(dup_private_key)
        self.assertNotIn("raw-shadowed-secret", out_pk)
        self.assertEqual(json.loads(out_pk), {"private_key": ""})

        dup_token = '{"token": "' + tok + '", "token": "ok"}'
        out_tok = redact_text(dup_token)
        self.assertNotIn(tok, out_tok)
        self.assertEqual(json.loads(out_tok), {"token": "ok"})

        nested_dup = (
            '{"outer": {"private_key": "' + self.pem.replace("\n", "\\n")
            + '", "private_key": ""}}'
        )
        out_nested = redact_text(nested_dup)
        self.assertNotIn("PRIVATE KEY", out_nested)
        self.assertEqual(json.loads(out_nested), {"outer": {"private_key": ""}})

        benign_dup = '{"a": 1, "a": 2}'
        self.assertEqual(redact_text(benign_dup), benign_dup)

    def test_rsa_3072_pkcs8_der_with_escaped_slash_in_prefix(self):
        der_pkcs8 = self.rsa_3072.private_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        b64_pkcs8 = base64.b64encode(der_pkcs8).decode("ascii")
        self.assertEqual(
            redact_text(b64_pkcs8.replace("/", r"\/")), REDACTED_PRIVATE_KEY
        )

        # Deterministic RSA-3072 PKCS#8 DER prefix with '/' in length slot.
        synthetic_pkcs8 = "MIIG/QIBADANBgkqhkiG9w0BAQEFAASCB" + "A" * 64
        self.assertEqual(redact_text(synthetic_pkcs8), REDACTED_PRIVATE_KEY)
        self.assertEqual(
            redact_text(synthetic_pkcs8.replace("/", r"\/")),
            REDACTED_PRIVATE_KEY,
        )


if __name__ == "__main__":
    unittest.main()

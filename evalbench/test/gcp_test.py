import unittest

from util.gcp import validate_gcp_location, validate_gcp_project_id


class TestGcpValidators(unittest.TestCase):

    def test_validate_gcp_project_id_valid(self):
        for project_id in [
            "p",
            "ab",
            "test-project",
            "cloud-db-nl2sql",
            "a1-b2-c3",
            "38355-aipex",
            "898603957982",
            "1",
            "google.com:cloud-db-nl2sql",
            "google.com:1p-tank",
            "sub.example.com:my-proj-1",
            "a" * 63,
            # Exact max-length (100) multi-label domain-scoped project ID.
            "a" * 40 + "." + "b" * 40 + ".com:" + "c" * 14,
        ]:
            with self.subTest(project_id=project_id):
                self.assertEqual(
                    validate_gcp_project_id(project_id), project_id
                )

    def test_validate_gcp_project_id_invalid(self):
        for project_id in [
            None,
            123,
            True,
            ["demo-proj"],
            "",
            "   ",
            " demo-proj",
            "demo-proj ",
            "demo-proj\n",
            "demo-proj\r\n",
            "demo-proj\x00",
            "DEMO-PROJ",
            "-demo-proj",
            "demo-proj-",
            "0",
            "012345",
            "1" * 21,
            "١٢٣",
            "１２３",
            "..",
            ".",
            "a..b",
            "../other-proj",
            "demo-proj/locations/global",
            "demo-proj?x=1",
            "demo-proj#frag",
            "demo-proj%2fother",
            "demo-proj:delete",
            "google.com:proj:extra",
            "google.com:a.b",
            "a..b.com:proj",
            ".example.com:proj",
            "example.com.:proj",
            "a" * 64,
            # Length 101: matches the regex shape but exceeds max length 100.
            "a" * 40 + "." + "b" * 40 + ".com:" + "c" * 15,
        ]:
            with self.subTest(project_id=project_id):
                with self.assertRaises(ValueError):
                    validate_gcp_project_id(project_id)

    def test_validate_gcp_location_valid(self):
        for location in [
            "global",
            "us",
            "eu",
            "us-central1",
            "europe-west4",
            "northamerica-northeast1",
            "us-central1-a",
            "a" * 63,
        ]:
            with self.subTest(location=location):
                self.assertEqual(validate_gcp_location(location), location)

    def test_validate_gcp_location_invalid(self):
        for location in [
            None,
            123,
            True,
            ["global"],
            "",
            "   ",
            " global",
            "global ",
            "global\n",
            "global\r\n",
            "global\x00",
            "GLOBAL",
            "-global",
            "global-",
            "us--central1",
            "123",
            "١٢٣",
            "１２３",
            "global.us",
            "global:queryData",
            "global/dataAgents/a1?",
            "global/../../other-proj",
            "global?x=1",
            "global#frag",
            "global%2f..",
            "a" * 64,
        ]:
            with self.subTest(location=location):
                with self.assertRaises(ValueError):
                    validate_gcp_location(location)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import unittest
from unittest.mock import Mock

from test_client import FakeTransport, document_response, search_response, yargitay

ROW = {
    "documentId": "123",
    "birimAdi": "18. Hukuk Dairesi",
    "esasNo": "2009/575",
    "kararNo": "2009/1652",
    "kararTarihiStr": "24.02.2009",
}
HEADER = "(Kapatılan) 18. Hukuk Dairesi 2009/575 E. , 2009/1652 K."
TEXT = HEADER + "<p>Örnek   ifade</p>24.02.2009 gününde oybirliğiyle karar verildi."
ARGS = ["verify", "--chamber", "18. HUKUK DAİRESİ", "--esas", "2009/575", "--karar", "2009/1652"]


class VerifyTests(unittest.TestCase):
    def check(self, *options, responses=None, text=TEXT, argv=ARGS):
        self.transport = FakeTransport(
            responses if responses is not None else [search_response(ROW), document_response(text)]
        )
        self.cache = Mock()
        client = yargitay.YargitayClient(self.transport, self.cache)
        return yargitay.verify(client, yargitay.build_parser().parse_args([*argv, *options]))

    def test_fresh_identity_quote_and_privacy(self):
        result = self.check(
            "--quote", "Örnek\nifade", "--document-id", "123", "--date", "24.02.2009"
        )
        self.assertTrue(result["verified"])
        self.assertEqual(result["status"], "VERIFIED")
        self.assertIn("Örnek ifade", result["quote_context"])
        self.assertNotIn("text", result)
        self.assertNotIn("Örnek", str(self.transport.calls))
        self.cache.get.assert_not_called()
        self.cache.put.assert_not_called()

    def test_include_text(self):
        self.assertIn("Örnek", self.check("--include-text")["text"])

    def test_missing_quote(self):
        result = self.check("--quote", "Örnek başka ifade")
        self.assertEqual(result["status"], "QUOTE_NOT_FOUND")
        self.assertFalse(result["verified"])

    def test_expected_date_and_document(self):
        for key, value in [("--date", "25.02.2009"), ("--document-id", "999")]:
            self.assertEqual(self.check(key, value)["status"], "MISMATCH")

    def test_body_cannot_rescue_wrong_header_or_date(self):
        for old, new in [("18.", "19."), ("575", "5751"), ("1652", "1653"), ("24.02.", "25.02.")]:
            altered = TEXT.replace(old, new).replace("Örnek", HEADER + " 24.02.2009")
            self.assertEqual(self.check(text=altered)["status"], "MISMATCH")

    def test_unparsed_text(self):
        for text in ["Gerekçe " + TEXT, HEADER, TEXT.replace("karar verildi.", "")]:
            self.assertEqual(self.check(text=text)["status"], "NEEDS_REVIEW")

    def test_no_records(self):
        result = self.check(responses=[search_response()] * 4)
        self.assertEqual(result["status"], "NOT_FOUND")
        self.assertFalse(result["possible_mixed_citation"])
        self.assertEqual(len(result["searches"]), 4)
        self.assertNotIn("birimAdi", self.transport.calls[1]["payload"]["data"])

    def test_mixed_numbers_do_not_become_authority(self):
        result = self.check(
            responses=[
                search_response(),
                search_response(),
                search_response({**ROW, "kararNo": "2009/1"}),
                search_response({**ROW, "documentId": "456", "esasNo": "2009/1"}),
            ]
        )
        self.assertTrue(result["possible_mixed_citation"])
        self.assertEqual(result["status"], "NOT_FOUND")
        self.assertFalse(result["full_text_checked"])

    def test_without_chamber_does_not_substitute(self):
        result = self.check(
            responses=[search_response(), search_response({**ROW, "birimAdi": "Ceza Genel Kurulu"})]
        )
        self.assertEqual(result["status"], "AMBIGUOUS")
        self.assertFalse(result["verified"])

    def test_duplicate_and_truncated_records(self):
        for batch in [
            search_response(ROW, {**ROW, "documentId": "456"}),
            search_response(ROW, total=125),
        ]:
            self.assertEqual(self.check(responses=[batch])["status"], "AMBIGUOUS")

    def test_composite_number_needs_original_header(self):
        argv = [
            "verify",
            "--chamber",
            "Hukuk Genel Kurulu",
            "--esas",
            "2009/4-575",
            "--karar",
            "2009/1652",
        ]
        for number, status in [("575", "MISMATCH"), ("4-575", "VERIFIED")]:
            result = self.check(
                argv=argv,
                responses=[
                    search_response({**ROW, "birimAdi": "Hukuk Genel Kurulu"}),
                    document_response(
                        TEXT.replace("(Kapatılan) 18. Hukuk Dairesi", "Hukuk Genel Kurulu").replace(
                            "575", number
                        )
                    ),
                ],
            )
            self.assertEqual(result["status"], status)
            self.assertEqual(result["requested"]["esas_no"], "2009/4-575")
            self.assertEqual(self.transport.calls[0]["payload"]["data"]["esasNoSira"], 575)

    def test_schema_failure_never_means_absence(self):
        result = self.check(responses=[search_response(ROW), {"data": {}}])
        self.assertEqual(result["status"], "UNAVAILABLE")
        self.assertEqual(result["error"]["code"], "schema_changed")
        self.assertFalse(result["ok"])

    def test_invalid_options_fail_before_network(self):
        for key, value in [
            ("--date", "30.02.2009"),
            ("--esas", "575"),
            ("--karar", "2009/4-575"),
            ("--quote", " "),
            ("--document-id", "a"),
            ("--chamber", "ALL"),
        ]:
            with self.assertRaises(yargitay.YargitayError):
                self.check(key, value)
            self.assertFalse(self.transport.calls)

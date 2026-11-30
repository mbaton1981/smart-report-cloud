import unittest

from employee_card_text import extract_employee_text


class EmployeeTextTests(unittest.TestCase):
    def test_swedish_message_inline_fields_and_whatsapp_sender(self):
        data, ambiguous = extract_employee_text(
            "[08:32, 30.11.2026] Alex: Namn: Test Person\n"
            "Personnummer: 19990101-0000\nAdress: Testgatan 7, 123 45 Exempelstad\n"
            "Mobil: +46 70 123 45 67; E-post: test@example.invalid\n"
            "Bank: Danske Bank\nClearingnummer: 0123 Kontonummer: 001234567")
        self.assertFalse(ambiguous)
        self.assertEqual(data, dict(name="Test Person", identifier="19990101-0000",
                                    identifier_type="personnummer", address="Testgatan 7",
                                    postal_code="123 45", city="Exempelstad", phone="+46 70 123 45 67",
                                    email="test@example.invalid", bank_name="Danske Bank",
                                    clearing="0123", account_number="001234567"))

    def test_unlabelled_contacts_and_multiline_labels(self):
        data, _ = extract_employee_text("Testvägen 2B, 12345 Exempelstad\n+46701234567\n"
                                        "t@example.invalid\nБанк:\nTestbanken\n"
                                        "IBAN: DE89 3704 0044 0532 0130 00\n"
                                        "Дата начала работы: 01.12.2026")
        self.assertEqual(data["address"], "Testvägen 2B")
        self.assertEqual(data["postal_code"], "12345")
        self.assertEqual(data["phone"], "+46701234567")
        self.assertEqual(data["email"], "t@example.invalid")
        self.assertEqual(data["bank_name"], "Testbanken")
        self.assertEqual(data["iban"], "DE89370400440532013000")
        self.assertEqual(data["start_date"], "2026-12-01")

    def test_conflicts_headers_and_unclassified_numbers(self):
        data, ambiguous = extract_employee_text(
            "От: boss@example.invalid\n> Email: old@example.invalid\n"
            "Email: a@example.invalid\nEmail: b@example.invalid\n"
            "Personnummer: 990101-0000\nSamordningsnummer: 990161-0000\n"
            "000012345678\n070101-1111\nДата увольнения: 31.02.2026")
        self.assertEqual(ambiguous, {"email", "identifier", "identifier_type"})
        self.assertFalse(data)

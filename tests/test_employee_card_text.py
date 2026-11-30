import unittest

from employee_card_text import extract_employee_text


class EmployeeTextTests(unittest.TestCase):
    def test_pasted_contract_with_detached_column_headings(self):
        source = """Anställningsavtal
Arbetsgivare
Anställd
Anställningen
Datum och underskrifter
Namn Org. nr
Adress Telefon
Anställning/befattning Tillträdesdatum
Fr.o.m. T.o.m.
Postadress E-post
Namn Personnummer
Adress Bank
Postadress Clearingnr
Exempelbolaget AB 559000-0000
Bolagsvägen 1 .+46000000000
11111 BOLAGSORT office@example.invalid
Anna Exempel 19900203-4567
Testpersons Väg 8 lgh 1102 SWEDBANK
222 22 Annan Ort 83279 0012345678
2026-06-05 2026-06-05
______Anna Exempel_____ ______Anna Exempel____
(Underskrift) (Underskrift)
(Namnförtydligande) (Namnförtydligande)
Kontonr
Byggnadsarbetare 2026-06-01
Den anställde är anställd tillsvidare 2026-06-02
Timlön utgår med 240 kr"""
        expected = dict(name="Anna Exempel", identifier_type="personnummer", identifier="19900203-4567",
                        address="Testpersons Väg 8 lgh 1102", postal_code="222 22", city="Annan Ort",
                        bank_name="SWEDBANK", clearing="83279", account_number="0012345678",
                        start_date="2026-06-01")
        for doc in (source, source.replace("\n", "\\\r\n")):
            self.assertEqual(extract_employee_text(doc), (expected, set()))
        # A partial or mixed document cannot provide a reliable employee identity.
        self.assertFalse(extract_employee_text(source.split("Anna Exempel")[0])[0])
        self.assertFalse(extract_employee_text(source + "\n" + source)[0])

    def test_freeform_message_apartment_inline_fields_and_repeated_mobile(self):
        data, ambiguous = extract_employee_text(
            "Test Person\n0760000001\nemployee@example.invalid \nExempelvägen 4B,  lgh 1102\n"
            "123 45 Djursholm  personnumer 19900203-4567 tel +46760000001     8320-1 0012345678 swedbank")
        self.assertFalse(ambiguous)
        self.assertEqual(data, dict(name="Test Person", phone="0760000001", email="employee@example.invalid",
                                    address="Exempelvägen 4B, lgh 1102", postal_code="123 45", city="Djursholm",
                                    identifier="19900203-4567", identifier_type="personnummer",
                                    clearing="8320-1", account_number="0012345678", bank_name="swedbank"))

    def test_reordered_details_and_conflicting_phones(self):
        data, ambiguous = extract_employee_text(
            "Swedbank 8320-1 0012345678; tel 0760000001\n"
            "Exempelvägen 4B lgh 1102, 123 45 Djursholm\ntelefon: +46760000002")
        self.assertEqual(ambiguous, {"phone"})
        self.assertEqual(data, dict(address="Exempelvägen 4B lgh 1102", postal_code="123 45",
                                    city="Djursholm", bank_name="Swedbank", clearing="8320-1",
                                    account_number="0012345678"))
        self.assertFalse(extract_employee_text("8320-1 0012345678")[0])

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

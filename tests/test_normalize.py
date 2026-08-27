"""Tests for the normalizers.

These exist because each function has a failure mode that is invisible in the
output: a wrongly normalized phone finds the wrong customer, a fuzzy status
mapping inverts DELIVERED and RETURNED, and an over-eager redaction destroys
case history. All three produce well-formed data, so nothing downstream can
detect them. That is the property every S1 in the assessment shares.
"""

from remediate.normalize import (
    STATUS_MAP,
    canonical_status,
    normalize_email,
    redact_pii,
    to_e164,
)


class TestToE164:
    def test_all_four_observed_formats_normalize_identically(self):
        # The four formats probe B4 found in one column.
        assert to_e164("(738) 354-9311") == "+17383549311"
        assert to_e164("246.672.3097") == "+12466723097"
        assert to_e164("508-848-7109") == "+15088487109"
        assert to_e164("+15954378205") == "+15954378205"

    def test_already_canonical_is_idempotent(self):
        assert to_e164(to_e164("(738) 354-9311")) == "+17383549311"

    def test_unresolvable_returns_none_rather_than_guessing(self):
        # Each of these has a "reasonable" interpretation that would be wrong.
        assert to_e164("555-1234") is None  # 7 digits, no area code to invent
        assert to_e164("+442071838750") is None  # UK, not NANP
        assert to_e164("738-354-9311 x204") is None  # extension inflates to 13
        assert to_e164("") is None
        assert to_e164(None) is None

    def test_a_wrong_normalization_would_collide_with_a_real_customer(self):
        # The reason None is correct: truncating to the last 10 digits of a UK
        # number produces a well-formed NANP number belonging to someone else.
        assert to_e164("+442071838750") != "+12071838750"


class TestNormalizeEmail:
    def test_case_and_whitespace_only(self):
        assert normalize_email("  Mary.Taylor@Yahoo.COM ") == "mary.taylor@yahoo.com"

    def test_does_not_canonicalize_dots_or_plus_tags(self):
        # Merging these would collapse addresses the customer may be using to
        # keep accounts apart, and email is an authentication factor (F-15).
        assert normalize_email("a.b+billing@gmail.com") == "a.b+billing@gmail.com"

    def test_null_and_empty_both_become_none(self):
        assert normalize_email(None) is None
        assert normalize_email("   ") is None


class TestCanonicalStatus:
    def test_the_pair_that_breaks_fuzzy_matching(self):
        # F-04's central claim. A prefix or edit-distance match maps these
        # together; they are opposite outcomes.
        assert canonical_status("COMPLETE")[0] == "DELIVERED"
        assert canonical_status("RMA_COMPLETE")[0] == "RETURNED"

    def test_case_and_whitespace_variants_converge(self):
        for raw in ("SHIPPED", "shipped", "Shipped ", "In Transit", "in_transit"):
            assert canonical_status(raw)[0] == "SHIPPED", raw

    def test_both_cancelled_spellings_converge(self):
        assert canonical_status("CANCELED")[0] == "CANCELLED"
        assert canonical_status("cancelled")[0] == "CANCELLED"

    def test_opaque_values_are_marked_as_archaeology(self):
        # These are the F-05 values: correct only if item 14 was done properly,
        # so the provenance has to survive into the data.
        for raw in ("COMPLETE", "RMA_COMPLETE", "Void", "In Progress", "PICKING"):
            assert canonical_status(raw)[2] == "archaeology", raw

    def test_self_describing_values_need_no_investigation(self):
        assert canonical_status("DELIVERED")[2] == "self_describing"

    def test_unmapped_value_fails_closed(self):
        # A status invented by a future OMS release must not pass through.
        assert canonical_status("PARTIALLY_SHIPPED") == ("UNKNOWN", "unknown", "unmapped")
        assert canonical_status(None) == ("UNKNOWN", "unknown", "unmapped")

    def test_every_mapping_targets_the_canonical_enum(self):
        from remediate.normalize import CANONICAL_STATUSES

        for raw, (canonical, provenance) in STATUS_MAP.items():
            assert canonical in CANONICAL_STATUSES, raw
            assert provenance in ("self_describing", "archaeology"), raw


class TestRedactPii:
    def test_card_number_is_replaced_with_a_typed_placeholder(self):
        note = "cx read card over phone 4111-1111-1111-1111 exp 04/29"
        out, found = redact_pii(note)
        assert "4111" not in out
        assert "[REDACTED:CARD]" in out
        assert found == ["CARD"]

    def test_the_surrounding_sentence_survives(self):
        # Deletion would leave "cx read card over phone  exp 04/29", which reads
        # as though the number was never given. The next human needs to know.
        out, _ = redact_pii("cx read card over phone 4111-1111-1111-1111 exp 04/29")
        assert out.startswith("cx read card over phone ")

    def test_ssn_and_password(self):
        out, found = redact_pii("verified with 000-12-3456")
        assert found == ["SSN"] and "000-12" not in out
        out, found = redact_pii("resolved acct pw is trailmix2026 per cx")
        assert found == ["PASSWORD"] and "trailmix2026" not in out

    def test_tracking_numbers_are_not_mistaken_for_cards(self):
        # A carrier tracking number is a long digit string an agent legitimately
        # needs. Over-redacting it destroys the answer to "where is my order".
        out, found = redact_pii("shipped, tracking 1Z721423005339 via UPS")
        assert found == []
        assert "1Z721423005339" in out

    def test_order_ids_and_dates_survive(self):
        out, found = redact_pii("re order NW-800446 placed 2026-07-02, refunded 04/29")
        assert found == []
        assert out == "re order NW-800446 placed 2026-07-02, refunded 04/29"

    def test_redaction_is_idempotent_for_every_type(self):
        # Testing this on a card number alone is what let the bug through: the
        # CARD and SSN placeholders contain no digits so they cannot re-match,
        # but "[REDACTED:PASSWORD]" contains the word PASSWORD. A pipeline gets
        # re-run, and each re-run ate more of the surrounding sentence.
        for note in (
            "card 4111-1111-1111-1111",
            "verified with 000-12-3456",
            "resolved acct pw is trailmix2026 per cx",
            "pw: hunter2 and card 4111 1111 1111 1111 and ssn 000-12-3456",
        ):
            once, first = redact_pii(note)
            twice, second = redact_pii(once)
            assert first, note  # the fixture must actually contain PII
            assert once == twice, note
            assert second == [], note

    def test_the_whole_disclosure_phrase_is_replaced_not_just_the_value(self):
        # The keyword goes too, so "pw is x", "password: x" and "PIN = x" all
        # normalize to one placeholder. The typed label already tells the next
        # human a credential was disclosed, so keeping "pw is" adds nothing --
        # and leaving the keyword behind is what made the pattern re-match
        # itself on a second pass.
        assert redact_pii("resolved acct pw is trailmix2026 per cx")[0] == (
            "resolved acct [REDACTED:PASSWORD] per cx"
        )
        assert redact_pii("PIN = 4021 confirmed")[0] == "[REDACTED:PASSWORD] confirmed"

    def test_no_matched_value_is_ever_returned_to_the_caller(self):
        # The return contract is types only. A report that quotes what it
        # removed has relocated the defect, not fixed it.
        _, found = redact_pii("card 4111-1111-1111-1111 and pw is hunter2")
        assert set(found) <= {"CARD", "SSN", "PASSWORD"}

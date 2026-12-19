from kaushal_os.pii import leaked_pii, mask, unmask
from kaushal_os.text import detect_language, facts, find_order_id, is_angry, reply_match


def test_masks_common_indian_pii():
    t = ("my name is Priya Sharma, call +91 98765 43210, mail priya.s@gmail.com, upi priya@okaxis, "
         "PAN ABCDE1234F, aadhaar 2345 6789 0123, card 4111 1111 1111 1111, pincode 560001")
    m = mask(t)
    for raw in ["Priya", "98765", "gmail", "okaxis", "ABCDE1234F", "2345 6789", "4111", "560001"]:
        assert raw not in m.text, raw
    assert leaked_pii(m.text) == []
    assert unmask(m.text, m.vault) == t


def test_keeps_order_ids_and_ordinary_words():
    m = mask("I am waiting for KO-2231 since 5 days")
    assert m.text == "I am waiting for KO-2231 since 5 days"


def test_masks_profile_name_and_signoff():
    assert "<NAME>" in mask("hi this is about my order - rohit sharma pls").text
    assert mask("Hi Priya, your order", ["Priya"]).text == "Hi <NAME>, your order"


def test_language_detection():
    assert detect_language("bhai mera order kab aayega") == "hinglish"
    assert detect_language("where is my order") == "en"
    assert detect_language("मेरा ऑर्डर कब आएगा") == "hi"


def test_reply_match_needs_same_facts():
    a = "Hi <NAME>, shipping is free on orders above Rs 499. Below that it is Rs 49."
    b = "Hello <NAME>! Orders above Rs 499 ship free; smaller orders have a Rs 49 delivery fee."
    assert reply_match(a, b)
    assert not reply_match(a, b.replace("499", "599"))


def test_order_id_and_anger():
    assert find_order_id("status of ko-55862 pls") == "KO-55862"
    assert facts("Order KO-1234 is shipped. Track: chaipatti.in/track/KO-1234") == \
        frozenset({"url:chaipatti.in/track", "oid:KO-1234"})
    assert is_angry("WORST SERVICE EVER!!! where is my order")
    assert not is_angry("where is my order")

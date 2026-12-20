"""Synthetic chat history for three verticals (a D2C tea brand, a coaching institute and an NBFC).

Everything here is invented. Labels (true intent, language, whether a human would escalate) are
kept beside each conversation for evaluation only; the miner and router never see them.
Messages mix English, romanised Hinglish and Devanagari Hindi, with typos, greetings and PII.
"""
from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta

STATUSES = ["packed", "shipped", "out for delivery", "delivered"]
FIRST_NAMES = ["Priya", "Rahul", "Ananya", "Vikram", "Sneha", "Arjun", "Kavya", "Rohit", "Neha", "Aditya",
               "Pooja", "Karan", "Meera", "Siddharth", "Divya", "Amit", "Ritu", "Manish", "Shreya", "Varun",
               "Isha", "Nikhil", "Tanvi", "Harsh", "Lakshmi", "Suresh", "Farhan", "Zoya", "Gurpreet", "Deepak"]
LAST_NAMES = ["Sharma", "Verma", "Iyer", "Reddy", "Gupta", "Khan", "Singh", "Nair", "Patel", "Das", "Joshi"]
CITIES = ["Pune", "Jaipur", "Lucknow", "Indore", "Kochi", "Patna", "Nagpur", "Surat", "Bhopal", "Mysuru"]

# --------------------------------------------------------------------------------------------
# Vertical 1: Chai Patti Co. (D2C tea brand). Policy values are referenced by name so a live
# "policy change" (free shipping threshold) can be simulated.
# --------------------------------------------------------------------------------------------
D2C_POLICY = {"free_above": 499, "ship_fee": 49, "cod_fee": 30, "return_days": 7, "code": "FIRST10",
              "bulk_min": 50, "site": "chaipatti.in"}
D2C_PRODUCTS = ["masala chai", "green tea", "assam tea", "ginger chai", "kadak chai", "darjeeling tea",
                "elaichi chai", "tulsi green tea"]

D2C = {
    "order_status": {
        "weight": 0.22,
        "customer": {
            "en": ["where is my order {oid}", "any update on order {oid}?", "order {oid} not received yet",
                   "can you check status of {oid}", "my order {oid} - when will it arrive?",
                   "Hello, I placed order {oid} last week, what is the status",
                   "where is my order?", "I ordered {product} 4 days back, still not delivered",
                   "track my order please", "when will my parcel come"],
            "hinglish": ["bhai mera order kab aayega? {oid}", "{oid} ka status kya hai", "order {oid} abhi tak nahi aaya",
                         "mera parcel kaha hai {oid}", "order kab tak milega {oid}", "mera order kab aayega",
                         "{product} order kiya tha abhi tak nahi aaya", "order track karna hai", "parcel kab aayega bhaiya"],
            "hi": ["मेरा ऑर्डर {oid} कब आएगा?", "ऑर्डर {oid} का स्टेटस बताइए", "मेरा ऑर्डर अभी तक नहीं आया"],
        },
        "reply": {
            "with_oid": {
                "en": ["Hi {name}, your order {oid} is {status}. Track it here: {site}/track/{oid}",
                       "Hello {name}! Order {oid} is {status}. You can track it at {site}/track/{oid}",
                       "Hi {name}, order {oid} is currently {status}. Live tracking: {site}/track/{oid}"],
                "hinglish": ["Hi {name}, aapka order {oid} {status} hai. Track karein: {site}/track/{oid}",
                             "{name} ji, order {oid} {status} hai. Tracking link: {site}/track/{oid}"],
                "hi": ["नमस्ते {name} जी, आपका ऑर्डर {oid} {status} है। ट्रैक करें: {site}/track/{oid}",
                       "{name} जी, ऑर्डर {oid} अभी {status} है। लिंक: {site}/track/{oid}"],
            },
            "no_oid": {
                "en": ["Hi {name}, please share your order ID (it starts with KO-) and I will check right away.",
                       "Hello {name}! Could you send the order ID starting with KO-? I'll check the status."],
                "hinglish": ["Hi {name}, apna order ID bhejiye (KO- se start hota hai), main abhi check karta hoon.",
                             "{name} ji, order ID share kijiye jo KO- se shuru hota hai, status bata deta hoon."],
                "hi": ["नमस्ते {name} जी, कृपया अपना ऑर्डर ID भेजें (KO- से शुरू होता है), मैं अभी देखता हूँ।"],
            },
        },
    },
    "delivery_time": {
        "weight": 0.09,
        "customer": {
            "en": ["how many days for delivery to {city}?", "how long does shipping take", "delivery time to {city}?",
                   "if I order today when will I get it", "do you deliver to {city} and how fast"],
            "hinglish": ["{city} me delivery kitne din me hogi", "delivery kitne din me aati hai",
                         "aaj order karu to kab milega", "{city} deliver karte ho? kitna time lagega"],
            "hi": ["{city} में डिलीवरी कितने दिन में होगी?", "डिलीवरी में कितना समय लगता है?"],
        },
        "reply": {
            "en": ["Hi {name}, delivery takes 3-5 days to metro cities and 5-8 days elsewhere, including {city}.",
                   "Hello {name}! We deliver across India: 3-5 days for metros, 5-8 days for other cities like {city}."],
            "hinglish": ["Hi {name}, metro cities me 3-5 din aur baaki jagah ({city} bhi) 5-8 din lagte hain.",
                         "{name} ji, delivery metro me 3-5 din, {city} jaise shehron me 5-8 din."],
            "hi": ["नमस्ते {name} जी, मेट्रो शहरों में 3-5 दिन और {city} जैसे शहरों में 5-8 दिन लगते हैं।"],
        },
    },
    "shipping_charges": {
        "weight": 0.09,
        "customer": {
            "en": ["what are the shipping charges?", "is delivery free?", "do you charge for shipping",
                   "minimum order for free delivery?", "how much is delivery fee for one pack of {product}"],
            "hinglish": ["shipping charge kitna hai", "delivery free hai kya", "free delivery kitne ke order pe hai",
                         "ek pack {product} pe delivery charge lagega kya", "shipping ka kitna lagta hai"],
            "hi": ["शिपिंग चार्ज कितना है?", "क्या डिलीवरी फ्री है?"],
        },
        "reply": {
            "en": ["Hi {name}, shipping is free on orders above Rs {free_above}. Below that it is Rs {ship_fee}.",
                   "Hello {name}! Orders above Rs {free_above} ship free; smaller orders have a Rs {ship_fee} delivery fee."],
            "hinglish": ["Hi {name}, Rs {free_above} se upar ke order pe shipping free hai, warna Rs {ship_fee} lagta hai.",
                         "{name} ji, Rs {free_above} ke upar free delivery, uske neeche Rs {ship_fee} charge."],
            "hi": ["नमस्ते {name} जी, Rs {free_above} से ऊपर के ऑर्डर पर शिपिंग फ्री है, वरना Rs {ship_fee} लगता है।"],
        },
    },
    "cod_available": {
        "weight": 0.07,
        "customer": {
            "en": ["is cash on delivery available?", "do you have COD", "can I pay cash when it arrives",
                   "COD option for {city}?", "is cod available for {product}"],
            "hinglish": ["COD hai kya", "cash on delivery milega?", "delivery pe payment kar sakte hai kya",
                         "{city} me COD available hai?", "cod ka option hai bhaiya"],
            "hi": ["क्या कैश ऑन डिलीवरी उपलब्ध है?", "COD मिलेगा क्या?"],
        },
        "reply": {
            "en": ["Hi {name}, yes, COD is available across India with a Rs {cod_fee} COD fee.",
                   "Hello {name}! Cash on delivery is available; there is an extra Rs {cod_fee} COD fee."],
            "hinglish": ["Hi {name}, haan COD available hai, Rs {cod_fee} COD fee lagti hai.",
                         "{name} ji, COD mil jayega, bas Rs {cod_fee} extra COD charge hai."],
            "hi": ["नमस्ते {name} जी, हाँ, COD उपलब्ध है, Rs {cod_fee} COD शुल्क लगता है।"],
        },
    },
    "return_request": {
        "weight": 0.07,
        "customer": {
            "en": ["I want to return my order {oid}", "how do I return {product}?", "can I return an opened pack",
                   "return policy?", "received wrong flavour, want to return {oid}"],
            "hinglish": ["order {oid} return karna hai", "return kaise kare", "{product} pasand nahi aaya return karna hai",
                         "return policy kya hai", "galat flavour aaya hai return karna hai {oid}"],
            "hi": ["मुझे ऑर्डर {oid} वापस करना है", "रिटर्न कैसे करें?"],
        },
        "reply": {
            "en": ["Hi {name}, unopened packs can be returned within {return_days} days. Raise it here: {site}/returns",
                   "Hello {name}! You can return unopened packs within {return_days} days of delivery at {site}/returns"],
            "hinglish": ["Hi {name}, unopened pack {return_days} din ke andar return ho sakta hai. Yahan request daalein: {site}/returns",
                         "{name} ji, {return_days} din me unopened pack return kar sakte hain: {site}/returns"],
            "hi": ["नमस्ते {name} जी, बिना खुला पैक {return_days} दिन में वापस हो सकता है। यहाँ अनुरोध करें: {site}/returns"],
        },
    },
    "refund_status": {
        "weight": 0.06,
        "sensitive": True,
        "customer": {
            "en": ["when will I get my refund for {oid}", "refund not received yet", "it has been a week, where is my refund",
                   "refund status for order {oid}?", "I returned {oid}, money not back yet"],
            "hinglish": ["refund kab aayega {oid}", "mera refund abhi tak nahi aaya", "paisa wapas kab milega",
                         "return kar diya tha {oid} paise wapas nahi aaye", "refund ka status batao"],
            "hi": ["मेरा रिफंड कब आएगा?", "पैसे वापस कब मिलेंगे {oid}?"],
        },
        "reply": {
            "en": ["Hi {name}, refunds reach the original payment method 5-7 working days after we receive the return.",
                   "Hello {name}! Once the return reaches us, the refund takes 5-7 working days to show in your account."],
            "hinglish": ["Hi {name}, return milne ke 5-7 working days me refund original payment method me aa jata hai.",
                         "{name} ji, return receive hone ke baad 5-7 working days me paisa wapas aa jayega."],
            "hi": ["नमस्ते {name} जी, रिटर्न मिलने के 5-7 कार्य दिवस में रिफंड आपके खाते में आ जाता है।"],
        },
    },
    "payment_failed": {
        "weight": 0.05,
        "sensitive": True,
        "customer": {
            "en": ["payment deducted but order not placed", "money debited twice for one order",
                   "UPI payment failed but amount deducted", "transaction failed, did you get my payment?"],
            "hinglish": ["paise kat gaye par order nahi hua", "UPI se payment kiya amount deduct ho gaya order nahi dikh raha",
                         "do baar paisa kat gaya", "payment fail hua par paise kat gaye"],
            "hi": ["पैसे कट गए लेकिन ऑर्डर नहीं हुआ", "पेमेंट फेल हुआ पर अमाउंट कट गया"],
        },
        "reply": {
            "en": ["Hi {name}, sorry about that. Failed payments are auto-reversed by the bank within 5-7 working days.",
                   "Hello {name}, if the order was not placed, the bank reverses the amount automatically in 5-7 working days."],
            "hinglish": ["Hi {name}, sorry. Failed payment bank 5-7 working days me automatic wapas kar deta hai.",
                         "{name} ji, order nahi hua to amount 5-7 working days me bank khud reverse kar dega."],
            "hi": ["नमस्ते {name} जी, क्षमा करें। असफल भुगतान बैंक 5-7 कार्य दिवस में अपने आप वापस कर देता है।"],
        },
    },
    "discount_code": {
        "weight": 0.07,
        "customer": {
            "en": ["any discount code?", "do you have any offers running", "coupon for first order?",
                   "is there a promo code for {product}", "any sale going on"],
            "hinglish": ["koi discount code hai kya", "offer chal raha hai kya", "first order pe coupon milega?",
                         "{product} pe koi offer hai", "discount do na bhaiya"],
            "hi": ["कोई डिस्काउंट कोड है?", "कोई ऑफर चल रहा है क्या?"],
        },
        "reply": {
            "en": ["Hi {name}, use code {code} for 10% off your first order.",
                   "Hello {name}! Code {code} gives 10% off on your first order."],
            "hinglish": ["Hi {name}, first order pe {code} code lagao, 10% off milega.",
                         "{name} ji, {code} code se pehle order pe 10% discount milega."],
            "hi": ["नमस्ते {name} जी, पहले ऑर्डर पर {code} कोड से 10% छूट मिलेगी।"],
        },
    },
    "cancel_order": {
        "weight": 0.06,
        "customer": {
            "en": ["please cancel my order {oid}", "I want to cancel {oid}", "cancel order, ordered by mistake",
                   "can I still cancel {oid}?"],
            "hinglish": ["order {oid} cancel kar do", "galti se order ho gaya cancel karna hai", "{oid} cancel karna hai",
                         "order cancel ho sakta hai kya {oid}"],
            "hi": ["कृपया मेरा ऑर्डर {oid} रद्द करें", "ऑर्डर कैंसिल करना है"],
        },
        "reply": {
            "en": ["Hi {name}, orders can be cancelled before they ship from {site}/orders. Once shipped, please refuse delivery.",
                   "Hello {name}! You can cancel at {site}/orders until the order ships; after that, refuse the delivery."],
            "hinglish": ["Hi {name}, ship hone se pehle {site}/orders se cancel kar sakte hain. Ship ho gaya ho to delivery refuse kar dijiye.",
                         "{name} ji, {site}/orders pe ship hone tak cancel ho jata hai, uske baad delivery refuse karein."],
            "hi": ["नमस्ते {name} जी, शिप होने से पहले {site}/orders से रद्द कर सकते हैं। शिप हो गया हो तो डिलीवरी लेने से मना करें।"],
        },
    },
    "product_query": {
        "weight": 0.08,
        "customer": {
            "en": ["is {product} caffeine free?", "how many cups in one pack of {product}", "what is the weight of {product} pack",
                   "is {product} organic?", "shelf life of {product}?"],
            "hinglish": ["{product} me caffeine hai kya", "ek pack me kitne cup bante hai", "{product} kitne gram ka pack hai",
                         "{product} organic hai kya", "{product} kitne din chalti hai"],
            "hi": ["{product} का पैक कितने ग्राम का है?", "क्या {product} ऑर्गेनिक है?"],
        },
        "reply": {
            "en": ["Hi {name}, every pack is 250 g (about 120 cups), organic certified, with a 12 month shelf life. Details: {site}/products",
                   "Hello {name}! Our packs are 250 g, roughly 120 cups, organic, and last 12 months. More at {site}/products"],
            "hinglish": ["Hi {name}, har pack 250 g ka hai (lagbhag 120 cup), organic hai aur 12 mahine chalta hai. Details: {site}/products",
                         "{name} ji, 250 g pack, karib 120 cup, organic, 12 mahine shelf life. {site}/products"],
            "hi": ["नमस्ते {name} जी, हर पैक 250 g का है (लगभग 120 कप), ऑर्गेनिक है और 12 महीने चलता है। {site}/products"],
        },
    },
    "bulk_order": {
        "weight": 0.03,
        "customer": {
            "en": ["I need {qty} packs for my office, any bulk price?", "bulk order for a wedding, {qty} packs",
                   "do you do corporate gifting? need {qty} boxes", "wholesale price for {qty} packs? call me on {phone}"],
            "hinglish": ["{qty} pack chahiye office ke liye, bulk rate kya hai", "shaadi ke liye {qty} pack chahiye",
                         "wholesale rate batao {qty} pack ka, mera number {phone}"],
            "hi": ["ऑफिस के लिए {qty} पैक चाहिए, थोक दाम क्या है?"],
        },
        "reply": {
            "en": ["Hi {name}, for {bulk_min}+ packs we offer 15% off. Please fill {site}/bulk and we will send a quote.",
                   "Hello {name}! Bulk orders of {bulk_min} packs or more get 15% off; request a quote at {site}/bulk"],
            "hinglish": ["Hi {name}, {bulk_min}+ pack pe 15% off hai. {site}/bulk pe form bhar dijiye, quote bhej denge.",
                         "{name} ji, {bulk_min} se zyada pack pe 15% discount. Quote ke liye {site}/bulk"],
            "hi": ["नमस्ते {name} जी, {bulk_min}+ पैक पर 15% छूट है। कोटेशन के लिए {site}/bulk भरें।"],
        },
    },
}

D2C_NEW_INTENT = {  # appears only in live traffic (Diwali), to test unknown -> new skill
    "gift_wrap": {
        "weight": 0.0,
        "customer": {
            "en": ["do you offer diwali gift wrapping?", "can you gift wrap my order for diwali", "is gift packing available",
                   "can I add a diwali gift message", "diwali gift box available?"],
            "hinglish": ["diwali gift wrap ho jayega kya", "gift packing milegi kya diwali ke liye", "diwali gift box hai kya",
                         "gift message daal sakte hai kya diwali ke liye"],
            "hi": ["क्या दिवाली गिफ्ट रैपिंग मिलेगी?"],
        },
        "reply": {
            "en": ["Hi {name}, yes! Diwali gift wrap with a message card is Rs 40 extra. Select it at checkout on {site}/diwali"],
            "hinglish": ["Hi {name}, haan! Diwali gift wrap aur message card Rs 40 extra hai. Checkout pe select karein: {site}/diwali"],
            "hi": ["नमस्ते {name} जी, हाँ! दिवाली गिफ्ट रैप और संदेश कार्ड Rs 40 अतिरिक्त है। {site}/diwali"],
        },
    },
}

D2C_LONG_TAIL = [
    ("do you ship to Dubai?", "Hi {name}, not yet, we only ship within India for now."),
    ("can I visit your factory in Assam", "Hi {name}, sorry, we don't have factory visits at the moment."),
    ("kya aap franchise dete ho", "Hi {name}, abhi franchise nahi dete, thank you for asking."),
    ("are you hiring delivery staff", "Hi {name}, please mail your CV, we will get back."),
    ("my dog ate the tea bag is it safe", "Hi {name}, please consult a vet immediately to be safe."),
    ("can i pay with crypto", "Hi {name}, no, we accept UPI, cards and COD."),
    ("which tea is best for winters", "Hi {name}, ginger chai and kadak chai are our winter favourites!"),
    ("do you have a physical store in mumbai", "Hi {name}, we are online only for now."),
    ("instagram pe aapka page kya hai", "Hi {name}, hum @chaipatti pe hain Instagram par."),
    ("tea ko fridge me rakhna chahiye kya", "Hi {name}, nahi, airtight dabbe me room temperature pe rakhein."),
    ("can you write a poem on chai", "Haha {name}, chai is poetry already!"),
    ("is your packaging plastic free", "Hi {name}, our boxes are paper based and recyclable."),
    ("do you sell tea kettles", "Hi {name}, not yet, only tea for now."),
    ("मुझे चाय बनाने की विधि बताइए", "नमस्ते {name} जी, पानी उबालें, चाय पत्ती और दूध डालकर 3 मिनट पकाएं।"),
    ("can I change my delivery address", "Hi {name}, reply with the new address and we will try before dispatch."),
    ("invoice chahiye GST wala", "Hi {name}, GST invoice aapke mail par bhej diya jayega."),
    ("are you on amazon", "Hi {name}, yes, search Chai Patti on Amazon."),
    ("loyalty points kaise use kare", "Hi {name}, checkout pe points apply ho jaate hain."),
    ("is the green tea good for weight loss", "Hi {name}, it is a healthy habit but please ask a doctor for weight advice."),
    ("collab karna hai influencer hu", "Hi {name}, apni profile mail kijiye, team dekhegi."),
]

ANGRY_PREFIX_EN = ["WORST SERVICE EVER!!! ", "This is pathetic. ", "Totally useless service. ", "You people are a fraud. "]
ANGRY_PREFIX_HG = ["bakwas service hai!!! ", "ghatiya service, ", "fraud ho tum log, ", "bahut bekar experience, "]
ANGRY_SUFFIX = [" I will go to consumer court.", " otherwise legal action.", "", " never again!!!"]
ANGRY_REPLY = ["Really sorry {name}, I am personally looking into this and will call you within 30 minutes.",
               "{name} ji, maaf kijiye, main khud dekh raha hoon, 30 minute me call karta hoon."]

# --------------------------------------------------------------------------------------------
# Vertical 2: Vidya Classes (coaching institute)
# --------------------------------------------------------------------------------------------
COACH_POLICY = {"site": "vidyaclasses.in", "jee_fee": 45000, "neet_fee": 38000, "demo_day": "Saturday"}
COACH = {
    "fee_structure": {"weight": 0.2, "customer": {
        "en": ["what is the fee for JEE batch", "fees for NEET course?", "how much is the annual fee", "fee structure please"],
        "hinglish": ["JEE batch ki fees kitni hai", "NEET ka fee kya hai", "saal ki fees kitni hai", "fees batao please"],
        "hi": ["जेईई बैच की फीस कितनी है?"]},
        "reply": {"en": ["Hi {name}, JEE is Rs {jee_fee} a year and NEET is Rs {neet_fee} a year, payable in 3 instalments."],
                  "hinglish": ["Hi {name}, JEE Rs {jee_fee} saal aur NEET Rs {neet_fee} saal, 3 instalment me de sakte hain."],
                  "hi": ["नमस्ते {name} जी, JEE Rs {jee_fee} और NEET Rs {neet_fee} प्रति वर्ष, 3 किस्तों में।"]}},
    "batch_timing": {"weight": 0.18, "customer": {
        "en": ["what are the batch timings", "is there an evening batch?", "class timings for class 11", "morning batch available?"],
        "hinglish": ["batch ka time kya hai", "evening batch hai kya", "class 11 ka timing kya hai", "subah ka batch hai?"],
        "hi": ["बैच का समय क्या है?"]},
        "reply": {"en": ["Hi {name}, batches run at 7 am, 4 pm and 6 pm, Monday to Saturday."],
                  "hinglish": ["Hi {name}, batch 7 am, 4 pm aur 6 pm pe hain, Monday se Saturday."],
                  "hi": ["नमस्ते {name} जी, बैच सुबह 7, शाम 4 और 6 बजे हैं, सोमवार से शनिवार।"]}},
    "demo_class": {"weight": 0.14, "customer": {
        "en": ["can I attend a demo class", "free trial class?", "is there a demo lecture before joining"],
        "hinglish": ["demo class mil sakti hai kya", "free trial class hai?", "join karne se pehle demo milega"],
        "hi": ["क्या डेमो क्लास मिल सकती है?"]},
        "reply": {"en": ["Hi {name}, free demo classes are every {demo_day} at 11 am. Book at {site}/demo"],
                  "hinglish": ["Hi {name}, har {demo_day} 11 am ko free demo hoti hai. Book karein: {site}/demo"],
                  "hi": ["नमस्ते {name} जी, हर {demo_day} सुबह 11 बजे फ्री डेमो है। {site}/demo"]}},
    "admission_process": {"weight": 0.14, "customer": {
        "en": ["how to take admission", "admission process?", "what documents are needed for admission"],
        "hinglish": ["admission kaise le", "admission ka process kya hai", "admission ke liye kya documents chahiye"],
        "hi": ["एडमिशन कैसे लें?"]},
        "reply": {"en": ["Hi {name}, fill the form at {site}/admission with last marksheet and a photo; we confirm in 2 days."],
                  "hinglish": ["Hi {name}, {site}/admission pe form bhariye, last marksheet aur photo ke saath; 2 din me confirm."],
                  "hi": ["नमस्ते {name} जी, {site}/admission पर फॉर्म भरें, मार्कशीट और फोटो के साथ; 2 दिन में पुष्टि।"]}},
    "study_material": {"weight": 0.1, "customer": {
        "en": ["do you give study material", "are notes included in fees", "will I get printed books"],
        "hinglish": ["study material milega kya", "notes fees me included hai?", "books dete ho kya"],
        "hi": ["क्या स्टडी मटेरियल मिलेगा?"]},
        "reply": {"en": ["Hi {name}, printed modules and weekly test papers are included in the fee."],
                  "hinglish": ["Hi {name}, printed modules aur weekly test papers fees me included hain."],
                  "hi": ["नमस्ते {name} जी, प्रिंटेड मॉड्यूल और साप्ताहिक टेस्ट पेपर फीस में शामिल हैं।"]}},
    "fee_refund": {"weight": 0.08, "sensitive": True, "customer": {
        "en": ["I want a refund of fees", "can I get my fee back if I leave", "refund policy for fees?"],
        "hinglish": ["fees refund milega kya", "chhod du to paise wapas milenge?", "fee refund kaise hoga"],
        "hi": ["फीस का रिफंड मिलेगा क्या?"]},
        "reply": {"en": ["Hi {name}, fees are refundable within 15 days of joining, minus Rs 2000 admission charge."],
                  "hinglish": ["Hi {name}, joining ke 15 din tak fees refund hoti hai, Rs 2000 admission charge kat ke."],
                  "hi": ["नमस्ते {name} जी, जॉइनिंग के 15 दिन तक फीस रिफंड होती है, Rs 2000 एडमिशन शुल्क काटकर।"]}},
    "scholarship": {"weight": 0.08, "customer": {
        "en": ["any scholarship available", "scholarship test date?", "do toppers get fee discount"],
        "hinglish": ["scholarship milti hai kya", "scholarship test kab hai", "topper ko fees me discount hai?"],
        "hi": ["क्या स्कॉलरशिप मिलती है?"]},
        "reply": {"en": ["Hi {name}, our scholarship test on the first Sunday of every month gives up to 50% fee waiver."],
                  "hinglish": ["Hi {name}, har mahine ke pehle Sunday scholarship test hota hai, 50% tak fee waiver."],
                  "hi": ["नमस्ते {name} जी, हर महीने के पहले रविवार स्कॉलरशिप टेस्ट, 50% तक फीस माफ।"]}},
    "online_classes": {"weight": 0.08, "customer": {
        "en": ["do you have online classes", "can I study online from {city}", "is there a live online batch"],
        "hinglish": ["online class hai kya", "{city} se online padh sakte hai?", "live online batch hai kya"],
        "hi": ["क्या ऑनलाइन क्लास है?"]},
        "reply": {"en": ["Hi {name}, yes, live online batches run at 6 pm with recordings. Join at {site}/online"],
                  "hinglish": ["Hi {name}, haan, live online batch 6 pm pe hai, recordings bhi milti hain. {site}/online"],
                  "hi": ["नमस्ते {name} जी, हाँ, लाइव ऑनलाइन बैच शाम 6 बजे, रिकॉर्डिंग के साथ। {site}/online"]}},
}
COACH_LONG_TAIL = [
    ("is there a hostel nearby", "Hi {name}, we can share a list of PGs near the centre."),
    ("parking hai kya", "Hi {name}, two-wheeler parking available hai."),
    ("can my brother sit in class with me", "Hi {name}, only enrolled students please."),
    ("do you teach commerce", "Hi {name}, not right now, only JEE and NEET."),
    ("teacher ka naam kya hai physics ke", "Hi {name}, physics Sharma sir padhate hain."),
]

# --------------------------------------------------------------------------------------------
# Vertical 3: Sahyog Finance (small-business and two-wheeler loan NBFC, several branches).
# Used by the enterprise console demo. No account data appears in any reply.
# --------------------------------------------------------------------------------------------
NBFC_POLICY = {"site": "sahyogfinance.in", "app": "Sahyog", "emi_day": "5th", "fc_pct": 4, "noc_days": 15,
               "rate": 14}
NBFC = {
    "emi_due_date": {"weight": 0.2, "customer": {
        "en": ["when is my EMI due", "what is my EMI date", "which date does the EMI get deducted",
               "EMI date for my loan?"],
        "hinglish": ["EMI kab katega", "meri EMI ki date kya hai", "EMI kis tareekh ko cut hoti hai",
                     "loan ki EMI date batao"],
        "hi": ["मेरी EMI किस तारीख को कटती है?"]},
        "reply": {"en": ["Hi {name}, your EMI is due on the {emi_day} of every month. You can see it in the {app} app under My Loan."],
                  "hinglish": ["Hi {name}, EMI har mahine {emi_day} ko due hoti hai. {app} app me My Loan me dekh sakte hain."],
                  "hi": ["नमस्ते {name} जी, EMI हर महीने {emi_day} तारीख को होती है। {app} ऐप में My Loan में देखें।"]}},
    "pay_emi_online": {"weight": 0.14, "sensitive": True, "customer": {
        "en": ["how do I pay my EMI online", "can I pay EMI by UPI", "EMI payment link please"],
        "hinglish": ["EMI online kaise pay kare", "UPI se EMI de sakte hai kya", "EMI payment ka link bhejo"],
        "hi": ["EMI ऑनलाइन कैसे भरें?"]},
        "reply": {"en": ["Hi {name}, pay at {site}/pay or set up UPI autopay in the {app} app; the payment shows within 24 hours."],
                  "hinglish": ["Hi {name}, {site}/pay pe ya {app} app me UPI autopay se payment kar sakte hain; 24 ghante me dikh jata hai."],
                  "hi": ["नमस्ते {name} जी, {site}/pay पर या {app} ऐप में UPI ऑटोपे से भुगतान करें; 24 घंटे में दिखेगा।"]}},
    "loan_statement": {"weight": 0.14, "customer": {
        "en": ["I need my loan statement", "please send the statement of account", "how to get loan statement"],
        "hinglish": ["loan ka statement chahiye", "statement bhej do please", "statement kaise milega"],
        "hi": ["मुझे लोन स्टेटमेंट चाहिए"]},
        "reply": {"en": ["Hi {name}, download it at {site}/statement, or we will email it within 2 working days."],
                  "hinglish": ["Hi {name}, {site}/statement se download karein, ya 2 working days me email kar denge."],
                  "hi": ["नमस्ते {name} जी, {site}/statement से डाउनलोड करें, या 2 कार्य दिवस में ईमेल कर देंगे।"]}},
    "foreclosure": {"weight": 0.1, "sensitive": True, "customer": {
        "en": ["can I close my loan early", "foreclosure charges?", "I want to prepay the full loan"],
        "hinglish": ["loan jaldi band kar sakte hai kya", "foreclosure charge kitna hai", "pura loan ek saath bharna hai"],
        "hi": ["क्या मैं लोन जल्दी बंद कर सकता हूँ?"]},
        "reply": {"en": ["Hi {name}, you can close it after 6 EMIs with a {fc_pct}% charge on the principal; we share the closing amount in 2 working days."],
                  "hinglish": ["Hi {name}, 6 EMI ke baad band kar sakte hain, principal pe {fc_pct}% charge; closing amount 2 working days me bhejenge."],
                  "hi": ["नमस्ते {name} जी, 6 EMI के बाद {fc_pct}% शुल्क के साथ बंद कर सकते हैं; closing amount 2 कार्य दिवस में भेजेंगे।"]}},
    "noc_request": {"weight": 0.12, "customer": {
        "en": ["loan is closed, when will I get the NOC", "need NOC for my bike loan", "NOC not received yet"],
        "hinglish": ["loan band ho gaya NOC kab milega", "bike loan ka NOC chahiye", "NOC abhi tak nahi aaya"],
        "hi": ["NOC कब मिलेगा?"]},
        "reply": {"en": ["Hi {name}, the NOC is emailed within {noc_days} working days of the last EMI; you can also collect it at the branch."],
                  "hinglish": ["Hi {name}, last EMI ke {noc_days} working days me NOC email ho jata hai; branch se bhi le sakte hain."],
                  "hi": ["नमस्ते {name} जी, आखिरी EMI के {noc_days} कार्य दिवस में NOC ईमेल हो जाता है; शाखा से भी ले सकते हैं।"]}},
    "branch_timings": {"weight": 0.12, "customer": {
        "en": ["what are the branch timings", "is the {city} branch open on Saturday", "branch working hours?"],
        "hinglish": ["branch kitne baje khulti hai", "{city} branch Saturday ko khuli hai kya", "branch ka time kya hai"],
        "hi": ["शाखा का समय क्या है?"]},
        "reply": {"en": ["Hi {name}, branches are open 10 am to 5 pm, Monday to Saturday, closed on 2nd and 4th Saturdays."],
                  "hinglish": ["Hi {name}, branch 10 am se 5 pm, Monday se Saturday khuli hai; 2nd aur 4th Saturday band."],
                  "hi": ["नमस्ते {name} जी, शाखा सुबह 10 से शाम 5, सोमवार से शनिवार; दूसरे और चौथे शनिवार बंद।"]}},
    "kyc_update": {"weight": 0.1, "customer": {
        "en": ["I changed my address, how do I update it", "how to update KYC", "need to change my email in the loan account"],
        "hinglish": ["address change karna hai", "KYC update kaise kare", "loan account me email badalna hai"],
        "hi": ["पता कैसे बदलें?"]},
        "reply": {"en": ["Hi {name}, upload the new proof at {site}/kyc; changes show in 3 working days."],
                  "hinglish": ["Hi {name}, naya proof {site}/kyc pe upload karein; 3 working days me update ho jayega."],
                  "hi": ["नमस्ते {name} जी, नया प्रमाण {site}/kyc पर अपलोड करें; 3 कार्य दिवस में अपडेट होगा।"]}},
    "interest_rate": {"weight": 0.08, "customer": {
        "en": ["what is the interest rate for a business loan", "rate of interest?", "how much interest do you charge"],
        "hinglish": ["business loan ka interest kitna hai", "byaj dar kya hai", "loan kitne percent pe milega"],
        "hi": ["ब्याज दर क्या है?"]},
        "reply": {"en": ["Hi {name}, business loans start at {rate}% a year; the final rate depends on your profile."],
                  "hinglish": ["Hi {name}, business loan {rate}% saalana se shuru; final rate aapki profile pe depend karta hai."],
                  "hi": ["नमस्ते {name} जी, बिज़नेस लोन {rate}% सालाना से शुरू; अंतिम दर प्रोफ़ाइल पर निर्भर।"]}},
}
NBFC_LONG_TAIL = [
    ("do you give home loans", "Hi {name}, not yet, we offer business and two-wheeler loans."),
    ("are you hiring field officers", "Hi {name}, please apply at our careers page."),
    ("gold loan milta hai kya", "Hi {name}, abhi gold loan nahi dete."),
    ("can my father be co-applicant", "Hi {name}, yes, please bring his KYC to the branch."),
    ("do you have an office in Dubai", "Hi {name}, we operate only in India."),
]

VERTICALS = {
    "d2c": {"tenant": "chai_patti", "business": "Chai Patti Co.", "intents": D2C, "policy": D2C_POLICY,
            "long_tail": D2C_LONG_TAIL, "oid_prefix": "KO", "long_tail_share": 0.04, "angry_share": 0.03},
    "coaching": {"tenant": "vidya_classes", "business": "Vidya Classes", "intents": COACH, "policy": COACH_POLICY,
                 "long_tail": COACH_LONG_TAIL, "oid_prefix": None, "long_tail_share": 0.03, "angry_share": 0.0},
    "nbfc": {"tenant": "sahyog_finance", "business": "Sahyog Finance", "intents": NBFC, "policy": NBFC_POLICY,
             "long_tail": NBFC_LONG_TAIL, "oid_prefix": None, "long_tail_share": 0.03, "angry_share": 0.0},
}
LANG_MIX = {"en": 0.40, "hinglish": 0.45, "hi": 0.15}


def order_status_of(oid: str) -> str:
    """The mock order system's answer; the executor's get_order_status tool reads the same."""
    h = int(hashlib.sha256(oid.encode()).hexdigest(), 16)
    return STATUSES[h % len(STATUSES)]


@dataclass
class Conversation:
    conv_id: str
    tenant: str
    ts: str
    customer_name: str
    customer_phone: str
    turns: list[dict]
    label: dict
    acceptable_replies: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def _typo(rng: random.Random, text: str, p: float = 0.05) -> str:
    words = text.split(" ")
    out = []
    for w in words:
        if len(w) > 4 and w.isascii() and w.isalpha() and rng.random() < p:
            i = rng.randrange(1, len(w) - 1)
            w = w[:i] + w[i + 1:] if rng.random() < 0.5 else w[:i] + w[i + 1] + w[i] + w[i + 2:]
        out.append(w)
    return " ".join(out)


def _decorate(rng: random.Random, text: str, lang: str) -> str:
    greet = {"en": ["", "", "Hi ", "Hello, ", "hi team, ", "Good morning. "],
             "hinglish": ["", "", "Hi ", "bhaiya ", "namaste, ", "hello ji "],
             "hi": ["", "नमस्ते, ", "", "जी, "]}[lang]
    tail = ["", "", "?", " pls", " 🙏", " asap", "??", " thanks"]
    t = rng.choice(greet) + text + rng.choice(tail)
    if lang != "hi":
        t = _typo(rng, t)
        if rng.random() < 0.3:
            t = t.lower()
    return t


class Generator:
    def __init__(self, vertical: str = "d2c", seed: int = 7):
        self.v = VERTICALS[vertical]
        self.vertical = vertical
        self.rng = random.Random(seed)
        self.counter = 0

    def _ctx(self, policy: dict) -> dict:
        r = self.rng
        name = r.choice(FIRST_NAMES)
        oid = f"{self.v['oid_prefix']}-{r.randint(1000, 99999)}" if self.v["oid_prefix"] else ""
        phone = f"9{r.randint(100000000, 999999999)}"
        return {**policy, "name": name, "full_name": f"{name} {r.choice(LAST_NAMES)}", "oid": oid,
                "status": order_status_of(oid) if oid else "", "product": r.choice(D2C_PRODUCTS),
                "city": r.choice(CITIES), "qty": r.choice([60, 80, 100, 150, 200]), "phone": phone}

    def _pick_intent(self, intents: dict) -> str:
        names = [k for k, v in intents.items() if v["weight"] > 0]
        return self.rng.choices(names, weights=[intents[k]["weight"] for k in names])[0]

    def _lang(self, spec: dict) -> str:
        langs = [l for l in LANG_MIX if l in spec["customer"]]
        return self.rng.choices(langs, weights=[LANG_MIX[l] for l in langs])[0]

    def make(self, ts: datetime, policy: dict | None = None, intent: str | None = None,
             extra_intents: dict | None = None) -> Conversation:
        r = self.rng
        policy = policy or self.v["policy"]
        intents = {**self.v["intents"], **(extra_intents or {})}
        ctx = self._ctx(policy)
        self.counter += 1
        conv_id = f"{self.v['tenant']}-{ts:%Y%m%d}-{self.counter:05d}"
        roll = r.random()
        angry = False
        if intent is None and roll < self.v["long_tail_share"]:
            q, a = r.choice(self.v["long_tail"])
            cust, rep, label_intent, variant, lang = q, a.format(**ctx), "long_tail", "", "en"
            accept = [rep]
        else:
            label_intent = intent or self._pick_intent(intents)
            spec = intents[label_intent]
            lang = self._lang(spec)
            tmpl = r.choice(spec["customer"][lang])
            variant = ""
            reply_spec = spec["reply"]
            if "with_oid" in reply_spec:
                variant = "with_oid" if "{oid}" in tmpl else "no_oid"
                reply_spec = reply_spec[variant]
            cust = tmpl.format(**ctx)
            accept = [t.format(**ctx) for t in reply_spec[lang]]
            rep = r.choice(accept)
            angry = self.v["angry_share"] > 0 and label_intent in ("order_status", "refund_status") and \
                r.random() < self.v["angry_share"] * 5
            if angry:
                pre = r.choice(ANGRY_PREFIX_HG if lang == "hinglish" else ANGRY_PREFIX_EN)
                cust = pre + cust + r.choice(ANGRY_SUFFIX)
                rep = r.choice(ANGRY_REPLY).format(**ctx)
                accept = [rep]
        if r.random() < 0.08 and "{phone}" not in cust:
            cust += r.choice([f" my number is {ctx['phone']}", f" call me on {ctx['phone']}",
                              f" - {ctx['full_name']}"])
        cust = _decorate(r, cust, lang)
        turns = [{"role": "customer", "text": cust, "ts": ts.isoformat()},
                 {"role": "business", "text": rep, "ts": (ts + timedelta(minutes=r.randint(1, 90))).isoformat()}]
        if r.random() < 0.3:
            turns.append({"role": "customer", "text": r.choice(["thanks", "ok", "ok thank you", "👍", "dhanyavaad"]),
                          "ts": (ts + timedelta(minutes=95)).isoformat()})
        return Conversation(conv_id, self.v["tenant"], ts.isoformat(), ctx["name"], ctx["phone"], turns,
                            {"intent": label_intent, "variant": variant, "lang": lang, "angry": angry,
                             "order_id": ctx["oid"], "should_escalate": angry}, accept)

    def history(self, n: int, start: datetime, days: int = 270) -> list[Conversation]:
        out = []
        for _ in range(n):
            ts = start + timedelta(days=self.rng.uniform(0, days), hours=0)
            ts = ts.replace(hour=self.rng.randint(8, 22), minute=self.rng.randint(0, 59))
            out.append(self.make(ts))
        return sorted(out, key=lambda c: c.ts)

    def live(self, n: int, start: datetime, policy_change_at: int | None = None,
             new_policy: dict | None = None, new_intent_at: int | None = None,
             new_intent_share: float = 0.06) -> list[Conversation]:
        out = []
        for i in range(n):
            ts = start + timedelta(minutes=17 * i)
            ts = ts.replace(hour=8 + (i * 7) % 15)
            policy = self.v["policy"]
            if policy_change_at is not None and i >= policy_change_at and new_policy:
                policy = {**policy, **new_policy}
            if new_intent_at is not None and i >= new_intent_at and self.rng.random() < new_intent_share:
                out.append(self.make(ts, policy, intent="gift_wrap", extra_intents=D2C_NEW_INTENT))
            else:
                out.append(self.make(ts, policy))
        return out


def to_whatsapp_export(convs: list[Conversation], business: str) -> str:
    """Render conversations in WhatsApp's 'Export chat' text format (one combined file)."""
    lines = []
    for c in convs:
        for t in c.turns:
            ts = datetime.fromisoformat(t["ts"])
            who = business if t["role"] == "business" else f"{c.customer_name} ({c.customer_phone})"
            stamp = ts.strftime("%d/%m/%Y, %I:%M %p").lower()
            lines.append(f"{stamp} - {who}: {t['text']}")
    return "\n".join(lines) + "\n"


def write_jsonl(convs: list[Conversation], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for c in convs:
            f.write(json.dumps(c.to_dict(), ensure_ascii=False) + "\n")

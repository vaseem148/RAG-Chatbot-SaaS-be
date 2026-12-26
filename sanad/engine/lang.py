"""Which language somebody writes, and what Sanad says in it.

Tamil is often typed in Latin letters ("refund epdi evlo naal aagum"). Models know little of that, so
Sanad recognises it and adds the English meaning of the most common words to the search.
"""

import re

from sanad.engine.text import script_of, words

LANGUAGES = {
    "en": "English", "ta": "Tamil", "tl": "Tamil in Latin letters", "hi": "Hindi", "ar": "Arabic",
    "te": "Telugu", "kn": "Kannada", "ml": "Malayalam", "bn": "Bengali", "gu": "Gujarati", "xx": "Another language",
}  # fmt: skip
_BY_SCRIPT = {
    "tamil": "ta", "devanagari": "hi", "arabic": "ar", "telugu": "te", "kannada": "kn", "malayalam": "ml",
    "bengali": "bn", "gujarati": "gu", "other": "xx",
}  # fmt: skip


def _key(word: str) -> str:
    """One spelling for the many ways to type a Tamil word: veedu, veetu, vidu -> vidu."""
    for old, new in (
        ("aa", "a"), ("ee", "i"), ("oo", "u"), ("uu", "u"), ("ii", "i"), ("zh", "l"), ("dh", "t"), ("th", "t"),
        ("d", "t"), ("w", "v"), ("sh", "s"), ("ch", "s"), ("ck", "k"), ("gh", "g"), ("kh", "k"),
    ):  # fmt: skip
        word = word.replace(old, new)
    return re.sub(r"(.)\1+", r"\1", word)


# Tamil words in Latin letters -> English words for the search ("" = says nothing about the subject).
_MEANINGS = """
veedu veetu veettu = house home; maatrina maathina maatha maathanum maatranum matha matra maarina = move change shift
panam kaasu kasu = money; thirumba thirupi thiruppi thirumbi = back return; naal naalu naatkal = days
evlo evalavu evvalavu yevlo = how much; ethana ethanai = how many; eppo eppa eppothu eppodhu = when time
enga enge engae = where; epdi eppadi yepdi yeppadi = how; yen een = why; yaar yaaru = who; enna yenna ena = what
edhu ethu = which; kattanum katta kattina kattalena kattalana kattala kattuven kattalama = pay; selavu = cost
vilai vila = price; kammi kuraiva = less lower; adhigam jaasthi jasthi jaasti = more; pudhu pudhusu puthu pudhiya = new
pazhaya palaya = old; mudhal mudhala = first; kadai kada = shop; thirandhu thorandhu thirakkum = open; moodum mooduvinga = close
neram = time hours; mani = hours time; vela velai = work; seiyala seiyavillai seiyalai = not working; varala varalai varavillai = not working
kidaikkum kidaikuma kedaikkum kedaikuma kidaikum kedaikum = get available; venum vendum venuma thevai = need required
venam vendam = not want; niruthanum niruthu niruthuvathu niruthuradhu = stop cancel; prachanai prachana pirachanai problem = problem
pillai pasanga kuzhandhai kulandhai pullainga = children; padam = film television; pesanum pesa pesalam pesuradhu = talk speak call
aal aalu manushan = person; kelvi = question; padhil = answer; uthavi udhavi = help; idam edam = place area; oor ooru = town area
pakkam pakkathula = near; thallupadi = discount; ilavasam ilavasama = free; maasam matham maasathuku maasathukku = month
varusham varudam varushathuku = year; vaaram = week; innaiku inniku = today; naalaiku = tomorrow; sivappu = red; pachai = green
manjal = yellow; peyar peru = name; en ennoda enoda = my; unga ungaloda = your; kudukka kodukka kuduthu kudukanum tharuvinga = give
vaanga vaangalam vaanganum = get buy; vaadagai vadagai vaadaga = rent; aavanam = document papers; mudiyuma mudiyum mudiuma = can
iruka irukka irukku iruku irukuma undu undaa = is there; illa illai ille illaya = not; aagum aaguma agum aagumaa = takes
poganum pona = go; varuvaanga varuvinga varuvaaru varuvaar = come visit; paakka pakka paakanum paarkka = see watch; thaniya thani = separate
kooda = also; ellam = all; munnadi munadi = before; apram appuram piragu = after; seekiram seekirama = fast; sambalam = salary
leavu = leave; konjam = ; romba = very; sollunga sollu solunga = ; neenga ninga nenga = you; naan = ; ku kku ukku = ; la le = ; oda = ; ah aa = ; na nu = ; da pa ga =
pannanum panna pannuvathu panradhu pandradhu pannuradhu pannalam pannunga pannurathu = ; seiya seiyanum seivadhu seiyalama =
koopidanum koopiduven koopida koopidu = call; tholanja tholanju tholaindhal thulanja = lost; ezhuthu ezhuthukal eluthu = letters characters
yaara yaarai yaarta = whom; neram nerathula = time; raathiri raathri iravu = night; kaalai kaalaila = morning; saayandhiram = evening
irundhu irunthu = from; varum varuma varalam varalama = come; kooti kootitu = bring; tharuma tharum = give; irukanum irukkanum = must be
podhum pothum = enough; ella ellaam = all; onnu oru = one; rendu irandu = two; moonu moondru = three; vera veru = other
saapadu sapadu unavu = food lunch; naai nai = dog; vandi = vehicle car; vithi vidhi = rule; kelambanum = leave; velila veliya = outside
thirudu thiruttu = stolen; udanju odanju udaindhu = broken damaged; erika eriyudhu eriyuthu = is on lit; anaikka anaikanum = switch off
podanum podradhu poda = put; eduthutu edukka edukkanum = take; aachu ayiduchu aagiduchu = ; vachu vechu vaikka = ; ethuku edhuku = why; aana = but
"""


def _read_meanings() -> dict[str, str]:
    out = {}
    for entry in _MEANINGS.replace("\n", ";").split(";"):
        left, _, right = entry.partition("=")
        for word in left.split():
            out[_key(word)] = right.strip()
    return out


MEANINGS = _read_meanings()
_ENDINGS = ("ukku", "kku", "ku", "ula", "la", "oda", "nga", "aana", "um", "na", "ah", "a", "u")
# English words whose spelling collides with a Tamil key.
_ENGLISH = frozenset(
    """the and for you are can how what when who why with my our is in on it to of a an at do does i me we not no yes ok go
    all name home house time open close help problem pay plan bill net wifi router speed price cost change move shift
    call person free new old month year day days week need want get back late fee give work working slow fast line
    internet connection cancel refund money discount office area shop kids children en la vela ena enna leave man men""".split()  # noqa: SIM905
) - {"en", "la", "vela", "ena", "enna"}


def _meaning(word: str) -> str | None:
    """The English meaning of a Tamil word in Latin letters, also with an ending: veetla -> house home."""
    if word in _ENGLISH:
        return None
    key = _key(word)
    if key in MEANINGS:
        return MEANINGS[key]
    for ending in _ENDINGS:
        base = key.removesuffix(_key(ending))
        if len(base) >= 3 and base != key:
            for form in (base, base + "u"):
                if MEANINGS.get(form):
                    return MEANINGS[form]
    return None


def detect(text: str, default: str = "en") -> str:
    counts: dict[str, int] = {}
    for char in text:
        if char.isalpha():
            script = script_of(char)
            counts[script] = counts.get(script, 0) + 1
    if not counts:
        return default
    # One Tamil word in an English sentence is enough to answer in Tamil only when it dominates.
    script = max(counts, key=lambda s: counts[s] * (1 if s == "latin" else 2))
    if script != "latin":
        return _BY_SCRIPT[script]
    found = [w for w in words(text) if w.isalpha()]
    tamil = sum(1 for w in found if _meaning(w) is not None)
    if tamil and tamil / len(found) >= 0.24:
        return "tl"
    if len(found) <= 2 and default == "tl":  # "ok", "Velachery": stay in the language of the chat
        return default
    return "en"


def english_meaning(text: str) -> str:
    """`refund epdi evlo naal aagum` -> `refund how how much days takes`."""
    out = []
    for word in words(text):
        meaning = _meaning(word)
        out.append(word if meaning is None else meaning)
    return " ".join(w for w in out if w)


# --- What people say besides questions -----------------------------------------------------------

_HELLO = (
    r"hi+|hello+|hey+|hai|good (?:morning|afternoon|evening)|vanakkam|vanakam|namaste|namaskaram|salam|"
    r"as?salamu? alaikum|வணக்கம்|ஹலோ|ஹாய்|नमस्ते|हैलो|हेलो|नमस्कार|مرحبا|مرحبًا|أهلا|اهلا|السلام عليكم|هلا"
)
_THANKS = (
    r"thanks?(?: you)?(?: so much| very much| a lot)?|thank u|thx|tnx|ty|nandri|romba nandri|super|great|perfect|"
    r"ok(?:ay)? thanks?(?: you)?|got it|நன்றி|மிக்க நன்றி|சரி நன்றி|धन्यवाद|शुक्रिया|شكرا|شكرًا|شكرا جزيلا"
)
_BYE = r"bye+(?: bye)?|good ?bye|see you|poitu varen|பை|அப்புறம் பார்க்கலாம்|अलविदा|مع السلامة|وداعا"
_WHO = (
    r"(?:who|what) are you|are you (?:a )?(?:robot|bot|human|real|person|ai).*|is this a (?:bot|robot|person).*|"
    r"(?:nee|neenga) (?:yaar|yaaru|bot ah|robot ah)|நீ(?:ங்கள்)? யார்|आप कौन हैं|तुम कौन हो|من أنت|من انت|هل أنت روبوت"
)
_PERSON = re.compile(
    r"\b(?:talk|speak|chat|connect|transfer|pass)\b.{0,24}\b(?:human|person|agent|someone|somebody|staff|representative|people)\b"
    r"|\b(?:real|live|actual) (?:human|person|agent)\b|\bhuman (?:please|agent)\b|\b(?:agent|human)$"
    r"|\b(?:aal|aalu|oruthar|person|agent|yaar\w*) ?(?:kitta|kooda|ku|oda)? pes\w+"
    r"|(?:ஆள்|ஆளிடம்|நபரிடம்|ஒருவரிடம்|மனிதரிடம்|அலுவலரிடம்).{0,12}பேச|(?:इंसान|व्यक्ति|एजेंट|किसी).{0,10}(?:से )?बात"
    r"|(?:أتحدث|اتحدث|التحدث|أتكلم|اتكلم|التكلم|أكلم).{0,12}(?:شخص|موظف|إنسان|انسان)",
    re.IGNORECASE,
)


def small_talk(text: str) -> str | None:
    """hello, thanks, bye, who: said without a question."""
    said = re.sub(r"[\s!.,?؟।🙂😊👍🙏❤️]+", " ", text.lower()).strip()
    if not said:
        return None
    for kind, pattern in (("hello", _HELLO), ("thanks", _THANKS), ("bye", _BYE), ("who", _WHO)):
        if re.fullmatch(rf"(?:{pattern})(?: (?:there|da|bro|sir|madam|team|anna|akka))?", said):
            return kind
    return None


def wants_person(text: str) -> bool:
    return _PERSON.search(text.strip().rstrip(" .!?")) is not None


# --- What Sanad says -----------------------------------------------------------------------------

PHRASES: dict[str, dict[str, str]] = {
    "en": {
        "quote": "This is written in {title}:",
        "quote_more": "And in {title}:",
        "team": "{name} was asked “{title}” and wrote:",
        "unknown": "I don't know. I looked through all {count} sources and found nothing that answers this.",
        "unknown_one": "I don't know. I looked through my source and found nothing that answers this.",
        "unknown_none": "I don't know anything yet: nobody has given me a source to read.",
        "closest": "The closest I found is about something else:",
        "disagree": "My sources do not agree on this, so please check before you rely on it:",
        "hello": "Hello! Ask me anything about {name}. I show you where my answers are written.",
        "thanks": "You're welcome!",
        "bye": "Goodbye, and thank you for your visit.",
        "who": "I am a program, not a person. I answer only from the documents of {name}, and I show you the place.",
        "person": "I'll ask a person to join this chat.",
        "person_away": "Nobody can join right now. Leave your email address, and a person will write to you.",
        "limit": "I have reached the limit for this month. Please contact {name} directly.",
        "error": "Something went wrong on my side. Please ask again.",
    },
    "ta": {
        "quote": "{title} என்பதில் இப்படி எழுதப்பட்டுள்ளது:",
        "quote_more": "{title} என்பதில்:",
        "team": "“{title}” என்ற கேள்விக்கு {name} தந்த பதில்:",
        "unknown": "எனக்குத் தெரியவில்லை. {count} ஆவணங்களையும் பார்த்தேன், இதற்கான பதில் எதிலும் இல்லை.",
        "unknown_one": "எனக்குத் தெரியவில்லை. என்னிடம் உள்ள ஆவணத்தில் இதற்கான பதில் இல்லை.",
        "unknown_none": "எனக்கு இன்னும் எதுவும் தெரியாது. படிக்க ஆவணம் எதுவும் தரப்படவில்லை.",
        "closest": "நெருக்கமாகக் கிடைத்தது வேறொன்றைப் பற்றியது:",
        "disagree": "இதில் என் ஆவணங்கள் ஒத்துப்போகவில்லை. நம்பும் முன் உறுதிப்படுத்திக் கொள்ளுங்கள்:",
        "hello": "வணக்கம்! {name} பற்றி எதையும் கேளுங்கள். பதில் எங்கே எழுதப்பட்டுள்ளது என்பதையும் காட்டுகிறேன்.",
        "thanks": "மகிழ்ச்சி! வேறு ஏதாவது வேண்டுமா?",
        "bye": "வந்ததற்கு நன்றி. மீண்டும் சந்திப்போம்.",
        "who": "நான் ஒரு கணினி நிரல், மனிதர் அல்ல. {name} ஆவணங்களில் இருந்து மட்டுமே பதில் சொல்கிறேன், அந்த இடத்தையும் காட்டுகிறேன்.",
        "person": "இந்த உரையாடலில் சேர ஒருவரை அழைக்கிறேன்.",
        "person_away": "இப்போது யாரும் இல்லை. உங்கள் மின்னஞ்சலைக் கொடுங்கள், ஒருவர் உங்களுக்கு எழுதுவார்.",
        "limit": "இந்த மாதத்திற்கான எல்லையை அடைந்துவிட்டேன். {name} நிறுவனத்தை நேரடியாகத் தொடர்பு கொள்ளுங்கள்.",
        "error": "என் பக்கம் ஏதோ தவறு நடந்தது. மீண்டும் கேளுங்கள்.",
    },
    "tl": {
        "quote": "{title}-la ippadi ezhudhi iruku:",
        "quote_more": "{title}-la:",
        "team": "“{title}” nu kettadhukku {name} kudutha badhil:",
        "unknown": "Enakku theriyala. {count} documents-um paathen, idhukku badhil edhulayum illa.",
        "unknown_one": "Enakku theriyala. En kitta irukura document-la idhukku badhil illa.",
        "unknown_none": "Enakku innum edhuvum theriyadhu. Padikka document edhuvum kudukkala.",
        "closest": "Kitta irukuradhu vera oru vishayam pathi:",
        "disagree": "Idhula en documents onnukkonnu othu pogala. Nambaradhukku munnadi check pannikonga:",
        "hello": "Vanakkam! {name} pathi enna venumnaalum kelunga. Badhil enga ezhudhi irukunu kaatuven.",
        "thanks": "Sandhosham! Vera edhavadhu venuma?",
        "bye": "Vandhadhukku nandri. Marubadiyum paakalam.",
        "who": "Naan oru program, manushan illa. {name} documents-la irundhu mattum dhaan badhil solren, andha idathaiyum kaatuven.",
        "person": "Indha chat-la sera oruthara koopiduren.",
        "person_away": "Ippo yaarum illa. Unga email kudunga, oruthar ungalukku ezhudhuvaanga.",
        "limit": "Indha maasathukku limit mudinjiduchu. {name}-a direct-ah contact pannunga.",
        "error": "En pakkam edho thappu nadandhuduchu. Marubadiyum kelunga.",
    },
    "hi": {
        "quote": "{title} में यह लिखा है:",
        "quote_more": "और {title} में:",
        "team": "“{title}” इस सवाल का {name} ने यह जवाब दिया है:",
        "unknown": "मुझे नहीं पता। मैंने सभी {count} दस्तावेज़ देखे, इसका जवाब किसी में नहीं है।",
        "unknown_one": "मुझे नहीं पता। मेरे दस्तावेज़ में इसका जवाब नहीं है।",
        "unknown_none": "मुझे अभी कुछ नहीं पता। मुझे पढ़ने के लिए कोई दस्तावेज़ नहीं दिया गया है।",
        "closest": "जो सबसे पास मिला, वह किसी और बात के बारे में है:",
        "disagree": "इस बारे में मेरे दस्तावेज़ एक जैसे नहीं हैं। भरोसा करने से पहले पक्का कर लें:",
        "hello": "नमस्ते! {name} के बारे में कुछ भी पूछें। मैं यह भी दिखाता हूँ कि जवाब कहाँ लिखा है।",
        "thanks": "खुशी हुई! और कुछ पूछना है?",
        "bye": "आने के लिए धन्यवाद। फिर मिलेंगे।",
        "who": "मैं एक प्रोग्राम हूँ, इंसान नहीं। मैं केवल {name} के दस्तावेज़ों से जवाब देता हूँ और वह जगह भी दिखाता हूँ।",
        "person": "मैं किसी व्यक्ति को इस चैट में बुलाता हूँ।",
        "person_away": "अभी कोई नहीं है। अपना ईमेल छोड़ दें, कोई आपको लिखेगा।",
        "limit": "इस महीने की सीमा पूरी हो गई है। कृपया {name} से सीधे संपर्क करें।",
        "error": "मेरी तरफ़ कुछ गड़बड़ हुई। कृपया फिर से पूछें।",
    },
    "ar": {
        "quote": "هذا ما كُتب في {title}:",
        "quote_more": "وفي {title}:",
        "team": "هذا جواب {name} عن سؤال «{title}»:",
        "unknown": "لا أعرف. بحثت في المصادر كلها ({count}) ولم أجد فيها جوابًا عن هذا.",
        "unknown_one": "لا أعرف. لا يوجد في المصدر الذي لديّ جواب عن هذا.",
        "unknown_none": "لا أعرف شيئًا بعد، فلم يعطني أحد مصدرًا أقرؤه.",
        "closest": "أقرب ما وجدته يتحدث عن أمر آخر:",
        "disagree": "مصادري غير متفقة في هذا الأمر، فتحقّق منه قبل أن تعتمد عليه:",
        "hello": "مرحبًا! اسألني ما تشاء عن {name}. وسأريك أين كُتب الجواب.",
        "thanks": "على الرحب والسعة! هل من سؤال آخر؟",
        "bye": "شكرًا لزيارتك، وإلى اللقاء.",
        "who": "أنا برنامج ولست إنسانًا. أجيب من وثائق {name} فقط، وأريك الموضع الذي أخذت منه الجواب.",
        "person": "سأطلب من أحد الموظفين أن ينضم إلى هذه المحادثة.",
        "person_away": "لا يوجد أحد الآن. اترك بريدك الإلكتروني وسيكتب إليك أحد الموظفين.",
        "limit": "بلغتُ الحد المسموح لهذا الشهر. يُرجى التواصل مع {name} مباشرة.",
        "error": "حدث خطأ من جهتي. يُرجى السؤال مرة أخرى.",
    },
}


def say(language: str, key: str, **values: object) -> str:
    return PHRASES.get(language, PHRASES["en"])[key].format(**values)

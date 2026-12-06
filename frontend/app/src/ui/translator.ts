// Translator mode on the phone screen (server message `translate`, backend aira_live/translate.py).
// Pure: the chip text a sighted helper reads ("Translator: Tamil ⇄ Hindi") and the sentence the screen reader
// says when the mode goes on or off (the arrow glyph is never given to a screen reader).
import type { Lang, TranslateChannel } from "@aira/contracts";

/** The two languages of the running translator mode: base codes ("ta", "hi"). */
export interface TranslatorState { owner: string; customer: string }

type S = Record<Lang, string>;

/** Language names as drawn on the chip, in the three label languages. Unknown codes are shown as they are. */
export const LANGUAGE_NAMES: Record<string, S> = {
  ta: { en: "Tamil", ta: "தமிழ்", hi: "तमिल" },
  hi: { en: "Hindi", ta: "ஹிந்தி", hi: "हिंदी" },
  en: { en: "English", ta: "ஆங்கிலம்", hi: "अंग्रेज़ी" },
  te: { en: "Telugu", ta: "தெலுங்கு", hi: "तेलुगु" },
  kn: { en: "Kannada", ta: "கன்னடம்", hi: "कन्नड़" },
  ml: { en: "Malayalam", ta: "மலையாளம்", hi: "मलयालम" },
  bn: { en: "Bengali", ta: "வங்காளம்", hi: "बंगाली" },
  mr: { en: "Marathi", ta: "மராத்தி", hi: "मराठी" },
  gu: { en: "Gujarati", ta: "குஜராத்தி", hi: "गुजराती" },
  pa: { en: "Punjabi", ta: "பஞ்சாபி", hi: "पंजाबी" },
  ur: { en: "Urdu", ta: "உருது", hi: "उर्दू" },
  ar: { en: "Arabic", ta: "அரபி", hi: "अरबी" },
  fr: { en: "French", ta: "பிரெஞ்சு", hi: "फ़्रेंच" },
  de: { en: "German", ta: "ஜெர்மன்", hi: "जर्मन" },
  es: { en: "Spanish", ta: "ஸ்பானிஷ்", hi: "स्पेनिश" },
  ja: { en: "Japanese", ta: "ஜப்பானீஸ்", hi: "जापानी" },
  zh: { en: "Chinese", ta: "சைனீஸ்", hi: "चीनी" },
};

export const TRANSLATOR: Record<"chip" | "on" | "off" | "forOwner" | "forCustomer", S> = {
  chip: { en: "Translator", ta: "மொழிபெயர்ப்பு", hi: "अनुवादक" },
  on: {
    en: "Translator mode on: {a} and {b}. Say stop translation, or long-press, to end it.",
    ta: "மொழிபெயர்ப்பு தொடங்கியது: {a}, {b}. நிறுத்த, மொழிபெயர்ப்பை நிறுத்து என்று சொல்லுங்கள் அல்லது அழுத்திப் பிடியுங்கள்.",
    hi: "अनुवादक चालू: {a} और {b}। बंद करने के लिए अनुवाद बंद करो कहें या दबाकर रखें।",
  },
  off: { en: "Translator mode off.", ta: "மொழிபெயர்ப்பு நின்றது.", hi: "अनुवादक बंद।" },
  // who a translated caption is for (the caption's speaker label while the mode is on)
  forOwner: { en: "For you", ta: "உங்களுக்கு", hi: "आपके लिए" },
  forCustomer: { en: "For the customer", ta: "வாடிக்கையாளருக்கு", hi: "ग्राहक के लिए" },
};

export function languageName(code: string, lang: Lang): string {
  return LANGUAGE_NAMES[code.toLowerCase().split("-")[0]]?.[lang] ?? code;
}

/** "Translator: Tamil ⇄ Hindi": the visible state, appended to the status chip. */
export function translatorChip(t: TranslatorState, lang: Lang): string {
  return `${TRANSLATOR.chip[lang]}: ${languageName(t.owner, lang)} ⇄ ${languageName(t.customer, lang)}`;
}

/** What the screen reader says when translator mode goes on or off. */
export function translatorAnnouncement(m: { on: boolean; owner: string; customer: string }, lang: Lang): string {
  if (!m.on) return TRANSLATOR.off[lang];
  return TRANSLATOR.on[lang].replace("{a}", languageName(m.owner, lang)).replace("{b}", languageName(m.customer, lang));
}

/** The label of a translated caption: who it is for. */
export function channelLabel(channel: TranslateChannel, lang: Lang): string {
  return (channel === "owner" ? TRANSLATOR.forOwner : TRANSLATOR.forCustomer)[lang];
}

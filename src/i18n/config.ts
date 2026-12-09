import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import LanguageDetector from "i18next-browser-languagedetector";
import { applyDirectionToDocument } from "../utils/rtl";
import { resolveLocale } from "./languages";
import LazyLocaleBackend from "./i18next-lazy-backend";

// In-memory cache for language (synchronous access)
let cachedLanguage: string | undefined;

// Initialize cache from storage on module load
if (typeof chrome !== "undefined" && chrome.storage) {
  chrome.storage.local.get(["language"], (result) => {
    if (result.language) {
      cachedLanguage = result.language;
      // If i18n is already initialized and language differs, update it
      if (i18n.isInitialized && result.language !== i18n.language) {
        i18n.changeLanguage(result.language);
      }
    }
  });
}

// Custom language detector that checks chrome.storage first
const chromeStorageDetector = {
  name: "chromeStorage",

  lookup(): string | undefined {
    return cachedLanguage ? resolveLocale(cachedLanguage) : undefined;
  },

  cacheUserLanguage(lng: string): void {
    cachedLanguage = lng;
    if (typeof chrome !== "undefined" && chrome.storage) {
      chrome.storage.local.set({ language: lng });
    }
  },
};

// Browser languages mapped to an existing locale file (nb -> no, zh-HK -> zh-TW, ...)
const resolvedNavigatorDetector = {
  name: "resolvedNavigator",

  lookup(): string | undefined {
    if (typeof navigator === "undefined") return undefined;
    const tags = navigator.languages?.length
      ? navigator.languages
      : [navigator.language];
    for (const tag of tags) {
      if (!tag) continue;
      const resolved = resolveLocale(tag);
      // Skip an unknown language if a later preference is supported
      if (resolved !== "en" || tag.toLowerCase().startsWith("en")) {
        return resolved;
      }
    }
    return undefined;
  },
};

const languageDetector = new LanguageDetector();
languageDetector.addDetector(chromeStorageDetector);
languageDetector.addDetector(resolvedNavigatorDetector);

i18n
  .use(LazyLocaleBackend)
  .use(languageDetector)
  .use(initReactI18next)
  .init({
    fallbackLng: "en",

    detection: {
      order: ["chromeStorage", "resolvedNavigator", "htmlTag"],
      caches: ["chromeStorage"],
    },

    interpolation: {
      escapeValue: false, // React already escapes values
    },

    react: {
      useSuspense: false,
    },
  });

// Set document.title from translations (<title data-i18n-title="app.title">)
const applyDocumentTitle = (): void => {
  if (typeof document === "undefined") return;
  const el = document.querySelector("title[data-i18n-title]");
  const key = el?.getAttribute("data-i18n-title");
  if (!key) return;
  const text = i18n.t(key);
  if (text && text !== key) document.title = text;
};

// Apply direction and title when language (or its resources) changes
i18n.on("languageChanged", (lng) => {
  applyDirectionToDocument(lng);
  applyDocumentTitle();
});
i18n.on("loaded", applyDocumentTitle);

// Apply direction on initial load
applyDirectionToDocument(i18n.language);
applyDocumentTitle();

export default i18n;

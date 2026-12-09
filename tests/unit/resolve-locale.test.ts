import { describe, it, expect } from "vitest";
import { resolveLocale, SUPPORTED_LOCALES } from "../../src/i18n/languages";

describe("resolveLocale", () => {
  const table: [string | null | undefined, string][] = [
    ["en", "en"],
    ["en-US", "en"],
    ["EN-gb", "en"],
    ["nb", "no"],
    ["nn", "no"],
    ["nb-NO", "no"],
    ["nn-NO", "no"],
    ["no", "no"],
    ["zh-HK", "zh-TW"],
    ["zh-MO", "zh-TW"],
    ["zh-TW", "zh-TW"],
    ["zh-Hant", "zh-TW"],
    ["zh-Hant-HK", "zh-TW"],
    ["zh-Hant-TW", "zh-TW"],
    ["zh", "zh-CN"],
    ["zh-CN", "zh-CN"],
    ["zh-Hans", "zh-CN"],
    ["zh-Hans-CN", "zh-CN"],
    ["zh-SG", "zh-CN"],
    ["pt", "pt"],
    ["pt-PT", "pt"],
    ["pt-BR", "pt-BR"],
    ["pt_br", "pt-BR"],
    ["de-AT", "de"],
    ["es-419", "es"],
    ["fr-CA", "fr"],
    ["iw", "he"],
    ["in", "id"],
    ["tl", "fil"],
    ["fil-PH", "fil"],
    ["xx", "en"],
    ["tlh", "en"],
    ["", "en"],
    [undefined, "en"],
    [null, "en"],
  ];
  it.each(table)("%s -> %s", (input, expected) => {
    expect(resolveLocale(input)).toBe(expected);
  });

  it("always returns a supported locale and never throws", () => {
    for (const t of ["zh-HK", "!!", "-", "a-b-c", "123", "sr-Latn-RS"]) {
      expect(SUPPORTED_LOCALES).toContain(resolveLocale(t));
    }
  });
});

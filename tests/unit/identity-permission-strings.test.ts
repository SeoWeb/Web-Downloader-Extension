/**
 * google-only-auth: the `identity` permission dialog strings.
 *
 * Every locale must:
 * - interpolate the real button labels into `permissions.identity.denied`
 *   (the retry path is "Continue with Google" → "Allow"), and
 * - never mention email/password sign-in anywhere in the identity block
 *   (password login was removed; 5.1.0.2 still told users to use it).
 */

import { readFileSync, readdirSync } from "fs";
import { join } from "path";
import i18next from "i18next";

const LOCALES_DIR = join(__dirname, "..", "..", "src", "i18n", "locales");
const locales = readdirSync(LOCALES_DIR)
  .filter((f) => f.endsWith(".json"))
  .map((f) => f.replace(/\.json$/, ""));

function load(locale: string) {
  return JSON.parse(
    readFileSync(join(LOCALES_DIR, `${locale}.json`), "utf8"),
  ) as {
    translation: {
      filter: { cloudContinueWithGoogle: string; cloudGoogleOnlyNote: string };
      permissions: { identity: Record<string, string> };
    };
  };
}

/** "password" (and "email") in the shipped languages. */
const FORBIDDEN =
  /password|e-?mail|passwort|mot de passe|contraseña|senha|parola|wachtwoord|hasło|heslo|jelszó|lozink|e-pošt|geslo|lösenord|adgangskode|passord|salasana|parool|slaptažod|parol|пароль|парола|лозинк|κωδικ|पासवर्ड|পাসওয়ার্ড|கடவுச்சொல்|รหัสผ่าน|mật khẩu|kata sandi|kata laluan|nenosiri|şifre|sifre|كلمة المرور|رمز عبور|پاس ورڈ|סיסמה|密码|密碼|パスワード|비밀번호|ईमेल|ইমেল|மின்னஞ்சல்|อีเมล|البريد|ایمیل|ای میل|אימייל|電子郵件|电子邮件|メール|이메일|почт|пошт|имейл|ηλεκτρονικ/i;

describe("identity permission strings", () => {
  it("has a full identity block in every locale", () => {
    const enKeys = Object.keys(load("en").translation.permissions.identity)
      .sort()
      .join(",");
    for (const locale of locales) {
      expect(
        Object.keys(load(locale).translation.permissions.identity)
          .sort()
          .join(","),
      ).toBe(enKeys);
    }
  });

  it.each(locales)(
    "%s: denied interpolates the real button labels",
    async (locale) => {
      const data = load(locale);
      const identity = data.translation.permissions.identity;
      expect(identity.denied).toContain("{{continueLabel}}");
      expect(identity.denied).toContain("{{allowLabel}}");

      const i18n = i18next.createInstance();
      await i18n.init({
        lng: locale,
        resources: { [locale]: data },
        interpolation: { escapeValue: false },
      });
      const text = i18n.t("permissions.identity.denied", {
        continueLabel: i18n.t("filter.cloudContinueWithGoogle"),
        allowLabel: i18n.t("permissions.identity.grant"),
      });
      expect(text).toContain(data.translation.filter.cloudContinueWithGoogle);
      expect(text).toContain(identity.grant);
      expect(text).not.toMatch(/\{\{|\}\}/);
    },
  );

  it.each(locales)("%s: identity block never mentions password/email", (l) => {
    for (const value of Object.values(
      load(l).translation.permissions.identity,
    )) {
      expect(value).not.toMatch(FORBIDDEN);
    }
  });

  // The sign-in screen's Google-only note must be translated: an English
  // fallback left by scripts/sync-locales.mjs fails here. No locale is
  // exempt (none legitimately shares the English sentence).
  it.each(locales.filter((l) => l !== "en"))(
    "%s: cloudGoogleOnlyNote is translated",
    (locale) => {
      const en = load("en").translation.filter.cloudGoogleOnlyNote;
      const note = load(locale).translation.filter.cloudGoogleOnlyNote;
      expect(note.trim().length).toBeGreaterThan(0);
      expect(note).not.toBe(en);
    },
  );
});

import { CHROME_WEB_STORE_SUPPORT_URL } from "@/components/marketing/site-json-ld";
import type { Metadata } from "next";
import Link from "next/link";

export const metadata: Metadata = {
  title: "Privacy Policy",
  description:
    "What PagePocket collects, where your archives are stored, the cookies the site uses, and how to get your data deleted.",
  alternates: {
    canonical: "https://pagepocket.app/privacy",
  },
  openGraph: {
    title: "Privacy Policy",
    description:
      "What PagePocket collects, where your archives are stored, the cookies the site uses, and how to get your data deleted.",
  },
  twitter: {
    card: "summary_large_image",
    title: "Privacy Policy",
    description:
      "What PagePocket collects, where your archives are stored, the cookies the site uses, and how to get your data deleted.",
  },
};

export default function PrivacyPage() {
  return (
    <section className="px-4 py-16">
      <div className="mx-auto max-w-3xl">
        <h1 className="text-3xl font-bold">Privacy Policy</h1>
        <p className="text-muted-foreground mt-2 text-sm">
          Last updated: 22 December 2026
        </p>

        <p className="text-muted-foreground mt-6 leading-relaxed">
          PagePocket is a browser extension and web app for saving your own copy
          of web pages. This page explains what data the service handles and
          why. The short version: we store what you need to use the product — an
          account, and the pages you save — and nothing else. There is no
          advertising tracking, and we do not use analytics cookies.
        </p>

        <h2 className="mt-10 mb-3 text-xl font-semibold">What we collect</h2>
        <ul className="text-muted-foreground list-outside list-disc space-y-2 pl-5 leading-relaxed">
          <li>
            <span className="text-foreground font-medium">Account data:</span>{" "}
            you sign in with your Google account. From Google we store your
            Google account ID, your email address and your name. We do not store
            your Google profile picture. We also store your plan (Free or Pro),
            when your account was created, and when you last signed in.
          </li>
          <li>
            <span className="text-foreground font-medium">
              Sign-in sessions:
            </span>{" "}
            when you sign in we issue a short-lived access token (valid for one
            hour) and a refresh token (valid for up to 30 days). We store
            refresh tokens only as cryptographic hashes. Signing out revokes all
            of your sessions.
          </li>
          <li>
            <span className="text-foreground font-medium">Archived pages:</span>{" "}
            the content and metadata of the pages you choose to save (URL,
            title, save time, size, a text preview, a thumbnail image, full page
            content, and a full-text search index).
          </li>
          <li>
            <span className="text-foreground font-medium">Library data:</span>{" "}
            your collections and tags, which pages belong to them, and any share
            links you create.
          </li>
          <li>
            <span className="text-foreground font-medium">Usage counters:</span>{" "}
            how many pages you saved this month and how much storage you use, so
            we can apply your plan&rsquo;s limits.
          </li>
        </ul>
        <p className="text-muted-foreground mt-4 leading-relaxed">
          We do not collect browsing history, behavioural profiles, or data from
          pages you visit without explicitly saving them. The extension only
          sends a page to PagePocket when you ask it to.
        </p>
        <p className="text-muted-foreground mt-4 leading-relaxed">
          Our servers use your IP address for rate limiting, which protects the
          service from abuse. These counters expire within minutes. Our services
          also keep operational logs, for example of sign-in and security
          events, for troubleshooting and security.
        </p>
        <p className="text-muted-foreground mt-4 leading-relaxed">
          Password sign-in is no longer available. Accounts created before
          Google sign-in became the only option may still hold an old password,
          stored only as a bcrypt hash. When such an account is migrated to
          Google sign-in, its password hash is deleted.
        </p>

        <h2 className="mt-10 mb-3 text-xl font-semibold">Google sign-in</h2>
        <p className="text-muted-foreground leading-relaxed">
          PagePocket asks Google only for the basic sign-in scopes{" "}
          <code>openid</code>, <code>email</code> and <code>profile</code>. We
          do not request access to your Gmail, Drive, contacts or any other
          Google data. Google must have verified your email address, or the
          sign-in is refused. In the browser extension, Chrome&rsquo;s{" "}
          <code>identity</code> permission is optional. The extension asks for
          it only when you choose &ldquo;Continue with Google&rdquo;, and uses
          it only to open Google&rsquo;s sign-in window. The extension keeps its
          sign-in tokens on your device, and it stores the long-lived refresh
          token encrypted.
        </p>

        <h2 className="mt-10 mb-3 text-xl font-semibold">
          Where your data is stored
        </h2>
        <p className="text-muted-foreground leading-relaxed">
          Archived page content and thumbnails are stored as objects in
          Cloudflare R2 object storage. Your account record, library data and
          search index are stored in a MySQL database on a server we rent from
          Contabo. That server sits behind Cloudflare, which carries traffic
          between your browser and PagePocket.
        </p>

        <h2 className="mt-10 mb-3 text-xl font-semibold">Cookies</h2>
        <p className="text-muted-foreground leading-relaxed">
          The site sets only the cookies needed to sign you in and keep you
          signed in: two authentication session cookies; a short-lived cookie
          (10 minutes) that secures the Google sign-in step; and a cookie that
          shows a one-time notice after sign-in and expires within two minutes.
          Signing out clears the session cookies. We do not use advertising or
          analytics cookies. The app also saves a few display preferences in
          your browser&rsquo;s local storage, such as light or dark theme and
          which collections are expanded. These preferences are never sent to
          our servers.
        </p>
        <p className="text-muted-foreground mt-4 leading-relaxed">
          The marketing pages may use Cloudflare Web Analytics, which counts
          page views in aggregate and sets no cookies. It is not used inside the
          app.
        </p>

        <h2 className="mt-10 mb-3 text-xl font-semibold">Email</h2>
        <p className="text-muted-foreground leading-relaxed">
          We may email you about your account, for example a security
          notification. If you email us at hello@pagepocket.app, or we write to
          you from that address, we store the message (sender, recipient,
          subject and body). We keep only the file names and sizes of
          attachments, not their contents. Email is delivered through
          Cloudflare&rsquo;s email service.
        </p>

        <h2 className="mt-10 mb-3 text-xl font-semibold">Third parties</h2>
        <p className="text-muted-foreground leading-relaxed">
          PagePocket uses a small number of service providers: Cloudflare for
          storage, delivery and email; Contabo for server hosting; and Google
          for sign-in. These providers process data on our behalf as
          infrastructure, not for their own purposes. We do not sell data, and
          we do not share it with advertisers or data brokers. The browser
          extension itself is distributed through the Chrome Web Store, which is
          subject to Google&rsquo;s own policies.
        </p>
        <p className="text-muted-foreground mt-4 leading-relaxed">
          If you create a public share link for a page, anyone who has the link
          can view that archived page until you revoke the link or it expires.
          We count how many times a share link is viewed.
        </p>

        <h2 className="mt-10 mb-3 text-xl font-semibold">
          What the browser extension uploads
        </h2>
        <p className="text-muted-foreground leading-relaxed">
          When you save a page with the PagePocket browser extension, the
          extension uploads the captured page HTML and its assets (images,
          stylesheets, fonts and similar files) to the PagePocket server, where
          they are processed and stored in your library. Assets from the same
          site as the page you save are fetched using your browser&rsquo;s
          cookies for that site, so content you are signed in to can be included
          in the archive. Nothing is captured or uploaded for pages you do not
          choose to save.
        </p>

        <h2 className="mt-10 mb-3 text-xl font-semibold">
          Retention and deletion
        </h2>
        <p className="text-muted-foreground leading-relaxed">
          Your archived pages are kept until you delete them. You can remove
          individual pages from your library in the app at any time. Deleting a
          page removes its stored content, thumbnail and search entry, and
          revokes its share links. Account deletion is not automated yet: if you
          want your account and all of its data permanently deleted, reach out
          through the Chrome Web Store support tab (see Contact below) and we
          will delete it for you. Deleted data can stay in our database backups
          for a limited time, until those backups are rotated out.
        </p>

        <h2 className="mt-10 mb-3 text-xl font-semibold">Contact</h2>
        <p className="text-muted-foreground leading-relaxed">
          For any privacy question or request — including data deletion —
          contact us through the{" "}
          <Link
            href={CHROME_WEB_STORE_SUPPORT_URL}
            className="text-primary hover:underline"
            target="_blank"
            rel="noopener noreferrer"
          >
            Chrome Web Store support tab
          </Link>
          .
        </p>
      </div>
    </section>
  );
}

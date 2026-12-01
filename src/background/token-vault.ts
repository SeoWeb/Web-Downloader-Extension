/**
 * Token vault — at-rest encryption for the keep-signed-in refresh token.
 *
 * Why not `chrome.storage.local.setAccessLevel({accessLevel:
 * "TRUSTED_CONTEXTS"})`? Chrome implements `setAccessLevel` only for
 * `storage.session`; on `storage.local` the call is rejected ("This
 * StorageArea is not available for setting access level") even though
 * @types/chrome declares it on every StorageArea. `storage.local` therefore
 * stays readable from content-script contexts, which run inside web pages.
 *
 * Instead the refresh token is persisted as AES-GCM ciphertext. The key is a
 * NON-EXTRACTABLE `CryptoKey` kept in the extension origin's IndexedDB:
 * content scripts run in the page's origin and cannot open the extension's
 * IndexedDB, and even trusted extension code cannot export the raw key
 * bytes. A content-script reader of storage.local only ever sees ciphertext.
 *
 * Fail-closed: when the vault is unavailable (no IndexedDB / WebCrypto, or
 * the key was lost) `encryptSecret` / `decryptSecret` return null and the
 * caller must NOT fall back to plaintext persistence.
 */

/** On-disk envelope for an encrypted secret (base64 fields). */
export interface EncryptedSecret {
  v: 1;
  iv: string;
  ct: string;
}

const DB_NAME = "pagepocket-token-vault";
const STORE_NAME = "keys";
const KEY_ID = "refresh-token-key-v1";
/** Binds ciphertext to its purpose (AES-GCM additional authenticated data). */
const AAD = new TextEncoder().encode("pagepocket:refresh-token:v1");

type KeyProvider = () => Promise<CryptoKey | null>;

function idbRequest<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function openVaultDb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DB_NAME, 1);
    request.onupgradeneeded = () => {
      if (!request.result.objectStoreNames.contains(STORE_NAME)) {
        request.result.createObjectStore(STORE_NAME);
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

/** Default provider: load-or-create the non-extractable key in IndexedDB. */
async function indexedDbKeyProvider(): Promise<CryptoKey | null> {
  if (typeof indexedDB === "undefined" || !globalThis.crypto?.subtle) {
    return null;
  }
  const db = await openVaultDb();
  try {
    const readTx = db.transaction(STORE_NAME, "readonly");
    const existing = await idbRequest<CryptoKey | undefined>(
      readTx.objectStore(STORE_NAME).get(KEY_ID),
    );
    if (existing) return existing;

    // generateKey is async, so it cannot run inside an IDB transaction
    // (which would auto-commit). Generate first, then get-or-put atomically.
    const fresh = await crypto.subtle.generateKey(
      { name: "AES-GCM", length: 256 },
      false, // non-extractable
      ["encrypt", "decrypt"],
    );
    const writeTx = db.transaction(STORE_NAME, "readwrite");
    const store = writeTx.objectStore(STORE_NAME);
    const raced = await idbRequest<CryptoKey | undefined>(store.get(KEY_ID));
    if (raced) return raced;
    await idbRequest(store.put(fresh, KEY_ID));
    return fresh;
  } finally {
    db.close();
  }
}

let keyProvider: KeyProvider = indexedDbKeyProvider;
let keyPromise: Promise<CryptoKey | null> | null = null;

async function getKey(): Promise<CryptoKey | null> {
  if (!keyPromise) {
    keyPromise = keyProvider().catch((err) => {
      console.warn("[TokenVault] key unavailable:", err);
      keyPromise = null; // allow a later retry
      return null;
    });
  }
  return keyPromise;
}

function toBase64(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

function fromBase64(text: string): Uint8Array<ArrayBuffer> {
  const binary = atob(text);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

/** Whether a stored value looks like an {@link EncryptedSecret}. */
export function isEncryptedSecret(value: unknown): value is EncryptedSecret {
  const v = value as Partial<EncryptedSecret> | null;
  return (
    !!v &&
    typeof v === "object" &&
    v.v === 1 &&
    typeof v.iv === "string" &&
    typeof v.ct === "string"
  );
}

/** Encrypt a secret; null when the vault is unavailable (fail closed). */
export async function encryptSecret(
  plaintext: string,
): Promise<EncryptedSecret | null> {
  const key = await getKey();
  if (!key) return null;
  try {
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const ct = await crypto.subtle.encrypt(
      { name: "AES-GCM", iv, additionalData: AAD },
      key,
      new TextEncoder().encode(plaintext),
    );
    return { v: 1, iv: toBase64(iv), ct: toBase64(new Uint8Array(ct)) };
  } catch (err) {
    console.warn("[TokenVault] encrypt failed:", err);
    return null;
  }
}

/** Decrypt a secret; null when unavailable, tampered, or the key changed. */
export async function decryptSecret(
  secret: EncryptedSecret,
): Promise<string | null> {
  const key = await getKey();
  if (!key) return null;
  try {
    const plain = await crypto.subtle.decrypt(
      { name: "AES-GCM", iv: fromBase64(secret.iv), additionalData: AAD },
      key,
      fromBase64(secret.ct),
    );
    return new TextDecoder().decode(plain);
  } catch {
    return null;
  }
}

/** Test hook: swap the key provider (null restores the IndexedDB default). */
export function __setTokenVaultKeyProviderForTests(
  provider: KeyProvider | null,
): void {
  keyProvider = provider ?? indexedDbKeyProvider;
  keyPromise = null;
}

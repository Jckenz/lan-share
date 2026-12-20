import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { webcrypto } from "node:crypto";

const directJs = await readFile(new URL("../web/direct/direct.js", import.meta.url), "utf8");

function readConstant(name) {
  const match = new RegExp(
    "\\bvar\\s+" + name + "\\s*=\\s*([0-9]+(?:\\s*\\*\\s*[0-9]+)*)\\s*;"
  ).exec(directJs);
  assert.ok(match, `could not find ${name} in direct.js`);
  return match[1].split("*").map((part) => Number(part.trim())).reduce((a, b) => a * b, 1);
}

const ENC_CHUNK = readConstant("ENC_CHUNK");
const ENC_TAG = readConstant("ENC_TAG");
const PUT_GROUP = readConstant("PUT_GROUP");
assert.equal(ENC_CHUNK, 1024 * 1024, "test requires the production 1 MiB encryption chunk");

const plain = Buffer.alloc(10 * ENC_CHUNK + 12345);
for (let i = 0; i < plain.length; i++) {
  plain[i] = (i * 31 + (i >>> 8)) & 255;
}

const rawKey = webcrypto.getRandomValues(new Uint8Array(32));
const prefix = webcrypto.getRandomValues(new Uint8Array(4));
const key = await webcrypto.subtle.importKey("raw", rawKey, "AES-GCM", false, ["encrypt", "decrypt"]);
const pieces = Math.ceil(plain.length / ENC_CHUNK);
const unit = ENC_CHUNK + ENC_TAG;

function pieceIv(index) {
  const iv = new Uint8Array(12);
  iv.set(prefix);
  let value = index;
  for (let i = 11; i >= 4; i--) {
    iv[i] = value & 255;
    value = Math.floor(value / 256);
  }
  return iv;
}

async function encryptPiece(index) {
  const start = index * ENC_CHUNK;
  const end = Math.min(plain.length, start + ENC_CHUNK);
  const encrypted = await webcrypto.subtle.encrypt(
    { name: "AES-GCM", iv: pieceIv(index) },
    key,
    plain.subarray(start, end)
  );
  return Buffer.from(encrypted);
}

const originalPieces = [];
for (let i = 0; i < pieces; i++) {
  originalPieces.push(await encryptPiece(i));
}
const originalCipher = Buffer.concat(originalPieces);

let storedCipher = Buffer.alloc(0);
function appendAt(offset, bytes) {
  assert.equal(offset, storedCipher.length, "server append offset must equal state.have");
  storedCipher = Buffer.concat([storedCipher, bytes]);
}

// Two complete PUT groups, followed by a PUT that ends 37 bytes into the next AES-GCM block.
for (let start = 0; start < 2 * PUT_GROUP; start += PUT_GROUP) {
  const group = await Promise.all(
    Array.from({ length: Math.min(PUT_GROUP, pieces - start) }, (_, i) => encryptPiece(start + i))
  );
  appendAt(storedCipher.length, Buffer.concat(group));
}

const interruptedStart = 2 * PUT_GROUP;
const interruptedGroup = await Promise.all(
  Array.from(
    { length: Math.min(PUT_GROUP, pieces - interruptedStart) },
    (_, i) => encryptPiece(interruptedStart + i)
  )
);
const interruptedPayload = Buffer.concat(interruptedGroup);
const bytesIntoBlock = 37;
const stateHave = storedCipher.length + unit + bytesIntoBlock;
appendAt(storedCipher.length, interruptedPayload.subarray(0, unit + bytesIntoBlock));

assert.equal(stateHave, 9 * unit + bytesIntoBlock, "state.have crosses two PUT groups and lands inside a block");
assert.deepEqual(storedCipher, originalCipher.subarray(0, stateHave), "persisted tail must be the exact ciphertext prefix");

// Mirrors direct.js: derive the encryption piece and byte skip from the server's raw ciphertext offset.
const resumePiece = Math.floor(stateHave / unit);
const pieceOffset = resumePiece * unit;
const skipBytes = stateHave - pieceOffset;
assert.equal(resumePiece, 2 * PUT_GROUP + 1);
assert.equal(skipBytes, bytesIntoBlock);

const resumeCount = Math.min(PUT_GROUP, pieces - resumePiece);
const rebuiltGroup = Buffer.concat(
  await Promise.all(Array.from({ length: resumeCount }, (_, i) => encryptPiece(resumePiece + i)))
);
assert.deepEqual(
  rebuiltGroup,
  originalCipher.subarray(pieceOffset, pieceOffset + rebuiltGroup.length),
  "re-encrypting with the same key and piece IV must reproduce identical ciphertext"
);
appendAt(stateHave, rebuiltGroup.subarray(skipBytes));
assert.deepEqual(storedCipher, originalCipher, "resume must append once without gaps, overlap, or duplication");
assert.throws(() => appendAt(stateHave, rebuiltGroup.subarray(skipBytes)), /state\.have/);

const decryptedPieces = [];
for (let i = 0; i < pieces; i++) {
  const start = i * unit;
  const end = start + originalPieces[i].length;
  decryptedPieces.push(
    Buffer.from(
      await webcrypto.subtle.decrypt(
        { name: "AES-GCM", iv: pieceIv(i) },
        key,
        storedCipher.subarray(start, end)
      )
    )
  );
}
assert.deepEqual(Buffer.concat(decryptedPieces), plain, "reassembled ciphertext must decrypt to the original file");

console.log(
  `PASS partial AES-GCM retry: ${pieces} pieces, ${PUT_GROUP}-piece PUT groups, ` +
  `state.have=${stateHave}, final cipher=${storedCipher.length}; plaintext verified`
);

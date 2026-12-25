
/* Pure-JS X25519, SHA-256, HMAC, HKDF, AES-256-GCM for non-secure HTTP LAN origins.
   Used only when window.isSecureContext is false or crypto.subtle is unavailable.
   Interoperates with Python cryptography AESGCM / X25519 / HKDF-SHA256. */
(function (root) {
  function sha256(bytes) {
    const K = new Uint32Array([
      0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
      0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
      0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
      0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
      0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
      0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
      0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
      0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
    ]);
    let h0=0x6a09e667,h1=0xbb67ae85,h2=0x3c6ef372,h3=0xa54ff53a,h4=0x510e527f,h5=0x9b05688c,h6=0x1f83d9ab,h7=0x5be0cd19;
    const l = bytes.length;
    const bitLen = l * 8;
    const withPad = ((l + 9 + 63) >> 6) << 6;
    const m = new Uint8Array(withPad);
    m.set(bytes);
    m[l] = 0x80;
    const dv = new DataView(m.buffer);
    dv.setUint32(withPad - 4, bitLen >>> 0);
    dv.setUint32(withPad - 8, Math.floor(bitLen / 0x100000000));
    const w = new Uint32Array(64);
    const rotr = (x, n) => (x >>> n) | (x << (32 - n));
    for (let off = 0; off < withPad; off += 64) {
      for (let i = 0; i < 16; i++) w[i] = dv.getUint32(off + i * 4);
      for (let i = 16; i < 64; i++) {
        const s0 = rotr(w[i-15],7) ^ rotr(w[i-15],18) ^ (w[i-15] >>> 3);
        const s1 = rotr(w[i-2],17) ^ rotr(w[i-2],19) ^ (w[i-2] >>> 10);
        w[i] = (w[i-16] + s0 + w[i-7] + s1) >>> 0;
      }
      let a=h0,b=h1,c=h2,d=h3,e=h4,f=h5,g=h6,h=h7;
      for (let i = 0; i < 64; i++) {
        const S1 = rotr(e,6) ^ rotr(e,11) ^ rotr(e,25);
        const ch = (e & f) ^ (~e & g);
        const t1 = (h + S1 + ch + K[i] + w[i]) >>> 0;
        const S0 = rotr(a,2) ^ rotr(a,13) ^ rotr(a,22);
        const maj = (a & b) ^ (a & c) ^ (b & c);
        const t2 = (S0 + maj) >>> 0;
        h=g; g=f; f=e; e=(d + t1) >>> 0; d=c; c=b; b=a; a=(t1 + t2) >>> 0;
      }
      h0=(h0+a)>>>0; h1=(h1+b)>>>0; h2=(h2+c)>>>0; h3=(h3+d)>>>0;
      h4=(h4+e)>>>0; h5=(h5+f)>>>0; h6=(h6+g)>>>0; h7=(h7+h)>>>0;
    }
    const out = new Uint8Array(32);
    const od = new DataView(out.buffer);
    [h0,h1,h2,h3,h4,h5,h6,h7].forEach((v,i)=>od.setUint32(i*4, v));
    return out;
  }

  function hmacSha256(key, msg) {
    if (key.length > 64) key = sha256(key);
    const k = new Uint8Array(64);
    k.set(key);
    const ipad = new Uint8Array(64), opad = new Uint8Array(64);
    for (let i = 0; i < 64; i++) { ipad[i] = k[i] ^ 0x36; opad[i] = k[i] ^ 0x5c; }
    const inner = new Uint8Array(64 + msg.length);
    inner.set(ipad); inner.set(msg, 64);
    const ih = sha256(inner);
    const outer = new Uint8Array(64 + 32);
    outer.set(opad); outer.set(ih, 64);
    return sha256(outer);
  }

  function hkdfSha256(ikm, salt, info, length) {
    if (!salt || salt.length === 0) salt = new Uint8Array(32);
    const prk = hmacSha256(salt, ikm);
    const out = new Uint8Array(length);
    let t = new Uint8Array(0);
    let pos = 0, counter = 1;
    while (pos < length) {
      const buf = new Uint8Array(t.length + info.length + 1);
      buf.set(t); buf.set(info, t.length); buf[buf.length - 1] = counter;
      t = hmacSha256(prk, buf);
      out.set(t.subarray(0, Math.min(t.length, length - pos)), pos);
      pos += t.length;
      counter++;
    }
    return out;
  }

  // X25519 Montgomery ladder, RFC 7748
  const P = (1n << 255n) - 19n;
  function mod(a) { a %= P; return a < 0n ? a + P : a; }
  function powMod(b, e) {
    let r = 1n; b = mod(b);
    while (e > 0n) { if (e & 1n) r = (r * b) % P; b = (b * b) % P; e >>= 1n; }
    return r;
  }
  function leToBig(b) {
    let x = 0n;
    for (let i = b.length - 1; i >= 0; i--) x = (x << 8n) | BigInt(b[i]);
    return x;
  }
  function bigToLe(x) {
    const out = new Uint8Array(32);
    for (let i = 0; i < 32; i++) { out[i] = Number(x & 255n); x >>= 8n; }
    return out;
  }
  function x25519(scalar, uBytes) {
    const k = new Uint8Array(scalar);
    k[0] &= 248; k[31] = (k[31] & 127) | 64;
    const kInt = leToBig(k);
    let u = leToBig(uBytes) & ((1n << 255n) - 1n);
    const x1 = u;
    let x2 = 1n, z2 = 0n, x3 = u, z3 = 1n, swap = 0n;
    for (let t = 254; t >= 0; t--) {
      const kt = (kInt >> BigInt(t)) & 1n;
      swap ^= kt;
      if (swap) { [x2, x3] = [x3, x2]; [z2, z3] = [z3, z2]; }
      swap = kt;
      const A = mod(x2 + z2), AA = mod(A * A);
      const B = mod(x2 - z2), BB = mod(B * B);
      const E = mod(AA - BB);
      const C = mod(x3 + z3), D = mod(x3 - z3);
      const DA = mod(D * A), CB = mod(C * B);
      x3 = mod((DA + CB) * (DA + CB));
      z3 = mod(x1 * mod((DA - CB) * (DA - CB)));
      x2 = mod(AA * BB);
      z2 = mod(E * mod(AA + 121665n * E));
    }
    if (swap) { [x2, x3] = [x3, x2]; [z2, z3] = [z3, z2]; }
    return bigToLe(mod(x2 * powMod(z2, P - 2n)));
  }
  function x25519Generate() {
    const priv = new Uint8Array(32);
    crypto.getRandomValues(priv);
    const base = new Uint8Array(32); base[0] = 9;
    return { priv, pub: x25519(priv, base) };
  }

  // AES-256
  const SBOX = new Uint8Array(256);
  (function initSbox() {
    const p = new Uint8Array(256), inv = new Uint8Array(256);
    let x = 1;
    for (let i = 0; i < 256; i++) {
      p[i] = x;
      // multiply by 3
      let hi = x & 0x80;
      x = ((x << 1) ^ (hi ? 0x1b : 0)) & 0xff;
      x ^= p[i];
    }
    // simpler: compute sbox via inverse
    const log = new Uint8Array(256), exp = new Uint8Array(256);
    let v = 1;
    for (let i = 0; i < 255; i++) { exp[i] = v; log[v] = i; v ^= (v << 1) ^ (v & 0x80 ? 0x11b : 0); v &= 0xff; }
    SBOX[0] = 0x63;
    for (let i = 1; i < 256; i++) {
      let invb = exp[(255 - log[i]) % 255];
      let s = invb;
      s ^= (invb << 1) | (invb >>> 7);
      s ^= (invb << 2) | (invb >>> 6);
      s ^= (invb << 3) | (invb >>> 5);
      s ^= (invb << 4) | (invb >>> 4);
      SBOX[i] = (s ^ 0x63) & 0xff;
    }
  })();

  function xtime(a) { return ((a << 1) ^ ((a & 0x80) ? 0x1b : 0)) & 0xff; }

  function aes256Expand(key) {
    const Nk = 8, Nr = 14;
    const w = new Uint8Array(16 * (Nr + 1));
    w.set(key);
    let rcon = 1;
    const bytes = 16 * (Nr + 1);
    for (let i = 32; i < bytes; i += 4) {
      let t0 = w[i-4], t1 = w[i-3], t2 = w[i-2], t3 = w[i-1];
      if (i % 32 === 0) {
        const tmp = t0;
        t0 = SBOX[t1] ^ rcon; t1 = SBOX[t2]; t2 = SBOX[t3]; t3 = SBOX[tmp];
        rcon = xtime(rcon);
      } else if (i % 32 === 16) {
        t0 = SBOX[t0]; t1 = SBOX[t1]; t2 = SBOX[t2]; t3 = SBOX[t3];
      }
      w[i] = w[i-32] ^ t0;
      w[i+1] = w[i-31] ^ t1;
      w[i+2] = w[i-30] ^ t2;
      w[i+3] = w[i-29] ^ t3;
    }
    return w;
  }

  function aesEncryptBlock(rk, input) {
    const s = new Uint8Array(input);
    const Nr = 14;
    for (let i = 0; i < 16; i++) s[i] ^= rk[i];
    for (let round = 1; round <= Nr; round++) {
      for (let i = 0; i < 16; i++) s[i] = SBOX[s[i]];
      // shift rows
      let t = s[1]; s[1] = s[5]; s[5] = s[9]; s[9] = s[13]; s[13] = t;
      t = s[2]; s[2] = s[10]; s[10] = t; t = s[6]; s[6] = s[14]; s[14] = t;
      t = s[15]; s[15] = s[11]; s[11] = s[7]; s[7] = s[3]; s[3] = t;
      if (round !== Nr) {
        for (let c = 0; c < 4; c++) {
          const i = c * 4;
          const a0=s[i], a1=s[i+1], a2=s[i+2], a3=s[i+3];
          s[i]   = xtime(a0) ^ xtime(a1) ^ a1 ^ a2 ^ a3;
          s[i+1] = a0 ^ xtime(a1) ^ xtime(a2) ^ a2 ^ a3;
          s[i+2] = a0 ^ a1 ^ xtime(a2) ^ xtime(a3) ^ a3;
          s[i+3] = xtime(a0) ^ a0 ^ a1 ^ a2 ^ xtime(a3);
        }
      }
      for (let i = 0; i < 16; i++) s[i] ^= rk[round * 16 + i];
    }
    return s;
  }

  function gmul(x, y) {
    // x, y 16-byte big-endian blocks
    const z = new Uint8Array(16);
    const v = new Uint8Array(y);
    for (let i = 0; i < 128; i++) {
      if ((x[i >> 3] >> (7 - (i & 7))) & 1) {
        for (let j = 0; j < 16; j++) z[j] ^= v[j];
      }
      const lsb = v[15] & 1;
      for (let j = 15; j > 0; j--) v[j] = (v[j] >>> 1) | ((v[j-1] & 1) << 7);
      v[0] >>>= 1;
      if (lsb) v[0] ^= 0xe1;
    }
    return z;
  }

  function ghash(h, aad, ct) {
    let y = new Uint8Array(16);
    function absorb(data) {
      for (let off = 0; off < data.length; off += 16) {
        const block = new Uint8Array(16);
        block.set(data.subarray(off, Math.min(off + 16, data.length)));
        for (let i = 0; i < 16; i++) y[i] ^= block[i];
        y = gmul(y, h);
      }
    }
    absorb(aad);
    absorb(ct);
    const len = new Uint8Array(16);
    const dv = new DataView(len.buffer);
    dv.setUint32(4, aad.length * 8);
    dv.setUint32(12, ct.length * 8);
    for (let i = 0; i < 16; i++) y[i] ^= len[i];
    return gmul(y, h);
  }

  function inc32(block) {
    const b = new Uint8Array(block);
    for (let i = 15; i >= 12; i--) { b[i] = (b[i] + 1) & 0xff; if (b[i] !== 0) break; }
    return b;
  }

  function gctr(rk, icb, data) {
    const out = new Uint8Array(data.length);
    let cb = new Uint8Array(icb);
    for (let off = 0; off < data.length; off += 16) {
      const ks = aesEncryptBlock(rk, cb);
      const n = Math.min(16, data.length - off);
      for (let i = 0; i < n; i++) out[off + i] = data[off + i] ^ ks[i];
      cb = inc32(cb);
    }
    return out;
  }

  function aesGcmEncrypt(key, nonce, plain, aad) {
    const rk = aes256Expand(key);
    const h = aesEncryptBlock(rk, new Uint8Array(16));
    const j0 = new Uint8Array(16);
    j0.set(nonce); j0[15] = 1;
    const ct = gctr(rk, inc32(j0), plain);
    const s = ghash(h, aad, ct);
    const tagMask = aesEncryptBlock(rk, j0);
    const out = new Uint8Array(ct.length + 16);
    out.set(ct);
    for (let i = 0; i < 16; i++) out[ct.length + i] = s[i] ^ tagMask[i];
    return out;
  }

  function aesGcmDecrypt(key, nonce, data, aad) {
    if (data.length < 16) throw new Error("short ciphertext");
    const ct = data.subarray(0, data.length - 16);
    const tag = data.subarray(data.length - 16);
    const rk = aes256Expand(key);
    const h = aesEncryptBlock(rk, new Uint8Array(16));
    const j0 = new Uint8Array(16);
    j0.set(nonce); j0[15] = 1;
    const s = ghash(h, aad, ct);
    const tagMask = aesEncryptBlock(rk, j0);
    let diff = 0;
    for (let i = 0; i < 16; i++) diff |= (s[i] ^ tagMask[i] ^ tag[i]);
    if (diff !== 0) throw new Error("AES-GCM authentication failed");
    return gctr(rk, inc32(j0), ct);
  }

  root.SiosPureCrypto = {
    sha256, hmacSha256, hkdfSha256, x25519, x25519Generate, aesGcmEncrypt, aesGcmDecrypt
  };
})(typeof window !== "undefined" ? window : globalThis);

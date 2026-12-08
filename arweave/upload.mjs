#!/usr/bin/env node
// ShotFarm Arweave helper.
//
// Uploads one file as a signed Arweave transaction. The wallet JWK is read from the
// environment variable named by --wallet-env; it is never written to disk by this
// script, never put in argv and never printed.
//
//   node upload.mjs <file> --gateway <url> [--wallet-env NAME]   tags JSON on stdin
//   node upload.mjs --address [--wallet-env NAME]               prints the wallet's address
//   node upload.mjs --genkey                                    prints a throwaway JWK
//   node upload.mjs --mint <address> <winston> --gateway <url>  local gateway only
//   node upload.mjs --mine [n] --gateway <url>                  local gateway only
//
// stdout is always one line of JSON. Errors go to stderr with exit code 1.
// Uploads refuse any non-localhost gateway unless SHOTFARM_ARWEAVE_ALLOW_MAINNET=1.
import fs from "node:fs";
import process from "node:process";
import Arweave from "arweave";

const USAGE = `usage:
  node upload.mjs <file> --gateway <url> [--wallet-env NAME]   (tags JSON on stdin)
  node upload.mjs --address [--wallet-env NAME]
  node upload.mjs --genkey
  node upload.mjs --mint <address> <winston> --gateway <url>   (local gateway only)
  node upload.mjs --mine [blocks] --gateway <url>              (local gateway only)`;

function fail(message) {
  console.error(message);
  process.exit(1);
}

function parseArgs(argv) {
  const opts = { positional: [] };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--gateway") opts.gateway = argv[++i];
    else if (arg === "--wallet-env") opts.walletEnv = argv[++i];
    else if (arg === "--mint") opts.mint = { address: argv[++i], winston: argv[++i] };
    else if (arg === "--mine") {
      // Optional block count; leave it at 1 when the next token is a flag.
      opts.mine = 1;
      const next = argv[i + 1];
      if (next && !next.startsWith("--")) {
        opts.mine = Number(next);
        i++;
      }
    } else if (arg === "--genkey") opts.genkey = true;
    else if (arg === "--address") opts.address = true;
    else if (arg === "--help" || arg === "-h") opts.help = true;
    else if (arg.startsWith("--")) fail(`unknown option ${arg}\n${USAGE}`);
    else opts.positional.push(arg);
  }
  return opts;
}

function readStdin() {
  try {
    return fs.readFileSync(0, "utf8");
  } catch {
    return "";
  }
}

function initArweave(gateway) {
  if (!gateway) fail(`--gateway is required\n${USAGE}`);
  let url;
  try {
    url = new URL(gateway);
  } catch {
    fail(`invalid gateway URL: ${gateway}`);
  }
  const config = {
    host: url.hostname,
    protocol: url.protocol.replace(":", ""),
    port: url.port || (url.protocol === "https:" ? "443" : "80"),
    timeout: 600000,
    logging: false,
  };
  return Arweave.init(config);
}

function assertLocal(gateway, what) {
  const host = new URL(gateway).hostname;
  if (!["127.0.0.1", "localhost", "::1", "[::1]"].includes(host)) {
    fail(`${what} only works against a local gateway (ArLocal), got host ${host}`);
  }
}

// Uploads cost AR and can never be deleted, so they are local-only by default.
function assertUploadAllowed(gateway) {
  const allowed = String(process.env.SHOTFARM_ARWEAVE_ALLOW_MAINNET || "").trim().toLowerCase();
  if (["1", "true", "yes"].includes(allowed)) return;
  assertLocal(gateway, "upload");
}

function readWallet(walletEnv) {
  const rawKey = process.env[walletEnv];
  if (!rawKey) fail(`wallet JWK is not set in environment variable ${walletEnv}`);
  let jwk;
  try {
    jwk = JSON.parse(rawKey);
  } catch {
    fail(`environment variable ${walletEnv} does not contain valid JWK JSON`);
  }
  if (!jwk || typeof jwk !== "object" || !jwk.kty || !jwk.n) {
    fail(`environment variable ${walletEnv} does not look like an RSA JWK`);
  }
  return jwk;
}

async function address(opts) {
  const walletEnv = opts.walletEnv || "SHOTFARM_ARWEAVE_JWK";
  const jwk = readWallet(walletEnv);
  const arweave = Arweave.init({});
  const addr = await arweave.wallets.jwkToAddress(jwk);
  process.stdout.write(JSON.stringify({ address: addr }) + "\n");
}

async function genkey() {
  // Throwaway key for tests/ArLocal. It has no value and never leaves this process.
  const arweave = Arweave.init({});
  const jwk = await arweave.wallets.generate();
  process.stdout.write(JSON.stringify(jwk) + "\n");
}

async function mint(gateway, { address, winston }) {
  assertLocal(gateway, "--mint");
  if (!address || !winston) fail("--mint needs <address> <winston>");
  const url = `${gateway.replace(/\/+$/, "")}/mint/${encodeURIComponent(address)}/${encodeURIComponent(winston)}`;
  const res = await fetch(url);
  const body = await res.text();
  if (!res.ok) fail(`mint failed: ${res.status} ${body.slice(0, 500)}`);
  process.stdout.write(JSON.stringify({ minted: address, winston, body: body.slice(0, 200) }) + "\n");
}

async function mine(gateway, blocks) {
  assertLocal(gateway, "--mine");
  const base = gateway.replace(/\/+$/, "");
  const url = blocks && blocks > 1 ? `${base}/mine/${blocks}` : `${base}/mine`;
  const res = await fetch(url);
  const body = await res.text();
  if (!res.ok) fail(`mine failed: ${res.status} ${body.slice(0, 500)}`);
  process.stdout.write(JSON.stringify({ mined: blocks && blocks > 1 ? blocks : 1 }) + "\n");
}

async function upload(opts) {
  const file = opts.positional[0];
  if (!file) fail(`missing file path\n${USAGE}`);
  if (!opts.gateway) fail(`--gateway is required\n${USAGE}`);
  assertUploadAllowed(opts.gateway);
  const walletEnv = opts.walletEnv || "SHOTFARM_ARWEAVE_JWK";
  const jwk = readWallet(walletEnv);

  let payload = {};
  const stdin = readStdin();
  if (stdin.trim()) {
    try {
      payload = JSON.parse(stdin);
    } catch {
      fail("stdin is not valid JSON (expected {\"tags\": [{\"name\": ..., \"value\": ...}]})");
    }
  }
  const tags = Array.isArray(payload.tags) ? payload.tags : [];
  for (const tag of tags) {
    if (!tag || typeof tag.name !== "string" || typeof tag.value !== "string") {
      fail("every tag needs string name and value");
    }
  }

  const data = fs.readFileSync(file);
  const arweave = initArweave(opts.gateway);
  const tx = await arweave.createTransaction({ data }, jwk);
  for (const tag of tags) tx.addTag(tag.name, tag.value);
  await arweave.transactions.sign(tx, jwk);

  // Chunked uploader: works for a few bytes and for files of tens of MB alike.
  const uploader = await arweave.transactions.getUploader(tx);
  while (!uploader.isComplete) {
    await uploader.uploadChunk();
  }
  process.stdout.write(JSON.stringify({ id: tx.id, size: data.byteLength }) + "\n");
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  if (opts.help) {
    process.stdout.write(USAGE + "\n");
    return;
  }
  if (opts.genkey) return genkey();
  if (opts.address) return address(opts);
  if (opts.mint) return mint(opts.gateway, opts.mint);
  if (opts.mine !== undefined && opts.positional.length === 0) return mine(opts.gateway, opts.mine);
  return upload(opts);
}

main().catch((error) => {
  // Keep the message short and free of key material: only error names/messages.
  fail(`error: ${error && error.message ? error.message : String(error)}`);
});

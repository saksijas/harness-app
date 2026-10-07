// Writes the PWA icons (public/icons/icon-192.png, icon-512.png): a dark
// square with three switch bars. Pure Node (zlib), no image tooling needed.
// Run once with `pnpm run icons` and commit the PNGs.
import { mkdirSync, writeFileSync } from "node:fs";
import { crc32, deflateSync } from "node:zlib";

const BG = [15, 17, 21];
const BAR = [122, 162, 255];
const KNOB = [231, 233, 238];

function pixel(x, y, size) {
  const u = x / size;
  const v = y / size;
  for (const [row, knob] of [[0.3, 0.68], [0.5, 0.32], [0.7, 0.6]]) {
    if (Math.abs(v - row) < 0.045 && u > 0.2 && u < 0.8) {
      return Math.hypot(u - knob, v - row) < 0.07 ? KNOB : BAR;
    }
    if (Math.hypot(u - knob, v - row) < 0.07) return KNOB;
  }
  return BG;
}

function chunk(type, data) {
  const head = Buffer.alloc(8);
  head.writeUInt32BE(data.length, 0);
  head.write(type, 4, "ascii");
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(Buffer.concat([head.subarray(4), data])), 0);
  return Buffer.concat([head, data, crc]);
}

function png(size) {
  const rows = [];
  for (let y = 0; y < size; y++) {
    const row = Buffer.alloc(1 + size * 3); // filter byte 0, then RGB
    for (let x = 0; x < size; x++) row.set(pixel(x, y, size), 1 + x * 3);
    rows.push(row);
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0);
  ihdr.writeUInt32BE(size, 4);
  ihdr.set([8, 2, 0, 0, 0], 8); // 8-bit RGB, no interlace
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk("IHDR", ihdr),
    chunk("IDAT", deflateSync(Buffer.concat(rows))),
    chunk("IEND", Buffer.alloc(0)),
  ]);
}

const dir = new URL("../public/icons/", import.meta.url);
mkdirSync(dir, { recursive: true });
for (const size of [192, 512]) writeFileSync(new URL(`icon-${size}.png`, dir), png(size));
console.log("wrote public/icons/icon-192.png and icon-512.png");

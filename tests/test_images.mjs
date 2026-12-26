import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { realpathSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { transform } from "../app/image_preprocessing/images.mjs";

const cli = process.env.PI_CLI || spawnSync("which", ["pi"], { encoding: "utf8" }).stdout?.trim();

test("tiny images preserve pixel boundaries, aspect ratio and original bytes", { skip: !cli }, () => {
    const photon = createRequire(realpathSync(cli))("@silvia-odwyer/photon-node");
    for (const [w, h] of [[16, 16], [8, 16], [1, 1], [16, 32], [64, 64]]) {
        const pixels = Uint8Array.from({ length: 4 * w * h }, (_, i) => (i % 4 === 3 ? 255 : i % 251));
        const source = new photon.PhotonImage(pixels, w, h);
        const data = Buffer.from(source.get_bytes()).toString("base64");
        const result = transform(data, 512, photon);
        assert.equal(Buffer.from(source.get_bytes()).toString("base64"), data);
        source.free();
        if (w * h >= 512) {
            assert.equal(result, null);
            continue;
        }
        const target = photon.PhotonImage.new_from_byteslice(Buffer.from(result, "base64"));
        const factor = Math.ceil(Math.sqrt(512 / (w * h)));
        assert.equal(target.get_width(), w * factor);
        assert.equal(target.get_height(), h * factor);
        const out = target.get_raw_pixels();
        for (let i = 0; i < out.length; i++) {
            const x = Math.floor(i / 4) % (w * factor);
            const y = Math.floor(i / (4 * w * factor));
            assert.equal(out[i], pixels[4 * (Math.floor(y / factor) * w + Math.floor(x / factor)) + i % 4]);
        }
        target.free();
    }
});

// Use the same Photon WASM package as Pi. Never write the image or its path.
import { createRequire } from "node:module";
import { realpathSync, readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

export function transform(data, minimum, photon) {
    // Avoid decoding full-size renders, including PNGs with very large headers.
    const bytes = Buffer.from(data, "base64");
    if (bytes.length >= 24 && bytes.toString("ascii", 1, 4) === "PNG" &&
        bytes.readUInt32BE(16) * bytes.readUInt32BE(20) >= minimum) return null;
    const source = photon.PhotonImage.new_from_byteslice(bytes);
    let scaled;
    try {
        const w = source.get_width(), h = source.get_height();
        if (!w || !h || w * h >= minimum) return null;
        const factor = Math.ceil(Math.sqrt(minimum / (w * h)));
        scaled = photon.resize(source, w * factor, h * factor, photon.SamplingFilter.Nearest);
        return Buffer.from(scaled.get_bytes()).toString("base64");
    } finally {
        scaled?.free();
        source.free();
    }
}

function engine() {
    return createRequire(realpathSync(process.env.BENCHMARK_PI_CLI || "/opt/competition/pi-cli.js"))("@silvia-odwyer/photon-node");
}

export default function register(pi) {
    const minimum = Number(process.env.BENCHMARK_MIN_IMAGE_PIXELS);
    const photon = engine();
    pi.on("context", ({ messages }) => {
        for (const message of messages) {
            if (!Array.isArray(message.content)) continue;
            for (const part of message.content) {
                if (part.type !== "image" || !part.data) continue;
                // Pi supplies a detached context for each request, including tool results.
                try {
                    const scaled = transform(part.data, minimum, photon);
                    if (scaled) Object.assign(part, { data: scaled, mimeType: "image/png" });
                } catch {
                    console.warn("Benchmark image could not be decoded. Keeping the original.");
                }
            }
        }
        return { messages };
    });
}

// The Vibe adapter uses stdin so no image data appears in argv or on disk.
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
    const result = transform(readFileSync(0, "utf8"), Number(process.env.BENCHMARK_MIN_IMAGE_PIXELS), engine());
    process.stdout.write(result || "");
}

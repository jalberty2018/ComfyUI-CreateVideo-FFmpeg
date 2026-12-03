import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("./web/encrypted.js", import.meta.url), "utf8")
    .replace(/^import .*;\r?\n/gm, "").replace(/^export /gm, "");

function fixture(fail = false) {
    let extension;
    const calls = [], clicks = [], revoked = [];
    class Element {
        children = []; style = {};
        append(...items) { this.children.push(...items); }
        replaceChildren(...items) { this.children = items; }
        querySelectorAll() { return []; }
        click() { clicks.push(this.download); }
    }
    const context = vm.createContext({
        app: { registerExtension(value) { extension = value; } },
        api: { async fetchApi(path, options) {
            calls.push({ path, options });
            return { ok: !fail, blob: async () => ({ bytes: "video" }), text: async () => "Transfer failed" };
        } },
        console, URLSearchParams,
        URL: { createObjectURL: () => "blob:video", revokeObjectURL: (url) => revoked.push(url) },
        document: { createElement: () => new Element() },
    });
    vm.runInContext(source, context);
    class Node { addDOMWidget() { return {}; } }
    extension.beforeRegisterNodeDef(Node, { name: "SaveVideoPreviewSwitchEncrypt" });
    const node = new Node(); node.onNodeCreated();
    return { node, calls, clicks, revoked };
}
const result = (hide, auto) => ({ ffmpeg_encrypted: [{ file: "lsvideo/token", filename: "video.mp4" }],
    ffmpeg_hide_preview: [hide], ffmpeg_auto_download: [auto] });

test("auto download receives Blob before ACK and never uses normal /view", async () => {
    const f = fixture(); f.node.onExecuted(result(true, true));
    await new Promise(setImmediate);
    assert.deepEqual(f.calls.map(c => c.path), [
        "/external_ffmpeg/encrypted/view?file=lsvideo%2Ftoken",
        "/external_ffmpeg/encrypted/ack?file=lsvideo%2Ftoken",
    ]);
    assert.equal(f.calls[0].options.cache, "no-store");
    assert.equal(f.calls[1].options.method, "POST");
    assert.deepEqual(f.clicks, ["video.mp4"]);
    f.node.onRemoved(); assert.deepEqual(f.revoked, ["blob:video"]);
});

test("hidden manual download waits for a click; preview does not auto-download", async () => {
    const f = fixture(); f.node.onExecuted(result(true, false));
    assert.equal(f.calls.length, 0);
    f.node._encryptedVideoPanel.children[0].children[0].onclick();
    await new Promise(setImmediate);
    assert.deepEqual(f.clicks, ["video.mp4"]);
    const g = fixture(); g.node.onExecuted(result(false, false));
    await new Promise(setImmediate);
    assert.equal(g.calls.length, 2);
    assert.equal(g.clicks.length, 0);
    assert.equal(g.node._encryptedVideoPanel.children[0].children[1].src, "blob:video");
});

test("failed transfer retains ciphertext and exposes retry", async () => {
    const f = fixture(true); f.node.onExecuted(result(false, false));
    await new Promise(setImmediate);
    assert.equal(f.calls.length, 1);
    const [button, status] = f.node._encryptedVideoPanel.children[0].children;
    assert.equal(button.disabled, false);
    assert.match(status.textContent, /Transfer failed/);
    assert.equal(f.clicks.length, 0);
});

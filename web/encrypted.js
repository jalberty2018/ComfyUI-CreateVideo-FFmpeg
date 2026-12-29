import { app } from "../../../scripts/app.js";
import { api } from "../../../scripts/api.js";

export async function receiveVideo(entry) {
    const response = await api.fetchApi(`/external_ffmpeg/encrypted/view?${new URLSearchParams({ file: entry.file })}`, { cache: "no-store" });
    if (!response.ok) throw new Error(await response.text());
    return response.blob();
}

export async function acknowledgeVideo(entry) {
    const response = await api.fetchApi(`/external_ffmpeg/encrypted/ack?${new URLSearchParams({ file: entry.file })}`, { method: "POST" });
    if (!response.ok) throw new Error("Server cleanup deferred until expiry");
}

function clear(node) {
    node._encryptedVideoGeneration = (node._encryptedVideoGeneration || 0) + 1;
    for (const video of node._encryptedVideoPanel?.querySelectorAll("video") || []) {
        video.pause(); video.removeAttribute("src"); video.load();
    }
    for (const url of node._encryptedVideoUrls || []) URL.revokeObjectURL(url);
    node._encryptedVideoUrls = [];
    node._encryptedVideoPanel?.replaceChildren();
}

app.registerExtension({
    name: "ExternalFFmpeg.Encrypt",
    beforeRegisterNodeDef(nodeType, nodeData) {
        const combined = ["CreateSaveVideoExternalFFmpegEncrypt", "CreateSaveVideoRTXExternalFFmpegEncrypt"].includes(nodeData.name);
        if (!combined && nodeData.name !== "PreviewVideoExternalFFmpegEncrypt") return;
        const created = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            created?.apply(this, arguments);
            this._encryptedVideoPanel = document.createElement("div");
            this._encryptedVideoPanel.style.cssText = "display:flex;flex-direction:column;width:100%;height:100%;min-width:0;min-height:0;overflow:hidden";
            this._encryptedVideoUrls = [];
            this.addDOMWidget("encrypted_video", "video", this._encryptedVideoPanel, {
                serialize: false,
                getMinHeight: () => this._encryptedVideoHidden ? 44 : 120,
                getHeight: () => this._encryptedVideoHidden ? 44 : "100%",
            });
        };
        const executed = nodeType.prototype.onExecuted;
        nodeType.prototype.onExecuted = function (message) {
            executed?.apply(this, arguments);
            clear(this);
            const generation = this._encryptedVideoGeneration;
            const hidePanelPreview = message.ffmpeg_hide_preview?.[0] ?? false;
            const automatic = message.ffmpeg_auto_download?.[0] === true;
            this._encryptedVideoHidden = hidePanelPreview;
            const minimum = this.computeSize?.() || [340, hidePanelPreview ? 200 : 460];
            this.setSize?.([Math.max(this.size?.[0] || 0, minimum[0]), Math.max(this.size?.[1] || 0, minimum[1])]);
            this.setDirtyCanvas?.(true, true);
            for (const entry of message.ffmpeg_encrypted || []) {
                const hidden = combined ? entry.download_only === true : hidePanelPreview;
                const autoDownload = automatic && (!combined || entry.download_only === true);
                const row = document.createElement("div");
                row.style.cssText = `display:flex;flex:${hidden ? "0 0 44px" : "1"};flex-direction:column;min-width:0;min-height:0`;
                const button = document.createElement("button");
                button.textContent = hidden ? "Download video" : "Retry preview";
                const status = document.createElement("span");
                row.append(button, status); this._encryptedVideoPanel.append(row);
                let ready = false;
                const receive = async (download) => {
                    button.disabled = true;
                    try {
                        const blob = await receiveVideo(entry);
                        if (this._encryptedVideoGeneration !== generation) return;
                        const url = URL.createObjectURL(blob);
                        this._encryptedVideoUrls.push(url);
                        const link = document.createElement("a"); link.href = url;
                        link.download = entry.filename; link.textContent = `Download ${entry.filename}`;
                        row.replaceChildren(...(hidden ? [link] : []));
                        if (!hidden) {
                            const video = document.createElement("video");
                            video.controls = true; video.loop = true; video.muted = true; video.playsInline = true;
                            video.setAttribute("controlsList", "nodownload");
                            video.oncontextmenu = (event) => event.preventDefault();
                            video.style.cssText = "display:block;width:100%;height:100%;min-width:0;min-height:0;object-fit:contain";
                            video.src = url;
                            row.append(video);
                        }
                        ready = true;
                        if (download) link.click();
                        // Receipt is confirmed only after the complete Blob exists in the browser.
                        await acknowledgeVideo(entry);
                    } catch (error) {
                        if (!ready) { status.textContent = ` ${error.message}`; button.disabled = false; }
                        else console.warn(error.message);
                    }
                };
                button.onclick = () => { void receive(hidden); };
                if (autoDownload || !hidden) void receive(autoDownload);
            }
        };
        const removed = nodeType.prototype.onRemoved;
        nodeType.prototype.onRemoved = function () {
            clear(this);
            removed?.apply(this, arguments);
        };
    },
});

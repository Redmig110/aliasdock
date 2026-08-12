"use strict";

const BLOCKED_TAGS = new Set([
  "APPLET",
  "AUDIO",
  "BASE",
  "BUTTON",
  "CANVAS",
  "DIALOG",
  "EMBED",
  "FORM",
  "FRAME",
  "FRAMESET",
  "IFRAME",
  "INPUT",
  "LINK",
  "MARQUEE",
  "MATH",
  "META",
  "NOSCRIPT",
  "OBJECT",
  "OPTION",
  "SCRIPT",
  "SELECT",
  "SOURCE",
  "SVG",
  "TEMPLATE",
  "TEXTAREA",
  "TRACK",
  "VIDEO",
]);
const DATA_IMAGE_RE = /^data:image\/(?:gif|jpe?g|png|webp);base64,[a-z0-9+/=\s]+$/i;
const IMAGE_PROXY_RE = /^\/api\/messages\/[1-9]\d*\/image(?:\?account=(?:default|[0-9a-f]{16}))?$/;

function normalizeLink(value) {
  const candidate = String(value || "").trim();
  if (!candidate) {
    return "";
  }
  try {
    const url = new URL(candidate);
    return ["http:", "https:", "mailto:"].includes(url.protocol) ? url.href : "";
  } catch (_error) {
    return "";
  }
}

function normalizeImageSource(value) {
  const candidate = String(value || "").trim();
  if (!candidate) {
    return null;
  }
  if (DATA_IMAGE_RE.test(candidate)) {
    return { kind: "embedded", value: candidate.replace(/\s+/g, "") };
  }
  try {
    const url = new URL(candidate.startsWith("//") ? `https:${candidate}` : candidate);
    if (url.protocol === "https:") {
      return { kind: "remote", value: url.href };
    }
  } catch (_error) {
    return null;
  }
  return null;
}

function normalizeImageProxyBase(value) {
  const candidate = String(value || "").trim();
  return IMAGE_PROXY_RE.test(candidate) ? candidate : "";
}

function proxyRemoteImage(source, imageProxyBase) {
  const separator = imageProxyBase.includes("?") ? "&" : "?";
  return `${imageProxyBase}${separator}url=${encodeURIComponent(source.value)}`;
}

function imageDimension(element, name) {
  const attribute = element.getAttribute(name);
  const direct = /^\s*(\d+(?:\.\d+)?)\s*(?:px)?\s*$/i.exec(attribute || "");
  if (direct) {
    return Number(direct[1]);
  }
  const style = element.getAttribute("style") || "";
  const styled = new RegExp(`(?:^|;)\\s*${name}\\s*:\\s*(\\d+(?:\\.\\d+)?)\\s*(?:px)?(?:;|$)`, "i")
    .exec(style);
  return styled ? Number(styled[1]) : null;
}

function isTrackingPixel(element) {
  const width = imageDimension(element, "width");
  const height = imageDimension(element, "height");
  return width !== null && height !== null && width <= 1 && height <= 1;
}

function sanitizeCss(value) {
  const css = String(value || "")
    .replace(/@import\s+(?:url\s*\([^)]*\)|[^;]+);?/gi, "")
    .replace(/url\s*\([^)]*\)/gi, "none")
    .replace(/expression\s*\([^)]*\)/gi, "")
    .replace(/(?:behavior|-moz-binding)\s*:[^;}]+;?/gi, "");
  return /javascript\s*:/i.test(css) ? "" : css;
}

function sanitizeHtml(
  value,
  { allowRemoteImages = false, imageProxyBase = "" } = {},
) {
  const template = document.createElement("template");
  template.innerHTML = String(value || "");
  const normalizedImageProxyBase = normalizeImageProxyBase(imageProxyBase);
  const remoteImagesEnabled = allowRemoteImages && Boolean(normalizedImageProxyBase);
  const imageStats = { blockedRemoteImageCount: 0, remoteImageCount: 0 };
  const styles = Array.from(template.content.querySelectorAll("style"))
    .map((style) => sanitizeCss(style.textContent))
    .filter(Boolean);
  template.content.querySelectorAll("style").forEach((style) => style.remove());
  template.content.querySelectorAll(Array.from(BLOCKED_TAGS, (tag) => tag.toLowerCase()).join(","))
    .forEach((element) => element.remove());

  template.content.querySelectorAll("*").forEach((element) => {
    Array.from(element.attributes).forEach((attribute) => {
      const name = attribute.name.toLowerCase();
      if (
        name.startsWith("on")
        || [
          "action",
          "formaction",
          "integrity",
          "ping",
          "poster",
          "srcdoc",
          "srcset",
        ].includes(name)
      ) {
        element.removeAttribute(attribute.name);
      }
    });

    if (element.hasAttribute("background")) {
      const source = normalizeImageSource(element.getAttribute("background"));
      if (source?.kind === "remote") {
        imageStats.remoteImageCount += 1;
      }
      if (source?.kind === "embedded") {
        element.setAttribute("background", source.value);
      } else if (source?.kind === "remote" && remoteImagesEnabled) {
        element.setAttribute(
          "background",
          proxyRemoteImage(source, normalizedImageProxyBase),
        );
      } else {
        if (source?.kind === "remote") {
          imageStats.blockedRemoteImageCount += 1;
        }
        element.removeAttribute("background");
      }
    }

    if (element.hasAttribute("style")) {
      const style = sanitizeCss(element.getAttribute("style"));
      if (style) {
        element.setAttribute("style", style);
      } else {
        element.removeAttribute("style");
      }
    }

    if (element.tagName === "A") {
      const href = normalizeLink(element.getAttribute("href"));
      Array.from(element.attributes).forEach((attribute) => {
        if (["href", "style", "class", "id", "title", "lang", "dir"].includes(attribute.name.toLowerCase())) {
          return;
        }
        element.removeAttribute(attribute.name);
      });
      if (href) {
        element.setAttribute("href", href);
        element.setAttribute("target", "_blank");
        element.setAttribute("rel", "noopener noreferrer");
      } else {
        element.removeAttribute("href");
      }
    } else if (element.hasAttribute("href")) {
      element.removeAttribute("href");
    }

    if (element.tagName === "IMG") {
      const source = normalizeImageSource(element.getAttribute("src"));
      if (source?.kind === "remote" && isTrackingPixel(element)) {
        element.remove();
        return;
      }
      if (source?.kind === "remote") {
        imageStats.remoteImageCount += 1;
      }
      if (source?.kind === "embedded") {
        element.setAttribute("src", source.value);
      } else if (source?.kind === "remote" && remoteImagesEnabled) {
        element.setAttribute(
          "src",
          proxyRemoteImage(source, normalizedImageProxyBase),
        );
      } else {
        if (source?.kind === "remote") {
          imageStats.blockedRemoteImageCount += 1;
        }
        element.removeAttribute("src");
      }
    } else if (element.hasAttribute("src")) {
      element.removeAttribute("src");
    }
  });

  const emailStyles = styles.length ? `<style>${styles.join("\n")}</style>` : "";
  const imagePolicy = remoteImagesEnabled ? "data: 'self'" : "data:";
  const html = `<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src ${imagePolicy}; style-src 'unsafe-inline'; font-src data:; base-uri 'none'; form-action 'none'">
    <style>
      html { color-scheme: light; background: #fff; }
      body { box-sizing: border-box; max-width: 100%; margin: 0; padding: 16px; overflow-wrap: anywhere; background: #fff; color: #1f2933; font: 14px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
      img { max-width: 100%; height: auto; }
      img:not([src]) { display: none !important; }
      table { max-width: 100%; }
      pre { max-width: 100%; overflow: auto; white-space: pre-wrap; }
      a { color: #2167c5; }
    </style>
    ${emailStyles}
    <style>
      @media (max-width: 600px) {
        html, body { width: auto !important; min-width: 0 !important; }
        body { padding: 12px !important; overflow-x: auto !important; }
        body * { box-sizing: border-box !important; min-width: 0 !important; max-width: 100% !important; white-space: normal !important; overflow-wrap: anywhere !important; word-break: break-word !important; }
        table { width: 100% !important; min-width: 0 !important; max-width: 100% !important; }
      }
    </style>
  </head>
  <body>${template.innerHTML}</body>
</html>`;
  return { ...imageStats, html };
}

window.addEventListener("message", (event) => {
  if (
    event.source !== window.parent
    || event.data?.type !== "ic-veilmail:render-message"
    || typeof event.data.html !== "string"
  ) {
    return;
  }
  const result = sanitizeHtml(event.data.html, {
    allowRemoteImages: event.data.allowRemoteImages === true,
    imageProxyBase: event.data.imageProxyBase,
  });
  window.parent.postMessage(
    {
      type: "ic-veilmail:viewer-rendered",
      blockedRemoteImageCount: result.blockedRemoteImageCount,
      remoteImageCount: result.remoteImageCount,
      renderKey: typeof event.data.renderKey === "string" ? event.data.renderKey : "",
    },
    "*",
  );
  document.open();
  document.write(result.html);
  document.close();
});

window.parent.postMessage({ type: "ic-veilmail:viewer-ready" }, "*");

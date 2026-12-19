// build.py supplies "archives" from the public release manifest. Only local
// index entries can select an archive and a byte range. No user headers,
// query strings, cookies or request bodies are sent to the release service.
async function readAsset(env, url, path) {
  const asset = await env.ASSETS.fetch(new URL(path, url).href);
  if (!asset.ok) return null;
  return asset.json();
}

async function lesson(env, url, book, name) {
  const lessons = await readAsset(env, url, "/data/books/" + book + "/lessons.json");
  if (!lessons || !Object.hasOwn(lessons, name)) return new Response(null, {status: 404});
  return new Response(lessons[name], {
    headers: {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-cache"},
  });
}

function responseRange(request, data, size, headers) {
  const head = request.method === "HEAD";
  let first = 0, last = size - 1;
  const validator = request.headers.get("If-Range");
  const range = request.headers.get("Range");
  const useRange = range && (!validator || validator === headers.get("ETag"));
  if (useRange) {
    const match = /^bytes=(\d*)-(\d*)$/i.exec(range);
    if (match) {
      first = match[1] ? Number(match[1]) : Math.max(0, size - Number(match[2]));
      if (match[1] && match[2]) last = Math.min(last, Number(match[2]));
    }
    if (!match || first > last) {
      headers.set("Content-Range", "bytes */" + size);
      return new Response(null, {status: 416, headers});
    }
    headers.set("Content-Range", "bytes " + first + "-" + last + "/" + size);
  }
  headers.set("Content-Length", last - first + 1);
  const body = head ? null : data.subarray(first, last + 1);
  return new Response(body, {status: useRange ? 206 : 200, headers});
}

async function fromRelease(name, offset, size, expected) {
  const end = offset + size - 1;
  const read = () => fetch(archives[name], {
    headers: {"Range": "bytes=" + offset + "-" + end, "Accept-Encoding": "identity"},
    redirect: "follow",
    signal: AbortSignal.timeout(10000),
  });
  // Retry one transient connection or gateway failure. Never accept a whole
  // archive in response to a range request, or cache unverified bytes.
  let response = await read().catch(() => null);
  if (!response || response.status >= 500) {
    await response?.body?.cancel();
    response = await read();
  }
  const returned = response.headers.get("Content-Range") || "";
  if (response.status !== 206 || !returned.startsWith("bytes " + offset + "-" + end + "/")) {
    await response.body?.cancel();
    throw Error("Unexpected release response " + response.status + " for " + name);
  }
  const data = new Uint8Array(await response.arrayBuffer());
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", data));
  const hex = Array.from(hash, b => b.toString(16).padStart(2, "0")).join("");
  if (data.length !== size || hex !== expected) throw Error("Release checksum mismatch: " + name);
  return data;
}

const types = {mp3: "audio/mpeg", opus: "audio/ogg", jpg: "image/jpeg", json: "application/json"};
async function media(request, env, ctx, url) {
  const path = url.pathname;
  const audio = /^\/audio\/[\da-f]{2}\/([\da-f]{3})/.exec(path);
  const key = audio ? String(parseInt(audio[1], 16) % 2048) : path.split("/")[1];
  if (key === "audio") return new Response(null, {status: 404});
  const index = await readAsset(env, url, "/release-index/" + key + ".json");
  if (!index || !Object.hasOwn(index, path)) return new Response(null, {status: 404});
  const [archive, offset, size, digest] = index[path];
  const headers = new Headers({
    "Content-Type": types[path.split(".").pop()] || "application/octet-stream",
    "Accept-Ranges": "bytes",
    "Cache-Control": "public, max-age=86400",
    ETag: '"' + digest + '"',
  });
  if (request.headers.get("If-None-Match") === headers.get("ETag")) {
    return new Response(null, {status: 304, headers});
  }
  if (request.method === "HEAD") return responseRange(request, null, size, headers);

  // Cache the verified full file by content so different renderers, playback
  // ranges, old aliases and new releases can share the same bytes safely.
  const cache = caches.default;
  const cacheKey = new Request(new URL("/.media-cache/" + digest, url));
  const hit = await cache.match(cacheKey);
  let data;
  if (hit) {
    data = new Uint8Array(await hit.arrayBuffer());
  } else {
    data = await fromRelease(archive, offset, size, digest);
    ctx.waitUntil(cache.put(cacheKey, new Response(data, {
      headers: {"Cache-Control": "public, max-age=31536000"},
    })));
  }
  return responseRange(request, data, size, headers);
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (!["HEAD", "GET"].includes(request.method)) {
      return new Response(null, {status: 405, headers: {Allow: "GET, HEAD"}});
    }
    const match = /^\/data\/books\/([\w-]+)\/lessons\/([\w-]+\.json)$/.exec(url.pathname);
    if (match) return lesson(env, url, match[1], match[2]);
    if (!/^\/(audio|story-images|textbook-pages)\//.test(url.pathname)) {
      return env.ASSETS.fetch(request);
    }
    try {
      return await media(request, env, ctx, url);
    } catch (error) {
      console.error("Media unavailable", error.message);
      return new Response(null, {status: 502, headers: {"Cache-Control": "no-store"}});
    }
  },
};

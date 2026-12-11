/* Offline rendering of Discord content and rich embeds. Input never becomes executable HTML. */
const DiscordPreview = (() => {
  const esc = (value) =>
    String(value ?? "").replace(
      /[&<>"']/g,
      (c) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#39;",
        })[c],
    );
  function date(value, style) {
    const d = new Date(value);
    if (!Number.isFinite(d.getTime())) return "";
    const options =
      style === "t" || style === "T"
        ? { timeStyle: style === "t" ? "short" : "medium" }
        : style === "d" || style === "D"
          ? { dateStyle: "medium" }
          : { dateStyle: "medium", timeStyle: "short" };
    return esc(d.toLocaleString("en-GB", options));
  }
  function rich(value) {
    const tokens =
      /(\x60{3}[\s\S]*?\x60{3}|\x60[^\x60\n]+\x60|\*\*[^*\n]+\*\*|__[^_\n]+__|\*[^*\n]+\*|\[[^\]\n]+\]\(https?:\/\/[^\s)]+\)|<(?:@!?|@&|#)\d+>|<t:\d+(?::[tTdDfFR])?>|<a?:[\w-]+:\d+>|@everyone|@here)/g;
    return String(value ?? "")
      .split(tokens)
      .map((s, i) => {
        if (!(i % 2)) return esc(s);
        if (s.startsWith("\x60\x60\x60"))
          return "<pre>" + esc(s.slice(3, -3)) + "</pre>";
        if (s.startsWith("\x60"))
          return "<code>" + esc(s.slice(1, -1)) + "</code>";
        if (s.startsWith("**"))
          return "<strong>" + esc(s.slice(2, -2)) + "</strong>";
        if (s.startsWith("__")) return "<u>" + esc(s.slice(2, -2)) + "</u>";
        if (s.startsWith("*")) return "<em>" + esc(s.slice(1, -1)) + "</em>";
        if (s.startsWith("["))
          return (
            '<span class="link">' + esc(s.slice(1, s.indexOf("]("))) + "</span>"
          );
        if (s.startsWith("<t:")) {
          const [, n, f] = s.slice(1, -1).split(":");
          return '<span class="stamp">' + date(Number(n) * 1000, f) + "</span>";
        }
        if (/^<a?:/.test(s)) return esc(":" + s.split(":")[1] + ":");
        const id = s.match(/\d+/)?.[0];
        return (
          '<span class="mention">' +
          (id ? esc((s.startsWith("<#") ? "#" : "@") + id) : esc(s)) +
          "</span>"
        );
      })
      .join("");
  }
  function normal(input) {
    if (!input || typeof input !== "object" || Array.isArray(input))
      throw Error("Paste one message object or one embed object.");
    if (!("embeds" in input || "content" in input)) {
      if (
        ![
          "title",
          "author",
          "description",
          "fields",
          "image",
          "thumbnail",
          "footer",
          "timestamp",
        ].some((k) => k in input)
      )
        throw Error("Expected content, embeds, or a rich embed.");
      input = { embeds: [input] };
    }
    if (input.content != null && typeof input.content !== "string")
      throw Error("content must be a string.");
    if ("embeds" in input && !Array.isArray(input.embeds))
      throw Error("embeds must be an array.");
    for (const e of input.embeds || []) {
      if (!e || typeof e !== "object" || Array.isArray(e))
        throw Error("Each embed must be an object.");
      if (
        e.fields != null &&
        (!Array.isArray(e.fields) ||
          e.fields.some(
            (f) =>
              !f || typeof f.name !== "string" || typeof f.value !== "string",
          ))
      )
        throw Error("Each field needs a name and a value.");
    }
    return input;
  }
  function media(item, cls, label) {
    if (!item?.url) return "";
    if (
      /^data:image\/(?:png|jpeg|webp|gif);base64,[A-Za-z0-9+/=]+$/i.test(
        item.url,
      )
    )
      return (
        '<img class="' +
        cls +
        '" src="' +
        esc(item.url) +
        '" alt="' +
        label +
        '">'
      );
    return (
      '<span class="media ' +
      cls +
      '" aria-label="' +
      label +
      '">' +
      label +
      "</span>"
    );
  }
  function fields(fs) {
    let html = "",
      group = [];
    function flush() {
      if (group.length)
        html +=
          '<div class="fieldrow" style="--n:' +
          group.length +
          '">' +
          group.join("") +
          "</div>";
      group = [];
    }
    for (const f of fs || []) {
      if (!f.inline) flush();
      group.push(
        '<div class="field"><b>' +
          rich(f.name) +
          "</b><div>" +
          rich(f.value) +
          "</div></div>",
      );
      if (!f.inline || group.length === 3) flush();
    }
    flush();
    return html;
  }
  function embed(e) {
    const color =
      Number.isInteger(e.color) && e.color >= 0 && e.color <= 0xffffff
        ? "#" + e.color.toString(16).padStart(6, "0")
        : "#202225";
    const icon = (on) =>
      on ? '<span class="tinyicon" aria-hidden="true"></span>' : "";
    return (
      '<div class="embed" style="--accent:' +
      color +
      '">' +
      media(e.thumbnail, "thumb", "Thumbnail") +
      (e.author?.name
        ? '<div class="author">' +
          icon(e.author.icon_url) +
          esc(e.author.name) +
          "</div>"
        : "") +
      (e.title
        ? '<div class="etitle ' +
          (e.url ? "link" : "") +
          '">' +
          rich(e.title) +
          "</div>"
        : "") +
      (e.description
        ? '<div class="desc">' + rich(e.description) + "</div>"
        : "") +
      fields(e.fields) +
      media(e.image, "picture", "Image") +
      (e.footer?.text || e.timestamp
        ? '<div class="footer">' +
          icon(e.footer?.icon_url) +
          esc(e.footer?.text) +
          (e.footer?.text && e.timestamp ? " · " : "") +
          date(e.timestamp) +
          "</div>"
        : "") +
      "</div>"
    );
  }
  function message(input) {
    const m = normal(input);
    return (
      '<article class="msg"><span class="avatar">B</span><div class="msgbody"><div class="by">Example bot <span class="app">APP</span> <small>20:24</small></div>' +
      (m.content ? '<div class="content">' + rich(m.content) + "</div>" : "") +
      (m.embeds || []).map(embed).join("") +
      "</div></article>"
    );
  }
  return { normal, message, esc };
})();
if (typeof module !== "undefined" && module.exports)
  module.exports = DiscordPreview;
